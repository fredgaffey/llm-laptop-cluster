"""lb/heathub.py - the hub's half of the heat limits (the laptops' half is lb/heat.py):
the mode (normal, or sprint until a set time), each laptop's target, holding back new
jobs from a laptop its own speed cap can't cool, how much the cap slows jobs (so learned
run times stay honest), and battery health day by day.

    GET  /heat               mode, targets, caps, battery history (open, read-only)
    POST /heat               {"mode": "normal"} | {"mode": "sprint", "seconds": N, "by":, "reason":}
                             (signed in: Fred on the dashboard, or an agent with its token)
    POST /heat/<node>        a laptop's report; the answer is its settings

Targets, from a week of temp_c (21-28 Dec 2026) and what Fred already chose:
  - dingo, koala, wombat: median 81-85 C when busy, peaks 93-96, and over 75 C for 73-80%
    of their busy time; idle 45-54. 75 takes off the hot part and leaves room to work.
  - numbat: the same 75; it seldom gets there (busy median 59, peak 81).
  - possum: 65. With turbo off (Fred, 28 Dec, "near 60 C") it levels out at 60-62, peak 66,
    so this only guards against a blocked vent.
  - emu: 70. Turbo off since 22 Dec, peak since then 62; its battery is the most worn (60%).
  - deb: 85, for placement only: nothing caps Fred's own machine.
CPU temperature is a STAND-IN: none of the Linux laptops has a battery sensor, so how much
battery wear a given target saves is a guess. The Mac's battery reports its own.
"""
from __future__ import annotations

import dataclasses
import json
import math
import os
import time

NORMAL_C = {"possum": 65, "emu": 70, "deb": 85}
DEFAULT_C = 75
SPRINT_C = 90                   # lb/heat.py's 95 C ceiling holds in every mode
SPRINT_DEFAULT_S = SPRINT_MAX_S = 2 * 86400        # each grant; renewing is allowed (Fred, 28 Dec)
FLOOR = {"possum": 60, "emu": 60}       # no turbo there: 60% of an already low top speed
DEFAULT_FLOOR = 45
# Clock with every core busy, as a share of the top clock (dingo measured 2.9 of 5.0 GHz,
# 28 Dec 2026; no turbo = 1). A cap above that costs a full laptop nothing.
SUSTAINED = {"possum": 1.0, "emu": 1.0}
DEFAULT_SUSTAINED = 0.6
MIN_SPEED = 0.4
FRESH_S = 90
KEEP_SAMPLES_S = 90 * 86400
HOT_FOR_S, COOL_FOR_S = 180, 120        # hold back one more quarter / give one back after this long
HOLD_S = 600                            # the planner assumes a held-back quarter is back in this long
STUCK_S = 900                           # hot with nothing of ours on it: holding back isn't helping

SCHEMA = """
CREATE TABLE IF NOT EXISTS heat_samples(ts REAL, node TEXT, cap_pct INT, speed REAL);
CREATE INDEX IF NOT EXISTS heat_samples_node ON heat_samples(node, ts);
CREATE TABLE IF NOT EXISTS heat_log(ts REAL, mode TEXT, until REAL, by TEXT, reason TEXT, login TEXT);
CREATE TABLE IF NOT EXISTS battery_health(
  node TEXT, day TEXT, ts REAL, full REAL, design REAL, cycles INT, charge_pct INT,
  charge_limit TEXT, battery_temp_c REAL, PRIMARY KEY(node, day));
"""


# ------------------------------------------------------------------ mode
def _path(sched) -> str:
    return os.path.join(sched.state_dir, "heat.json")


def mode(sched, now: float | None = None) -> dict:
    now = now or time.time()
    try:
        with open(_path(sched)) as f:
            d = json.load(f)
        until = float(d["until"])
        if d.get("mode") == "sprint" and now < until <= now + SPRINT_MAX_S + 60:
            return {"mode": "sprint", "until": until, "left_s": round(until - now),
                    "by": d.get("by"), "reason": d.get("reason"), "since": d.get("since")}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"mode": "normal", "until": None, "left_s": None, "by": None, "reason": None, "since": None}


