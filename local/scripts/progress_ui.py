"""Web page with the progress of an EnterpriseRAG ingestion (and its evaluation, if any).

Runs in the coa-api image, like register_documents.py, whose login and API helpers it reuses.
A poller reads every 15 s:
  - the namespace's sources from the COA API (status, documentsProcessed, chunksLLM);
  - the manifest in /data, for the expected total and the names of the parts not created yet;
  - the model server's /v1/telemetry (LLM_BASE_URL, LLM_API_KEY), if one is configured;
  - /data/eval/*.jsonl, for answered questions;
  - /state/machines.json, written on the host by host_metrics.py (containers, GPU, host CPU/RAM), on each request.
It keeps a time series in /state/progress_history.jsonl so a restart does not lose the chart,
and serves the page on :8096 (GET /) and the JSON on GET /api/status. Read-only towards COA.
"""

from __future__ import annotations

import argparse
import collections
import glob
import json
import math
import os
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import register_documents as rd  # noqa: E402

POLL = 15
STALL_SECONDS = 600
OFF_GAP_SECONDS = 600  # a sample is written at least every 300 s while the poller runs
STATE_DIR = os.environ.get("PROGRESS_STATE", "/state")
LLM = (os.environ.get("LLM_BASE_URL") or "").rstrip("/").replace("127.0.0.1", "host.docker.internal").replace(
    "localhost", "host.docker.internal")
LLM_KEY = os.environ.get("LLM_API_KEY") or "local"

state: dict = {"updated": None, "error": "starting"}
lock = threading.Lock()


