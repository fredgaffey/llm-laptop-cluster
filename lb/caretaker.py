"""lb-caretaker: a small Claude on wombat that looks after the cluster while the Mac
and deb are away. Run by a systemd timer every 10 minutes (setup/caretaker.yml), as
user lb-ops, whose long-lived Claude token (/etc/lb/claude.token) no job can read.

Costs nothing while the cluster is healthy: this script only calls Claude when
lb-sched has an alert it hasn't looked at in the last hour, or for one short check-up
a day. It leaves room for Fred: no run while his 5-hour use is over 70% or the week
over 90%. Claude may only read the cluster's state and use lb.sched (cancel, maint,
forgive...) and restart the cluster's own services on wombat; anything bigger it
reports on the agent board.

    python3 -m lb.caretaker            # one check (what the timer runs)
    python3 -m lb.caretaker --force    # call Claude now, alerts or not
"""
from __future__ import annotations

import argparse
import fcntl
import shlex
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

from lb import proposals as PR

SCHED = os.environ.get("LB_SCHED", "http://100.79.119.47:7490")
LEDGER = os.environ.get("LB_LEDGER", "http://100.79.119.47:7480")
STATE = os.path.expanduser("~/caretaker.json")
RECHECK_S = 3600          # the same alert again after an hour at most
DAILY_S = 24 * 3600
FIVE_MAX, WEEK_MAX = 70.0, 90.0
SID = "caretaker-wombat"

PROMPT = """You are the caretaker of Fred's laptop compute cluster (lb-sched on wombat, 6 Ubuntu
laptops: wombat possum dingo koala emu numbat). Fred and his main machines may be away;
you run unattended. Reason: {why}

Current alerts (JSON): {alerts}

Look at the cluster, read-only (python3 -m lb.sched status / show / logs / kinds;
curl -s {sched}/cluster, {sched}/alerts, {sched}/u; journalctl -u <service> -n 50 --no-pager;
systemctl status <service>). Find what is wrong and why. Do NOT change anything yourself:
no cancel, no maint, no restarts, no POST/PATCH/DELETE. Fred approves every fix.

For each fix you recommend, write one line exactly like this, from this list only:
PROPOSE: python3 -m lb.sched cancel <job id>
PROPOSE: python3 -m lb.sched forgive <laptop>
PROPOSE: python3 -m lb.sched maint add <laptop> ...
PROPOSE: sudo systemctl restart lb-sched        (or nomad, or lb-ledger)
Anything else (code, config, reboots, a laptop needing hands): describe it in words for Fred.
Be brief: 2-4 lines on what you found and why, then the PROPOSE: lines (if any)."""


def get(url: str, token: str | None = None, body: dict | None = None) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 method="POST" if body is not None else "GET",
                                 headers={"Content-Type": "application/json"})
    if token:
        req.add_header("X-Nomad-Token", token)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def nomad_token() -> str:
    return open(os.path.expanduser("~/.config/lb/nomad.token")).read().strip()


def load_state() -> dict:
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    # Whole or not at all: a half-written file would forget which fixes already ran.
    with open(STATE + ".tmp", "w") as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(STATE + ".tmp", STATE)


def alert_key(a: dict) -> str:
    return a.get("key") or f"{a.get('node', '?')}:{a.get('kind', '?')}"      # as lb-sched's alert_tick names them


def decide(alerts: list[dict], state: dict, usage: dict, now: float, force: bool) -> str | None:
    """Why to call Claude now, or None. Pure: tested."""
    five, week = usage.get("five"), usage.get("week")
    if not force and ((five or 0) > FIVE_MAX or (week or 0) > WEEK_MAX):
        return None
    if force:
        return "Fred asked for a check now."
    seen = state.get("seen", {})
    # A proposal waiting for Fred is an alert too, but it is ours: nothing to look into.
    new = [a for a in alerts if a.get("node") != "caretaker" and now - seen.get(alert_key(a), 0) > RECHECK_S]
    if new:
        return "new or unhandled alerts: " + "; ".join(a.get("text", a.get("key", "?")) for a in new)
    if now - state.get("daily", 0) > DAILY_S:
        return "the daily check-up (nothing is alerting; look for quiet problems: stuck queues, idle laptops, failures)"
    return None


FRESH_S = 600     # a reading younger than this came from the Mac or deb: nothing to do


def fallback_probe(now: float) -> str:
    """Keep usage known while the Mac and deb are away: if no reading has reached the
    ledger for FRESH_S, take one here (one tiny Haiku reply) and send it."""
    try:
        a = (get(LEDGER + "/usage").get("accounts") or {}).get("default") or {}
        if a.get("age_s") is not None and a["age_s"] < FRESH_S:
            return "fresh"
        from lb import ledger
        env = dict(os.environ, CLAUDE_CODE_OAUTH_TOKEN=open("/etc/lb/claude.token").read().strip())
        ev = ledger.probe_event(env, claude=os.path.expanduser("~/.local/bin/claude"))
        if not ev:
            return "probe gave no reading"
        ledger.send_reading(LEDGER, open(os.path.expanduser("~/.config/lb/ledger.token")).read().strip(), "default", ev)
        return "probed"
    except Exception as e:
        return f"probe failed: {e}"


