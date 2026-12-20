"""Host-side collector for the "Machines" section of the progress page (progress_ui.py).

The progress page runs in a container without the Docker socket or the GPU, so this script runs
on the host instead. Every INTERVAL seconds it reads:
  - `docker ps -a` and `docker stats --no-stream`: state, health, CPU, memory, network and disk per container;
  - `nvidia-smi`: GPU use, VRAM, temperature and power;
  - psutil (if installed): host CPU and RAM;
  - the model server's /health (LLM_HEALTH_URL, default http://localhost:8080/health), since it runs on the host, not in Docker.
It writes everything, with the last HISTORY_SECONDS of samples, to <out>/machines.json (atomic replace).
The default <out> is local/data/enterprise-rag-500/progress, which the page mounts as /state.

Run it from the repository root, in the background:
    Start-Process pythonw -ArgumentList "local\\scripts\\host_metrics.py" -WindowStyle Hidden
Read-only: it never changes a container.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import subprocess
import sys
import time
import urllib.request

try:
    import psutil  # type: ignore
except ImportError:  # host CPU/RAM are then left out
    psutil = None

INTERVAL = 5
HISTORY_SECONDS = 1800
LLM_HEALTH_URL = os.environ.get("LLM_HEALTH_URL", "http://localhost:8080/health")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
UNITS = {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12,
         "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4}


def run(cmd: list[str], timeout: float = 20) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW,
                          encoding="utf-8", errors="replace").stdout


def size(text: str) -> float | None:
    """'1.504GiB' -> bytes."""
    text = text.strip()
    for unit in sorted(UNITS, key=len, reverse=True):
        if text.endswith(unit):
            try:
                return float(text[: -len(unit)]) * UNITS[unit]
            except ValueError:
                return None
    try:
        return float(text)
    except ValueError:
        return None


def pair(text: str) -> tuple[float | None, float | None]:
    a, _, b = text.partition("/")
    return size(a), size(b)


def containers() -> list[dict]:
    rows = {}
    for line in run(["docker", "ps", "-a", "--format", "{{json .}}"]).splitlines():
        try:
            c = json.loads(line)
        except ValueError:
            continue
        status = c.get("Status", "")
        health = ("unhealthy" if "(unhealthy)" in status else "healthy" if "(healthy)" in status
                  else "starting" if "health: starting" in status else None)
        exit_code = None
        if c.get("State") == "exited" and "Exited (" in status:
            try:
                exit_code = int(status.split("Exited (")[1].split(")")[0])
            except ValueError:
                pass
        rows[c["Names"]] = {"name": c["Names"], "state": c.get("State"), "health": health, "status": status,
                            "exit_code": exit_code, "image": c.get("Image"),
                            "service": (c.get("Labels") or "").split("com.docker.compose.service=")[-1].split(",")[0]
                            if "com.docker.compose.service=" in (c.get("Labels") or "") else None}
    for line in run(["docker", "stats", "--no-stream", "--format", "{{json .}}"], timeout=40).splitlines():
        try:
            s = json.loads(line)
        except ValueError:
            continue
        r = rows.get(s.get("Name"))
        if r is None:
            continue
        mem_used, mem_limit = pair(s.get("MemUsage", ""))
        net_in, net_out = pair(s.get("NetIO", ""))
        blk_in, blk_out = pair(s.get("BlockIO", ""))
        try:
            cpu = float(s.get("CPUPerc", "").rstrip("%"))
        except ValueError:
            cpu = None
        r.update({"cpu": cpu, "mem": mem_used, "mem_limit": mem_limit, "net_in": net_in, "net_out": net_out,
                  "blk_in": blk_in, "blk_out": blk_out, "pids": s.get("PIDs")})
    return sorted(rows.values(), key=lambda r: r["name"])


def gpu() -> dict | None:
    out = run(["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,"
               "power.draw,power.limit,fan.speed", "--format=csv,noheader,nounits"], timeout=10).strip()
    if not out:
        return None
    f = [x.strip() for x in out.splitlines()[0].split(",")]

    def num(v: str) -> float | None:
        try:
            return float(v)
        except ValueError:
            return None
    return {"name": f[0], "util": num(f[1]), "vram_used": num(f[2]), "vram_total": num(f[3]), "temp": num(f[4]),
            "power": num(f[5]), "power_limit": num(f[6]), "fan": num(f[7]) if len(f) > 7 else None}


def host() -> dict | None:
    if psutil is None:
        return None
    vm = psutil.virtual_memory()
    return {"cpu": psutil.cpu_percent(interval=None), "cores": psutil.cpu_count(), "ram_used": vm.total - vm.available,
            "ram_total": vm.total}


def llm() -> dict:
    t0 = time.time()
    try:
        with urllib.request.urlopen(LLM_HEALTH_URL, timeout=10) as r:
            body = json.load(r)
        return {"ok": body.get("status") == "ok", "ms": round((time.time() - t0) * 1000), "model": body.get("model"),
                "backend": body.get("backend")}
    except Exception as e:  # noqa: BLE001 - reported on the page
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:160]}


def main() -> None:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=os.path.join(root, "data", "enterprise-rag-500", "progress"))
    ap.add_argument("--interval", type=float, default=INTERVAL)
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    path = os.path.join(args.out, "machines.json")
    hist: collections.deque = collections.deque()
    try:  # keep the history across restarts of the collector
        hist.extend(json.load(open(path, encoding="utf-8")).get("history") or [])
    except (OSError, ValueError):
        pass
    if psutil:
        psutil.cpu_percent(interval=None)  # first call returns 0
    while True:
        t0 = time.time()
        try:
            snap = {"t": t0, "containers": containers(), "gpu": gpu(), "host": host(), "llm": llm(),
                    "interval": args.interval}
            g, h = snap["gpu"] or {}, snap["host"] or {}
            hist.append({"t": round(t0, 1), "gpu": g.get("util"), "vram": g.get("vram_used"), "power": g.get("power"),
                         "temp": g.get("temp"), "cpu": h.get("cpu"), "ram": h.get("ram_used"),
                         "c": {c["name"]: c.get("cpu") for c in snap["containers"] if c.get("cpu") is not None}})
            while hist and hist[0]["t"] < t0 - HISTORY_SECONDS:
                hist.popleft()
            snap["history"] = list(hist)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(snap, fh, separators=(",", ":"))
            os.replace(tmp, path)
        except Exception as e:  # noqa: BLE001 - keep collecting
            print(f"{time.strftime('%H:%M:%S')} {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        time.sleep(max(0.5, args.interval - (time.time() - t0)))


if __name__ == "__main__":
    main()
