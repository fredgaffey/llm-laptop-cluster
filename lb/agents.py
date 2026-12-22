"""Agent board: which Claude sessions are working, where, on what, and an inbox each.

Fed by a Claude Code hook on the Mac and deb (lb/agenthook.py), which costs no model
usage: it is a script, throttled to one beat a minute while an agent works, plus one
per prompt and one when a turn ends (then carrying the agent's own last reply, read
from its transcript, as the summary). Served by lb-sched:

    POST /agents/beat              the hook: upsert this session, collect its messages
    GET  /agents                   the board (recent sessions + their cluster jobs)
    GET  /agents/<sid>/chat        its last ~30 chat messages (sent by the hook at each turn's end)
    POST /agents/<sid>/message     {"text", "from"}: delivered at the agent's next step
"""
from __future__ import annotations

import json
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
  sid TEXT PRIMARY KEY, host TEXT, cwd TEXT, project TEXT, tmux TEXT,
  title TEXT, last_prompt TEXT, summary TEXT, state TEXT,
  started REAL, last_seen REAL, prompts INT DEFAULT 0, chat TEXT);
CREATE TABLE IF NOT EXISTS agent_msgs (
  id INTEGER PRIMARY KEY, sid TEXT, sender TEXT, text TEXT, created REAL, delivered REAL);
"""
SHOW_S = 24 * 3600         # sessions seen in the last day are listed
WORKING_S = 120            # a beat this recent while "working" = busy now
STATES = ("working", "idle", "ended")


def _setup(db) -> None:
    db.executescript(SCHEMA)


def beat(db, b: dict) -> dict:
    """One hook call. Returns the messages waiting for this session (marked delivered)."""
    _setup(db)
    sid = str(b.get("sid") or "")[:80]
    if not sid:
        raise ValueError("need sid")
    now = time.time()
    state = b.get("state") if b.get("state") in STATES else "working"
    cut = lambda k, n: (str(b[k])[:n] if b.get(k) else None)
    prompt = cut("prompt", 2000)
    db.execute("INSERT INTO agents (sid, host, cwd, project, tmux, title, started, last_seen, state) "
               "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(sid) DO NOTHING",
               (sid, cut("host", 64), cut("cwd", 300), cut("project", 80), cut("tmux", 40),
                (prompt or "")[:200] or None, now, now, state))
    db.execute("UPDATE agents SET last_seen=?, state=?, host=COALESCE(?, host), cwd=COALESCE(?, cwd), "
               "project=COALESCE(?, project), tmux=COALESCE(?, tmux), "
               "title=COALESCE(title, ?), last_prompt=COALESCE(?, last_prompt), "
               "summary=COALESCE(?, summary), chat=COALESCE(?, chat), prompts=prompts+? WHERE sid=?",
               (now, state, cut("host", 64), cut("cwd", 300), cut("project", 80), cut("tmux", 40),
                (prompt or "")[:200] or None, prompt, cut("summary", 1500), _chat(b.get("chat")),
                1 if prompt else 0, sid))
    take = state != "ended" and b.get("take", True)
    msgs = [] if not take else [dict(r) for r in db.execute(
        "SELECT id, sender, text, created FROM agent_msgs WHERE sid=? AND delivered IS NULL ORDER BY id", (sid,))]
    if msgs:
        db.execute(f"UPDATE agent_msgs SET delivered=? WHERE id IN ({','.join('?' * len(msgs))})",
                   (now, *[m["id"] for m in msgs]))
    db.commit()
    return {"ok": True, "messages": msgs}


def _chat(chat) -> str | None:
    """[{"role": "user"|"assistant", "text": str, "ts"?: str}], last 30, each cut to 4000 chars."""
    if not isinstance(chat, list):
        return None
    keep = [{"role": str(m.get("role"))[:10], "text": str(m.get("text") or "")[:4000], "ts": str(m.get("ts") or "")[:32]}
            for m in chat[-30:] if isinstance(m, dict) and m.get("text")]
    return json.dumps(keep)


def chat(db, sid: str) -> dict:
    _setup(db)
    r = db.execute("SELECT sid, project, host, tmux, title, summary, chat, last_seen FROM agents WHERE sid=?",
                   (sid,)).fetchone()
    if not r:
        raise LookupError("no such agent")
    out = dict(r)
    out["chat"] = json.loads(out["chat"] or "[]")
    out["messages"] = [dict(m) for m in db.execute(
        "SELECT sender, text, created, delivered FROM agent_msgs WHERE sid=? ORDER BY id DESC LIMIT 20", (sid,))]
    return out


def message(db, sid: str, text: str, sender: str) -> dict:
    _setup(db)
    if not db.execute("SELECT 1 FROM agents WHERE sid=?", (sid,)).fetchone():
        raise LookupError("no such agent")
    text = str(text or "").strip()
    if not text:
        raise ValueError("need text")
    cur = db.execute("INSERT INTO agent_msgs (sid, sender, text, created) VALUES (?,?,?,?)",
                     (sid, str(sender)[:64], text[:4000], time.time()))
    db.commit()
    return {"id": cur.lastrowid, "queued": True}


def board(db, now: float | None = None) -> list[dict]:
    """Recent sessions, busiest first, each with its cluster jobs (owner = project)."""
    _setup(db)
    now = now or time.time()
    out = []
    for r in db.execute("SELECT * FROM agents WHERE last_seen > ? ORDER BY last_seen DESC", (now - SHOW_S,)):
        a = dict(r)
        if a["state"] == "ended" and now - a["last_seen"] > 3600:
            continue
        a.pop("chat", None)                 # GET /agents/<sid>/chat has it
        if a["state"] == "working" and now - a["last_seen"] > 15 * 60:
            a["state"] = "stale"            # no beat for 15 min mid-turn: closed or stuck
        a["busy"] = a["state"] == "working" and now - a["last_seen"] < WORKING_S
        a["age_s"] = round(now - a["last_seen"])
        a["pending"] = db.execute("SELECT COUNT(*) FROM agent_msgs WHERE sid=? AND delivered IS NULL",
                                  (a["sid"],)).fetchone()[0]
        try:
            a["jobs"] = [dict(j) for j in db.execute(
                "SELECT id, state FROM jobs WHERE owner=? AND state IN ('queued','dispatched','running') "
                "ORDER BY submitted LIMIT 20", (a["project"],))]
        except Exception:               # no jobs table (tests)
            a["jobs"] = []
        out.append(a)
    rank = {"working": 0, "stale": 1, "idle": 2, "ended": 3}
    return sorted(out, key=lambda a: (not a["busy"], rank.get(a["state"], 9), -a["last_seen"]))
