"""Starts a COA container the way ECS (task definition) or AgentCore (runtime) would.

    python /launcher/launch.py <task family | runtime name> [NAME=value ...] -- <command ...>

ECS injects the task definition's environment into the container, AgentCore the runtime's
EnvironmentVariables. Here they come from
/runtime/plan.json (written by bootstrap from the synthesised templates), then the
NAME=value overrides given on the command line, then the container's own environment
(compose `environment:` wins, so local endpoints stay in charge).

It also builds a CA bundle with the image's system roots plus the local CA (/certs/ca.pem,
certs/gen.sh), and points SSL_CERT_FILE, REQUESTS_CA_BUNDLE and AWS_CA_BUNDLE at it: the managed
endpoints the code expects over HTTPS (Neptune, OpenSearch Serverless) are local nginx
fronts with certificates from that CA.

With COA_S3_LOOPBACK=1 it also forwards 127.0.0.1:4566 to Floci before starting the
service, for clients that address S3 buckets virtual-hosted (coa_common.s3 does): with
AWS_ENDPOINT_URL_S3=http://localhost:4566 they reach <bucket>.localhost:4566, which resolves
to 127.0.0.1 and which Floci (FLOCI_HOSTNAME=localhost) understands; presigned URLs signed
that way also open in the host's browser. Same idea as coa-api's router/loopback.py.

Python standard library only: it runs inside whatever image the service uses.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time

PLAN = os.environ.get("COA_PLAN", "/runtime/plan.json")
LOCAL_CA = "/certs/ca.pem"
SYSTEM_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",  # Debian, Alpine
    "/etc/pki/tls/certs/ca-bundle.crt",  # Amazon Linux, Fedora
    "/etc/ssl/cert.pem",
)


def _ca_bundle() -> str | None:
    if not os.path.exists(LOCAL_CA):
        return None
    parts = []
    for path in SYSTEM_BUNDLES:
        if os.path.exists(path):
            parts.append(open(path, encoding="utf-8").read())
            break
    try:  # what requests/httpx use by default
        import certifi  # noqa: PLC0415

        parts.append(open(certifi.where(), encoding="utf-8").read())
    except ImportError:
        pass
    parts.append(open(LOCAL_CA, encoding="utf-8").read())
    target = "/tmp/coa-ca-bundle.pem"
    with open(target, "w", encoding="utf-8") as fh:
        fh.write("\n".join(parts))
    return target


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


def _loopback(port: int, target: tuple[str, int]) -> None:
    """Forwards 127.0.0.1:port to target in a forked child; the parent goes on to exec."""
    listener = socket.create_server(("127.0.0.1", port))
    if os.fork() != 0:
        listener.close()
        return
    os.setsid()
    while True:
        client, _ = listener.accept()
        try:
            upstream = socket.create_connection(target, timeout=10)
            upstream.settimeout(None)
        except OSError:
            client.close()
            continue
        threading.Thread(target=_pipe, args=(client, upstream), daemon=True).start()
        threading.Thread(target=_pipe, args=(upstream, client), daemon=True).start()


def main() -> None:
    args = sys.argv[1:]
    if "--" not in args or not args:
        sys.exit("usage: launch.py <task family | runtime name> [NAME=value ...] -- <command ...>")
    split = args.index("--")
    family, overrides, command = args[0], args[1:split], args[split + 1 :]

    for _ in range(60):  # bootstrap writes the plan; compose usually orders it first
        if os.path.exists(PLAN):
            break
        time.sleep(2)
    plan = json.load(open(PLAN, encoding="utf-8"))
    if family in plan.get("taskDefinitions", {}):
        (container,) = plan["taskDefinitions"][family]["containers"].values()
        base = container["environment"]
    elif family in plan.get("agentRuntimes", {}):  # AgentCore runtime: its EnvironmentVariables
        base = plan["agentRuntimes"][family]["environment"]
    else:
        sys.exit(f"launch.py: {family!r} is neither a task family nor an AgentCore runtime in {PLAN}")

    env = dict(base)
    for item in overrides:
        name, _, value = item.partition("=")
        env[name] = value
    env.update(os.environ)  # compose settings win
    if env.get("COA_S3_LOOPBACK") == "1":
        _loopback(4566, ("floci", 4566))
        print("launch.py: 127.0.0.1:4566 -> floci:4566 (S3 loopback)", flush=True)
    if env.get("COA_HOST_ALIASES") or env.get("COA_KWDEFAULTS") or env.get("COA_SOURCE_PATCHES"):  # pyhooks/sitecustomize.py
        hooks = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pyhooks")
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [hooks, env.get("PYTHONPATH")]))
    bundle = _ca_bundle()
    if bundle:
        env.setdefault("SSL_CERT_FILE", bundle)
        env.setdefault("REQUESTS_CA_BUNDLE", bundle)
        env.setdefault("AWS_CA_BUNDLE", bundle)  # botocore (neptunedata over https://neptune:8182)
    print(f"launch.py: {family}: {len(base)} variables from the plan", flush=True)
    os.execvpe(command[0], command, env)


if __name__ == "__main__":
    main()
