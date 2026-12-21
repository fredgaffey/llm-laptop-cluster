"""Claude usage database: one row of METADATA per Claude Code message (no text).

Tables (in the ledger's SQLite on wombat):

  messages(machine, msg_id, ts, model, project, session, sidechain, speed,
           input, cw5, cw1h, cache_read, output)          -- raw counts, never priced
  prices(model, effective_from, input, cw5, cw1h, cache_read, output,
         long_threshold, long_factor, fast_factor, source) -- USD per MTok, dated rows
  message_cost (view): every message with usd_then (the price in effect at its
         time) and usd_now (the latest price). Prices are never baked into rows:
         add a prices row with a new effective_from when a price changes.

Each machine re-sends its last 26 h of metadata every 10 minutes (INSERT OR
REPLACE by msg_id), so a lost report heals itself.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time

from lb.prices import FAMILY, HAIKU_55_LONG, PRICES

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages(
  msg_id TEXT PRIMARY KEY, machine TEXT, ts REAL, model TEXT, price_key TEXT,
  project TEXT, session TEXT, sidechain INT, speed TEXT,
  input INT, cw5 INT, cw1h INT, cache_read INT, output INT);
CREATE INDEX IF NOT EXISTS messages_ts ON messages(ts);
CREATE INDEX IF NOT EXISTS messages_key ON messages(price_key, ts);
CREATE TABLE IF NOT EXISTS prices(
  model TEXT, effective_from REAL, input REAL, cw5 REAL, cw1h REAL, cache_read REAL, output REAL,
  long_threshold INT, long_factor REAL, fast_factor REAL, source TEXT,
  PRIMARY KEY(model, effective_from));
DROP VIEW IF EXISTS message_cost;
CREATE VIEW message_cost AS
SELECT m.*,
  (m.input * t.input + m.cw5 * t.cw5 + m.cw1h * t.cw1h + m.cache_read * t.cache_read + m.output * t.output) / 1e6
    * CASE WHEN t.long_threshold IS NOT NULL AND m.input + m.cw5 + m.cw1h + m.cache_read > t.long_threshold
           THEN t.long_factor ELSE 1 END
    * CASE WHEN m.speed = 'fast' THEN COALESCE(t.fast_factor, 1) ELSE 1 END AS usd_then,
  (m.input * n.input + m.cw5 * n.cw5 + m.cw1h * n.cw1h + m.cache_read * n.cache_read + m.output * n.output) / 1e6
    * CASE WHEN n.long_threshold IS NOT NULL AND m.input + m.cw5 + m.cw1h + m.cache_read > n.long_threshold
           THEN n.long_factor ELSE 1 END
    * CASE WHEN m.speed = 'fast' THEN COALESCE(n.fast_factor, 1) ELSE 1 END AS usd_now
FROM messages m
LEFT JOIN prices t ON t.model = m.price_key AND t.effective_from =
  (SELECT MAX(effective_from) FROM prices WHERE model = m.price_key AND effective_from <= m.ts)
LEFT JOIN prices n ON n.model = m.price_key AND n.effective_from =
  (SELECT MAX(effective_from) FROM prices WHERE model = m.price_key);
"""

SEED_SOURCE = "platform.claude.com/docs/en/about-claude/pricing, read 2026-12-21"


def init(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)
    if not db.execute("SELECT 1 FROM prices LIMIT 1").fetchone():
        for model, p in PRICES.items():
            long_t, long_f = (100_000, HAIKU_55_LONG[0] / p[0]) if model == "claude-haiku-5-5" else (None, None)
            db.execute("INSERT INTO prices VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (model, 0, *p, long_t, long_f, 2.0, SEED_SOURCE))
    db.commit()


def price_key(model: str, keys: list[str]) -> str:
    """The prices.model a message's model id is priced as: the longest matching
    prefix (claude-opus-5-5-2026... -> claude-opus-5-5), else its family's model."""
    m = (model or "").lower()
    for k in sorted(keys, key=len, reverse=True):
        if m.startswith(k):
            return k
    for fam, k in FAMILY.items():
        if fam in m:
            return k
    return m


def insert(db: sqlite3.Connection, machine: str, rows: list[dict]) -> int:
    keys = [r[0] for r in db.execute("SELECT DISTINCT model FROM prices")]
    n = 0
    for r in rows:
        db.execute("INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (str(r["id"])[:120], machine[:40], float(r["ts"]), str(r["model"])[:80],
                    price_key(r["model"], keys), str(r.get("project") or "")[:200],
                    str(r.get("session") or "")[:80], int(bool(r.get("sidechain"))), r.get("speed"),
                    int(r.get("input") or 0), int(r.get("cw5") or 0), int(r.get("cw1h") or 0),
                    int(r.get("cache_read") or 0), int(r.get("output") or 0)))
        n += 1
    db.commit()
    return n


