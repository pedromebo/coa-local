"""Smoke test of the coa-mcp bridge with a real MCP client (streamable HTTP)."""
import asyncio, json, os, sys
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

URL = os.environ.get("COA_MCP_URL", "http://coa-mcp:8080/mcp")

def text(res):
    return " ".join(c.text for c in res.content if getattr(c, "text", None))

async def main() -> int:
    ok = True
    async with streamablehttp_client(URL) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = (await s.list_tools()).tools
            names = {t.name for t in tools}
            print(f"tools: {len(tools)}")
            for need in ("list_namespaces", "get_namespace", "create_namespace", "list_grants"):
                print(("OK  " if need in names else "FAIL"), "tool", need); ok &= need in names
            gn = next(t for t in tools if t.name == "get_namespace")
            print("get_namespace schema:", json.dumps(gn.inputSchema)[:200])
            res = await s.call_tool("list_namespaces", {})
            body = text(res); print("list_namespaces ->", body[:300])
            ok &= not res.isError and "namespace" in body.lower()
            ns = json.loads(body)
            items = ns.get("namespaces") or ns.get("items") or []
            if items:
                nid = items[0].get("namespaceId") or items[0].get("id")
                res = await s.call_tool("get_namespace", {"namespace_id": nid})
                print("get_namespace ->", text(res)[:300]); ok &= not res.isError
                res = await s.call_tool("list_grants", {"namespace_id": nid})
                print("list_grants ->", text(res)[:300]); ok &= not res.isError
    print("RESULT", "OK" if ok else "FAIL")
    return 0 if ok else 1

sys.exit(asyncio.run(main()))