def usage_now() -> dict:
    try:
        a = (get(LEDGER + "/usage").get("accounts") or {}).get("default") or {}
        return {"five": (a.get("five_hour") or {}).get("pct"), "week": (a.get("seven_day") or {}).get("pct")}
    except Exception:
        return {"five": None, "week": None}


def report_done(pid: int, token: str, result: str, tries: int = 30, wait_s: float = 2.0) -> bool:
    """Record a fix's result. The fix may have restarted lb-sched itself, so keep trying while it starts."""
    for i in range(tries):
        try:
            get(SCHED + f"/proposals/{pid}/done", token, {"result": result})
            return True
        except Exception as e:
            err = e
            if i < tries - 1:
                time.sleep(wait_s)
    print(f"could not record proposal {pid} as done: {err}", flush=True)
    return False


def run_approved() -> None:
    """Fixes Fred approved on the dashboard: run each once (safe list only) and record the result.
    What ran is kept in STATE first, so a lost report is sent again, never the fix run again."""
    try:
        token = nomad_token()
        todo = [p for p in get(SCHED + "/proposals", token) if p.get("state") == "approved"]
    except Exception:
        return
    state = load_state()
    ran = state.setdefault("ran", {})
    for p in todo:
        key = f"{p['id']}:{p.get('decided_at')}"
        if key in ran:
            report_done(p["id"], token, ran[key])
            continue
        ran[key] = "started, but the caretaker stopped before it had a result"
        save_state(state)
        res = []
        for c in p.get("cmds") or []:
            if not PR.safe(c):
                res.append(f"$ {c}\nrefused: not on the safe list")
                continue
            try:
                r = subprocess.run(shlex.split(c), capture_output=True, text=True, timeout=300, cwd="/opt/lb",
                                   env=dict(os.environ, LB_SCHED=SCHED, LB_NO_SKILL_CHECK="1"))
            except (OSError, ValueError, subprocess.TimeoutExpired) as e:
                res.append(f"$ {c}\nfailed: {e}")
                continue
            res.append(f"$ {c}\nexit {r.returncode}\n{(r.stdout + r.stderr).strip()[-800:]}")
        ran[key] = "\n".join(res)
        save_state(state)
        report_done(p["id"], token, ran[key])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lb-caretaker")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)
    lock = open(STATE + ".lock", "w")       # held until this process ends
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another caretaker is running; nothing done", flush=True)
        return 0
    now = time.time()
    run_approved()
    print("usage:", fallback_probe(now), flush=True)
    state = load_state()
    alerts = get(SCHED + "/alerts").get("alerts") or []
    why = decide(alerts, state, usage_now(), now, args.force)
    if not why:
        return 0
    token = nomad_token()
    beat = {"sid": SID, "host": socket.gethostname(), "cwd": os.getcwd(), "project": "caretaker"}
    try:
        inbox = get(SCHED + "/agents/beat", token, {**beat, "state": "working", "prompt": why}).get("messages") or []
    except Exception:
        inbox = []
    prompt = PROMPT.format(why=why, alerts=json.dumps(alerts)[:6000], sched=SCHED)
    if inbox:
        prompt += "\n\nMessages for you from the agent board:\n" + "\n".join(
            f"- from {m.get('sender')}: {m.get('text')}" for m in inbox)
    # Read-only: Claude finds and proposes; approved fixes are run by run_approved(), not by Claude.
    allowed = [f"Bash(python3 -m lb.sched {c}:*)" for c in ("status", "show", "logs", "kinds", "alerts")] + \
              ["Bash(curl:*)", "Bash(journalctl:*)", "Bash(systemctl status:*)", "Read"]
    env = dict(os.environ, CLAUDE_CODE_OAUTH_TOKEN=open("/etc/lb/claude.token").read().strip(),
               LB_NO_AGENTHOOK="1", LB_SCHED=SCHED, LB_NO_SKILL_CHECK="1")
    cmd = [os.path.expanduser("~/.local/bin/claude"), "-p", prompt, "--model", "sonnet",
           "--max-turns", "25", "--allowedTools", *allowed]
    try:
        p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=1800, cwd="/opt/lb")
    except subprocess.TimeoutExpired:       # counts as looked at, else it starts again every 10 minutes
        p = subprocess.CompletedProcess(cmd, 1, "", "the check timed out after 30 minutes")
    out = (p.stdout or p.stderr or "").strip()
    print(out[-4000:])
    cmds = PR.parse(out)
    if cmds:
        try:
            get(SCHED + "/proposals", token, {"text": out.split("PROPOSE:")[0].strip()[-600:] or why, "cmds": cmds})
        except Exception as e:
            print("could not file the proposal:", e)
    state.setdefault("seen", {}).update({alert_key(a): now for a in alerts})
    if "daily" in why or not alerts:
        state["daily"] = now
    save_state(state)
    try:
        get(SCHED + "/agents/beat", token, {**beat, "state": "idle", "summary": out[-1500:],
                                            "chat": [{"role": "user", "text": why},
                                                     {"role": "assistant", "text": out[-4000:]}],
                                            "take": False})
    except Exception:
        pass
    return 0 if p.returncode == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
