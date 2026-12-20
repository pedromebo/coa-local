"""Local stand-in for API Gateway (REST, v1 proxy integrations) in front of the COA Lambdas.

Routes, the REQUEST authorizer, CORS preflights and gateway responses all come from the
RestApi definition in the synthesised templates (via /runtime/plan.json), so the local API
answers the same paths, with the same auth, as the deployed one. Each request:

  1. matches an OpenAPI path (the `/prod` stage prefix is optional);
  2. runs the authorizer Lambda for secured routes and enforces its policy;
  3. sends a proxy event to the route's Lambda and returns its response as is.

Routes whose Lambda is not part of the local stack yet answer 501.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from . import loopback
from .agentcore import AgentCore
from .ecs import TaskRunner
from .events import EventBus, SqsPollers
from .functions import FunctionUnavailable, Registry
from .neptune import NeptuneFront
from .opencypher import OpenCypherFront
from .sfn import StepFunctions, TaskFailed

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("coa-api")

PLAN_PATH = os.environ.get("COA_PLAN", "/runtime/plan.json")
STAGE = "prod"
ACCOUNT = "000000000000"
REGION = os.environ.get("AWS_REGION", "us-east-1")
API_ID = "local"
FLOCI_URL = os.environ.get("AWS_ENDPOINT_URL", "http://floci:4566")
DEFAULT_FUNCTIONS = ",".join(
    [
        "coa-dev-authorizer",
        "coa-dev-namespace-api",
        "coa-dev-roles-api",
        "coa-dev-platform-roles-api",
        "coa-dev-grants-api",
        # namespace deletion pipeline (Step Functions, run by sfn.py)
        "coa-dev-ns-deletion-sources",
        "coa-dev-ns-deletion-metrics",
        "coa-dev-ns-deletion-ontology",
        "coa-dev-ns-deletion-platform",
        "coa-dev-ns-deletion-finalize",
        "coa-dev-ns-deletion-mark-failed",
        # database sources: API, scan pipeline (SQS trigger -> Step Functions), review, deletion
        "coa-dev-sources-api",
        "coa-dev-sources-db-scan-trigger",
        "coa-dev-sources-db-connector",
        "coa-dev-sources-federation-provisioner",
        "coa-dev-sources-db-scan-reaper",
        "coa-dev-sources-bulk-review-worker",
        "coa-dev-sources-delete-worker",
        # ontology: API proxy to the engine service, VKG reload on ontology.deployed
        "coa-dev-ontology-api-proxy",
        "coa-dev-vkg-reload",
        # Serve: the data-layer API (query routes -> AgentCore) and Serve's vector search proxy
        "coa-dev-data-layer-api",
        "coa-dev-aoss-search-proxy",
        # document sources: ingestion (SQS trigger -> Step Functions -> ECS workers), dead
        # letters, run cleanup, deletion, graph check
        "coa-dev-sources-doc-ingestion-trigger",
        "coa-dev-sources-doc-ingestion-dlq-recovery",
        "coa-dev-sources-doc-run-cleanup",
        "coa-dev-sources-doc-deletion-cleanup",
        "coa-dev-sources-graph-verify",
        # metrics: the metric API (CRUD, validation, evaluation through Serve's tier-1 code and
        # its direct-JDBC executor) and OSI import (SQS worker, dead letters)
        "coa-dev-metric-api",
        "coa-dev-metric-import-worker",
        "coa-dev-metric-import-dlq-recovery",
    ]
)


class Route:
    def __init__(self, spec: dict[str, Any]) -> None:
        self.path: str = spec["path"]
        self.method: str = spec["method"]
        self.function: str | None = spec["function"]
        self.auth: bool = spec["auth"]
        self.operation: str | None = spec.get("operationId")
        pattern, self.params = "", []
        for part in self.path.strip("/").split("/"):
            if part.startswith("{") and part.endswith("}"):
                name = part[1:-1]
                greedy = name.endswith("+")
                name = name.rstrip("+")
                self.params.append(name)
                pattern += f"/(?P<{name}>.+)" if greedy else f"/(?P<{name}>[^/]+)"
            elif part:
                pattern += "/" + re.escape(part)
        self.regex = re.compile("^" + (pattern or "/") + "/?$")
        # Literal segments win over parameters, as in API Gateway.
        self.rank = (-sum(1 for p in self.path.split("/") if p and not p.startswith("{")), self.path.count("+"))


class Api:
    def __init__(self, plan: dict[str, Any]) -> None:
        api = plan["api"]
        self.routes = sorted((Route(r) for r in api["routes"]), key=lambda r: r.rank)
        self.cors: dict[str, dict[str, str]] = api["cors"]
        self.authorizer: str = api["authorizer"]
        self.responses = {
            kind: {k.rsplit(".", 1)[-1]: v.strip("'") for k, v in params.items()}
            for kind, params in api["gatewayResponses"].items()
        }

    def match(self, method: str, path: str) -> tuple[Route | None, dict[str, str], bool]:
        """Returns (route, path params, path_exists)."""
        exists = False
        for route in self.routes:
            m = route.regex.match(path)
            if m:
                exists = True
                if route.method == method or route.method == "ANY":
                    return route, m.groupdict(), True
        return None, {}, exists

    def cors_for(self, path: str) -> dict[str, str] | None:
        for template, headers in self.cors.items():
            if Route({"path": template, "method": "OPTIONS", "function": None, "auth": False}).regex.match(path):
                return headers
        return None

    def gateway_error(self, status: int, message: str, key: str = "message") -> Response:
        headers = dict(self.responses.get("DEFAULT_5XX" if status >= 500 else "DEFAULT_4XX", {}))
        headers["x-amzn-ErrorType"] = {401: "UnauthorizedException", 403: "AccessDeniedException"}.get(status, "")
        return JSONResponse({key: message}, status_code=status, headers={k: v for k, v in headers.items() if v})


def _write_ca_bundle() -> None:
    """System roots + the local CA (sample-db, aoss) for REQUESTS_CA_BUNDLE."""
    target = os.environ.get("REQUESTS_CA_BUNDLE")
    if not target:
        return
    parts = []
    for path in ("/etc/ssl/certs/ca-certificates.crt", "/certs/ca.pem"):
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                parts.append(fh.read())
    with open(target, "w", encoding="utf-8") as fh:
        fh.write("\n".join(parts))


@asynccontextmanager
async def lifespan(app: FastAPI):
    with open(PLAN_PATH, encoding="utf-8") as fh:
        plan = json.load(fh)
    forwarder = await loopback.start(4566, "floci", 4566)
    _write_ca_bundle()
    enabled = [f.strip() for f in os.environ.get("COA_FUNCTIONS", DEFAULT_FUNCTIONS).split(",") if f.strip()]
    app.state.api = Api(plan)
    app.state.registry = Registry(plan, enabled, int(os.environ.get("FUNCTION_CONCURRENCY", "2")))
    app.state.bus = EventBus(plan.get("eventRules", []), app.state.registry, ACCOUNT, REGION)
    app.state.sfn = StepFunctions(
        plan.get("stateMachines", {}),
        app.state.registry,
        TaskRunner(plan.get("taskDefinitions", {}), ACCOUNT, REGION),
        app.state.bus,
    )
    app.state.agentcore = AgentCore(plan)
    app.state.neptune = NeptuneFront()
    app.state.opencypher = OpenCypherFront()
    log.info("loaded %d routes; local functions: %s", len(app.state.api.routes), ", ".join(app.state.registry.functions))
    pollers = SqsPollers(plan.get("eventSources", []), app.state.registry, REGION)
    if os.environ.get("COA_SQS_POLLERS", "true").lower() == "true":
        pollers.start()
    try:
        await app.state.registry.get(app.state.api.authorizer).invoke({"type": "REQUEST", "headers": {}, "methodArn": ""})
    except Exception as exc:  # warm-up only
        log.warning("authorizer warm-up failed: %s", exc)
    yield
    await pollers.stop()
    await app.state.agentcore.close()
    await app.state.neptune.close()
    await app.state.opencypher.close()
    app.state.registry.close()
    forwarder.close()


app = FastAPI(title="coa-api (local API Gateway)", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/_local/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "functions": sorted(app.state.registry.functions)}


@app.post("/2015-03-31/functions/{name}/invocations")
async def lambda_invoke(name: str, request: Request) -> Response:
    """Lambda Invoke API (functions call each other through boto3 with AWS_ENDPOINT_URL_LAMBDA)."""
    name = name.split(":function:")[-1].split(":")[0]
    raw = await request.body()
    payload = json.loads(raw) if raw else {}
    sfn: StepFunctions = app.state.sfn
    if request.headers.get("x-amz-invocation-type") == "Event":
        asyncio.create_task(_invoke_async(sfn, name, payload))
        return Response(status_code=202)
    try:
        result = await sfn.invoke_lambda(name, payload)
    except TaskFailed as exc:
        if exc.error == "Lambda.ResourceNotFoundException":
            return JSONResponse(
                {"Type": "User", "message": f"Function not found: {name} ({exc.cause})"},
                status_code=404,
                headers={"x-amzn-ErrorType": "ResourceNotFoundException"},
            )
        return Response(content=exc.cause, status_code=200, headers={"X-Amz-Function-Error": "Unhandled", "content-type": "application/json"})
    return JSONResponse(result, status_code=200)


async def _invoke_async(sfn: StepFunctions, name: str, payload: Any) -> None:
    try:
        await sfn.invoke_lambda(name, payload)
    except TaskFailed as exc:
        log.warning("async invoke of %s failed: %s", name, exc)


def _headers(request: Request) -> tuple[dict[str, str], dict[str, list[str]]]:
    single: dict[str, str] = {}
    multi: dict[str, list[str]] = {}
    for key, value in request.headers.items():
        # API Gateway keeps the client's casing; Starlette lowercases. Handlers in this repo
        # look up both spellings, and the authorizer checks Authorization/authorization.
        single[key] = value
        multi.setdefault(key, []).append(value)
    if "authorization" in single:
        single["Authorization"] = single["authorization"]
    return single, multi


def _query(request: Request) -> tuple[dict[str, str] | None, dict[str, list[str]] | None]:
    if not request.query_params:
        return None, None
    multi: dict[str, list[str]] = {}
    for key, value in request.query_params.multi_items():
        multi.setdefault(key, []).append(value)
    return {k: v[-1] for k, v in multi.items()}, multi


def _request_context(request: Request, route: Route, path: str, request_id: str) -> dict[str, Any]:
    return {
        "accountId": ACCOUNT,
        "apiId": API_ID,
        "stage": STAGE,
        "requestId": request_id,
        "extendedRequestId": request_id,
        "resourceId": route.operation or route.path,
        "resourcePath": route.path,
        "httpMethod": route.method,
        "path": f"/{STAGE}{path}",
        "protocol": "HTTP/1.1",
        "domainName": request.url.hostname or "localhost",
        "requestTimeEpoch": int(time.time() * 1000),
        "identity": {
            "sourceIp": request.client.host if request.client else "127.0.0.1",
            "userAgent": request.headers.get("user-agent", ""),
        },
    }


def _policy_allows(policy: dict[str, Any], method_arn: str) -> bool:
    allowed = False
    for stmt in (policy.get("policyDocument") or {}).get("Statement", []):
        resources = stmt.get("Resource")
        resources = resources if isinstance(resources, list) else [resources]
        hit = any(re.fullmatch(re.escape(r).replace(r"\*", ".*"), method_arn) for r in resources if r)
        if hit and stmt.get("Effect") == "Deny":
            return False
        if hit and stmt.get("Effect") == "Allow":
            allowed = True
    return allowed


@app.api_route("/runtimes/{arn:path}/invocations", methods=["GET", "POST", "DELETE"])
async def agentcore_invoke(arn: str, request: Request) -> Response:
    """AgentCore Runtime data plane (router/agentcore.py)."""
    return await app.state.agentcore.handle(arn, request)


@app.api_route("/_neptune/sparql", methods=["GET", "POST"])
async def neptune_sparql(request: Request) -> Response:
    """Neptune SPARQL endpoint behind tls-proxy (router/neptune.py)."""
    return await app.state.neptune.handle(request)


@app.api_route("/_neptune/opencypher", methods=["GET", "POST"])
async def neptune_opencypher(request: Request) -> Response:
    """Neptune openCypher endpoint behind tls-proxy, run on Neo4j (router/opencypher.py)."""
    return await app.state.opencypher.handle(request)


@app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
async def proxy(full_path: str, request: Request) -> Response:
    target = request.headers.get("x-amz-target", "")
    if target.startswith("AWSStepFunctions."):
        raw = await request.body()
        status, out = await app.state.sfn.handle(target.split(".", 1)[1], json.loads(raw or b"{}"))
        return JSONResponse(out, status_code=status, media_type="application/x-amz-json-1.0")
    if target == "AWSEvents.PutEvents":
        # Custom events go to the local bus, which runs the rules' Lambda targets here.
        body = json.loads(await request.body() or b"{}")
        results = []
        for entry in body.get("Entries", []):
            try:
                detail = json.loads(entry.get("Detail") or "{}")
            except ValueError:
                results.append({"ErrorCode": "MalformedDetail", "ErrorMessage": "Detail is not valid JSON"})
                continue
            app.state.bus.publish(entry.get("Source", ""), entry.get("DetailType", ""), detail, entry.get("Resources"))
            results.append({"EventId": str(uuid.uuid4())})
        log.info("PutEvents: %d event(s) published on the local bus", len(results))
        return JSONResponse({"FailedEntryCount": sum("ErrorCode" in r for r in results), "Entries": results},
                            media_type="application/x-amz-json-1.1")
    if target.startswith("AWSEvents."):
        # Rules, buses, archives: Floci keeps them.
        async with httpx.AsyncClient(timeout=30) as client:
            headers = {k: v for k, v in request.headers.items() if k.lower() not in ("host", "content-length")}
            r = await client.post(FLOCI_URL, content=await request.body(), headers=headers)
        return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))
    api: Api = app.state.api
    registry: Registry = app.state.registry
    path = "/" + full_path
    if path == f"/{STAGE}" or path.startswith(f"/{STAGE}/"):
        path = path[len(STAGE) + 1 :] or "/"
    method = request.method.upper()

    if method == "OPTIONS":
        cors = api.cors_for(path)
        if cors is None:
            return api.gateway_error(403, "Missing Authentication Token")
        return Response(status_code=200, headers=cors)

    route, path_params, exists = api.match(method, path)
    if route is None:
        return api.gateway_error(403, "Missing Authentication Token")
    if route.function is None:  # mock integration (health check)
        return JSONResponse({"status": "healthy"}, headers=api.cors_for(path) and {"Access-Control-Allow-Origin": "*"})

    request_id = str(uuid.uuid4())
    headers, multi_headers = _headers(request)
    query, multi_query = _query(request)
    context = _request_context(request, route, path, request_id)
    method_arn = f"arn:aws:execute-api:{REGION}:{ACCOUNT}:{API_ID}/{STAGE}/{method}{path}"

    if route.auth:
        if not headers.get("authorization"):
            return api.gateway_error(401, "Unauthorized")
        auth_event = {
            "type": "REQUEST",
            "methodArn": method_arn,
            "resource": route.path,
            "path": path,
            "httpMethod": method,
            "headers": headers,
            "multiValueHeaders": multi_headers,
            "queryStringParameters": query,
            "multiValueQueryStringParameters": multi_query,
            "pathParameters": path_params or None,
            "stageVariables": None,
            "requestContext": context,
        }
        try:
            outcome = await registry.get(api.authorizer).invoke(auth_event)
        except Exception as exc:
            log.exception("authorizer invocation failed")
            return api.gateway_error(500, f"Authorizer error: {exc}")
        if "error" in outcome:
            # A Lambda authorizer that raises "Unauthorized" makes API Gateway answer 401.
            if "Unauthorized" in outcome["error"]:
                return api.gateway_error(401, "Unauthorized")
            log.error("authorizer error: %s", outcome.get("trace"))
            return api.gateway_error(500, "Internal server error")
        policy = outcome["ok"] or {}
        if not _policy_allows(policy, method_arn):
            return api.gateway_error(403, "User is not authorized to access this resource with an explicit deny", key="Message")
        context["authorizer"] = {**{k: v for k, v in (policy.get("context") or {}).items()}, "principalId": policy.get("principalId", "")}

    raw = await request.body()
    body: str | None = None
    is_b64 = False
    if raw:
        try:
            body = raw.decode("utf-8")
        except UnicodeDecodeError:
            body, is_b64 = base64.b64encode(raw).decode(), True

    event = {
        "resource": route.path,
        "path": path,
        "httpMethod": method,
        "headers": headers,
        "multiValueHeaders": multi_headers,
        "queryStringParameters": query,
        "multiValueQueryStringParameters": multi_query,
        "pathParameters": path_params or None,
        "stageVariables": None,
        "requestContext": context,
        "body": body,
        "isBase64Encoded": is_b64,
    }
    try:
        fn = registry.get(route.function)
        outcome = await fn.invoke(event)
    except FunctionUnavailable as exc:
        return JSONResponse(
            {"message": str(exc), "operation": route.operation},
            status_code=501,
            headers={"Access-Control-Allow-Origin": "*"},
        )
    except TimeoutError:
        return api.gateway_error(504, "Endpoint request timed out")
    except Exception as exc:
        log.exception("invocation of %s failed", route.function)
        return api.gateway_error(502, f"Internal server error ({exc})")
    if "error" in outcome:
        log.error("%s raised: %s", route.function, outcome.get("trace"))
        return api.gateway_error(502, "Internal server error")
    return _lambda_response(outcome["ok"])


def _lambda_response(result: Any) -> Response:
    if not isinstance(result, dict) or "statusCode" not in result:
        # API Gateway rejects a malformed proxy response.
        return JSONResponse({"message": "Internal server error"}, status_code=502)
    body = result.get("body") or ""
    content = base64.b64decode(body) if result.get("isBase64Encoded") else str(body).encode("utf-8")
    raw_headers: list[tuple[bytes, bytes]] = []
    seen: set[str] = set()
    for key, values in (result.get("multiValueHeaders") or {}).items():
        seen.add(key.lower())
        for value in values:
            raw_headers.append((key.lower().encode(), str(value).encode()))
    for key, value in (result.get("headers") or {}).items():
        if key.lower() not in seen and key.lower() != "content-length":
            raw_headers.append((key.lower().encode(), str(value).encode()))
    if not any(k == b"content-type" for k, _ in raw_headers):
        raw_headers.append((b"content-type", b"application/json"))
    response = Response(content=content, status_code=int(result["statusCode"]))
    response.raw_headers = [h for h in response.raw_headers if h[0] == b"content-length"] + raw_headers
    return response