def set_mode(sched, new: str, login: str, seconds: float | None = None, by: str = "", reason: str = "") -> dict:
    """Start or renew a sprint (at most SPRINT_MAX_S from now), or go back to normal. `login`
    is who the hub knows is asking; `by` is the name they gave."""
    if new not in ("normal", "sprint"):
        raise ValueError("heat mode is normal or sprint")
    secs = SPRINT_DEFAULT_S if seconds is None else float(seconds)
    if new == "sprint" and not 600 <= secs <= SPRINT_MAX_S:
        raise ValueError(f"a sprint lasts 10 minutes .. {SPRINT_MAX_S // 86400} days (renew it later if needed)")
    now, by, reason = time.time(), (by or login)[:64], reason[:200]
    until = now + secs if new == "sprint" else 0
    old = mode(sched, now)
    since = old["since"] if old["mode"] == new == "sprint" else now
    tmp = _path(sched) + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"mode": new, "until": until, "by": by, "reason": reason, "since": since}, f)
    os.replace(tmp, _path(sched))
    sched.db().execute("INSERT INTO heat_log VALUES (?,?,?,?,?,?)", (now, new, until or None, by, reason, login))
    return mode(sched)


def target(sched, node: str, now: float | None = None) -> int:
    return SPRINT_C if mode(sched, now)["mode"] == "sprint" else NORMAL_C.get(node, DEFAULT_C)


# ------------------------------------------------------------------ reports
def _num(v, lo: float, hi: float) -> float | None:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and lo <= v <= hi else None


def put(sched, node: str, body: dict) -> dict:
    """A laptop's report. Unauthenticated like /hw: known laptops only, numbers in range only."""
    if node not in sched.known_nodes():
        raise LookupError("unknown laptop")
    now = time.time()
    sched.heat[node] = {"cap_pct": int(_num(body.get("cap_pct"), 1, 100) or 100),
                        "smooth_c": _num(body.get("smooth_c"), 0, 130),
                        "at_floor": body.get("at_floor") is True, "at": now}
    if isinstance(body.get("battery"), dict):
        put_battery(sched, node, body["battery"], now)
    m = mode(sched, now)
    return {"mode": m["mode"], "target": NORMAL_C.get(node, DEFAULT_C), "sprint_target": SPRINT_C,
            "sprint_left_s": m["left_s"] or 0, "floor": FLOOR.get(node, DEFAULT_FLOOR)}


def put_battery(sched, node: str, b: dict, now: float) -> None:
    sched.db().execute("INSERT OR REPLACE INTO battery_health VALUES (?,?,?,?,?,?,?,?,?)", (
        node, time.strftime("%Y-%m-%d", time.localtime(now)), now, _num(b.get("full"), 1, 1e9),
        _num(b.get("design"), 1, 1e9), _num(b.get("cycles"), 0, 1e5), _num(b.get("charge_pct"), 0, 100),
        str(b.get("limit") or "unknown")[:60], _num(b.get("battery_temp_c"), -20, 100)))


# ------------------------------------------------------------------ speed under a cap
def speed(cap_pct: float, busy: float, sustained: float) -> float:
    """Estimated speed under a cap, 1.0 = uncapped. The busier a laptop, the lower it
    clocks by itself, so the less a cap takes away."""
    natural = 1 - (1 - sustained) * max(0.0, min(1.0, busy))
    return max(MIN_SPEED, min(1.0, cap_pct / 100 / natural))


def speed_now(sched, node: str, cores: float, now: float) -> float:
    h = sched.heat.get(node)
    if not h or now - h["at"] > FRESH_S or h["cap_pct"] >= 100:
        return 1.0
    busy = float((sched.hw.get(node) or {}).get("load1") or 0) / cores if cores else 1.0
    return round(speed(h["cap_pct"], busy, SUSTAINED.get(node, DEFAULT_SUSTAINED)), 3)


