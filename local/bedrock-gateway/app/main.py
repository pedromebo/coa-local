"""Local stand-in for the Amazon Bedrock Runtime API.

Point boto3 at it with AWS_ENDPOINT_URL_BEDROCK_RUNTIME=http://bedrock-gateway:8080[/p/<profile>].
Backends: Anthropic, Ollama, an OpenAI-compatible local server (openai_backend) and Claude Code
in headless mode (claude_code_backend, for a Claude seat without an API key).
Implemented operations: Converse, ConverseStream, InvokeModel (Cohere and Titan embeddings,
native Anthropic bodies) and ApplyGuardrail (always "no intervention").
Request signatures are not checked: the gateway listens only on the compose network and
on 127.0.0.1.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from . import eventstream
from .anthropic_backend import AnthropicBackend
from .claude_code_backend import ClaudeCodeBackend
from .errors import BedrockError, validation
from .ollama_backend import OllamaBackend
from .openai_backend import OpenAIBackend, probe
from .routing import NoRouteError, Router, available_backends

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bedrock-gateway")

ROUTES_FILE = os.environ.get("GATEWAY_ROUTES", "/app/routes.yaml")
EVENTSTREAM = "application/vnd.amazon.eventstream"


@asynccontextmanager
async def lifespan(app: FastAPI):
    timeout = httpx.Timeout(connect=10.0, read=float(os.environ.get("GATEWAY_READ_TIMEOUT", "900")), write=60.0, pool=60.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        available = available_backends()
        app.state.llm_status = "disabled (LLM_BASE_URL not set)"
        if os.environ.get("LLM_BASE_URL", "").strip():
            # The local OpenAI-compatible model joins the routes only if it answers now;
            # otherwise its targets are skipped and the next one (Ollama) serves.
            ok, app.state.llm_status = await probe(client)
            if ok:
                available.add("openai")
            else:
                log.warning("local LLM not used: %s", app.state.llm_status)
        app.state.router = Router.from_file(ROUTES_FILE, available)
        app.state.backends = {
            "anthropic": AnthropicBackend(client),
            "ollama": OllamaBackend(client),
            "openai": OpenAIBackend(client),
            "claude-code": ClaudeCodeBackend(),
        }
        log.info("backends available: %s", sorted(app.state.router.available))
        yield


app = FastAPI(title="bedrock-gateway", lifespan=lifespan)


def _error(err: BedrockError) -> JSONResponse:
    return JSONResponse(
        status_code=err.status,
        content={"message": err.message},
        headers={"x-amzn-ErrorType": f"{err.error_type}:http://internal.amazon.com/coral/com.amazon.bedrock/"},
    )


@app.exception_handler(BedrockError)
async def _on_bedrock_error(_: Request, err: BedrockError) -> JSONResponse:
    return _error(err)


@app.exception_handler(NoRouteError)
async def _on_no_route(_: Request, err: NoRouteError) -> JSONResponse:
    return _error(validation(str(err)))


@app.get("/health")
async def health(request: Request) -> dict[str, Any]:
    router: Router = request.app.state.router
    return {
        "status": "ok",
        "backends": sorted(router.available),
        "local_llm": request.app.state.llm_status,
        "routes": [
            {"name": r.name, "profile": r.profile.pattern, "model": r.model.pattern,
             "targets": [f"{t.backend}/{t.model}" for t in r.targets]}
            for r in router.routes
        ],
    }


@app.get("/resolve")
async def resolve(request: Request, model: str, profile: str = "default") -> dict[str, str]:
    route, target = request.app.state.router.resolve(profile, model)
    return {"route": route.name, "target": f"{target.backend}/{target.model}"}


def _parse(path: str) -> tuple[str, str, str]:
    """Split '[p/<profile>/]model/<modelId>/<op>' into (profile, model_id, op)."""
    profile = "default"
    if path.startswith("p/"):
        _, profile, path = path.split("/", 2)
    if not path.startswith("model/"):
        raise validation(f"unsupported path: /{path}")
    model_id, _, op = path[len("model/"):].rpartition("/")
    if not model_id:
        raise validation(f"missing model id in /{path}")
    return profile, model_id, op


@app.post("/{path:path}")
async def dispatch(path: str, request: Request) -> Response:
    if "/guardrail/" in f"/{path}":
        # ApplyGuardrail: no guardrails locally.
        return JSONResponse({"usage": {}, "action": "NONE", "outputs": [], "assessments": []})

    profile, model_id, op = _parse(path)
    route, target = request.app.state.router.resolve(profile, model_id)
    backend = request.app.state.backends[target.backend]
    started = time.monotonic()
    raw = await request.body()

    if op == "converse":
        req = json.loads(raw or b"{}")
        result = await backend.converse(req, target.model, target.options)
        _log(profile, model_id, target, started, result.get("usage"))
        return JSONResponse(result)

    if op == "converse-stream":
        req = json.loads(raw or b"{}")
        events = backend.converse_stream(req, target.model, target.options).__aiter__()
        first = await events.__anext__()  # upstream errors surface as a normal HTTP error

        async def frames():
            usage = None
            try:
                yield eventstream.event(*first)
                async for name, body in events:
                    if name == "metadata":
                        usage = body.get("usage")
                    yield eventstream.event(name, body)
            except BedrockError as err:
                yield eventstream.exception(err.error_type[0].lower() + err.error_type[1:], err.message)
            finally:
                _log(profile, model_id, target, started, usage, stream=True)

        return StreamingResponse(frames(), media_type=EVENTSTREAM)

    if op == "invoke":
        payload = json.loads(raw or b"{}")
        if "texts" in payload or "inputText" in payload:
            return await _embed(payload, model_id, target, backend, profile, started)
        if "anthropic_version" in payload and target.backend == "anthropic":
            result = await backend.invoke_messages(payload, target.model)
            _log(profile, model_id, target, started, None)
            return JSONResponse(result)
        raise validation(f"InvokeModel body for {model_id!r} is not supported locally; use Converse")

    raise validation(f"operation {op!r} is not supported by the local gateway")


async def _embed(payload: dict[str, Any], model_id: str, target, backend, profile: str, started: float) -> Response:
    if target.backend != "ollama":
        raise validation(f"embeddings for {model_id!r} must route to an ollama target, not {target.backend}")
    if "texts" in payload:  # Cohere
        texts = payload["texts"]
        dims = payload.get("output_dimension") or target.options.get("dimensions")
        vectors = await backend.embed(texts, target.model, dims, target.options)
        body: dict[str, Any] = {
            "id": str(uuid.uuid4()),
            "texts": texts,
            "response_type": "embeddings_by_type",
            "embeddings": {"float": vectors},
        }
    else:  # Titan
        dims = payload.get("dimensions") or target.options.get("dimensions")
        [vector] = await backend.embed([payload["inputText"]], target.model, dims, target.options)
        body = {"embedding": vector, "embeddingsByType": {"float": vector},
                "inputTextTokenCount": max(1, len(payload["inputText"]) // 4)}
    _log(profile, model_id, target, started, None)
    return JSONResponse(body)


def _log(profile: str, model_id: str, target, started: float, usage: dict | None, stream: bool = False) -> None:
    log.info(
        "%s profile=%s model=%s -> %s/%s %dms tokens=%s",
        "stream" if stream else "call", profile, model_id, target.backend, target.model,
        int((time.monotonic() - started) * 1000), (usage or {}).get("totalTokens", "-"),
    )
