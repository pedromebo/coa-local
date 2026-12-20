"""Minimal Amazon DataZone (SMUS) emulator: the operations the COA metadata store calls.

COA uses DataZone as a catalogue: one project per namespace, project memberships for the
service role, and assets with forms for discovered tables. Floci has no DataZone, so boto3
is pointed here with AWS_ENDPOINT_URL_DATAZONE. State lives in SQLite on a named volume.

Wire format: REST-JSON as in the botocore model (paths /v2/domains/{domain}/...), errors
with the x-amzn-ErrorType header.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

DB_PATH = os.environ.get("DATAZONE_DB", "/data/datazone.db")
CALLER = os.environ.get("DATAZONE_CALLER", "local-user")

app = FastAPI(title="datazone-emu")
_lock = threading.Lock()


def _db() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("CREATE TABLE IF NOT EXISTS projects (domain TEXT, id TEXT PRIMARY KEY, name TEXT, doc TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS members (project TEXT, member TEXT, designation TEXT, PRIMARY KEY(project, member))")
    conn.execute("CREATE TABLE IF NOT EXISTS assets (domain TEXT, id TEXT PRIMARY KEY, project TEXT, name TEXT, doc TEXT)")
    return conn


DB = _db()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _id(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:14]


def error(kind: str, message: str, status: int) -> JSONResponse:
    return JSONResponse({"message": message}, status_code=status, headers={"x-amzn-ErrorType": kind})


def not_found(what: str) -> JSONResponse:
    return error("ResourceNotFoundException", f"{what} not found", 404)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


# ---- projects ----------------------------------------------------------------------------------
@app.post("/v2/domains/{domain}/projects", status_code=201)
async def create_project(domain: str, request: Request):
    body = await request.json()
    name = body["name"]
    with _lock:
        if DB.execute("SELECT 1 FROM projects WHERE domain=? AND name=?", (domain, name)).fetchone():
            return error("ConflictException", f"Project {name} already exists", 409)
        doc = {
            "id": _id("prj_"),
            "domainId": domain,
            "name": name,
            "description": body.get("description", ""),
            "projectProfileId": body.get("projectProfileId"),
            "projectStatus": "ACTIVE",
            "createdBy": CALLER,
            "createdAt": _now(),
            "lastUpdatedAt": _now(),
        }
        DB.execute("INSERT INTO projects VALUES (?,?,?,?)", (domain, doc["id"], name, json.dumps(doc)))
        DB.commit()
    return JSONResponse({k: v for k, v in doc.items() if v is not None}, status_code=201)


@app.get("/v2/domains/{domain}/projects/{pid}")
def get_project(domain: str, pid: str):
    row = DB.execute("SELECT doc FROM projects WHERE domain=? AND id=?", (domain, pid)).fetchone()
    return json.loads(row[0]) if row else not_found(f"Project {pid}")


@app.get("/v2/domains/{domain}/projects")
def list_projects(domain: str, name: str | None = None):
    rows = DB.execute("SELECT doc FROM projects WHERE domain=?", (domain,)).fetchall()
    items = [json.loads(r[0]) for r in rows]
    if name:
        items = [p for p in items if p["name"] == name]
    return {"items": [{k: p[k] for k in ("id", "domainId", "name", "createdBy", "projectStatus") if k in p} for p in items]}


@app.delete("/v2/domains/{domain}/projects/{pid}", status_code=204)
def delete_project(domain: str, pid: str):
    with _lock:
        if not DB.execute("SELECT 1 FROM projects WHERE domain=? AND id=?", (domain, pid)).fetchone():
            return not_found(f"Project {pid}")
        DB.execute("DELETE FROM assets WHERE project=?", (pid,))
        DB.execute("DELETE FROM members WHERE project=?", (pid,))
        DB.execute("DELETE FROM projects WHERE id=?", (pid,))
        DB.commit()
    return Response(status_code=204)


def _member_key(member: dict[str, Any]) -> str:
    user = member.get("userIdentifier")
    return f"user:{user}" if user else f"group:{member.get('groupIdentifier')}"


@app.post("/v2/domains/{domain}/projects/{pid}/createMembership", status_code=201)
async def create_membership(domain: str, pid: str, request: Request):
    body = await request.json()
    if not DB.execute("SELECT 1 FROM projects WHERE id=?", (pid,)).fetchone():
        return not_found(f"Project {pid}")
    with _lock:
        DB.execute(
            "INSERT OR REPLACE INTO members VALUES (?,?,?)",
            (pid, _member_key(body.get("member", {})), body.get("designation", "PROJECT_CONTRIBUTOR")),
        )
        DB.commit()
    return JSONResponse({}, status_code=201)


@app.post("/v2/domains/{domain}/projects/{pid}/deleteMembership", status_code=204)
async def delete_membership(domain: str, pid: str, request: Request):
    body = await request.json()
    with _lock:
        DB.execute("DELETE FROM members WHERE project=? AND member=?", (pid, _member_key(body.get("member", {}))))
        DB.commit()
    return Response(status_code=204)


@app.get("/v2/domains/{domain}/projects/{pid}/memberships")
def list_memberships(domain: str, pid: str):
    rows = DB.execute("SELECT member, designation FROM members WHERE project=?", (pid,)).fetchall()
    members = []
    for member, designation in rows:
        kind, ident = member.split(":", 1)
        details = {"user": {"userId": ident}} if kind == "user" else {"group": {"groupId": ident}}
        members.append({"designation": designation, "memberDetails": details})
    return {"members": members}


# ---- assets ------------------------------------------------------------------------------------------
def _asset_doc(domain: str, aid: str, project: str, body: dict[str, Any], revision: int, created: str | None) -> dict[str, Any]:
    forms = [
        {"formName": f["formName"], "typeName": f.get("typeIdentifier", f["formName"]), "typeRevision": f.get("typeRevision", "1"), "content": f.get("content", "{}")}
        for f in body.get("formsInput") or []
    ]
    return {
        "id": aid,
        "domainId": domain,
        "owningProjectId": project,
        "name": body["name"],
        "description": body.get("description", ""),
        "typeIdentifier": body.get("typeIdentifier", "unknown"),
        "typeRevision": body.get("typeRevision", "1"),
        "revision": str(revision),
        "formsOutput": forms,
        "createdBy": CALLER,
        "createdAt": created or _now(),
        "firstRevisionCreatedAt": created or _now(),
        "externalIdentifier": body.get("externalIdentifier"),
    }


@app.post("/v2/domains/{domain}/assets", status_code=201)
async def create_asset(domain: str, request: Request):
    body = await request.json()
    project = body["owningProjectIdentifier"]
    if not DB.execute("SELECT 1 FROM projects WHERE id=?", (project,)).fetchone():
        return not_found(f"Project {project}")
    with _lock:
        if DB.execute("SELECT 1 FROM assets WHERE project=? AND name=?", (project, body["name"])).fetchone():
            return error("ConflictException", f"Asset {body['name']} already exists", 409)
        doc = _asset_doc(domain, _id("ast_"), project, body, 1, None)
        DB.execute("INSERT INTO assets VALUES (?,?,?,?,?)", (domain, doc["id"], project, doc["name"], json.dumps(doc)))
        DB.commit()
    return JSONResponse({k: v for k, v in doc.items() if v is not None}, status_code=201)


@app.post("/v2/domains/{domain}/assets/{aid}/revisions")
async def create_asset_revision(domain: str, aid: str, request: Request):
    body = await request.json()
    with _lock:
        row = DB.execute("SELECT doc FROM assets WHERE id=?", (aid,)).fetchone()
        if not row:
            return not_found(f"Asset {aid}")
        old = json.loads(row[0])
        merged = {"typeIdentifier": old["typeIdentifier"], "typeRevision": old["typeRevision"], **body}
        if "formsInput" not in body:
            merged["formsInput"] = [{"formName": f["formName"], "typeIdentifier": f["typeName"], "content": f["content"]} for f in old["formsOutput"]]
        doc = _asset_doc(domain, aid, old["owningProjectId"], merged, int(old["revision"]) + 1, old["createdAt"])
        DB.execute("UPDATE assets SET name=?, doc=? WHERE id=?", (doc["name"], json.dumps(doc), aid))
        DB.commit()
    return {k: v for k, v in doc.items() if v is not None}


@app.get("/v2/domains/{domain}/assets/{aid}")
def get_asset(domain: str, aid: str):
    row = DB.execute("SELECT doc FROM assets WHERE id=?", (aid,)).fetchone()
    if not row:
        return not_found(f"Asset {aid}")
    return {k: v for k, v in json.loads(row[0]).items() if v is not None}


@app.delete("/v2/domains/{domain}/assets/{aid}", status_code=204)
def delete_asset(domain: str, aid: str):
    with _lock:
        if not DB.execute("SELECT 1 FROM assets WHERE id=?", (aid,)).fetchone():
            return not_found(f"Asset {aid}")
        DB.execute("DELETE FROM assets WHERE id=?", (aid,))
        DB.commit()
    return Response(status_code=204)


@app.post("/v2/domains/{domain}/search")
async def search(domain: str, request: Request):
    body = await request.json()
    project = body.get("owningProjectIdentifier")
    text = (body.get("searchText") or "").lower()
    rows = DB.execute(
        "SELECT doc FROM assets WHERE domain=?" + (" AND project=?" if project else ""),
        (domain, project) if project else (domain,),
    ).fetchall()
    attrs = [a.get("attribute") for a in body.get("searchIn") or []]
    tokens = [t for t in text.replace(".", " ").replace(":", " ").replace("#", " ").split() if t]
    hits = []
    for (raw,) in rows:
        doc = json.loads(raw)
        haystack = doc["name"].lower() if attrs == ["name"] else f"{doc['name']} {doc.get('description', '')}".lower()
        if not tokens or all(t in haystack for t in tokens):
            hits.append(doc)
    hits.sort(key=lambda d: d["name"])
    start = int(body.get("nextToken") or 0)
    size = int(body.get("maxResults") or 50)
    page = hits[start : start + size]
    with_forms = "FORMS" in (body.get("additionalAttributes") or [])
    items = []
    for d in page:
        item = {
            "identifier": d["id"],
            "name": d["name"],
            "domainId": d["domainId"],
            "owningProjectId": d["owningProjectId"],
            "typeIdentifier": d["typeIdentifier"],
            "typeRevision": d["typeRevision"],
            "createdBy": d["createdBy"],
        }
        if with_forms:
            item["additionalAttributes"] = {"formsOutput": d["formsOutput"]}
        items.append({"assetItem": item})
    out: dict[str, Any] = {"items": items, "totalMatchCount": len(hits)}
    if start + size < len(hits):
        out["nextToken"] = str(start + size)
    return out


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def unknown(path: str, request: Request):
    return error("ValidationException", f"datazone-emu: {request.method} /{path} is not emulated", 400)