def sample(sched, nodes: list[dict], now: float) -> None:
    """Once a minute, next to load_samples: the cap and the speed it leaves."""
    rows = [(now, n["name"], sched.heat[n["name"]]["cap_pct"], speed_now(sched, n["name"], n.get("cores") or 0, now))
            for n in nodes if now - (sched.heat.get(n["name"]) or {}).get("at", 0) <= FRESH_S]
    sched.db().executemany("INSERT INTO heat_samples VALUES (?,?,?,?)", rows)
    if int(now) % 3600 < 60:
        sched.db().execute("DELETE FROM heat_samples WHERE ts < ?", (now - KEEP_SAMPLES_S,))


def mean_speed(sched, node: str, start: float, end: float) -> float:
    """Average speed on node over a run; 1.0 when nothing was recorded (no cap)."""
    v = sched.db().execute("SELECT AVG(speed) FROM heat_samples WHERE node=? AND ts BETWEEN ? AND ?",
                           (node, start - 30, end + 30)).fetchone()[0]
    return max(MIN_SPEED, min(1.0, v)) if v else 1.0


# ------------------------------------------------------------------ fewer new jobs on a hot laptop
def gate(sched, node: str, temp: float | None, now: float) -> int:
    """How many quarters of this laptop's cores take no new jobs now (0-3). The speed cap
    goes first: only once that is at its floor (or the laptop has none) does this act."""
    g = sched.heat_gate.setdefault(node, {"level": 0, "t": None, "at": now, "since": now, "zero": now})
    if temp is None:                            # no report: don't hold back on old news
        g.update(level=0, t=None, at=now, since=now)
        return 0
    g["t"] = temp if g["t"] is None else g["t"] + (temp - g["t"]) * min(1.0, (now - g["at"]) / 60)
    g["at"] = now
    if g["level"] == 0:
        g["zero"] = now
    tgt = target(sched, node, now)
    h = sched.heat.get(node)
    capped_out = not h or now - h["at"] > FRESH_S or h["at_floor"]
    want = 1 if g["t"] > tgt + 3 and capped_out else -1 if g["t"] < tgt - 3 else 0
    if want != g.get("want"):
        g.update(want=want, since=now)
    if want and now - g["since"] >= (HOT_FOR_S if want > 0 else COOL_FOR_S):
        g.update(level=max(0, min(3, g["level"] + want)), since=now)
    return g["level"]


def hold_back(sched, nodes: list, now: float) -> list:
    """The planner's view of the laptops, with a hot one's free cores cut. Running jobs
    keep everything they have."""
    out = []
    for n in nodes:
        level = gate(sched, n.name, temp_of(sched, n.name, now), now)
        used = n.cpu_total - n.cpu_free
        stuck = used <= 0 and now - sched.heat_gate[n.name]["zero"] > STUCK_S
        if level and not stuck:
            room = max(0, int(n.cpu_total * (1 - level / 4)) - used)
            held = n.cpu_free - room
            if held > 0:
                n = dataclasses.replace(n, cpu_free=room, running=[*n.running, (now + HOLD_S, held, 0)])
        out.append(n)
    return out


def temp_of(sched, node: str, now: float) -> float | None:
    hw = sched.hw.get(node)
    if hw:
        return hw.get("temp_c") if now - (hw.get("at") or 0) < 180 else None
    r = sched.db().execute("SELECT report, at FROM daily WHERE node=?", (node,)).fetchone()
    try:
        return _num(json.loads(r["report"] or "{}").get("temp_c"), 5, 125) if r and now - r["at"] < 180 else None
    except (ValueError, AttributeError):
        return None


# ------------------------------------------------------------------ views
def judge(r: dict) -> dict:
    """Health %, and which readings not to believe."""
    out, doubts = dict(r), []
    full, design, cycles = r["full"], r["design"], r["cycles"]
    h = round(100 * full / design, 1) if full and design else None
    out["health_ok"] = True
    if h is None:
        doubts.append("no capacity reading")
        out["health_ok"] = False
    elif h > 110:
        doubts.append(f"{h}% can't be right")
        out["health_ok"] = False
    elif not cycles and full == design:
        doubts.append("exactly 100% and 0 cycles: looks made up")
        out["health_ok"] = False
    elif not cycles:
        doubts.append("cycles not counted")
    out.update(health_pct=h, cycles_ok=bool(cycles), doubts=doubts)
    return out


