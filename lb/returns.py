"""Getting a leased laptop back to the pool by itself, on the hub (lb-sched).

When a lease is released or runs out, the hub sends one small job to the laptop
(through Nomad, so no SSH or passwords on the hub). The job, in this order:
  1. marks what the owner left: every entry of ~/work changed during the lease gets
     a `.lb-held` file (not if the owner said "clean"). lb.janitor never deletes held things;
  2. takes the lease's SSH key away and ends its logins;
  3. checks health (Tailscale, disk, runaway services) and lists the system's state.
The hub compares that with the state when the lease began. Extra packages, services and
folders do no harm to jobs: the laptop goes back with them on it. What could break jobs
or needs trust (kernel, sysctl, users, login keys, cron, apt sources, removed packages,
edited /etc) keeps it out, with one alert, until a person or agent runs
`lb.sched reclaim` or `lb.sched restore NODE`. It is looked at again every 10 minutes,
so a laptop fixed by hand, or back after a crash, returns too.

Also here: warnings for leases nobody uses, and which cached files a laptop really has.
"""
from __future__ import annotations

import re
import shlex
import threading
import time

RETRY_S = 600                 # look again this often while a laptop can't go back
TRIES = 3                     # failed looks (laptop on, but no answer) before a person is told
LOOKING = "checking it for the pool"
STUCK_S = 2 * 3600            # a restore run from the Mac or deb that has not ended by then was cut off
IDLE_S = 3 * 3600             # no login and no load this long: warn
IDLE_LEFT_S = 3600            # ... if the lease still has this long to go
IDLE_LOAD = 0.7               # the laptops' own services stay under this

MARK_SCRIPT = r"""
cd ~/work 2>/dev/null && for e in * .[!.]*; do
  [ -e "$e" ] && [ ! -L "$e" ] || continue
  case "$e" in *.lb-held|.lbpush-*) continue;; esac
  if [ -d "$e" ]; then m=$e/.lb-held; else m=$e.lb-held; fi
  [ -e "$m" ] && continue
  [ -n "$(find "$e" -newerct "@SINCE" -print -quit 2>/dev/null)" ] || continue
  printf '%s\n' "$WHO" > "$m" && echo "held $e" || echo "held-failed $e"
done
"""


def setup(c) -> None:
    cols = {r[1] for r in c.execute("PRAGMA table_info(leases)")}
    for col, decl in (("looked", "REAL"), ("tries", "INT DEFAULT 0"), ("needs", "TEXT"), ("active", "REAL")):
        if col not in cols:
            c.execute(f"ALTER TABLE leases ADD COLUMN {col} {decl}")


# ---------------------------------------------------------------- the look
def command(r) -> str:
    from lb import lease as L
    who = (f"Held for {r['owner']} (lease {r['id']}: {' '.join((r['reason'] or '').split())[:120]}). "
           "Don't delete. Its owner deletes this file when done with the folder.")
    mark = "" if r["owner_state"] == "clean" else (
        f"WHO={shlex.quote(who)}\n" + MARK_SCRIPT.replace("@SINCE", f"@{int(r['created'])}"))
    return ('export HOME=$(getent passwd "$(id -u)" | cut -d: -f6)\n'
            f"echo '#### held'\n({mark}\n:)\n"
            f"END=1 {L.KEYS_SCRIPT_CMD} </dev/null >/dev/null 2>&1 || echo keys-failed\n"
            f"echo '#### health'\n({L.HEALTH_SCRIPT.replace('HOG_PCT', str(L.HOG_PCT))})\n"
            f"echo '#### state'\nsudo -n bash -c {shlex.quote(L.BASELINE_SCRIPT)}\n"
            "echo '#### end'\necho probe-ok\n")


def blockers(d: dict) -> list[str]:
    """What in a lease's diff could break other people's jobs or needs trust."""
    from lb import lease as L
    out = [f"{why}: {', '.join((d[sec][0] + d[sec][1])[:3])}" for sec, why in (
        ("kernel", "other kernel"), ("sysctl", "kernel settings changed"), ("apt", "package sources changed"),
        ("users", "users changed"), ("cron", "scheduled jobs changed"), ("ssh-keys", "login keys changed")) if sec in d]
    added, removed = d.get("dpkg", ([], []))
    if removed:
        out.append(f"packages removed: {', '.join(removed[:5])}")
    gone = d.get("units-enabled", ([], []))[1] + [
        u for u in d.get("units-running", ([], []))[1] if re.match(r"(nomad|tailscaled|ssh|lb-)", u)]
    if gone:
        out.append(f"services off: {', '.join(sorted(set(gone))[:5])}")
    new, edited, deleted = L._etc_changes(d)
    etc = [p for p in sorted((set() if added else new) | edited | deleted)
           if p not in L.ETC_NOISE and not p.startswith(L.ETC_NOISE_PREFIX)]
    if etc:
        out.append(f"system files changed: {', '.join(etc[:5])}")
    return out


def verdict(r, base: str | None, text: str) -> tuple[str, str]:
    """('ready' | 'person' | 'again', why) from the look's output."""
    from lb import lease as L
    m = re.search(r"#### held\n(.*?)#### health\n(.*?)#### state\n(.*?)#### end\n", text, re.S)
    if not m:
        return "again", "the check did not finish"
    held, health, state = m.groups()
    kept = [x[5:] for x in held.splitlines() if x.startswith("held ")]
    if "held-failed" in held:
        return "again", "could not mark the owner's folders as held"
    if "keys-failed" in held:
        return "again", "could not take the lease's login key away"
    bad = L.health_problems(health)
    if bad:
        return "person", "; ".join(bad)
    if r["owner_state"] != "clean":
        if "### etc" not in state:
            return "again", "could not read the laptop's settings"
        if base is None:
            return "person", "nothing was recorded when the lease began, so changes can't be seen"
        bad = blockers(L.diff(L.parse(base), L.parse(state)))
        if bad:
            return "person", "; ".join(bad)
    return "ready", ("owner said clean" if r["owner_state"] == "clean" else "safe for jobs") + (
        f"; held for {r['owner']}: {', '.join(kept[:8])}" if kept else "")


