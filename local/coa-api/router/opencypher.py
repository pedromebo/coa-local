"""Neptune openCypher over Neo4j.

The document pipeline (graphrag-toolkit's Neptune Database store) and Serve's tier 3 talk
to Neptune's openCypher HTTP API: ``POST https://neptune:8182/opencypher`` with a query
and JSON parameters (what boto3's ``neptunedata`` client sends), answered with
``{"results": [...]}``. tls-proxy sends that path here and this runs it on Neo4j, after
closing the gaps between Neptune's openCypher and Neo4j's Cypher that COA relies on:

* Node ids. Neptune keys every node by ``~id``: ``MERGE (c:`__Chunk__`{`~id`: $id})``
  sets it and ``id(c)`` reads it back as that string. Neo4j stores ``~id`` as an ordinary
  property (the backticks make the name valid), and ``id(x)`` is rewritten to
  ``x.`~id``` so it returns the same string instead of Neo4j's internal integer.
* Lookups by id. Neptune indexes ``~id``; here each label a query names gets an index on
  ``~id`` the first time it is seen (``CREATE INDEX IF NOT EXISTS``), and entity labels one
  on ``search_str`` too. Neo4j indexes are per label, so a lookup by id with no label
  (``MATCH (n) WHERE id(n) = $id``), direct on Neptune, reads every node here: the
  kg-build container patches graphrag-toolkit's queries that do it (launcher/pyhooks,
  ``COA_SOURCE_PATCHES=neo4j-entity-labels``).
* Results. Nodes and relationships come back in Neptune's shape (``~id``,
  ``~entityType``, ``~labels`` or ``~type``, ``~properties``); temporal values as ISO text.
* Errors. Cypher errors answer 400 ``MalformedQueryException``; Neo4j transient errors
  (lock conflicts between concurrent MERGEs) are retried, then answer 500
  ``ConcurrentModificationException``, which graphrag-toolkit retries like on Neptune.

Each request is one auto-commit transaction, as each Neptune HTTP query is.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.parse
import uuid
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response

log = logging.getLogger("coa-api.opencypher")

NEO4J_URL = os.environ.get("NEO4J_URL", "bolt://neo4j:7687")
NEO4J_USER = os.environ.get("NEO4J_USER", "neo4j")

# id(x) -> x.`~id`, but not elementId(x), uuid(x) or a.id(x)
_ID_CALL = re.compile(r"(?<![\w.`$])id\(\s*([A-Za-z_]\w*)\s*\)")
_LABEL_TICKED = re.compile(r"\(\s*[A-Za-z_]?\w*\s*:\s*`([^`]+)`")
_LABEL_PLAIN = re.compile(r"\(\s*[A-Za-z_]?\w*\s*:\s*([A-Za-z_]\w*)")
_TRANSIENT_RETRIES = 5


def rewrite(query: str) -> str:
    """``query`` in Neptune's openCypher, as Neo4j Cypher with the same meaning for ids."""
    return _ID_CALL.sub(lambda m: f"{m.group(1)}.`~id`", query)


def labels_of(query: str) -> set[str]:
    return set(_LABEL_TICKED.findall(query)) | set(_LABEL_PLAIN.findall(query))


def to_neptune(value: Any) -> Any:
    """A Neo4j driver value in the shape Neptune's openCypher HTTP API returns."""
    from neo4j.graph import Node, Path, Relationship

    if isinstance(value, Node):
        props = dict(value)
        return {"~id": props.pop("~id", value.element_id), "~entityType": "node",
                "~labels": sorted(value.labels), "~properties": {k: to_neptune(v) for k, v in props.items()}}
    if isinstance(value, Relationship):
        props = dict(value)
        return {"~id": props.pop("~id", value.element_id), "~entityType": "relationship",
                "~start": _endpoint(value.start_node), "~end": _endpoint(value.end_node),
                "~type": value.type, "~properties": {k: to_neptune(v) for k, v in props.items()}}
    if isinstance(value, Path):
        out: list[Any] = []
        for i, node in enumerate(value.nodes):
            out.append(to_neptune(node))
            if i < len(value.relationships):
                out.append(to_neptune(value.relationships[i]))
        return out
    if isinstance(value, dict):
        return {k: to_neptune(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_neptune(v) for v in value]
    if hasattr(value, "iso_format"):  # neo4j.time Date, DateTime, Time, Duration
        return value.iso_format()
    return value


class _Unresolved(str):
    """The element id of a relationship endpoint whose ``~id`` the result does not carry."""


def _endpoint(node: Any) -> Any:
    if node is None:
        return None
    nid = node.get("~id")
    return nid if nid is not None else _Unresolved(node.element_id)


def _unresolved(value: Any, found: set[str]) -> set[str]:
    if isinstance(value, _Unresolved):
        found.add(str(value))
    elif isinstance(value, dict):
        for v in value.values():
            _unresolved(v, found)
    elif isinstance(value, list):
        for v in value:
            _unresolved(v, found)
    return found


def _resolve(value: Any, ids: dict[str, Any]) -> Any:
    if isinstance(value, _Unresolved):
        return ids.get(str(value), str(value))
    if isinstance(value, dict):
        return {k: _resolve(v, ids) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve(v, ids) for v in value]
    return value


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"code": code, "detailedMessage": message, "requestId": str(uuid.uuid4())},
                        status_code=status, headers={"x-amzn-ErrorType": code})


