"""Presigned S3 URLs of the local stack, for the workflow tools that read or write them.

COA hands out presigned URLs for the proposal Turtle, the R2RML mapping and ontology uploads.
Locally they are signed for Floci as published on the host, http://localhost:4566 (or
virtual-hosted, http://<bucket>.localhost:4566), so they also open in the browser
(coa-api's router/loopback.py). Two things stop coa-mcp from using them:

* coa_api_client._require_https refuses any URL that is not https. Upstream that guards
  against sending a payload in clear to S3; here the only http endpoint is Floci on the
  container's own loopback, so http is allowed for that host and port only, and every other
  URL still has to be https.
* localhost:4566 inside this container is not Floci: install() forwards it there, like
  coa-api does for its functions. The URL is not rewritten, since the signature covers Host.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
from urllib.parse import urlsplit

from coa_workflow_agents.clients import coa_api_client

log = logging.getLogger("coa-mcp.s3")

PORT = int(os.environ.get("COA_LOCAL_S3_PORT", "4566"))
TARGET = (os.environ.get("COA_LOCAL_S3_TARGET", "floci"), PORT)
LOCAL_HOSTS = {"localhost", "127.0.0.1"}

_upstream_require_https = coa_api_client._require_https


def is_local_s3(url: object) -> bool:
    """True for http://localhost:4566/..., http://127.0.0.1:4566/... and http://<bucket>.localhost:4566/...."""
    if not isinstance(url, str):
        return False
    parts = urlsplit(url)
    if parts.scheme != "http" or parts.port != PORT or parts.username or parts.password:
        return False
    host = (parts.hostname or "").lower()
    return host in LOCAL_HOSTS or host.endswith(".localhost")


def require_https_or_local_s3(url: str) -> None:
    if is_local_s3(url):
        return
    _upstream_require_https(url)


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while data := src.recv(65536):
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()


def _serve(listener: socket.socket) -> None:
    while True:
        client, _ = listener.accept()
        try:
            upstream = socket.create_connection(TARGET, timeout=10)
            upstream.settimeout(None)
        except OSError as exc:
            log.warning("cannot reach %s:%s: %s", *TARGET, exc)
            client.close()
            continue
        threading.Thread(target=_pipe, args=(client, upstream), daemon=True).start()
        threading.Thread(target=_pipe, args=(upstream, client), daemon=True).start()


def install() -> None:
    """Allow local-S3 http URLs and forward 127.0.0.1:4566 to Floci (once per process)."""
    coa_api_client._require_https = require_https_or_local_s3
    try:
        listener = socket.create_server(("127.0.0.1", PORT))
    except OSError as exc:  # already forwarded (or something else listens there)
        log.info("127.0.0.1:%s not forwarded: %s", PORT, exc)
        return
    threading.Thread(target=_serve, args=(listener,), daemon=True, name="s3-loopback").start()
    log.info("127.0.0.1:%s -> %s:%s (presigned S3 URLs)", PORT, *TARGET)
