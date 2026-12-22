"""lb-burn: use the whole weekly Claude limit, late in the week, without ever
getting in Fred's way.

Rules (Fred, 21 Dec 2026):
  - Start late: when the % left in the week needs N full 5-hour blocks, start
    N x 5 h + MARGIN_H (12 h, "half a day early") before the weekly reset.
  - In each 5-hour block, aim to reach TARGET_FIVE % right at the block's end.
  - Fred's own use comes first: measure his rate (everything that isn't a burn
    session) and give the agents only what's left. If he uses a lot, pause.
  - Opus plans, Sonnet does, auto mode, one git worktree per task; heavy
    commands go to the laptop cluster.

Parts:
  decide()     the pacing brain (pure; tested)
  Plan / tasks served by lb-ledger on wombat:  GET /burn/plan, GET/POST /burn/tasks
  runner       on the agent host:  python3 -m lb.burn run [--live]   (dry-run by default)
  CLI          python3 -m lb.burn add "task text" --dir ~/project [--priority 5]
               python3 -m lb.burn list | plan

Burn sessions are recognised in the message database by their project folder,
which always contains "-burn-" (worktrees live in ~/burn/<task id>/).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shlex
import subprocess
import sys
import time
import urllib.request

LEDGER = os.environ.get("LB_LEDGER", "http://100.79.119.47:7480")
MARGIN_H = 12.0            # start half a day before strictly needed
TARGET_FIVE = 97.0         # % of the 5-hour limit to reach at each block's end (soft: not 100)
WEEK_STOP = 98.5           # weekly % at which burning stops
WEEK_PER_BLOCK = 0.14      # weekly % gained per full 5-hour block (measured: ~13-14 %)
AGENT_RATE = 8.0           # 5-hour % per hour one agent uses (learned later; a first guess)
MAX_AGENTS = 3
BURN_MARK = "-burn-"       # in a burn session's project folder name
BURN_ROOT = os.path.expanduser("~/burn")


def decide(now: float, week_pct: float, week_reset: float, five_pct: float | None,
           five_reset: float | None, fred_rate: float, agent_rate: float = AGENT_RATE,
           max_agents: int = MAX_AGENTS, week_per_block: float = WEEK_PER_BLOCK,
           margin_h: float = MARGIN_H, target_five: float = TARGET_FIVE) -> dict:
    """How many burn agents may run now. Rates are in % of the 5-hour limit per hour."""
    hours_left = max(0.0, (week_reset - now) / 3600)
    left = max(0.0, 100 - week_pct)
    blocks = left / (week_per_block * 100)
    start_in = hours_left - (blocks * 5 + margin_h)
    base = {"week_pct": week_pct, "five_pct": five_pct, "hours_to_week_reset": round(hours_left, 2),
            "blocks_needed": round(blocks, 2), "fred_rate": round(fred_rate, 2)}
    if week_pct >= WEEK_STOP:
        return {**base, "active": False, "agents": 0, "why": f"week at {week_pct:.0f}%: done"}
    if start_in > 0:
        return {**base, "active": False, "agents": 0, "starts_in_h": round(start_in, 2),
                "why": f"too early: {left:.0f}% left needs {blocks * 5:.0f} h of full blocks; "
                       f"starts in {start_in:.1f} h (with {margin_h:.0f} h margin)"}
    if five_reset is None or five_reset <= now or five_pct is None:
        five_pct, t5 = 0.0, 5.0          # no block running: using starts a fresh one
    else:
        t5 = max((five_reset - now) / 3600, 0.25)
    budget = max(0.0, target_five - five_pct) / t5           # % of 5 h per hour, all users
    mine = budget - fred_rate
    agents = max(0, min(max_agents, math.floor(mine / agent_rate + 1e-9)))
    if fred_rate >= budget:
        why = f"Fred is using {fred_rate:.1f}%/h, at or over the {budget:.1f}%/h this block allows: paused"
    else:
        why = (f"block at {five_pct:.0f}%, {t5:.1f} h left: {budget:.1f}%/h to reach {target_five:.0f}% at its end; "
               f"Fred {fred_rate:.1f}%/h, so {mine:.1f}%/h for agents = {agents} agent(s)")
    return {**base, "active": True, "agents": agents, "budget_rate": round(budget, 2),
            "agents_rate": round(max(mine, 0), 2), "hours_to_five_reset": round(t5, 2), "why": why}


# ------------------------------------------------------------------ ledger side
SCHEMA = """CREATE TABLE IF NOT EXISTS burn_tasks(
  id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, dir TEXT, priority INT DEFAULT 0,
  state TEXT DEFAULT 'queued', created REAL, started REAL, finished REAL,
  host TEXT, session TEXT, result TEXT, source TEXT);"""


def rates(db, account: str, now: float, window_s: float = 3600) -> dict:
    """Total 5-hour % per hour over the last hour, split between Fred and burn
    agents by API value (from the message database)."""
    rows = db.execute("SELECT ts, five_pct, five_reset FROM readings WHERE account=? AND ts>=? "
                      "AND five_pct IS NOT NULL ORDER BY ts", (account, now - window_s)).fetchall()
    total = 0.0
    if len(rows) >= 2:
        last_reset = rows[-1][2]
        same = [r for r in rows if r[2] == last_reset]
        if len(same) >= 2 and same[-1][0] > same[0][0]:
            total = max(0.0, (same[-1][1] - same[0][1]) / ((same[-1][0] - same[0][0]) / 3600))
    usd = dict(db.execute(
        "SELECT CASE WHEN project LIKE ? THEN 'burn' ELSE 'fred' END, TOTAL(usd_then) FROM message_cost "
        "WHERE ts>=? GROUP BY 1", (f"%{BURN_MARK}%", now - window_s)).fetchall())
    fred_usd, burn_usd = usd.get("fred", 0.0), usd.get("burn", 0.0)
    share = fred_usd / (fred_usd + burn_usd) if fred_usd + burn_usd > 0 else 1.0
    return {"total_rate": round(total, 2), "fred_rate": round(total * share, 2),
            "burn_rate": round(total * (1 - share), 2), "fred_usd_1h": round(fred_usd, 2),
            "burn_usd_1h": round(burn_usd, 2)}


def plan(store, account: str = "default", now: float | None = None) -> dict:
    now = now or time.time()
    db = store.db
    r = db.execute("SELECT five_pct, five_reset, week_pct, week_reset FROM readings WHERE account=? "
                   "AND week_pct IS NOT NULL ORDER BY ts DESC LIMIT 1", (account,)).fetchone()
    if not r:
        return {"active": False, "agents": 0, "why": "no usage readings yet"}
    rt = rates(db, account, now)
    d = decide(now, r[2], r[3], r[0], r[1], rt["fred_rate"])
    db.execute(SCHEMA)
    q = db.execute("SELECT COUNT(*) FROM burn_tasks WHERE state='queued'").fetchone()[0]
    running = db.execute("SELECT COUNT(*) FROM burn_tasks WHERE state='running'").fetchone()[0]
    return {**d, **rt, "tasks_queued": q, "tasks_running": running, "at": now}


def tasks(store, state: str | None = None) -> list[dict]:
    db = store.db
    db.execute(SCHEMA)
    q = "SELECT * FROM burn_tasks" + (" WHERE state=?" if state else "") + " ORDER BY priority DESC, id"
    cur = db.execute(q, (state,) if state else ())
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def task_post(store, body: dict) -> dict:
    """Add {"text", "dir", "priority"}; or update {"id", "state", "host", "session", "result"}."""
    db = store.db
    db.execute(SCHEMA)
    if body.get("id"):
        f = {k: body[k] for k in ("state", "host", "session", "result", "started", "finished") if k in body}
        if f:
            db.execute(f"UPDATE burn_tasks SET {', '.join(k + '=?' for k in f)} WHERE id=?", (*f.values(), body["id"]))
        db.commit()
        return {"ok": True}
    if not str(body.get("text") or "").strip():
        raise ValueError("need text")
    cur = db.execute("INSERT INTO burn_tasks(text, dir, priority, created, source) VALUES (?,?,?,?,?)",
                     (str(body["text"])[:20000], str(body.get("dir") or "")[:500], int(body.get("priority") or 0),
                      time.time(), str(body.get("source") or "api")[:40]))
    db.commit()
    return {"id": cur.lastrowid}


# ------------------------------------------------------------------ agent host side
def _api(method: str, path: str, body: dict | None = None) -> dict | list:
    headers = {"Content-Type": "application/json"}
    if method != "GET":
        tok = open(os.path.expanduser("~/.config/lb/ledger.token")).read().strip()
        headers["X-LB-Token"] = tok
    req = urllib.request.Request(LEDGER + path, method=method, headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


PLAN_PROMPT = """You are planning one task for an unattended agent. Do NOT change code yet.
Task: {text}
Working folder: {wt} (a git worktree on its own branch; never push, never touch GitHub).
Read what you need, then write PLAN.md in the working folder: the goal, the steps,
how to check it worked, and anything risky to avoid. Keep it short."""

DO_PROMPT = """Carry out PLAN.md in this folder ({wt}), step by step, and check your work.
Commit to this worktree's branch as you go. Never push, never touch GitHub (no gh, no PRs).
Run anything heavy (over a minute of CPU) on the laptop cluster:
  cd ~/random_stuff/load_balancer && python3 -m lb.submit --push <dir> --cpu 4000 --wait -- <command>