def battery_view(sched, days: int = 400) -> list[dict]:
    """Per laptop: the latest reading, the change since the first, and one point a day."""
    by: dict[str, list] = {}
    for r in sched.db().execute("SELECT * FROM battery_health WHERE ts > ? ORDER BY node, day",
                                (time.time() - days * 86400,)):
        by.setdefault(r["node"], []).append(judge(dict(r)))
    return [{**rows[-1], "since": rows[0]["day"],
             "change_pct": round(rows[-1]["health_pct"] - rows[0]["health_pct"], 1)
             if len(rows) > 1 and rows[-1]["health_ok"] and rows[0]["health_ok"] else None,
             "history": [[x["day"], x["health_pct"], x["cycles"], x["charge_pct"]] for x in rows]}
            for rows in by.values()]


def node_view(sched, node: str, cores: float, now: float) -> dict:
    h = sched.heat.get(node)
    fresh = bool(h and now - h["at"] <= FRESH_S)
    return {"target_c": target(sched, node, now), "cap_pct": h["cap_pct"] if fresh else None,
            "speed_pct": round(100 * speed_now(sched, node, cores, now)) if fresh else None,
            "held_back_pct": 25 * (sched.heat_gate.get(node) or {}).get("level", 0)}


def view(sched) -> dict:
    now = time.time()
    with sched.lock:
        cores = {n.name: n.cores for n in sched.all_nodes}
    return {**mode(sched, now), "sprint_target_c": SPRINT_C, "ceiling_c": 95,
            "laptops": {n: {**node_view(sched, n, cores.get(n, 0), now), "temp_c": temp_of(sched, n, now)}
                        for n in sorted(set(sched.heat) | set(sched.heat_gate) | set(cores))},
            "battery": battery_view(sched),
            "log": [dict(r) for r in sched.db().execute("SELECT * FROM heat_log ORDER BY ts DESC LIMIT 10")]}


def print_view(d: dict) -> None:
    left = d.get("left_s")
    print(f"heat mode: {d['mode']}" + (f" until {time.strftime('%a %H:%M', time.localtime(d['until']))} "
                                       f"({left / 3600:.1f} h left), then normal; set by {d.get('by') or '?'}"
                                       + (f": {d['reason']}" if d.get("reason") else "") if left else "")
          + f"  (hard ceiling {d['ceiling_c']} C in both)")
    show = lambda v, unit="": "-" if v is None else f"{v:g}{unit}"
    print(f"\n{'LAPTOP':<18} {'NOW':>6} {'TARGET':>7} {'CPU CAP':>8} {'SPEED~':>7} {'HELD BACK':>10}")
    for n, x in d["laptops"].items():
        print(f"{n:<18} {show(x['temp_c'], ' C'):>6} {show(x['target_c'], ' C'):>7} {show(x['cap_pct'], '%'):>8} "
              f"{show(x['speed_pct'], '%'):>7} {show(x['held_back_pct'], '%'):>10}")
    print(f"\n{'BATTERY':<18} {'HEALTH':>7} {'CHANGE':>7} {'CYCLES':>7} {'CHARGE':>7}  LIMIT / DOUBTS")
    for b in d["battery"]:
        print(f"{b['node']:<18} {show(b['health_pct'], '%') + ('' if b['health_ok'] else '?'):>7} "
              f"{show(b['change_pct']):>7} {show(b['cycles']) if b['cycles_ok'] else '?':>7} "
              f"{show(b['charge_pct'], '%'):>7}  limit {b['charge_limit']}"
              + (f"; {'; '.join(b['doubts'])}" if b["doubts"] else ""))
    if not d["battery"]:
        print("(no readings yet)")
