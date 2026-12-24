"""Fixes the caretaker proposes and Fred approves (find faults, don't fix them alone).

The caretaker's Claude only looks; it ends with PROPOSE: lines. caretaker.py stores them
here (POST /proposals, token). Each pending one is an alert, so Fred's phone pings
"Action proposed". He approves or rejects on the dashboard (POST /proposals/<id>/approve,
dashboard login only: agents hold tokens, so no agent can approve its own fix). The next
caretaker tick runs approved commands itself, only those matching SAFE, and records the
result.
"""
from __future__ import annotations

import json
import re
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
  id INTEGER PRIMARY KEY, at REAL, text TEXT, cmds TEXT, state TEXT DEFAULT 'pending',
  decided_by TEXT, decided_at REAL, result TEXT);
"""
EXPIRE_S = 2 * 86400          # an unanswered proposal goes stale after two days

SAFE = [re.compile(p) for p in (
    r"python3 -m lb\.sched cancel [A-Za-z0-9_.-]+",
    r"python3 -m lb\.sched forgive [a-z0-9-]+",
    r"python3 -m lb\.sched maint (add|done|cancel) [A-Za-z0-9 _.:'\"-]+",
    r"sudo systemctl restart (lb-sched|nomad|lb-ledger)",
)]


def safe(cmd: str) -> bool:
    return any(p.fullmatch(cmd.strip()) for p in SAFE)


def parse(out: str) -> list[str]:
    """PROPOSE: lines from the caretaker's answer, safe ones only."""
    cmds = []
    for line in out.splitlines():
        m = re.match(r"\s*[-*]?\s*PROPOSE:\s*`?(.+?)`?\s*$", line)
        if m and safe(m.group(1)) and m.group(1).strip() not in cmds:
            cmds.append(m.group(1).strip())
    return cmds


def _db(db):
    db.executescript(SCHEMA)
    return db


def add(db, text: str, cmds: list[str]) -> dict:
    cmds = [c for c in cmds if safe(c)]
    if not cmds:
        raise ValueError("no safe commands to propose")
    _db(db)
    same = db.execute("SELECT id FROM proposals WHERE state='pending' AND cmds=?", (json.dumps(cmds),)).fetchone()
    if same:                                  # already waiting for Fred: don't ping twice
        return {"id": same[0], "dup": True}
    cur = db.execute("INSERT INTO proposals(at, text, cmds) VALUES (?,?,?)", (time.time(), text[:2000], json.dumps(cmds)))
    db.commit()
    return {"id": cur.lastrowid}


def listing(db, limit: int = 30) -> list[dict]:
    _db(db)
    now = time.time()
    db.execute("UPDATE proposals SET state='expired' WHERE state='pending' AND at < ?", (now - EXPIRE_S,))
    db.commit()
    rows = db.execute("SELECT * FROM proposals ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r, cmds=json.loads(r["cmds"])) for r in rows]


def decide(db, pid: int, approve: bool, who: str) -> dict:
    _db(db)
    r = db.execute("SELECT state FROM proposals WHERE id=?", (pid,)).fetchone()
    if not r:
        raise LookupError("no such proposal")
    if r[0] != "pending":
        raise ValueError(f"proposal {pid} is {r[0]}, not pending")
    db.execute("UPDATE proposals SET state=?, decided_by=?, decided_at=? WHERE id=?",
               ("approved" if approve else "rejected", who, time.time(), pid))
    db.commit()
    return {"id": pid, "state": "approved" if approve else "rejected"}


def done(db, pid: int, result: str) -> dict:
    _db(db)
    db.execute("UPDATE proposals SET state='done', result=? WHERE id=? AND state='approved'", (result[:4000], pid))
    db.commit()
    return {"id": pid, "state": "done"}


def alerts(db) -> list[dict]:
    _db(db)
    out = []
    for r in db.execute("SELECT * FROM proposals WHERE state='pending' AND at > ?", (time.time() - EXPIRE_S,)):
        out.append({"node": "caretaker", "level": "warning", "kind": f"proposal{r['id']}", "since": r["at"],
                    "text": f"ACTION PROPOSED: {r['text'][:200]} Approve or reject on the dashboard."})
    return out