GROUPS = {
    "hour": "CAST(ts / 3600 AS INT) * 3600",
    "day": "date(ts, 'unixepoch', 'localtime')",
    "week": "strftime('%Y-W%W', ts, 'unixepoch', 'localtime')",
    "month": "strftime('%Y-%m', ts, 'unixepoch', 'localtime')",
    "family": "CASE WHEN model LIKE '%opus%' THEN 'Opus' WHEN model LIKE '%sonnet%' THEN 'Sonnet' "
              "WHEN model LIKE '%haiku%' THEN 'Haiku' WHEN model LIKE '%fable%' THEN 'Fable' ELSE 'Other' END",
    "model": "model", "machine": "machine", "project": "project", "session": "session",
    "sidechain": "CASE sidechain WHEN 1 THEN 'subagent' ELSE 'main' END",
}


def breakdown(db: sqlite3.Connection, by: list[str], since: float, until: float, limit: int = 500) -> dict:
    names = [b for b in by if b in GROUPS]
    sel = "".join(f"{GROUPS[n]} AS {n}, " for n in names)
    tail = (f" GROUP BY {', '.join(names)} ORDER BY "
            + ("usd_then DESC" if names[0] in ('model', 'family', 'machine', 'project', 'session', 'sidechain') else names[0])
            ) if names else ""          # no groups: one total row
    q = (f"SELECT {sel}COUNT(*) AS messages, TOTAL(input) AS input, TOTAL(cw5 + cw1h) AS cache_write, "
         f"TOTAL(cache_read) AS cache_read, TOTAL(output) AS output, "
         f"ROUND(TOTAL(usd_then), 2) AS usd_then, ROUND(TOTAL(usd_now), 2) AS usd_now "
         f"FROM message_cost WHERE ts >= ? AND ts < ?{tail} LIMIT ?")
    cur = db.execute(q, (since, until, limit))
    return {"columns": [d[0] for d in cur.description], "rows": [list(r) for r in cur.fetchall()]}


def readonly_query(path: str, sql: str, limit: int = 5000, timeout_s: float = 10.0) -> dict:
    """Run one SELECT on a read-only connection (for ad-hoc analysis)."""
    s = sql.strip().rstrip(";")
    if ";" in s or not s.lower().lstrip("( \n").startswith(("select", "with")):
        raise ValueError("one SELECT (or WITH ... SELECT) statement only")
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    deadline = time.time() + timeout_s
    con.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 10000)
    try:
        cur = con.execute(s)
        rows = cur.fetchmany(limit)
        return {"columns": [d[0] for d in cur.description or []], "rows": [list(r) for r in rows],
                "truncated": len(rows) == limit}
    finally:
        con.close()


# ------------------------------------------------------------------ reporter side
def scan_messages(since: float) -> list[dict]:
    """Metadata of every Claude Code message on this machine since `since`:
    model, time, project folder, session, token counts. Never any text."""
    from lb.tokens import _parse_ts, projects_dir
    import glob
    out: dict[str, dict] = {}
    base = projects_dir()
    for f in glob.glob(os.path.join(base, "**", "*.jsonl"), recursive=True):
        try:
            if os.path.getmtime(f) < since:
                continue
            fh = open(f, errors="ignore")
        except OSError:
            continue
        rel = os.path.relpath(f, base).split(os.sep)
        project = rel[0] if rel else ""
        with fh:
            for line in fh:
                if '"usage"' not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                msg = r.get("message") or {}
                u = msg.get("usage") if isinstance(msg, dict) else None
                model = msg.get("model") if isinstance(msg, dict) else None
                if not u or not model or model == "<synthetic>":
                    continue
                ts = _parse_ts(r.get("timestamp", ""))
                if ts is None or ts < since:
                    continue
                mid = msg.get("id") or r.get("requestId") or r.get("uuid")
                if not mid:
                    continue
                cw = u.get("cache_creation_input_tokens") or 0
                cw1 = (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
                out[mid] = {"id": mid, "ts": ts, "model": str(model).lower(), "project": project,
                            "session": r.get("sessionId") or "", "sidechain": bool(r.get("isSidechain")),
                            "speed": u.get("speed"), "input": u.get("input_tokens") or 0,
                            "cw5": max(cw - cw1, 0), "cw1h": cw1,
                            "cache_read": u.get("cache_read_input_tokens") or 0,
                            "output": u.get("output_tokens") or 0}
    return list(out.values())
