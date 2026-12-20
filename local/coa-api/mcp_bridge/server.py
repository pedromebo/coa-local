"""MCP bridge: the COA workflow-agents tools, served to Claude Code without their inner LLM.

Upstream, `coa-workflow-agents` wraps these tools in a Strands supervisor agent that runs
on Bedrock and exposes one MCP tool, `run_workflow`. Locally, Claude Code is the agent:
this server lists each tool itself (list_namespaces, create_namespace, grants, onboarding,
induction, ontology, rules, metrics, status...), so Claude plans the workflow and every
call still goes through the COA REST API with a Cognito token, under COA's Cedar policy.

Tools are built per call for the namespace given in `namespace_id`, like the upstream
sub-agents, which build theirs for one namespace. Claude Code's own tool permissions gate
each mutating call; destructive tools keep their dry-run + confirmation-code protocol.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import typing
from typing import Any, Callable

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from coa_workflow_agents.clients.coa_api_client import CoaApiClient, CoaApiError
from coa_workflow_agents.tools.acceptance import build_acceptance_tools
from coa_workflow_agents.tools.admin import build_admin_tools
from coa_workflow_agents.tools.grants import build_grant_tools
from coa_workflow_agents.tools.induction import build_induction_tools
from coa_workflow_agents.tools.metrics import build_metrics_tools
from coa_workflow_agents.tools.onboarding import build_onboarding_tools
from coa_workflow_agents.tools.ontology import build_ontology_tools
from coa_workflow_agents.tools.rules import build_rules_tools
from coa_workflow_agents.tools.status import build_status_tools

from . import s3_local, serve_proxy
from .cognito import CognitoTokenProvider

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("coa-mcp")

PLAN = json.load(open(os.environ.get("COA_PLAN", "/runtime/plan.json"), encoding="utf-8"))
API_URL = os.environ.get("COA_API_URL", "http://coa-api:8080/prod")
REVIEW_DIR = os.environ.get("REVIEW_DIR", "/tmp/coa-reviews")

s3_local.install()  # presigned URLs are http://localhost:4566 here (Floci): see s3_local.py

FAMILIES: list[tuple[str, Callable[..., list[Any]]]] = [
    ("status", build_status_tools),
    ("admin", build_admin_tools),
    ("grants", build_grant_tools),
    ("onboarding", lambda c, ns: build_onboarding_tools(c, ns, review_dir=REVIEW_DIR)),
    ("acceptance", build_acceptance_tools),
    ("induction", build_induction_tools),
    ("ontology", build_ontology_tools),
    ("rules", build_rules_tools),
    ("metrics", build_metrics_tools),
]
# Tools that do not act on one namespace.
NAMESPACE_FREE = {"list_namespaces", "create_namespace"}


client = CoaApiClient(base_url=API_URL, token_provider=CognitoTokenProvider(PLAN["cognito"]["webClientId"]))


def _tools_for(namespace_id: str) -> dict[str, Any]:
    tools: dict[str, Any] = {}
    for _, build in FAMILIES:
        for t in build(client, namespace_id):
            tools.setdefault(t.tool_name, t)
    return tools


def _catalogue() -> list[tuple[str, str, Any]]:
    """(family, name, tool) for every tool, built against a placeholder namespace."""
    seen: set[str] = set()
    out = []
    for family, build in FAMILIES:
        for t in build(client, "_schema_"):
            if t.tool_name not in seen:
                seen.add(t.tool_name)
                out.append((family, t.tool_name, t))
    return out


mcp = FastMCP(
    "coa-local",
    instructions=(
        "Tools of the Context Ontology Accelerator running locally. Most act on one namespace: pass its id "
        "as namespace_id (list_namespaces gives the ids). Mutating tools that can lose data first return a "
        "preview with a confirmationCode; call again with apply=True and that code only after the user agrees."
    ),
    host="0.0.0.0",
    port=8080,
    stateless_http=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=["localhost:*", "127.0.0.1:*", "coa-mcp:*"]),
)


def _register(family: str, name: str, tool: Any) -> None:
    func = getattr(tool, "_tool_func", None) or getattr(tool, "original_function", None)
    sig = inspect.signature(func) if func else inspect.Signature()
    # The tool modules use `from __future__ import annotations`: resolve the strings there.
    hints = typing.get_type_hints(func) if func else {}
    params = [
        p.replace(kind=inspect.Parameter.KEYWORD_ONLY, annotation=hints.get(p.name, p.annotation))
        for p in sig.parameters.values()
    ]
    needs_ns = name not in NAMESPACE_FREE
    if needs_ns:
        params.insert(0, inspect.Parameter("namespace_id", inspect.Parameter.KEYWORD_ONLY, annotation=str))

    def call(**kwargs: Any) -> Any:
        namespace_id = kwargs.pop("namespace_id", "_none_") if needs_ns else "_none_"
        target = _tools_for(namespace_id)[name]
        try:
            return target(**kwargs)
        except CoaApiError as exc:
            return {"error": str(exc)}

    call.__signature__ = sig.replace(parameters=params, return_annotation=Any)  # type: ignore[attr-defined]
    call.__name__ = name
    description = tool.tool_spec.get("description", "")
    prefix = f"[{family}] " + ("Pass namespace_id. " if needs_ns else "")
    mcp.add_tool(call, name=name, description=prefix + description)


for _family, _name, _tool in _catalogue():
    _register(_family, _name, _tool)
log.info("registered %d COA tools", len(mcp._tool_manager.list_tools()))
serve_proxy.register(mcp)  # /serve/mcp: the COA MCP server runtime, signed in

if __name__ == "__main__":
    mcp.run(transport="streamable-http")