When done, write RESULT.md: what you did, what works, what is left."""


def start_task(t: dict, live: bool) -> subprocess.Popen | None:
    base = os.path.expanduser(t["dir"] or "~")
    # Tasks run on the runner's host (deb): the folder must exist there, or the agent
    # would work in an empty directory.
    if t["dir"] and not os.path.isdir(base):
        print(f"SKIP task {t['id']}: {t['dir']} does not exist on {os.uname().nodename}", flush=True)
        if live:
            _api("POST", "/burn/tasks", {"id": t["id"], "state": "failed", "finished": time.time(),
                                         "result": f"{t['dir']} not on {os.uname().nodename}"})
        return None
    wt = os.path.join(BURN_ROOT, f"t{t['id']}")
    plan_cmd = ["claude", "-p", PLAN_PROMPT.format(text=t["text"], wt=wt), "--model", "opus",
                "--permission-mode", "auto"]
    do_cmd = ["claude", "-p", DO_PROMPT.format(wt=wt), "--model", "sonnet", "--permission-mode", "auto"]
    script = (f"set -e; mkdir -p {shlex.quote(BURN_ROOT)}; "
              f"if git -C {shlex.quote(base)} rev-parse --git-dir >/dev/null 2>&1; then "
              f"git -C {shlex.quote(base)} worktree add -B burn/t{t['id']} {shlex.quote(wt)} >/dev/null 2>&1 || true; "
              f"else mkdir -p {shlex.quote(wt)}; fi; cd {shlex.quote(wt)}; "
              f"{shlex.join(plan_cmd)} > plan.log 2>&1; {shlex.join(do_cmd)} > do.log 2>&1")
    print(("START " if live else "WOULD START ") + f"task {t['id']}: {t['text'][:80]!r} in {wt}", flush=True)
    if not live:
        return None
    _api("POST", "/burn/tasks", {"id": t["id"], "state": "running", "host": os.uname().nodename,
                                 "started": time.time()})
    return subprocess.Popen(["bash", "-c", script], start_new_session=True)


def run(live: bool, every: int = 120) -> None:
    procs: dict[int, subprocess.Popen] = {}
    print(f"lb-burn runner ({'LIVE' if live else 'dry run: launches nothing'}) -> {LEDGER}", flush=True)
    while True:
        try:
            p = _api("GET", "/burn/plan")
            for tid, pr in list(procs.items()):
                if pr.poll() is not None:
                    _api("POST", "/burn/tasks", {"id": tid, "state": "done" if pr.returncode == 0 else "failed",
                                                 "finished": time.time()})
                    del procs[tid]
            print(time.strftime("%H:%M ") + p.get("why", ""), flush=True)
            room = int(p.get("agents") or 0) - len(procs)
            if room > 0:
                for t in _api("GET", "/burn/tasks?state=queued")[:room]:
                    pr = start_task(t, live)
                    if pr:
                        procs[t["id"]] = pr
        except Exception as e:
            print(f"burn runner: {e}", flush=True)
        time.sleep(every)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lb-burn")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="queue a task")
    a.add_argument("text")
    a.add_argument("--dir", default="", help="project folder (a git repo gets its own worktree)")
    a.add_argument("--priority", type=int, default=0)
    sub.add_parser("list")
    sub.add_parser("plan")
    r = sub.add_parser("run", help="the runner on the agent host")
    r.add_argument("--live", action="store_true", help="really launch agents (default: dry run)")
    r.add_argument("--every", type=int, default=120)
    args = ap.parse_args(argv)
    if args.cmd == "add":
        print(_api("POST", "/burn/tasks", {"text": args.text, "dir": args.dir, "priority": args.priority,
                                           "source": "cli"}))
    elif args.cmd == "list":
        for t in _api("GET", "/burn/tasks"):
            print(f"{t['id']:>4} {t['state']:<8} p{t['priority']} {t['dir'] or '-':<30} {t['text'][:70]}")
    elif args.cmd == "plan":
        print(json.dumps(_api("GET", "/burn/plan"), indent=1))
    else:
        run(args.live, args.every)
    return 0


if __name__ == "__main__":
    sys.exit(main())
