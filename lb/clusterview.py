"""lb/clusterview.py - cluster inspection for people and AIs: one read-only view of every machine,
its jobs, its busiest processes and what fills its disk. Served by lb-sched on
wombat (no token: the listener is Tailscale-only), as plain JSON and as an MCP
server, so any agent can ask with one curl or one MCP tool call.

    GET  /cluster                       every machine: load, memory, disk, temp, jobs, top processes
    GET  /cluster/procs?node=possum     top processes there (sort=cpu|mem), tagged with their lb job
    GET  /cluster/disk?node=possum      free space, and folders >= 50 MB (2-3 levels)
    POST /inspect/<node>/<procs|disk>   reports from each laptop's lb-screen (every 1 / 30 min)
    POST /mcp                           MCP (streamable HTTP, JSON responses): the same, as tools

Add to Claude Code:  claude mcp add --transport http lb-cluster http://100.79.119.47:7490/mcp
"""
from __future__ import annotations

import json
import os
import time

KINDS = ("procs", "disk", "janitor", "boot", "health", "snapshots", "snapdirs", "labels")
MAX_REPORT = 256 * 1024
SCHEMA = """CREATE TABLE IF NOT EXISTS inspect(
  node TEXT, kind TEXT, ts REAL, data TEXT, PRIMARY KEY(node, kind));"""


def put(sched, node: str, kind: str, body: bytes) -> dict:
    if kind not in KINDS:
        raise ValueError("kind must be procs or disk")
    if len(body) > MAX_REPORT:
        raise ValueError("report too big")
    with sched.lock:
        known = {n.name for n in sched.all_nodes}
    known |= {r["node"] for r in sched.db().execute("SELECT node FROM seen")}
    if node not in known:
        raise LookupError("unknown laptop")
    data = json.loads(body or b"{}")
    c = sched.db()
    c.execute(SCHEMA)
    c.execute("INSERT OR REPLACE INTO inspect VALUES (?,?,?,?)", (node, kind, time.time(), json.dumps(data)))
    c.commit()
    if kind == "snapdirs":                       # the janitor: which of my snapshots can go
        return {"ok": True, **sched.snapshots_unwanted(node, [str(j) for j in data.get("jobs") or []])}
    if kind == "labels":                         # the janitor: which cached files are still there
        from lb import returns
        return {"ok": True, "labels": returns.labels(sched, node, data)}
    if kind == "snapshots":                      # lb-netwatch, back online after a reboot
        return {"ok": True, **sched.snapshots_back(node, [str(j) for j in data.get("jobs") or []])}
    return {"ok": True}


def _get(sched, node: str, kind: str) -> tuple[dict | None, float | None]:
    c = sched.db()
    c.execute(SCHEMA)
    r = c.execute("SELECT ts, data FROM inspect WHERE node=? AND kind=?", (node, kind)).fetchone()
    return (json.loads(r["data"]), r["ts"]) if r else (None, None)


def procs(sched, node: str, sort: str = "cpu", limit: int = 25) -> dict:
    d, ts = _get(sched, node, "procs")
    if d is None:
        return {"node": node, "error": "no process report from this machine (only the compute laptops send one)"}
    key = "rss_mb" if sort == "mem" else "cpu_pct"
    ps = sorted(d.get("procs") or [], key=lambda p: -(p.get(key) or 0))[:limit]
    return {"node": node, "age_s": round(time.time() - ts), "sort": key, "procs": ps}


def disk(sched, node: str) -> dict:
    d, ts = _get(sched, node, "disk")
    if d is None:
        return {"node": node, "error": "no disk report from this machine yet (sent every 30 min)"}
    j, jts = _get(sched, node, "janitor")
    return {"node": node, "age_s": round(time.time() - ts), **d,
            "janitor_last": ({**j, "age_s": round(time.time() - jts)} if j else None)}