class OpenCypherFront:
    def __init__(self) -> None:
        self._driver = None
        self._indexed: set[str] = set()
        self._index_lock = asyncio.Lock()

    def _get_driver(self):
        if self._driver is None:
            from neo4j import AsyncGraphDatabase

            self._driver = AsyncGraphDatabase.driver(
                NEO4J_URL, auth=(NEO4J_USER, os.environ.get("NEO4J_PASSWORD", "")),
                max_connection_pool_size=64, connection_acquisition_timeout=60)
        return self._driver

    async def close(self) -> None:
        if self._driver is not None:
            await self._driver.close()

    async def _ensure_indexes(self, labels: set[str]) -> None:
        new = labels - self._indexed
        if not new:
            return
        async with self._index_lock:
            for label in sorted(new - self._indexed):
                ident = label.replace("`", "``")
                async with self._get_driver().session() as session:
                    await (await session.run(f"CREATE INDEX IF NOT EXISTS FOR (n:`{ident}`) ON (n.`~id`)")).consume()
                    if label.startswith("__Entity__"):
                        # graphrag-toolkit matches entities by search_str when it folds local
                        # entities into real ones
                        await (await session.run(
                            f"CREATE INDEX IF NOT EXISTS FOR (n:`{ident}`) ON (n.search_str)")).consume()
                self._indexed.add(label)
                log.info("opencypher: index on ~id for label %s", label)

    async def handle(self, request: Request) -> Response:
        from neo4j.exceptions import ClientError, Neo4jError, ServiceUnavailable, TransientError

        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        raw = await request.body()
        if request.method == "GET":
            fields = dict(request.query_params)
        elif ctype == "application/x-www-form-urlencoded":
            fields = dict(urllib.parse.parse_qsl(raw.decode(), keep_blank_values=True))
        else:
            try:
                fields = json.loads(raw or b"{}")
            except ValueError:
                return _error(400, "BadRequestException", "body is not JSON")
        query = fields.get("query") or fields.get("openCypherQuery") or ""
        params = fields.get("parameters") or {}
        if isinstance(params, str):
            try:
                params = json.loads(params) if params.strip() else {}
            except ValueError:
                return _error(400, "InvalidParameterException", "parameters is not valid JSON")
        if not query.strip():
            return _error(400, "MalformedQueryException", "query is empty")

        cypher = rewrite(query)
        try:
            await self._ensure_indexes(labels_of(cypher))
        except Neo4jError as exc:  # an index is an optimisation: never fail the query for it
            log.warning("opencypher: index creation failed: %s", exc)
        for attempt in range(_TRANSIENT_RETRIES):
            try:
                async with self._get_driver().session() as session:
                    result = await session.run(cypher, params)
                    rows = [{k: to_neptune(v) for k, v in record.items()} async for record in result]
                    missing = _unresolved(rows, set())
                    if missing:  # relationship endpoints not returned themselves: fetch their ~id
                        found = await session.run(
                            "MATCH (n) WHERE elementId(n) IN $e RETURN elementId(n) AS e, n.`~id` AS id",
                            {"e": sorted(missing)})
                        ids = {r["e"]: r["id"] async for r in found if r["id"] is not None}
                        rows = _resolve(rows, ids)
                return JSONResponse({"results": rows})
            except TransientError as exc:
                if attempt == _TRANSIENT_RETRIES - 1:
                    return _error(500, "ConcurrentModificationException", str(exc.message or exc))
                await asyncio.sleep(0.2 * (2 ** attempt))
            except ClientError as exc:
                log.info("opencypher: rejected: %s | %s", exc.message, cypher[:300].replace("\n", " "))
                return _error(400, "MalformedQueryException", str(exc.message or exc))
            except ServiceUnavailable as exc:
                return _error(503, "ServiceUnavailableException", str(exc))
            except Neo4jError as exc:
                return _error(500, "InternalFailureException", str(exc.message or exc))
        return _error(500, "InternalFailureException", "unreachable")
