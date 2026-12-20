"""Local AgentCore Runtime data plane: /runtimes/{arn}/invocations.

COA runs two AgentCore runtimes, Serve (context-manager, HTTP protocol) and the MCP
server (MCP protocol). Their callers (the web, the data-layer Lambda, the MCP server
itself) build ``https://bedrock-agentcore.<region>.amazonaws.com/runtimes/<arn>/invocations``.
Inside the compose network that name belongs to the TLS proxy, which sends the call
here; the web reaches the same path through its own nginx (/agentcore/).

What AgentCore does in front of a runtime, this does too:
  * the runtime's CustomJWTAuthorizer: a Bearer token signed by the pool's JWKS, from its
    issuer, not expired, with ``aud`` in AllowedAudience (ID tokens) or ``client_id`` in
    AllowedClients / AllowedAudience (access tokens). Anything else is 401/403;
  * only the request headers on the runtime's allowlist (and the session id) reach the
    container, as AgentCore forwards them;
  * HTTP protocol -> POST <container>/invocations, streamed back (SSE);
    MCP protocol  -> <container>/mcp, any method, with the MCP session header.

Which container serves which runtime comes from AGENTCORE_TARGETS
("<runtime name>=<base URL>,...").
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any
from urllib.parse import unquote

import httpx
import jwt
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

log = logging.getLogger("coa-api.agentcore")

SESSION_HEADER = "x-amzn-bedrock-agentcore-runtime-session-id"
PASS_ALWAYS = {SESSION_HEADER, "content-type", "accept", "mcp-session-id", "mcp-protocol-version", "last-event-id"}
CUSTOM_PREFIX = "x-amzn-bedrock-agentcore-runtime-custom-"


class AgentCore:
    def __init__(self, plan: dict[str, Any]) -> None:
        self.runtimes = {r["arn"]: dict(r, name=name) for name, r in (plan.get("agentRuntimes") or {}).items()}
        targets = dict(
            item.split("=", 1) for item in os.environ.get("AGENTCORE_TARGETS", "").split(",") if "=" in item
        )
        for runtime in self.runtimes.values():
            runtime["target"] = targets.get(runtime["name"], "").rstrip("/")
        cognito = plan["cognito"]
        self.issuer = cognito["issuer"]
        self.jwks = jwt.PyJWKClient(cognito["jwksUri"], cache_keys=True, lifespan=3600)
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(connect=5, read=900, write=60, pool=30))

    def _authorize(self, runtime: dict[str, Any], header: str) -> dict[str, Any] | JSONResponse:
        if not header.startswith("Bearer "):
            return JSONResponse({"message": "Missing Bearer token"}, status_code=401)
        token = header[7:]
        try:
            key = self.jwks.get_signing_key_from_jwt(token)
            claims = jwt.decode(token, key.key, algorithms=["RS256"], issuer=self.issuer,
                                options={"verify_aud": False, "require": ["exp", "iss"]})
        except jwt.PyJWTError as exc:
            return JSONResponse({"message": f"Invalid token: {exc.__class__.__name__}"}, status_code=401)
        audiences = set(runtime["allowedAudience"])
        clients = set(runtime["allowedClients"]) or audiences
        aud = claims.get("aud")
        aud_ok = bool(audiences & (set(aud) if isinstance(aud, list) else {aud}))
        client_ok = claims.get("client_id") in clients
        if not (aud_ok or client_ok):
            return JSONResponse({"message": "Token audience/client not allowed for this runtime"}, status_code=403)
        return claims

    def _headers(self, runtime: dict[str, Any], request: Request) -> dict[str, str]:
        allow = {h.lower() for h in runtime["requestHeaderAllowlist"]} | PASS_ALWAYS
        return {k: v for k, v in request.headers.items() if k.lower() in allow or k.lower().startswith(CUSTOM_PREFIX)}

    async def handle(self, arn: str, request: Request) -> Response:
        runtime = self.runtimes.get(unquote(arn))
        if runtime is None:
            return JSONResponse({"message": f"Runtime not found: {unquote(arn)}"}, status_code=404)
        if not runtime["target"]:
            return JSONResponse({"message": f"Runtime {runtime['name']} does not run locally"}, status_code=503)
        claims = self._authorize(runtime, request.headers.get("authorization", ""))
        if isinstance(claims, Response):
            return claims
        headers = self._headers(runtime, request)
        if runtime["protocol"] == "MCP":
            url = f"{runtime['target']}/mcp"
        else:
            url = f"{runtime['target']}/invocations"
        body = await request.body()
        started = time.monotonic()
        try:
            upstream = await self.client.send(
                self.client.build_request(request.method, url, content=body, headers=headers), stream=True
            )
        except httpx.HTTPError as exc:
            log.warning("%s: %s unreachable: %s", runtime["name"], url, exc)
            return JSONResponse({"message": f"Runtime {runtime['name']} is not answering"}, status_code=502)
        log.info("%s %s -> %s %d (sub=%s)", request.method, runtime["name"], url, upstream.status_code,
                 str(claims.get("sub", ""))[:8])

        async def relay():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()
                log.info("%s: stream closed after %.1fs", runtime["name"], time.monotonic() - started)

        out_headers = {k: v for k, v in upstream.headers.items()
                       if k.lower() in ("content-type", "mcp-session-id", "cache-control", SESSION_HEADER)}
        if SESSION_HEADER in request.headers:
            out_headers.setdefault(SESSION_HEADER, request.headers[SESSION_HEADER])
        return StreamingResponse(relay(), status_code=upstream.status_code, headers=out_headers)

    async def close(self) -> None:
        await self.client.aclose()
