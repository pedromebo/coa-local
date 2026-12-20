"""Neptune SPARQL dialect over Fuseki.

tls-proxy sends https://neptune:8182/sparql here; this forwards to Fuseki's dataset after
closing the two gaps between Neptune's SPARQL and standard SPARQL 1.1 that COA relies on:

* Default prefixes. Neptune predeclares rdf:, rdfs:, owl: and xsd:, and COA's Serve
  queries use owl:Class without declaring it; Fuseki answers 400 "Unresolved prefixed
  name". A prefix the query uses but does not declare is added to its prologue.
* Query hints. Neptune drops triples like `hint:Query hint:queryTimeout 2000 .`; Fuseki
  would match them as data and return no rows. They are removed.

Everything else (form fields, the Accept header, the answer) passes through unchanged.
"""

from __future__ import annotations

import logging
import os
import re
import urllib.parse

import httpx
from fastapi import Request
from fastapi.responses import Response, StreamingResponse

log = logging.getLogger("coa-api.neptune")

FUSEKI_DATASET = os.environ.get("FUSEKI_DATASET_URL", "http://fuseki:3030/ds")

NEPTUNE_PREFIXES = {
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
    "owl": "http://www.w3.org/2002/07/owl#",
    "xsd": "http://www.w3.org/2001/XMLSchema#",
}
_HINT_NS = "http://aws.amazon.com/neptune/vocab/v01/QueryHints#"
_DECLARED = re.compile(r"(?i)\bPREFIX\s+([A-Za-z][\w.-]*)?\s*:")
_TERM = r'(?:"[^"]*"(?:\^\^\S+)?|[^\s.;}]+)'
_HINT_PREFIXED = re.compile(rf"\bhint:\w+\s+hint:\w+\s+{_TERM}\s*\.?")
_HINT_IRI = re.compile(rf"<{re.escape(_HINT_NS)}\w+>\s+<{re.escape(_HINT_NS)}\w+>\s+{_TERM}\s*\.?")
_HOP_HEADERS = {"content-length", "transfer-encoding", "connection", "content-encoding"}


def rewrite(text: str) -> str:
    """``text`` (a query or an update) in the SPARQL 1.1 Fuseki accepts."""
    out = _HINT_IRI.sub(" ", text)
    if "hint:" in out:
        out = _HINT_PREFIXED.sub(" ", out)
    declared = {m or "" for m in _DECLARED.findall(out)}
    missing = [
        f"PREFIX {p}: <{iri}>"
        for p, iri in NEPTUNE_PREFIXES.items()
        if p not in declared and re.search(rf"(?<![\w:<#/]){p}:", out)
    ]
    return ("\n".join(missing) + "\n" + out) if missing else out


class NeptuneFront:
    def __init__(self) -> None:
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=10.0))

    async def close(self) -> None:
        await self._client.aclose()

    async def handle(self, request: Request) -> Response:
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        headers = {k: v for k, v in request.headers.items() if k.lower() in ("accept", "content-type")}
        params = list(request.query_params.multi_items())
        body = b""
        if request.method == "GET":
            params = [(k, rewrite(v) if k in ("query", "update") else v) for k, v in params]
        elif ctype == "application/x-www-form-urlencoded":
            fields = urllib.parse.parse_qsl((await request.body()).decode(), keep_blank_values=True)
            fields = [(k, rewrite(v) if k in ("query", "update") else v) for k, v in fields]
            body = urllib.parse.urlencode(fields).encode()
        elif ctype in ("application/sparql-query", "application/sparql-update"):
            body = rewrite((await request.body()).decode()).encode()
        else:
            body = await request.body()
        upstream = await self._client.send(
            self._client.build_request(request.method, FUSEKI_DATASET, params=params, content=body or None, headers=headers),
            stream=True,
        )
        out_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in _HOP_HEADERS}

        async def chunks():
            try:
                async for chunk in upstream.aiter_bytes():
                    yield chunk
            finally:
                await upstream.aclose()

        return StreamingResponse(chunks(), status_code=upstream.status_code, headers=out_headers)
