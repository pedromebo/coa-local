"""VKG manager: one VKG instance per namespace, in a single container.

In AWS the vkg-reload Lambda gives every namespace its own ECS service
(``<prefix>-vkg-<ns>``, Cloud Map name ``vkg-<ns>.<services namespace>``), each running
packages/vkg/entrypoint.sh: download the namespace's published ontology.ttl +
mappings.r2rml (+ schema.sql) from S3, load the schema into H2, start Ontop and the
translation facade (translate-server.py).

Locally there is no ECS, so this process runs those instances itself, inside the VKG
image, each from a copy of entrypoint.sh whose fixed paths (/app/ontology, /tmp/*.log)
point at its own directory and with its own pair of ports. It listens on 8080 and
forwards a request to the namespace's instance, picked from

  * the Host header ``vkg-<ns>.<anything>`` (the name Serve derives from VKG_ENDPOINT), or
  * the path prefix ``/ns/<ns>/`` (for curl and tests).

Control (called by the local vkg-reload Lambda, local_lambdas/vkg_reload.py):

  POST   /_local/reload/<ns>      (re)start the namespace's instance from S3's latest/
  DELETE /_local/instances/<ns>   stop it
  GET    /_local/instances        list instances and their state
  GET    /health                  the manager itself

On start it brings up an instance for every namespace that has a published ontology
(``<prefix><ns>/latest/ontology.ttl``), so a container restart does not lose them.

Standard library only: the VKG image has Python 3.12 and the aws CLI, nothing else needed.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("vkg-manager")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

ENTRYPOINT = "/app/entrypoint.sh"
WORK = os.environ.get("VKG_WORK_DIR", "/app/ns")
BUCKET = os.environ["ONTOLOGY_BUCKET"]
PREFIX = os.environ.get("ONTOLOGY_PREFIX", "ontologies/")
PORT = int(os.environ.get("MANAGER_PORT", "8080"))
FIRST_PORT = 9000
NS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
HOST_RE = re.compile(r"^vkg-([A-Za-z0-9][A-Za-z0-9_-]{0,63})(?:\.|:|$)")
HOP_HEADERS = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade",
               "proxy-authorization", "proxy-authenticate", "host", "content-length"}


class Instance:
    def __init__(self, ns: str, slot: int) -> None:
        self.ns = ns
        self.slot = slot
        self.api_port = FIRST_PORT + 2 * slot
        self.ontop_port = self.api_port + 1
        self.dir = os.path.join(WORK, ns)
        self.proc: subprocess.Popen[bytes] | None = None
        self.started = 0.0

    def start(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)  # fresh H2 file and downloads, as a new task
        os.makedirs(self.dir)
        script = open(ENTRYPOINT, encoding="utf-8").read()
        script = script.replace('ARTIFACT_DIR="/app/ontology"', f'ARTIFACT_DIR="{self.dir}"')
        script = script.replace('H2_DB_PATH="/app/ontology/vkgdb"', f'H2_DB_PATH="{self.dir}/vkgdb"')
        script = script.replace("/tmp/", f"{self.dir}/")
        path = os.path.join(self.dir, "entrypoint.sh")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(script)
        os.chmod(path, 0o700)
        env = dict(os.environ, NAMESPACE=self.ns, ENDPOINT_PORT=str(self.api_port), ONTOP_PORT=str(self.ontop_port))
        self.proc = subprocess.Popen(["bash", path], env=env, cwd=self.dir, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        self.started = time.time()
        threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()
        log.info("%s: started (api %d, ontop %d)", self.ns, self.api_port, self.ontop_port)

    def _pump(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            print(f"[{self.ns[:8]}] {line.decode(errors='replace').rstrip()}", flush=True)
        log.info("%s: exited with %s", self.ns, proc.wait())

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(timeout=20)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.proc = None

    def state(self) -> dict:
        running = self.proc is not None and self.proc.poll() is None
        health = None
        if running:
            try:
                conn = http.client.HTTPConnection("127.0.0.1", self.api_port, timeout=2)
                conn.request("GET", "/health")
                resp = conn.getresponse()
                health = json.loads(resp.read() or b"{}")
            except (OSError, ValueError):
                health = "starting"
        return {"namespace": self.ns, "running": running, "apiPort": self.api_port,
                "startedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.started)), "health": health}


class Manager:
    def __init__(self) -> None:
        self.instances: dict[str, Instance] = {}
        self.lock = threading.Lock()

    def reload(self, ns: str) -> Instance:
        with self.lock:
            inst = self.instances.get(ns)
            if inst is None:
                used = {i.slot for i in self.instances.values()}
                slot = next(s for s in range(1000) if s not in used)
                inst = self.instances[ns] = Instance(ns, slot)
            inst.stop()
            inst.start()
            return inst

    def remove(self, ns: str) -> bool:
        with self.lock:
            inst = self.instances.pop(ns, None)
        if inst is None:
            return False
        inst.stop()
        shutil.rmtree(inst.dir, ignore_errors=True)
        return True

    def published(self) -> list[str]:
        """Namespaces with an ontology.ttl under <prefix><ns>/latest/ in the bucket."""
        out = subprocess.run(
            ["aws", "s3api", "list-objects-v2", "--bucket", BUCKET, "--prefix", PREFIX, "--output", "json"],
            capture_output=True, text=True, check=False,
        )
        if out.returncode != 0:
            log.warning("cannot list s3://%s/%s: %s", BUCKET, PREFIX, out.stderr.strip()[:300])
            return []
        keys = [o["Key"] for o in (json.loads(out.stdout or "{}").get("Contents") or [])]
        found = []
        for key in keys:
            parts = key[len(PREFIX):].split("/")
            if len(parts) == 3 and parts[1] == "latest" and parts[2] == "ontology.ttl" and NS_RE.match(parts[0]):
                found.append(parts[0])
        return sorted(set(found))


MANAGER = Manager()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:  # quieter than the default
        if not self.path.startswith("/health"):
            log.info("%s %s -> %s", self.command, self.path, args[1] if len(args) > 1 else "")

    def _json(self, status: int, body: object) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _control(self) -> bool:
        if self.path == "/health" and not HOST_RE.match(self.headers.get("Host", "")):
            self._json(200, {"status": "ok", "instances": len(MANAGER.instances)})
            return True
        if not self.path.startswith("/_local/"):
            return False
        parts = self.path.strip("/").split("/")
        if self.command == "GET" and parts == ["_local", "instances"]:
            self._json(200, {"instances": [i.state() for i in MANAGER.instances.values()]})
        elif self.command == "POST" and len(parts) == 3 and parts[1] == "reload" and NS_RE.match(parts[2]):
            self._json(202, MANAGER.reload(parts[2]).state())
        elif self.command == "DELETE" and len(parts) == 3 and parts[1] == "instances" and NS_RE.match(parts[2]):
            self._json(200 if MANAGER.remove(parts[2]) else 404, {"namespace": parts[2]})
        else:
            self._json(404, {"message": "unknown control call"})
        return True

    def _forward(self) -> None:
        path = self.path
        m = HOST_RE.match(self.headers.get("Host", ""))
        ns = m.group(1) if m else None
        if ns is None and path.startswith("/ns/"):
            ns, _, rest = path[4:].partition("/")
            path = "/" + rest
        inst = MANAGER.instances.get(ns or "")
        if inst is None:
            # The ECS name would not resolve at all: no service for this namespace yet.
            self._json(503, {"error": f"no VKG instance for namespace {ns!r}; deploy its ontology first"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_HEADERS}
        try:
            conn = http.client.HTTPConnection("127.0.0.1", inst.api_port, timeout=300)
            conn.request(self.command, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except OSError as exc:
            self._json(503, {"error": f"VKG instance for {ns} is not answering yet ({exc.__class__.__name__})"})
            return
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() not in HOP_HEADERS:
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self) -> None:
        if not self._control():
            self._forward()

    do_GET = do_POST = do_PUT = do_DELETE = _handle


def main() -> None:
    os.makedirs(WORK, exist_ok=True)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)

    def restore() -> None:
        for ns in MANAGER.published():
            log.info("%s: published ontology found, starting its instance", ns)
            MANAGER.reload(ns)

    threading.Thread(target=restore, daemon=True).start()

    def shutdown(*_: object) -> None:
        for inst in list(MANAGER.instances.values()):
            inst.stop()
        os._exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    log.info("listening on %d (bucket %s, prefix %s)", PORT, BUCKET, PREFIX)
    server.serve_forever()


if __name__ == "__main__":
    main()
