"""Local ECS worker: runs Fargate tasks of one image, on request of coa-api's ECS runner.

The document pipeline starts two Fargate tasks (preprocessing and kg-build) whose images
need torch, unstructured, spaCy or graphrag. Without the Docker socket coa-api cannot
start containers, so each image runs as a long-lived compose service with this agent as
its command (through launcher/launch.py, which gives it the task definition's
environment). coa-api's router/ecs.py posts each task here and this runs it as a process
in the same image, with the state machine's overrides on top.

Stdlib only. Listens inside the compose network (no published port) and runs only the
image's own Python modules under coa_sources.documents.

ECS_AGENT_PINNED_ENV (comma-separated names) keeps the worker's own value of those
variables over the state machine's overrides: USE_BATCH_INFERENCE comes from the
namespace's extraction_config (default "true"), and Floci has no Bedrock batch jobs.

  POST /run    {"taskId": "...", "command": [...], "env": {...}}
               -> 200 text/plain: the task's output, line by line, then "\\0EXIT <code>"
  GET  /health -> 200
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("ECS_AGENT_PORT", "8080"))
ALLOWED_MODULE_PREFIX = "coa_sources.documents."
PYTHONS = {"python", "python3", sys.executable}
PINNED = {n.strip() for n in os.environ.get("ECS_AGENT_PINNED_ENV", "").split(",") if n.strip()}


def allowed(command: list[str]) -> bool:
    return (len(command) >= 3 and command[0] in PYTHONS and command[1] == "-m"
            and command[2].startswith(ALLOWED_MODULE_PREFIX))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # the body ends when the connection closes

    def log_message(self, fmt: str, *args) -> None:  # requests are logged by run()
        pass

    def do_GET(self) -> None:
        self.send_response(200 if self.path == "/health" else 404)
        self.end_headers()

    def do_POST(self) -> None:
        if self.path != "/run":
            self.send_response(404)
            self.end_headers()
            return
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            command = [str(c) for c in req["command"]]
            env = {str(k): str(v) for k, v in (req.get("env") or {}).items()
                   if str(k) not in PINNED}
            task_id = str(req.get("taskId", "?"))[:40]
        except (ValueError, KeyError, TypeError):
            self.send_response(400)
            self.end_headers()
            return
        if not allowed(command):
            self.send_response(403)
            self.end_headers()
            self.wfile.write(f"command not allowed: {command[:3]}\n".encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        print(f"ecs-agent: task {task_id} starting: {' '.join(command)}", flush=True)
        proc = subprocess.Popen(command, env={**os.environ, **env}, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, cwd=os.environ.get("ECS_AGENT_CWD", "/tmp"))
        client_gone = False
        assert proc.stdout is not None
        for raw in proc.stdout:
            sys.stdout.write(f"[{task_id[:8]}] {raw.decode(errors='replace')}")
            sys.stdout.flush()
            if client_gone:
                continue
            try:
                self.wfile.write(raw)
                self.wfile.flush()
            except OSError:  # coa-api stopped the task (execution stopped or timed out)
                client_gone = True
                proc.kill()
        code = proc.wait()
        print(f"ecs-agent: task {task_id} exited {code}", flush=True)
        if not client_gone:
            try:
                self.wfile.write(f"\0EXIT {code}\n".encode())
            except OSError:
                pass


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    print(f"ecs-agent: listening on {PORT}", flush=True)
    threading.Thread(target=server.serve_forever, daemon=False).start()


if __name__ == "__main__":
    main()