def expected_parts(source: str) -> tuple[int, list[tuple[str, int]]]:
    files = json.load(open(os.path.join(rd.DATA, "manifest.json"), encoding="utf-8"))["files"]
    n = len(files)
    parts = [(source if k == 0 else f"{source}-{k + 1:03d}", min(rd.BATCH, n - k * rd.BATCH))
             for k in range((n + rd.BATCH - 1) // rd.BATCH)]
    return n, parts


def telemetry() -> dict | None:
    if not LLM:
        return None
    root = LLM[:-3] if LLM.endswith("/v1") else LLM
    try:
        req = urllib.request.Request(f"{root}/v1/telemetry", headers={"Authorization": f"Bearer {LLM_KEY}"})
        with urllib.request.urlopen(req, timeout=5) as r:
            t = json.load(r)
        keys = ("model", "gpu_name", "gpu_util_pct", "gpu_temp_c", "vram_used_mb", "vram_total_mb", "requests_total",
                "active_requests", "last_prompt_tokens", "last_completion_tokens", "last_prefill_tps",
                "last_decode_tps", "last_avg_accept", "uptime_sec")
        return {k: t.get(k) for k in keys} | {"ok": True}
    except Exception as e:  # noqa: BLE001 - shown on the page
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if not n:
        return 0.0, 0.0
    p, d = k / n, 1 + z * z / n
    c, m = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (c - m) / d, (c + m) / d


def summarise(records: list[dict]) -> dict:
    """Same figures as eval_enterprise_rag.summarise (top-k 8); copied because importing that
    script needs the COA certificates, which this container does not mount."""
    def block(rs: list[dict]) -> dict:
        n, k = len(rs), sum(bool(r.get("correct")) for r in rs)
        lo, hi = wilson(k, n)
        gold = [r for r in rs if r.get("expected")]
        secs = sorted(r.get("seconds") or 0 for r in rs)
        return {"n": n, "correct": k, "accuracy": k / n if n else 0.0, "ci95": [lo, hi],
                "fact_coverage": sum(r.get("fact_share") or 0 for r in rs) / n if n else 0.0,
                "recall_any@8": sum(bool(r.get("retrieved_any")) for r in gold) / len(gold) if gold else None,
                "gold_cited": sum(bool(r.get("cited_gold")) for r in gold) / len(gold) if gold else None,
                "errors": sum(bool(r.get("error")) for r in rs),
                "median_seconds": secs[len(secs) // 2] if secs else None}
    types = sorted({r.get("question_type") for r in records})
    return {"questions": len(records), "all": block(records),
            "types": {t: block([r for r in records if r.get("question_type") == t]) for t in types}}


def eval_progress() -> list[dict]:
    """Each run in /data/eval, newest first, with its results so far (same summary as the eval script)."""
    out = []
    for path in glob.glob(os.path.join(rd.DATA, "eval", "*.jsonl")):
        rows = []
        for line in open(path, encoding="utf-8"):
            try:
                rows.append(json.loads(line))
            except ValueError:  # a line being written
                pass
        label = os.path.basename(path)[:-6]
        summ = os.path.join(rd.DATA, "eval", f"{label}-summary.json")
        summary = json.load(open(summ, encoding="utf-8")) if os.path.exists(summ) else None
        plan_path = os.path.join(rd.DATA, "eval", f"{label}-plan.json")
        plan = json.load(open(plan_path, encoding="utf-8")) if os.path.exists(plan_path) else {}
        live = None
        if rows:
            try:
                live = summarise(rows)
            except Exception:  # noqa: BLE001
                live = None
        secs = [r.get("seconds") or 0 for r in rows[-20:]]
        out.append({"label": label, "answered": len(rows), "summary": summary, "live": live,
                     "total": plan.get("questions") or (summary["questions"] if summary else 500),
                     "traces": bool(plan.get("traces")), "mtime": os.path.getmtime(path),
                     "recent_seconds": sum(secs) / len(secs) if secs else None,
                     "recent": [{"id": r.get("question_id"), "type": r.get("question_type"), "ok": r.get("correct"),
                                 "facts": r.get("fact_share"), "s": r.get("seconds"), "tier": r.get("tier")}
                                for r in rows[-10:]][::-1]})
    return sorted(out, key=lambda e: -e["mtime"])


def load_history() -> collections.deque:
    hist: collections.deque = collections.deque(maxlen=20000)
    path = os.path.join(STATE_DIR, "progress_history.jsonl")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            try:
                hist.append(json.loads(line))
            except ValueError:
                pass
    return hist


def counted_seconds(h: list[dict]) -> list[float]:
    """Seconds each step h[i-1] -> h[i] counts as working time. A run of samples with no
    progress at all (docs and chunks unchanged) lasting more than STALL_SECONDS counts 0:
    the PC was off or the pipeline was stalled (LLM down, stuck run...)."""
    out = [0.0] * len(h)
    i = 1
    while i < len(h):
        j = i
        while j < len(h) and h[j]["docs"] == h[j - 1]["docs"] and h[j].get("chunks") == h[j - 1].get("chunks"):
            j += 1
        if j > i:  # steps i..j-1 made no progress
            if h[j - 1]["t"] - h[i - 1]["t"] <= STALL_SECONDS:
                for k in range(i, j):
                    out[k] = h[k]["t"] - h[k - 1]["t"]
            i = j
        else:
            out[i] = h[i]["t"] - h[i - 1]["t"]
            i += 1
    return out


def rate(hist: collections.deque, window: float) -> float | None:
    """Documents per hour over the last `window` seconds of working time (no stops/stalls)."""
    if len(hist) < 2:
        return None
    h = list(hist)
    secs = counted_seconds(h)
    now, old, on_time = h[-1], h[-1], 0.0
    for i in range(len(h) - 1, 0, -1):
        on_time += secs[i]
        old = h[i - 1]
        if on_time >= window:
            break
    return (now["docs"] - old["docs"]) / on_time * 3600 if on_time >= 120 else None


def poll(namespace: str, source: str) -> None:
    total, parts = expected_parts(source)
    hist = load_history()
    hist_path = os.path.join(STATE_DIR, "progress_history.jsonl")
    token, token_at, ns_id, last_change = None, 0.0, None, (None, time.time())
    done_cache: dict[str, dict] = {}
    while True:
        try:
            if token is None or time.time() - token_at > 1800:
                token, token_at = rd.login(), time.time()
            if ns_id is None:
                _, body = rd.call("GET", "/namespaces", token)
                ns = next((n for n in body.get("items") or body.get("namespaces") or [] if n.get("name") == namespace),
                          None)
                if ns is None:
                    raise RuntimeError(f"namespace {namespace} does not exist")
                ns_id = ns.get("namespaceId") or ns.get("id")
            code, body = rd.call("GET", f"/namespaces/{ns_id}/sources", token)
            if code == 401:
                token = None
                continue
            by_name = {s.get("name"): s for s in body.get("items") or body.get("sources") or []}
            rows, docs, chunks = [], 0, 0
            for name, size in parts:
                s = by_name.get(name)
                if s is None:
                    rows.append({"name": name, "files": size, "status": "PENDING", "docs": 0, "chunks": 0})
                    continue
                if s.get("status") == "COMPLETED" and s["sourceId"] in done_cache:
                    s = done_cache[s["sourceId"]]
                elif rd.running(s.get("status")) or "documentDetails" not in s:
                    _, d = rd.call("GET", f"/namespaces/{ns_id}/sources/{s['sourceId']}", token)
                    s = d.get("source") or d
                    if s.get("status") == "COMPLETED":
                        done_cache[s["sourceId"]] = s
                det = s.get("documentDetails") or {}
                done = int(det.get("filesTotal") or size) if s.get("status") == "COMPLETED" else int(
                    det.get("documentsProcessed") or 0)
                row = {"name": name, "files": size, "status": s.get("status"), "docs": done,
                       "chunks": int(det.get("chunksLLM") or 0), "errored": int(det.get("filesErrored") or 0),
                       "created": s.get("createdAt"), "updated": s.get("updatedAt")}
                rows.append(row)
                docs += done
                chunks += row["chunks"]
            now = time.time()
            if not hist:
                # first run: rebuild the past from the sources already completed
                done_rows = sorted((r for r in rows if r["status"] == "COMPLETED" and r.get("created")
                                    and r.get("updated")), key=lambda r: r["updated"])
                cd = cc = 0
                if done_rows:
                    hist.append({"t": float(min(r["created"] for r in done_rows)), "docs": 0, "chunks": 0})
                for r in done_rows:
                    cd, cc = cd + r["docs"], cc + r["chunks"]
                    hist.append({"t": float(r["updated"]), "docs": cd, "chunks": cc})
                for r in rows:  # the running source, from its start
                    if r["status"] != "PENDING" and rd.running(r["status"]) and r.get("created"):
                        hist.append({"t": float(r["created"]), "docs": cd, "chunks": cc})
                os.makedirs(STATE_DIR, exist_ok=True)
                with open(hist_path, "a", encoding="utf-8") as fh:
                    fh.writelines(json.dumps(h) + "\n" for h in hist)
            point = {"t": now, "docs": docs, "chunks": chunks}
            if not hist or (hist[-1]["docs"], hist[-1]["chunks"]) != (docs, chunks) or now - hist[-1]["t"] > 300:
                hist.append(point)
                os.makedirs(STATE_DIR, exist_ok=True)
                with open(hist_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(point) + "\n")
            if last_change[0] != (docs, chunks):
                last_change = ((docs, chunks), now)
            active = [r for r in rows if rd.running(r["status"]) and r["status"] != "PENDING"]
            done_sources = sum(r["status"] == "COMPLETED" for r in rows)
            r60 = rate(hist, 3600)
            r15 = rate(hist, 900)
            # completed sources give a steadier rate when the window is short
            durations = [(r["updated"] - r["created"], r["docs"]) for r in rows
                         if r["status"] == "COMPLETED" and r.get("created") and r.get("updated")]
            r_src = (sum(d for _, d in durations) / sum(t for t, _ in durations) * 3600) if durations else None
            r_use = r60 or r_src
            remaining = total - docs
            alerts = []
            if active and now - last_change[1] > STALL_SECONDS:
                alerts.append(f"No progress for {int((now - last_change[1]) // 60)} min on "
                              f"{active[0]['name']}: it may be stuck.")
            if not active and remaining > 0 and any(r["status"] != "PENDING" for r in rows):
                alerts.append("No source is ingesting and documents are missing: run register_documents.py again.")
            failed = [r["name"] for r in rows if r["status"] and ("FAIL" in r["status"] or r["status"] == "SCAN_STOPPED")]
            if failed:
                alerts.append("Sources failed or stopped: " + ", ".join(failed))
            tel = telemetry()
            if tel is not None and not tel.get("ok"):
                alerts.append("model server not answering: " + tel.get("error", ""))
            with lock:
                state.clear()
                state.update({
                    "updated": now, "namespace": namespace, "total": total, "docs": docs, "chunks": chunks,
                    "sources_total": len(parts), "sources_done": done_sources, "active": active,
                    "rate_60": r60, "rate_15": r15, "rate_sources": r_src,
                    "eta_seconds": remaining / r_use * 3600 if r_use and remaining > 0 else None,
                    "rows": rows, "history": list(hist)[-3000:], "llm": tel, "eval": eval_progress(),
                    "alerts": alerts, "last_change": last_change[1],
                })
        except Exception as e:  # noqa: BLE001 - keep polling, show it
            with lock:
                state["error"] = f"{type(e).__name__}: {e}"[:300]
                state["updated"] = time.time()
            token = None
        time.sleep(POLL)


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Progress · EnterpriseRAG</title>
<style>
:root{--night:#0D1117;--canvas:#161B22;--hover:#21262D;--line:#30363D;--ink:#E6EDF3;--muted:#ADBAC7;--meta:#8B949E;
--cyan:#3FB950;--mark:#58A6FF;--magenta:#F85149;--indigo:#58A6FF;--lav:#A5D6FF;--warn:#D29922;
--mono:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,"Liberation Mono",monospace;--sans:Inter,ui-sans-serif,system-ui,sans-serif}
*{box-sizing:border-box}body{margin:0;background:var(--canvas);color:var(--ink);font-family:var(--sans);-webkit-font-smoothing:antialiased}
header{background:var(--night);border-bottom:1px solid var(--line);padding:20px 32px;display:flex;align-items:baseline;gap:16px;flex-wrap:wrap}
header h1{margin:0;font-size:22px;font-weight:800;letter-spacing:-.01em}
header h1 span{color:var(--mark)}
.eyebrow{font-family:var(--mono);font-size:12px;color:var(--meta);text-transform:uppercase;letter-spacing:.08em}
main{padding:24px 32px;max-width:1280px;margin:0 auto;display:grid;gap:20px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:16px}
.card{background:var(--night);border:1px solid var(--line);border-radius:12px;padding:18px 20px}
.tile .v{font-size:30px;font-weight:700;margin-top:6px;font-variant-numeric:tabular-nums}
.tile .s{font-family:var(--mono);font-size:12px;color:var(--meta);margin-top:4px}
.bar{height:10px;background:var(--hover);border-radius:6px;overflow:hidden;margin-top:12px}
.bar>i{display:block;height:100%;background:var(--mark);border-radius:6px;transition:width .6s}
.alert{border-color:var(--warn);color:var(--ink)}.alert b{color:var(--warn);font-family:var(--mono);margin-right:8px}
.err{border-color:var(--magenta)}.err b{color:var(--magenta)}
h2{font-size:15px;margin:0 0 12px;font-weight:600}
.grid2{display:grid;grid-template-columns:2fr 1fr;gap:20px}@media(max-width:900px){.grid2{grid-template-columns:1fr}}
.kv{display:grid;grid-template-columns:auto 1fr;gap:6px 14px;font-family:var(--mono);font-size:13px}
.kv dt{color:var(--meta)}.kv dd{margin:0;text-align:right;font-variant-numeric:tabular-nums}
table{width:100%;border-collapse:collapse;font-family:var(--mono);font-size:12.5px}
th{color:var(--meta);font-weight:500;text-align:left;border-bottom:1px solid var(--line);padding:6px 8px;position:sticky;top:0;background:var(--night)}
td{padding:5px 8px;border-bottom:1px solid #21262D;font-variant-numeric:tabular-nums}td.n{text-align:right}
.scroll{max-height:420px;overflow:auto}
.st{display:inline-flex;align-items:center;gap:6px}.dot{width:8px;height:8px;border-radius:50%;display:inline-block}
.ok .dot{background:var(--cyan)}.run .dot{background:var(--indigo);box-shadow:0 0 0 3px rgba(88,166,255,.25)}
.pend{color:var(--meta)}.pend .dot{background:var(--line)}.bad .dot{background:var(--magenta)}
svg text{font-family:var(--mono);font-size:11px;fill:var(--meta)}
#tip{position:fixed;pointer-events:none;background:var(--night);border:1px solid var(--line);border-radius:8px;padding:8px 10px;
font-family:var(--mono);font-size:12px;display:none;z-index:5}
.muted{color:var(--muted)}.meta{color:var(--meta);font-family:var(--mono);font-size:12px}
.mgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:16px;margin-bottom:18px}
.mini h3{margin:0;font-size:12px;font-weight:500;color:var(--meta);font-family:var(--mono);display:flex;justify-content:space-between}
.mini h3 b{color:var(--ink);font-weight:600}
.badge{display:inline-flex;align-items:center;gap:6px;white-space:nowrap}.badge i{font-style:normal;width:12px;text-align:center}
.b-ok i{color:var(--cyan)}.b-run i{color:var(--indigo)}.b-bad{color:var(--magenta)}.b-warn{color:var(--warn)}.b-off{color:var(--meta)}
tr.dim td{color:var(--meta)}
.cpubar{display:inline-block;width:46px;height:6px;background:var(--hover);border-radius:3px;vertical-align:middle;margin-right:6px;overflow:hidden}
.cpubar>i{display:block;height:100%;background:var(--mark);border-radius:3px}
</style></head><body>
<header><h1>Ingestion <span>EnterpriseRAG</span></h1><span class="eyebrow" id="ns"></span><span class="meta" id="upd" style="margin-left:auto"></span></header>
<main>
<div id="alerts" style="display:grid;gap:10px"></div>
<section class="tiles">
 <div class="card tile"><div class="eyebrow">Documents</div><div class="v" id="docs">–</div><div class="s" id="docs_s"></div><div class="bar"><i id="docs_bar" style="width:0"></i></div></div>
 <div class="card tile"><div class="eyebrow">Sources completed</div><div class="v" id="src">–</div><div class="s" id="src_s"></div></div>
 <div class="card tile"><div class="eyebrow">Speed</div><div class="v" id="rate">–</div><div class="s" id="rate_s"></div></div>
 <div class="card tile"><div class="eyebrow">Estimated end</div><div class="v" id="eta">–</div><div class="s" id="eta_s"></div></div>
</section>
<section class="grid2">
 <div class="card"><h2>Documents processed over time</h2><div id="chart"></div></div>
 <div class="card"><h2>Sources in progress</h2><dl class="kv" id="cur"></dl><h2 style="margin-top:20px">Model server</h2><dl class="kv" id="llm"></dl></div>
</section>
<section class="card" id="evalcard" style="display:none"><h2>Evaluation</h2><div id="eval"></div></section>
<section class="card" id="machcard"><h2>Machines <span class="meta" id="mach_upd" style="font-weight:400;margin-left:8px"></span></h2>
 <div id="mach_alert"></div>
 <div class="tiles" style="margin-bottom:18px">
  <div class="tile"><div class="eyebrow">GPU</div><div class="v" id="m_gpu">–</div><div class="s" id="m_gpu_s"></div></div>
  <div class="tile"><div class="eyebrow">Host CPU</div><div class="v" id="m_cpu">–</div><div class="s" id="m_cpu_s"></div></div>
  <div class="tile"><div class="eyebrow">Host RAM</div><div class="v" id="m_ram">–</div><div class="s" id="m_ram_s"></div></div>
  <div class="tile"><div class="eyebrow">Services</div><div class="v" id="m_svc">–</div><div class="s" id="m_svc_s"></div></div>
 </div>
 <div class="mgrid">
  <div class="mini"><h3>GPU use <b id="v_gpu"></b></h3><div id="c_gpu"></div></div>
  <div class="mini"><h3>VRAM <b id="v_vram"></b></h3><div id="c_vram"></div></div>
  <div class="mini"><h3>Host CPU <b id="v_cpu"></b></h3><div id="c_cpu"></div></div>
  <div class="mini"><h3>Host RAM <b id="v_ram"></b></h3><div id="c_ram"></div></div>
 </div>
 <div class="scroll" style="max-height:none"><table><thead><tr><th>State</th><th>Machine</th><th>Detail</th><th title="Docker measures CPU per core: 100% = one whole core">CPU (100% = 1 core)</th><th>Last 30 min</th><th class="n">Memory</th><th class="n">Network in / out</th></tr></thead><tbody id="mrows"></tbody></table></div>
</section>
<section class="card"><h2>Sources (batches of 100 documents)</h2><div class="scroll"><table><thead><tr><th>Source</th><th>State</th><th class="n">Docs</th><th class="n">LLM chunks</th><th class="n">Duration</th></tr></thead><tbody id="rows"></tbody></table></div></section>
</main><div id="tip"></div>
<script>
const $=id=>document.getElementById(id), nf=new Intl.NumberFormat('en-GB');
const fmtDur=s=>{if(s==null||!isFinite(s))return'–';s=Math.max(0,Math.round(s));const h=Math.floor(s/3600),m=Math.floor(s%3600/60);return h?`${h} h ${String(m).padStart(2,'0')} min`:`${m} min`};
const fmtT=t=>new Date(t*1000).toLocaleString('en-GB',{weekday:'short',hour:'2-digit',minute:'2-digit'});
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function cls(st){if(st==='COMPLETED')return'ok';if(st==='PENDING')return'pend';if(/FAIL|STOPPED/.test(st))return'bad';return'run'}
const label={COMPLETED:'Completed',PENDING:'Pending',REGISTERED:'Registered',SCANNING:'Scanning',SCANNING_ENTITY_EXTRACTION:'Extracting entities',SCANNING_KG_BUILD:'Building graph',SCAN_STOPPED:'Stopped',STOPPING:'Stopping',DELETING:'Deleting'};
function chart(hist,total){
 const el=$('chart'),W=el.clientWidth||700,H=260,m={l:52,r:16,t:12,b:28};
 if(hist.length<2){el.innerHTML='<p class="meta">Not enough samples yet.</p>';return}
 // Time axis counts only working time: a run of samples with no progress (docs and chunks
 // unchanged) longer than STALL s is cut out and marked with a dashed line. If the run has a
 // single gap > OFF_GAP s the poller was not running either, so the PC/Docker was off.
 const OFF_GAP=__OFF_GAP__,STALL=__STALL__,cuts=[],pts=[];let acc=0,i=1;
 const same=(p,h)=>p.docs===h.docs&&p.chunks===h.chunks;
 pts.push({...hist[0],a:0});
 while(i<hist.length){
  if(!same(hist[i-1],hist[i])){acc+=hist[i].t-hist[i-1].t;pts.push({...hist[i],a:acc});i++;continue}
  let j=i;while(j<hist.length&&same(hist[j-1],hist[j]))j++;
  const from=hist[i-1].t,to=hist[j-1].t,span=to-from;
  if(span>STALL){let off=false;for(let k=i;k<j;k++)if(hist[k].t-hist[k-1].t>OFF_GAP)off=true;
   cuts.push({a:acc,off:span,from,to,kind:off?'off':'stalled',open:j===hist.length});
   for(let k=i;k<j;k++)pts.push({...hist[k],a:acc})}
  else for(let k=i;k<j;k++){acc+=hist[k].t-hist[k-1].t;pts.push({...hist[k],a:acc})}
  i=j}
 const a1=Math.max(acc,1),ymax=Math.max(...hist.map(h=>h.docs),1);
 const yTop=Math.ceil(Math.min(total,ymax*1.15)/200)*200||200;
 const x=a=>m.l+a/a1*(W-m.l-m.r), y=v=>H-m.b-v/yTop*(H-m.t-m.b);
 const tAt=a=>{let b=pts[0];for(const p of pts){if(p.a<=a)b=p;else break}return b.t+(a-b.a)};
 let g='';for(let i=0;i<=4;i++){const v=yTop*i/4;g+=`<line x1="${m.l}" x2="${W-m.r}" y1="${y(v)}" y2="${y(v)}" stroke="#30363D" stroke-width="1"/><text x="${m.l-8}" y="${y(v)+4}" text-anchor="end">${nf.format(Math.round(v))}</text>`}
 for(let i=0;i<=4;i++){const a=a1*i/4;g+=`<text x="${x(a)}" y="${H-8}" text-anchor="${i==0?'start':i==4?'end':'middle'}">${fmtT(tAt(a))}</text>`}
 const dur=s=>{const h=Math.floor(s/3600),mi=Math.round(s%3600/60);return h?`${h} h ${mi} min`:`${mi} min`};
 let prevX=-1e9,row=0;
 for(const c of cuts){const cx=x(c.a).toFixed(1);row=Math.abs(+cx-prevX)<130?row+1:0;prevX=+cx;g+=`<line x1="${cx}" x2="${cx}" y1="${m.t}" y2="${H-m.b}" stroke="#8B949E" stroke-width="1" stroke-dasharray="2 4"><title>${c.kind=='off'?'Machine off':'No progress'} ${fmtT(c.from)} → ${c.open?'now':fmtT(c.to)}</title></line><text x="${+cx>W-m.r-110?+cx-4:+cx+4}" y="${m.t+10+row*14}" text-anchor="${+cx>W-m.r-110?'end':'start'}" style="font-size:11px">${c.kind} ${dur(c.off)}</text>`}
 const d=pts.map((h,i)=>(i?'L':'M')+x(h.a).toFixed(1)+' '+y(h.docs).toFixed(1)).join(' ');
 const last=pts[pts.length-1];
 el.innerHTML=`<svg width="${W}" height="${H}" role="img" aria-label="Documents processed over working time">${g}
 <path d="${d}" fill="none" stroke="#58A6FF" stroke-width="2" stroke-linejoin="round"/>
 <line id="xh" y1="${m.t}" y2="${H-m.b}" stroke="#8B949E" stroke-width="1" stroke-dasharray="3 3" style="display:none"/>
 <circle id="xd" r="4.5" fill="#58A6FF" stroke="#0D1117" stroke-width="2" style="display:none"/>
 <circle cx="${x(last.a)}" cy="${y(last.docs)}" r="4.5" fill="#58A6FF" stroke="#0D1117" stroke-width="2"/>
 <text x="${Math.min(x(last.a),W-m.r)-8}" y="${y(last.docs)-10}" text-anchor="end" style="fill:#E6EDF3">${nf.format(last.docs)}</text>
 <rect x="${m.l}" y="${m.t}" width="${W-m.l-m.r}" height="${H-m.t-m.b}" fill="transparent" id="hit"/></svg>`;
 const hit=$('hit'),xh=$('xh'),xd=$('xd'),tip=$('tip');
 hit.onmousemove=e=>{const r=hit.getBoundingClientRect(),ta=(e.clientX-r.left)/r.width*a1;
  let b=pts[0];for(const h of pts){if(Math.abs(h.a-ta)<Math.abs(b.a-ta))b=h}
  xh.setAttribute('x1',x(b.a));xh.setAttribute('x2',x(b.a));xh.style.display='';xd.setAttribute('cx',x(b.a));xd.setAttribute('cy',y(b.docs));xd.style.display='';
  tip.style.display='block';tip.style.left=(e.clientX+14)+'px';tip.style.top=(e.clientY+14)+'px';
  tip.innerHTML=`${fmtT(b.t)}<br><b>${nf.format(b.docs)}</b> documents<br>${nf.format(b.chunks)} LLM chunks`};
 hit.onmouseleave=()=>{xh.style.display='none';xd.style.display='none';tip.style.display='none'};
}
// ---- Machines (machines.json, written on the host by host_metrics.py) ----
const GiB=1073741824;
const memF=b=>b==null?'–':b>=GiB?(b/GiB).toFixed(1)+' GB':Math.round(b/1048576)+' MB';
const ioF=b=>b==null?'–':b>=1e9?(b/1e9).toFixed(1)+' GB':b>=1e6?Math.round(b/1e6)+' MB':Math.round(b/1e3)+' kB';
const shortName=n=>n.replace(/^coa-local-/,'').replace(/-1$/,'');
const hms=t=>new Date(t*1000).toLocaleTimeString('en-GB');
function mstate(c){
 if(c.state==='running'){
  if(c.health==='healthy')return['ok','✓','Healthy'];
  if(c.health==='unhealthy')return['bad','✕','Unhealthy'];
  if(c.health==='starting')return['run','◌','Starting'];
  return['run','●','Running']}
 if(c.state==='exited')return c.exit_code===0?['off','■','Finished']:['warn','▲',`Stopped (code ${c.exit_code})`];
 return['warn','▲',c.state||'?']}
function mini(id,hist,key,ymax,fmt,step){
 const el=$(id),W=el.clientWidth||260,H=96,m={l:4,r:4,t:6,b:18};
 const pts=hist.filter(h=>h[key]!=null);
 if(pts.length<2){el.innerHTML='<p class="meta">collecting samples…</p>';return}
 const t1=pts[pts.length-1].t,t0=t1-1800,x=t=>m.l+(t-t0)/1800*(W-m.l-m.r),y=v=>H-m.b-Math.min(v,ymax)/ymax*(H-m.t-m.b);
 let g='';for(const f of [0,.5,1])g+=`<line x1="${m.l}" x2="${W-m.r}" y1="${y(ymax*f)}" y2="${y(ymax*f)}" stroke="#30363D" stroke-width="1"/>`;
 g+=`<text x="${m.l}" y="${H-4}">−30 min</text><text x="${(W)/2}" y="${H-4}" text-anchor="middle">−15</text><text x="${W-m.r}" y="${H-4}" text-anchor="end">now</text>`;
 let d='',prev=null;for(const p of pts){if(p.t<t0)continue;d+=(prev&&p.t-prev.t<=step*3?'L':'M')+x(p.t).toFixed(1)+' '+y(p[key]).toFixed(1);prev=p}
 const last=pts[pts.length-1];
 el.innerHTML=`<svg width="${W}" height="${H}" role="img" aria-label="${id} over the last 30 minutes">${g}<path d="${d}" fill="none" stroke="#58A6FF" stroke-width="2" stroke-linejoin="round"/>
 <line id="${id}_xh" y1="${m.t}" y2="${H-m.b}" stroke="#8B949E" stroke-dasharray="3 3" style="display:none"/><circle id="${id}_xd" r="4" fill="#58A6FF" stroke="#0D1117" stroke-width="2" style="display:none"/>
 <circle cx="${x(last.t)}" cy="${y(last[key])}" r="4" fill="#58A6FF" stroke="#0D1117" stroke-width="2"/>
 <rect id="${id}_hit" x="${m.l}" y="0" width="${W-m.l-m.r}" height="${H-m.b}" fill="transparent"/></svg>`;
 const hit=$(id+'_hit'),xh=$(id+'_xh'),xd=$(id+'_xd'),tip=$('tip');
 hit.onmousemove=e=>{const r=hit.getBoundingClientRect(),tt=t0+(e.clientX-r.left)/r.width*1800;let b=pts[0];for(const p of pts)if(Math.abs(p.t-tt)<Math.abs(b.t-tt))b=p;
  xh.setAttribute('x1',x(b.t));xh.setAttribute('x2',x(b.t));xh.style.display='';xd.setAttribute('cx',x(b.t));xd.setAttribute('cy',y(b[key]));xd.style.display='';
  tip.style.display='block';tip.style.left=(e.clientX+14)+'px';tip.style.top=(e.clientY+14)+'px';tip.innerHTML=`${hms(b.t)}<br><b>${fmt(b[key])}</b>`};
 hit.onmouseleave=()=>{xh.style.display='none';xd.style.display='none';tip.style.display='none'};
}
function spark(vals){
 if(vals.length<2)return'';const W=90,H=18,mx=Math.max(100,...vals);
 const d=vals.map((v,i)=>(i?'L':'M')+(i/(vals.length-1)*W).toFixed(1)+' '+(H-1-v/mx*(H-2)).toFixed(1)).join('');
 return`<svg width="${W}" height="${H}" aria-hidden="true"><path d="${d}" fill="none" stroke="#58A6FF" stroke-width="1.5"/></svg>`}
function machines(M){
 if(!M){$('mach_alert').innerHTML='<div class="card alert" style="margin-bottom:14px"><b>⚠ WARNING</b>No machine data: start local/scripts/host_metrics.py on the host (see README).</div>';return}
 const age=Date.now()/1000-M.t;
 $('mach_upd').textContent='sample at '+hms(M.t);
 $('mach_alert').innerHTML=age>60?`<div class="card alert" style="margin-bottom:14px"><b>⚠ WARNING</b>host_metrics.py has not written for ${fmtDur(age)}: the figures below are out of date.</div>`:'';
 const g=M.gpu,h=M.host,H=M.history||[],step=M.interval||5;
 if(g){$('m_gpu').textContent=Math.round(g.util)+' %';$('m_gpu_s').textContent=`VRAM ${(g.vram_used/1024).toFixed(1)} / ${(g.vram_total/1024).toFixed(1)} GB · ${g.temp} °C · ${Math.round(g.power)} W`;
  $('v_gpu').textContent=Math.round(g.util)+' %';$('v_vram').textContent=(g.vram_used/1024).toFixed(1)+' GB';
  mini('c_gpu',H,'gpu',100,v=>Math.round(v)+' % GPU',step);mini('c_vram',H,'vram',g.vram_total,v=>(v/1024).toFixed(1)+' GB VRAM',step)}
 if(h){$('m_cpu').textContent=Math.round(h.cpu)+' %';$('m_cpu_s').textContent=`${h.cores} logical cores`;
  $('m_ram').textContent=(h.ram_used/GiB).toFixed(1)+' GB';$('m_ram_s').textContent=`of ${(h.ram_total/GiB).toFixed(1)} GB · ${Math.round(h.ram_used/h.ram_total*100)} %`;
  $('v_cpu').textContent=Math.round(h.cpu)+' %';$('v_ram').textContent=(h.ram_used/GiB).toFixed(1)+' GB';
  mini('c_cpu',H,'cpu',100,v=>Math.round(v)+' % CPU',step);mini('c_ram',H,'ram',h.ram_total,v=>(v/GiB).toFixed(1)+' GB RAM',step)}
 const L=M.llm||{},rows=[];
 rows.push({k:L.ok?0:-1,cpu:1e9,html:`<tr><td><span class="badge b-${L.ok?'ok':'bad'}"><i>${L.ok?'✓':'✕'}</i>${L.ok?'Healthy':'Not answering'}</span></td><td>model server <span class="meta">(host)</span></td><td class="meta">${L.ok?`${esc(L.model)} · /health ${L.ms} ms`:esc(L.error)}</td><td>${g?`GPU ${Math.round(g.util)} %`:'–'}</td><td>${spark(H.map(p=>p.gpu).filter(v=>v!=null))}</td><td class="n">${g?(g.vram_used/1024).toFixed(1)+' GB VRAM':'–'}</td><td class="n">–</td></tr>`});
 for(const c of M.containers||[]){
  const [k,ic,lab]=mstate(c),run=c.state==='running',ser=H.map(p=>(p.c||{})[c.name]).filter(v=>v!=null);
  const order=k==='bad'?-1:k==='warn'?1:run?0:2;
  rows.push({k:order,cpu:c.cpu||0,html:`<tr class="${run?'':'dim'}"><td><span class="badge b-${k}" title="${esc(c.status)}"><i>${ic}</i>${lab}</span></td><td title="${esc(c.name)}">${esc(shortName(c.name))}</td><td class="meta">${esc(c.status)}</td>
   <td>${run&&c.cpu!=null?`<span class="cpubar"><i style="width:${Math.min(100,c.cpu)}%"></i></span>${c.cpu.toFixed(0)} %`:'–'}</td><td>${run?spark(ser):''}</td>
   <td class="n">${run?memF(c.mem):'–'}</td><td class="n">${run?ioF(c.net_in)+' / '+ioF(c.net_out):'–'}</td></tr>`})}
 rows.sort((a,b)=>a.k-b.k||(b.cpu||0)-(a.cpu||0));
 $('mrows').innerHTML=rows.map(r=>r.html).join('');
 const cs=M.containers||[],running=cs.filter(c=>c.state==='running'),bad=cs.filter(c=>mstate(c)[0]==='bad'),stopped=cs.filter(c=>mstate(c)[0]==='warn'),
  healthy=running.filter(c=>c.health==='healthy').length;
 $('m_svc').textContent=`${running.length+(L.ok?1:0)} running`;
 $('m_svc_s').innerHTML=[`${healthy} healthy`,`${running.length-healthy} without healthcheck`].concat(bad.length?[`<span style="color:var(--magenta)">✕ ${bad.length} unhealthy</span>`]:[],
  stopped.length?[`<span style="color:var(--warn)">▲ ${stopped.length} stopped</span>`]:[],L.ok?[]:['<span style="color:var(--magenta)">✕ model server down</span>']).join(' · ');
}
// ---- Evaluation ----
const TYPES={basic:'Basic',semantic:'Semantic',conflicting_info:'Conflicting information',constrained:'Constrained',
 intra_document_reasoning:'Reasoning within a document',inter_document_reasoning:'Reasoning across documents',miscellaneous:'Miscellaneous',
 project_related:'Project related',info_not_found:'Not in the corpus (must say so)',temporal:'Temporal',comparison:'Comparison',multi_hop:'Multi-hop'};
const pc=v=>v==null?'–':Math.round(v*100)+' %';
function accBar(b){const a=b.accuracy*100,lo=b.ci95[0]*100,hi=b.ci95[1]*100;
 return`<svg width="120" height="12" role="img" aria-label="${Math.round(a)}% correct, 95% CI ${Math.round(lo)}–${Math.round(hi)}%"><rect x="0" y="3" width="120" height="6" rx="3" fill="#21262D"/><rect x="0" y="3" width="${(a*1.2).toFixed(1)}" height="6" rx="3" fill="#58A6FF"/><line x1="${(lo*1.2).toFixed(1)}" x2="${(hi*1.2).toFixed(1)}" y1="6" y2="6" stroke="#ADBAC7" stroke-width="1"/><line x1="${(lo*1.2).toFixed(1)}" x2="${(lo*1.2).toFixed(1)}" y1="2" y2="10" stroke="#ADBAC7"/><line x1="${(hi*1.2).toFixed(1)}" x2="${(hi*1.2).toFixed(1)}" y1="2" y2="10" stroke="#ADBAC7"/></svg>`}
function evalCard(ev,now){
 $('evalcard').style.display=ev.length?'':'none';if(!ev.length)return;
 const cur=ev[0],ref=ev.find(e=>e!==cur&&(e.live||e.summary)),L=cur.live||cur.summary,R=ref&&(ref.summary||ref.live);
 const running=cur.answered<cur.total&&now-cur.mtime<900,left=cur.total-cur.answered;
 let h=`<div style="display:flex;align-items:baseline;gap:12px;flex-wrap:wrap"><b style="font-size:15px">${esc(cur.label)}</b><span class="meta">${running?'running':cur.answered>=cur.total?'finished':'stopped'}${cur.traces?' · with traces':''} · last answer ${fmtT(cur.mtime)}</span></div>`;
 h+=`<div class="bar" style="margin:10px 0 16px"><i style="width:${cur.answered/cur.total*100}%"></i></div>`;
 if(L){const a=L.all;
  h+=`<div class="tiles" style="margin-bottom:16px">
  <div class="tile"><div class="eyebrow">Correct</div><div class="v">${pc(a.accuracy)}</div><div class="s">${a.correct} of ${a.n} · 95% CI ${pc(a.ci95[0])}–${pc(a.ci95[1])}</div></div>
  <div class="tile"><div class="eyebrow">Answered</div><div class="v">${cur.answered} / ${cur.total}</div><div class="s">${running&&cur.recent_seconds?`~${fmtDur(left*cur.recent_seconds)} left (${Math.round(cur.recent_seconds)} s/question)`:''}</div></div>
  <div class="tile"><div class="eyebrow">Right document retrieved</div><div class="v">${pc(a['recall_any@8'])}</div><div class="s">in the top 8 chunks · cited ${pc(a.gold_cited)}</div></div>
  <div class="tile"><div class="eyebrow">Facts covered</div><div class="v">${pc(a.fact_coverage)}</div><div class="s">median ${a.median_seconds?Math.round(a.median_seconds):'–'} s · ${a.errors} errors</div></div></div>`;
  const types=Object.entries(L.types).sort((x,y)=>y[1].n-x[1].n);
  h+=`<div class="scroll" style="max-height:none"><table><thead><tr><th>Question type</th><th class="n">Answered</th><th class="n">Correct</th><th>Accuracy (line = 95% CI)</th><th class="n">Facts</th><th class="n">Retrieved</th><th class="n">Cited</th><th class="n">Median</th>${R?`<th class="n" title="${esc(ref.label)}">Run ${esc(ref.label)}</th>`:''}</tr></thead><tbody>`+
  types.map(([t,b])=>{const r=R&&R.types[t];return`<tr><td>${esc(TYPES[t]||t)}</td><td class="n">${b.n}</td><td class="n">${b.correct}</td><td>${accBar(b)} ${pc(b.accuracy)}</td><td class="n">${pc(b.fact_coverage)}</td><td class="n">${pc(b['recall_any@8'])}</td><td class="n">${pc(b.gold_cited)}</td><td class="n">${b.median_seconds?Math.round(b.median_seconds)+' s':'–'}</td>${R?`<td class="n meta">${r?pc(r.accuracy)+' ('+r.n+')':'–'}</td>`:''}</tr>`}).join('')+`</tbody></table></div>`;
 }
 if(cur.recent&&cur.recent.length)h+=`<h2 style="margin-top:18px">Latest answers</h2><table><tbody>`+cur.recent.map(r=>`<tr><td><span class="badge ${r.ok?'b-ok':'b-bad'}"><i>${r.ok?'✓':'✕'}</i>${r.ok?'Correct':'Wrong'}</span></td><td>${esc(r.id)}</td><td class="meta">${esc(TYPES[r.type]||r.type)}</td><td class="n">${pc(r.facts)} facts</td><td class="n">${r.s!=null?Math.round(r.s)+' s':'–'}</td></tr>`).join('')+`</tbody></table>`;
 const older=ev.slice(1);
 if(older.length)h+=`<p class="meta" style="margin-top:14px">Other runs: `+older.map(e=>{const s=e.summary||e.live;return`${esc(e.label)} ${e.answered} questions${s?' · '+pc(s.all.accuracy)+' correct':''}`}).join(' — ')+`</p>`;
 $('eval').innerHTML=h;
}
async function tick(){
 let s;try{s=await (await fetch('api/status')).json()}catch(e){$('upd').textContent='no connection to the progress server';return}
 $('upd').textContent='updated '+(s.updated?new Date(s.updated*1000).toLocaleTimeString('en-GB'):'–');
 machines(s.machines);
 const al=[...(s.alerts||[])];
 $('alerts').innerHTML=(s.error?`<div class="card err"><b>⚠ ERROR</b>${esc(s.error)}</div>`:'')+al.map(a=>`<div class="card alert"><b>⚠ WARNING</b>${esc(a)}</div>`).join('');
 if(s.total==null)return;
 $('ns').textContent='namespace '+s.namespace;
 const pct=s.docs/s.total*100;
 $('docs').textContent=nf.format(s.docs);$('docs_s').textContent=`of ${nf.format(s.total)} · ${pct.toFixed(1)}%`;$('docs_bar').style.width=pct+'%';
 $('src').textContent=`${s.sources_done} / ${s.sources_total}`;$('src_s').textContent=`${nf.format(s.chunks)} chunks through the LLM`;
 const r=s.rate_60??s.rate_sources;$('rate').textContent=r?`${nf.format(Math.round(r))} doc/h`:'–';
 $('rate_s').textContent=s.rate_15?`last 15 min: ${nf.format(Math.round(s.rate_15))} doc/h`:(s.rate_60?'last hour':'average of completed sources');
 if(s.eta_seconds){$('eta').textContent=new Date((s.updated+s.eta_seconds)*1000).toLocaleString('en-GB',{weekday:'short',hour:'2-digit',minute:'2-digit'});$('eta_s').textContent=fmtDur(s.eta_seconds)+' left'}
 else{$('eta').textContent=s.docs>=s.total?'Finished':'–';$('eta_s').textContent=''}
 const act=s.active||[];
 $('cur').innerHTML=act.length?act.map(a=>`<dt>Source</dt><dd>${esc(a.name)}</dd><dt>State</dt><dd>${esc(label[a.status]||a.status)}</dd><dt>Documents</dt><dd>${a.docs} / ${a.files}</dd><dt>LLM chunks</dt><dd>${nf.format(a.chunks)}</dd><dt>Running for</dt><dd>${a.created?fmtDur(s.updated-a.created):'–'}</dd><dt style="padding-bottom:10px"></dt><dd></dd>`).join('')+`<dt>Last progress</dt><dd>${fmtDur(s.updated-s.last_change)} ago</dd>`:'<dt>—</dt><dd>none</dd>';
 const l=s.llm;
 $('llm').innerHTML=!l?'<dt>—</dt><dd>no LLM_BASE_URL</dd>':!l.ok?`<dt>State</dt><dd style="color:var(--magenta)">not answering</dd>`:
  `<dt>Prefill</dt><dd>${nf.format(Math.round(l.last_prefill_tps||0))} tok/s</dd><dt>Decode</dt><dd>${nf.format(Math.round(l.last_decode_tps||0))} tok/s</dd><dt>Speculative acceptance</dt><dd>${(l.last_avg_accept??0).toFixed(2)}</dd><dt>Last prompt</dt><dd>${nf.format(l.last_prompt_tokens||0)} tok</dd><dt>GPU</dt><dd>${l.gpu_util_pct??'–'} % · ${l.gpu_temp_c??'–'} °C</dd><dt>VRAM</dt><dd>${((l.vram_used_mb||0)/1024).toFixed(1)} / ${((l.vram_total_mb||0)/1024).toFixed(1)} GB</dd><dt>Requests</dt><dd>${nf.format(l.requests_total||0)} (${l.active_requests||0} active)</dd>`;
 evalCard(s.eval||[],s.updated);
 $('rows').innerHTML=s.rows.map(r=>{const c=cls(r.status),dur=r.created&&r.updated&&c!=='pend'?(c==='run'?s.updated-r.created:r.updated-r.created):null;
  return `<tr class="${c==='pend'?'pend':''}"><td>${esc(r.name)}</td><td><span class="st ${c}"><i class="dot"></i>${esc(label[r.status]||r.status)}</span></td><td class="n">${r.docs} / ${r.files}</td><td class="n">${r.chunks?nf.format(r.chunks):'–'}</td><td class="n">${fmtDur(dur)}</td></tr>`}).join('');
 chart(s.history||[],s.total);
}
tick();setInterval(tick,10000);addEventListener('resize',tick);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path.startswith("/api/status"):
            with lock:
                data = dict(state)
            try:  # written on the host by host_metrics.py (no Docker socket or GPU in here)
                data["machines"] = json.load(open(os.path.join(STATE_DIR, "machines.json"), encoding="utf-8"))
            except (OSError, ValueError):
                data["machines"] = None
            payload = json.dumps(data, default=str).encode()
            self._send(200, "application/json", payload)
        elif self.path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", PAGE.replace("__OFF_GAP__", str(OFF_GAP_SECONDS)).replace("__STALL__", str(STALL_SECONDS)).encode())
        else:
            self._send(404, "text/plain", b"not found")

    def _send(self, code: int, ctype: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # quiet
        pass


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--namespace", default="enterprise-rag-500")
    ap.add_argument("--source", default="EnterpriseRAG-Bench-500")
    ap.add_argument("--port", type=int, default=8096)
    args = ap.parse_args()
    threading.Thread(target=poll, args=(args.namespace, args.source), daemon=True).start()
    print(f"progress page on :{args.port} (namespace {args.namespace})", flush=True)
    ThreadingHTTPServer(("0.0.0.0", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
