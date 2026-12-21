"""Tokens this machine's Claude Code sessions spent, counted from the transcripts
Claude Code writes (~/.claude/projects/**/*.jsonl, main sessions and subagents).

Incremental: remembers how far it read each file (~/.cache/lb/tokens-state.json)
and returns only what is new since the last call, deduped by message id. The
ledger reporter sends this with each usage reading, so the hub can measure what
1% of the plan is really worth, counting every machine (Mac + deb), not one.

    python3 -m lb.tokens            # tokens since the last call (first call: since now)
    python3 -m lb.tokens --since 24h --dry-run   # look back without moving the bookmark
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import time

STATE = os.path.expanduser("~/.cache/lb/tokens-state.json")
FIELDS = ("input", "cacheWrite", "cacheRead", "output", "messages")


from lb.prices import message_usd


def family(model: str) -> str:
    m = (model or "").lower()
    for f in ("opus", "sonnet", "haiku", "fable"):
        if f in m:
            return f
    return "other"


def projects_dir() -> str:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return os.path.join(base, "projects")


def _parse_ts(s: str) -> float | None:
    try:
        import datetime as dt
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def scan(since: float | None = None, dry_run: bool = False) -> dict:
    """{"from": t0, "to": now, "by_model": {model id: {input, cacheWrite, cacheRead, output, messages, usd}}}."""
    try:
        st = json.load(open(STATE))
    except (OSError, ValueError):
        st = {}
    offsets: dict = st.get("offsets", {})
    seen: list = [] if since is not None else st.get("seen", [])   # a look-back counts afresh
    seen_set = set(seen)
    first = not offsets and since is None
    now = time.time()
    t0 = st.get("at", now)
    if since is not None:
        t0 = since
    out: dict[str, dict] = {}
    for path in glob.glob(os.path.join(projects_dir(), "**", "*.jsonl"), recursive=True):
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        start = 0 if since is not None else offsets.get(path, 0 if not first else size)
        if size < start:            # rewritten / truncated: read it again
            start = 0
        if size == start:
            offsets[path] = size
            continue
        try:
            with open(path, "rb") as f:
                f.seek(start)
                data = f.read()
        except OSError:
            continue
        end = data.rfind(b"\n") + 1     # only whole lines; the rest next time
        offsets[path] = start + end
        for line in data[:end].splitlines():
            if b'"usage"' not in line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            msg = r.get("message") or {}
            u = msg.get("usage") if isinstance(msg, dict) else None
            if not u or msg.get("model") == "<synthetic>":
                continue
            if since is not None:
                ts = _parse_ts(r.get("timestamp", ""))
                if ts is None or ts < since:
                    continue
            mid = msg.get("id") or r.get("requestId") or r.get("uuid")
            if mid in seen_set:
                continue
            seen_set.add(mid)
            seen.append(mid)
            model = (msg.get("model") or "other").lower()
            b = out.setdefault(model, {**dict.fromkeys(FIELDS, 0), "usd": 0.0})
            inp = u.get("input_tokens") or 0
            cw = u.get("cache_creation_input_tokens") or 0
            cc = u.get("cache_creation") or {}
            cw1h = cc.get("ephemeral_1h_input_tokens") or 0
            cr = u.get("cache_read_input_tokens") or 0
            o = u.get("output_tokens") or 0
            b["input"] += inp
            b["cacheWrite"] += cw
            b["cacheRead"] += cr
            b["output"] += o
            b["messages"] += 1
            # API-equivalent value, priced per message (model version, 1 h cache
            # writes, Haiku 5.5's long-prompt rate all depend on the message)
            b["usd"] = round(b["usd"] + message_usd(model, inp, max(cw - cw1h, 0), cw1h, cr, o), 6)
    if not dry_run:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        tmp = STATE + ".tmp"
        json.dump({"at": now, "offsets": offsets, "seen": seen[-20000:]}, open(tmp, "w"))
        os.replace(tmp, STATE)
    return {"from": t0, "to": now, "by_model": out, "first": first}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="lb-tokens")
    ap.add_argument("--since", help="look back this far (e.g. 24h, 7d) instead of since the last call")
    ap.add_argument("--dry-run", action="store_true", help="don't move the bookmark")
    a = ap.parse_args(argv)
    since = None
    if a.since:
        n, u = float(a.since[:-1]), a.since[-1]
        since = time.time() - n * {"m": 60, "h": 3600, "d": 86400}[u]
    print(json.dumps(scan(since, a.dry_run or since is not None), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


def usd_minutes(since: float) -> dict[int, float]:
    """API value per minute (epoch minute -> USD) of every message since `since`,
    priced per message by its exact model. Stateless: safe to re-send (the ledger
    stores it with INSERT OR REPLACE), so a lost report heals on the next run."""
    import datetime as _dt
    out: dict[int, float] = {}
    seen: set = set()
    for f in glob.glob(os.path.join(projects_dir(), "**", "*.jsonl"), recursive=True):
        try:
            if os.path.getmtime(f) < since:
                continue
            fh = open(f, errors="ignore")
        except OSError:
            continue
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
                if not u or msg.get("model") in (None, "<synthetic>"):
                    continue
                ts = _parse_ts(r.get("timestamp", ""))
                if ts is None or ts < since:
                    continue
                mid = msg.get("id") or r.get("requestId") or r.get("uuid")
                if mid in seen:
                    continue
                seen.add(mid)
                cw = u.get("cache_creation_input_tokens") or 0
                cw1 = (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
                k = int(ts // 60 * 60)
                out[k] = out.get(k, 0.0) + message_usd(str(msg["model"]).lower(), u.get("input_tokens") or 0,
                                                        max(cw - cw1, 0), cw1, u.get("cache_read_input_tokens") or 0,
                                                        u.get("output_tokens") or 0)
    return {k: round(v, 6) for k, v in out.items()}