def look(hub, lease_id: int) -> None:
    """Check one released laptop and put it back, or say why not. Its own thread (up to ~3 minutes)."""
    c = hub.db()

    def row():
        return c.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone()
    r = row()
    if r is None or r["state"] != "dirty":
        return
    node = r["node"]
    hub.set_state(r, "restoring", note=LOOKING)
    try:
        p = hub.probe(node, timeout=180, command=command(r))
        try:
            base = hub.get_baseline(node)
        except LookupError:
            base = None
        what, why = verdict(r, base, p["output"]) if p.get("ok") else ("again", str(p.get("error")))
    except Exception as e:
        what, why = "again", f"{type(e).__name__}: {e}"
    now = row()
    if now["state"] != "restoring" or now["note"] != LOOKING:       # someone started a restore meanwhile: theirs now
        return
    if what == "ready":
        try:
            hub.ready(node, why)
            return
        except Exception as e:                  # the laptop left at the last moment
            what, why = "again", str(e)
    try:
        hub.set_eligible(node, False)
    except Exception as e:
        hub.say("lease", node, "ineligible failed:", e)
    tries = (r["tries"] or 0) + 1
    tell = what == "person" or (tries >= TRIES and node in getattr(hub, "heard", ()))      # off: the DOWN alert says so
    hub.set_state(now, "dirty", tries=tries, looked=time.time(), note=f"not back in the pool: {why}"[:500],
                  needs=why[:300] if tell else r["needs"])


def tick(hub, now: float) -> None:
    """Every scheduler step: start looks, and pick up what a crash left halfway."""
    for r in hub.db().execute("SELECT * FROM leases WHERE state IN ('dirty','restoring')").fetchall():
        if r["id"] in hub._returning:
            continue
        if r["state"] == "restoring":
            ours = r["note"] == LOOKING                      # the hub restarted during its look
            if ours or now - (r["looked"] or r["released"] or r["created"]) > STUCK_S:
                hub.set_state(r, "dirty", looked=None, note="the check was cut off" if ours else "the restore was cut off")
        elif r["owner_state"] == "wipe" or r["decision"] == "WIPE":
            hub.needs_reinstall(r["node"], r["decision_why"] or "owner said wipe", decision="WIPE")
        elif now - (r["looked"] or 0) > RETRY_S:
            hub._returning.add(r["id"])
            threading.Thread(target=_run, args=(hub, r["id"]), daemon=True).start()


def _run(hub, lease_id: int) -> None:
    try:
        look(hub, lease_id)
    except Exception as e:
        hub.say("lease", lease_id, "look failed:", e)
    finally:
        hub._returning.discard(lease_id)


# ---------------------------------------------------------------- unused leases, alerts
def activity(hub, node: str, hw: dict) -> None:
    """A laptop's report (every 15 s): is anyone using its lease?"""
    if hw.get("logins") == 0 and (hw.get("load1") or 0) < IDLE_LOAD:
        return                    # no `logins` in the report (older program) counts as used: no false warning
    now = time.time()
    hub.db().execute("UPDATE leases SET active=? WHERE node=? AND state='leased' AND COALESCE(active, 0) < ?",
                     (now, node, now - 60))


def idle_s(r, now: float) -> float | None:
    """How long a lease has gone unused, once that is worth a warning."""
    if r["state"] != "leased" or not r["active"] or r["expires"] - now < IDLE_LEFT_S:
        return None
    idle = now - max(r["active"], r["created"])
    return round(idle) if idle > IDLE_S else None


def alerts(hub, now: float) -> list[dict]:
    """Each is pushed once ("once"), and stays on the dashboard while true."""
    from lb.sched import fmt_s
    out = []
    for r in hub.db().execute("SELECT * FROM leases WHERE state IN ('leased','dirty','restoring','needs-reinstall')").fetchall():
        a = {"node": r["node"], "level": "warning", "once": True}
        if r["state"] == "needs-reinstall":
            out.append({**a, "kind": "lease", "since": r["released"], "text":
                        f"{r['node']} needs reinstalling after {r['owner']}'s lease ({r['decision_why'] or r['note']})."})
        elif r["needs"]:
            out.append({**a, "kind": "lease", "since": r["released"], "text":
                        f"{r['node']} can't go back to the pool after {r['owner']}'s lease: {r['needs']}. "
                        f"Put it right, or run `python3 -m lb.sched restore {r['node']}`; it is checked every 10 minutes."})
        elif idle_s(r, now):
            out.append({**a, "kind": "lease-idle", "since": r["active"], "text":
                        f"{r['node']} is leased to {r['owner']} for another {fmt_s(r['expires'] - now)} but nobody has used it "
                        f"for {fmt_s(idle_s(r, now))}. If it is done: `python3 -m lb.sched lease --release {r['node']}`."})
    return out


# ---------------------------------------------------------------- cached files
def labels(hub, node: str, body: dict) -> list[str]:
    """The janitor reports labels whose files are gone: forget them. Returns those still believed."""
    c = hub.db()
    for key in [k for k in body.get("gone") or [] if isinstance(k, str)][:1000]:
        if c.execute("DELETE FROM cache WHERE node=? AND key=? AND updated < ?", (node, key, time.time() - 60)).rowcount:
            hub.say("label gone", node, key)
    return [r["key"] for r in c.execute("SELECT key FROM cache WHERE node=?", (node,))]