def overview(sched) -> dict:
    """Everything an agent needs at a glance."""
    dd = sched.dash_data()
    now = time.time()
    machines = []
    for n in dd["nodes"]:
        hw = n.get("hw") or {}
        p, _ = _get(sched, n["name"], "procs")
        dk, _ = _get(sched, n["name"], "disk")
        bt, bts = _get(sched, n["name"], "boot")
        he, hets = _get(sched, n["name"], "health")
        root = next((f for f in (dk or {}).get("df", []) if f["mount"] == "/"), None)
        machines.append({
            "name": n["name"], "role": n.get("role"), "down": bool(n.get("down")),
            "state": n.get("state"), "lease": n.get("lease"), "off": n.get("off"), "heat": n.get("heat"),
            "in_pool": n.get("in_pool"), "cores": n.get("cores"),
            "load1": hw.get("load1"), "temp_c": hw.get("temp_c"), "battery": hw.get("battery"),
            "on_ac": hw.get("on_ac"),
            "mem_total_gb": hw.get("mem_total_gb"), "mem_avail_gb": hw.get("mem_avail_gb"),
            "disk_free_gb": hw.get("disk_free_gb") if root is None else round(root["free_mb"] / 1024, 1),
            "booked_cpu_pct": round(100 * (n["cpu_total"] - n["cpu_free"]) / n["cpu_total"]) if n.get("cpu_total") else None,
            "booked_mem_mb": (n["mem_total"] - n["mem_free"]) if n.get("mem_total") else None,
            "jobs": [j if isinstance(j, str) else j.get("id") for j in (n.get("jobs") or [])],
            "daily": n.get("daily"),
            "top_procs": sorted((p or {}).get("procs") or [], key=lambda q: -(q.get("cpu_pct") or 0))[:5],
            "report_age_s": hw.get("age_s"),
            "last_boot": ({**bt, "reported_ago_s": round(now - bts)} if bt else None),
            "setup_problems": ((he or {}).get("failed") or []) if he and now - hets < 7200 else None,
        })
    active = [_short(j) for j in dd.get("active", []) if isinstance(j, dict)]
    return {"now": now, "machines": machines, "active_jobs": active,
            "recent_jobs": dd.get("recent", [])[:20], "alerts": dd.get("alerts", []),
            "how": "details: /cluster/procs?node=X, /cluster/disk?node=X, /load/history?hours=24, "
                   "/dash/data, /usage; MCP at /mcp"}


def _short(v, n: int = 300):
    """Pushed folders ride inside the command as base64: show their size, not their bytes."""
    if isinstance(v, str) and len(v) > n:
        return v[:n] + f"…[{len(v) // 1024} KB more]"
    if isinstance(v, list):
        return [_short(x, n) for x in v]
    if isinstance(v, dict):
        return {k: _short(x, n) for k, x in v.items()}
    return v


def jobs(sched, state: str | None = None, group: str | None = None, owner: str | None = None,
         limit: int = 50) -> list[dict]:
    q, args = "SELECT * FROM jobs WHERE 1=1", []
    for col, v in (("state", state), ("grp", group), ("owner", owner)):
        if v:
            q += f" AND {col}=?"
            args.append(v)
    q += " ORDER BY COALESCE(updated, 0) DESC LIMIT ?"
    args.append(max(1, min(int(limit), 500)))
    return [_short(sched.job_view(r)) for r in sched.db().execute(q, args)]


def job_logs(sched, job_id: str, stream: str = "stdout", tail_lines: int = 200) -> str:
    stream = "stderr" if stream == "stderr" else "stdout"
    r = sched.db().execute("SELECT state, alloc_id, stdout_tail, stderr_tail FROM jobs WHERE id=?",
                           (job_id,)).fetchone()
    if not r:
        return f"no such job {job_id}"
    data = b""
    if r["state"] == "running" and r["alloc_id"]:
        try:
            with sched.live_logs(r["alloc_id"], stream, 0) as resp:
                data = resp.read(8 * 1024 * 1024)
        except Exception:
            data = b""
    if not data:
        path = sched.log_path(job_id, stream, None)
        if os.path.exists(path):
            with open(path, "rb") as f:
                f.seek(max(0, os.path.getsize(path) - 4 * 1024 * 1024))
                data = f.read()
    text = data.decode(errors="replace") if data else (r[f"{stream}_tail"] or "")
    lines = text.splitlines()
    return "\n".join(lines[-max(1, min(int(tail_lines), 5000)):])


