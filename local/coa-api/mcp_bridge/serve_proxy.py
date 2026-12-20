"""The COA MCP server (Serve's AgentCore MCP runtime) for Claude Code, signed in.

Upstream, an MCP client reaches the runtime through `packages/mcp-proxy`, which logs in to
Cognito with PKCE in a browser and adds the Bearer token. Locally this route does that
part: http://localhost:8095/serve/mcp forwards each Streamable HTTP request to the
runtime's data plane on coa-api (router/agentcore.py), with an ID token of the local user
for the MCP app client. The runtime still verifies the token and applies COA's Cedar
policy and grants to every tool call.

The port is bound to 127.0.0.1 only. Because this route adds credentials, it also refuses
a Host or Origin other than localhost, so a web page cannot reach it by DNS rebinding.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import urllib.parse

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from .cognito import CognitoTokenProvider

PLAN = json.load(open(os.environ.get("COA_PLAN", "/runtime/plan.json"), encoding="utf-8"))
AGENTCORE_URL = os.environ.get("COA_AGENTCORE_URL", "http://coa-api:8080").rstrip("/")
_RUNTIME = PLAN["agentRuntimes"]["coa_dev_mcp_server"]
TARGET = f"{AGENTCORE_URL}/runtimes/{urllib.parse.quote(_RUNTIME['arn'], safe='')}/invocations?qualifier=DEFAULT"
_LOCAL_HOST = re.compile(r"^(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$")
_LOCAL_ORIGIN = re.compile(r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$")
_PASS_IN = ("accept", "content-type", "mcp-session-id", "mcp-protocol-version", "last-event-id")
_HOP = {"content-length", "transfer-encoding", "connection", "content-encoding"}

_tokens = CognitoTokenProvider(_RUNTIME["allowedAudience"][0])
_client = httpx.AsyncClient(timeout=httpx.Timeout(900.0, connect=10.0))


def register(mcp) -> None:
    @mcp.custom_route("/serve/mcp", methods=["GET", "POST", "DELETE"])
    async def serve_mcp(request: Request) -> Response:
        origin = request.headers.get("origin")
        if not _LOCAL_HOST.match(request.headers.get("host", "")) or (origin and not _LOCAL_ORIGIN.match(origin)):
            return JSONResponse({"error": "only localhost may use this endpoint"}, status_code=403)
        token = await asyncio.to_thread(_tokens.get_id_token)
        headers = {k: v for k, v in request.headers.items() if k.lower() in _PASS_IN}
        headers["Authorization"] = f"Bearer {token}"
        upstream = await _client.send(
            _client.build_request(request.method, TARGET, content=await request.body() or None, headers=headers),
            stream=True,
        )
        out = {k: v for k, v in upstream.headers.items() if k.lower() not in _HOP}

        async def chunks():
            try:
                async for chunk in upstream.aiter_bytes():
                    yield chunk
            finally:
                await upstream.aclose()

        return StreamingResponse(chunks(), status_code=upstream.status_code, headers=out)
