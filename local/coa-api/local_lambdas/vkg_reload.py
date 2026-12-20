"""Local stand-in for the vkg-reload Lambda (infra/lambda/vkg-reload/index.py).

In AWS it reconciles an ECS service per namespace (create, new task-definition revision,
scale to zero) whenever the engine emits ``ontology.deployed`` / ``ontology.published``.
Locally there is no ECS: the VKG manager container (local/vkg-manager/manager.py) runs
the per-namespace instances, so this handler keeps the original's checks (valid
namespace, event from this deployment's bucket) and asks the manager to (re)start the
namespace's instance from the files just published.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request

MANAGER = os.environ.get("VKG_MANAGER_URL", "http://vkg:8080").rstrip("/")
NS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def handler(event, context):  # noqa: ARG001 - Lambda signature
    detail = event.get("detail") or {}
    ns = event.get("sweep_namespace") or detail.get("namespace") or ""
    version = detail.get("version", "unknown")
    if not NS_RE.match(ns):
        print(json.dumps({"action": "reload_skipped", "reason": "missing or invalid namespace"}))
        return {"status": "skipped", "reason": "missing or invalid namespace"}
    bucket = detail.get("s3Bucket")
    if bucket and bucket != os.environ.get("ONTOLOGY_BUCKET"):
        print(json.dumps({"action": "reload_skipped", "reason": "event from another deployment", "namespace": ns}))
        return {"status": "skipped", "reason": "event from another deployment"}

    req = urllib.request.Request(f"{MANAGER}/_local/reload/{ns}", data=b"{}", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            state = json.loads(resp.read() or b"{}")
    except (urllib.error.URLError, OSError) as exc:
        # Raise so the event shows as failed, as the original does when ECS refuses.
        raise RuntimeError(f"VKG manager unreachable at {MANAGER}: {exc}") from exc
    print(json.dumps({"action": "reloaded", "namespace": ns, "version": version, "apiPort": state.get("apiPort")}))
    return {"status": "reloaded", "namespace": ns, "version": version}