# ----------------------------------------------------------------------- MCP
TOOLS = [
    {"name": "cluster_overview",
     "description": "Every machine in Fred's laptop cluster (wombat, possum, dingo, koala, emu, numbat, plus the Mac and "
                    "deb when idle): up/down, load, memory, disk free, temperature, battery, booked CPU/memory, its "
                    "lb jobs and top processes; plus active and recent jobs and open alerts.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "node_processes",
     "description": "Top processes on one machine (refreshed each minute), with CPU %, resident memory, age, owner "
                    "and the lb job each belongs to.",
     "inputSchema": {"type": "object", "required": ["node"], "properties": {
         "node": {"type": "string"}, "sort": {"type": "string", "enum": ["cpu", "mem"]},
         "limit": {"type": "integer"}}}},
    {"name": "node_disk",
     "description": "Disk space on one machine: free space per filesystem and every folder of 50 MB or more, two to "
                    "three levels deep under /home, /opt, /var and /tmp (refreshed every 30 min).",
     "inputSchema": {"type": "object", "required": ["node"], "properties": {"node": {"type": "string"}}}},
    {"name": "list_jobs",
     "description": "Scheduler jobs, newest first. Filter by state (queued, dispatched, running, done, failed, "
                    "cancelled), group or owner.",
     "inputSchema": {"type": "object", "properties": {
         "state": {"type": "string"}, "group": {"type": "string"}, "owner": {"type": "string"},
         "limit": {"type": "integer"}}}},
    {"name": "job_detail",
     "description": "Everything about one job: command, resources, node, attempts and why each ended, error.",
     "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}}},
    {"name": "job_logs",
     "description": "The last lines of a job's stdout or stderr (live for a running job; kept 24 h after).",
     "inputSchema": {"type": "object", "required": ["id"], "properties": {
         "id": {"type": "string"}, "stream": {"type": "string", "enum": ["stdout", "stderr"]},
         "tail_lines": {"type": "integer"}}}},
    {"name": "load_history",
     "description": "Cluster load over time (one sample a minute, kept 90 days): per machine and in total, real "
                    "CPU/memory use next to what jobs booked.",
     "inputSchema": {"type": "object", "properties": {"hours": {"type": "number"}}}},
    {"name": "measurements_report",
     "description": "Ready-made answers from the measurement database (all detail kept for good): overview, efficiency, "
                    "job_efficiency, clock_limits, links, hot_full, battery, ssd, ssd_jobs, throttling, restarts, wasted, "
                    "time_saved, time_saved_days, speed_tests, size. Without a name: the list.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}, "days": {"type": "number"}}}},
    {"name": "measurements_sql",
     "description": "One read-only SELECT (DuckDB SQL) on the measurement database. Tables: readings (one row per laptop "
                    "per 15 s), load, heat, jobs, runs, leases, alerts, battery, restarts, job_energy, mac_jobs, mac_days, "
                    "speed_tests. Without sql: every table and column with its unit, and examples. 20 s, 10,000 rows at most.",
     "inputSchema": {"type": "object", "properties": {"sql": {"type": "string"}}}},
]


def metrics(sched, path: str, sql: str | None = None):
    """Ask lb-metrics, the measurement database beside us on this laptop (its own process)."""
    import urllib.error
    import urllib.parse
    import urllib.request
    host = urllib.parse.urlparse(sched.nomad.addr).hostname
    try:
        with urllib.request.urlopen(urllib.request.Request(f"http://{host}:7493{path}", data=sql.encode() if sql else None), timeout=30) as r:
            text = r.read(4 << 20).decode()
    except urllib.error.HTTPError as e:
        text = e.read(2000).decode(errors="replace")
    except OSError as e:
        return {"error": f"the measurement database isn't answering: {e}"}
    try:
        return json.loads(text)
    except ValueError:
        return text


def _word(s) -> str:
    return "".join(ch for ch in str(s) if ch.isalnum() or ch == "_")


def call_tool(sched, name: str, a: dict):
    if name == "cluster_overview":
        return overview(sched)
    if name == "node_processes":
        return procs(sched, a["node"], a.get("sort") or "cpu", int(a.get("limit") or 25))
    if name == "node_disk":
        return disk(sched, a["node"])
    if name == "list_jobs":
        return jobs(sched, a.get("state"), a.get("group"), a.get("owner"), int(a.get("limit") or 50))
    if name == "job_detail":
        r = sched.db().execute("SELECT * FROM jobs WHERE id=?", (a["id"],)).fetchone()
        return _short(sched.job_view(r, full=True), 2000) if r else {"error": f"no such job {a['id']}"}
    if name == "job_logs":
        return job_logs(sched, a["id"], a.get("stream") or "stdout", int(a.get("tail_lines") or 200))
    if name == "measurements_report":
        return metrics(sched, f"/q/{_word(a['name'])}?days={float(a.get('days') or 30)}" if a.get("name") else "/q")
    if name == "measurements_sql":
        return metrics(sched, "/sql", str(a["sql"])) if a.get("sql") else metrics(sched, "/docs")
    if name == "load_history":
        h = min(float(a.get("hours") or 24), 24 * 90)
        return sched.load_history(time.time() - h * 3600, max(60, int(h * 3600 / 200)))
    raise KeyError(name)


def mcp(sched, msg: dict) -> dict | None:
    """One JSON-RPC message in, one response out (None for notifications)."""
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return None
    ok = lambda result: {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion") or "2025-06-18",
                   "capabilities": {"tools": {}},
                   "serverInfo": {"name": "lb-cluster", "version": "1"},
                   "instructions": "Read-only view of Fred's laptop compute cluster. Start with cluster_overview. "
                                   "To run work, use lb.submit (see the shard-compute skill); this server never changes anything."})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        try:
            out = call_tool(sched, params.get("name"), params.get("arguments") or {})
            text = out if isinstance(out, str) else json.dumps(out, indent=1, default=str)
            return ok({"content": [{"type": "text", "text": text}], "isError": False})
        except KeyError as e:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool or missing argument {e}"}}
        except Exception as e:
            return ok({"content": [{"type": "text", "text": f"error: {e}"}], "isError": True})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"no method {method}"}}
