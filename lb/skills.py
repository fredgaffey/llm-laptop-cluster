"""Claude skills for the cluster, served by lb-sched on wombat, so every agent on every
machine runs the same version. Source: skills/<name>/ in this repo (deployed to /opt/lb).

    GET /skills              index: name, version, files, the install command
    GET /skills/<name>/<f>   one file
    GET /skills/install      a small installer:  curl -s <hub>/skills/install | python3 -
    GET /skills/claude-md    the lines to add to a CLAUDE.md, when Fred asks for that

lb.submit and lb.sched call notice(), which prints a one-line reminder (at most every
6 h) when this machine's copy is missing or older than wombat's.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.request

ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills")
HUB = "http://100.79.119.47:7490"
LOCAL = os.path.expanduser("~/.claude/skills")
STAMP = ".lb-version"
CHECK_FILE = os.path.expanduser("~/.cache/lb/skills-check.json")
CHECK_EVERY_S = 6 * 3600


def _files(d: str) -> list[str]:
    out = []
    for base, dirs, files in os.walk(d):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        out += [os.path.relpath(os.path.join(base, f), d) for f in files if not f.startswith(".")]
    return sorted(out)


def index(root: str = ROOT, hub: str = HUB) -> dict:
    skills = []
    for name in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        d = os.path.join(root, name)
        if not os.path.isfile(os.path.join(d, "SKILL.md")):
            continue
        h = hashlib.sha256()
        files = _files(d)
        for f in files:
            h.update(f.encode() + b"\0" + open(os.path.join(d, f), "rb").read())
        skills.append({"name": name, "version": h.hexdigest()[:12], "files": files})
    return {"skills": skills, "install": f"curl -s {hub}/skills/install | python3 -",
            "claude_md": f"{hub}/skills/claude-md"}


def read(name: str, path: str, root: str = ROOT) -> bytes:
    d = os.path.realpath(os.path.join(root, name))
    f = os.path.realpath(os.path.join(d, path))
    if not d.startswith(os.path.realpath(root) + os.sep) or not f.startswith(d + os.sep) or not os.path.isfile(f):
        raise LookupError("no such skill file")
    return open(f, "rb").read()


INSTALLER = '''import json, os, urllib.request
HUB = "%s"
idx = json.load(urllib.request.urlopen(HUB + "/skills", timeout=15))
for s in idx["skills"]:
    d = os.path.expanduser("~/.claude/skills/" + s["name"])
    for f in s["files"]:
        p = os.path.join(d, f)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        data = urllib.request.urlopen(HUB + "/skills/" + s["name"] + "/" + f, timeout=15).read()
        open(p, "wb").write(data)
    open(os.path.join(d, ".lb-version"), "w").write(s["version"])
    print("installed skill", s["name"], s["version"], "->", d)
print("Done. New Claude sessions see the skills; running ones after a restart.")
'''


def installer(hub: str = HUB) -> str:
    return INSTALLER % hub


def claude_md(hub: str = HUB) -> str:
    return f"""## Compute cluster (Fred's laptops)

Heavy or parallel work (more than ~1 minute of CPU, sweeps, builds, test suites, batches)
goes to Fred's laptop cluster through the scheduler on wombat, not this machine.
Read the `shard-compute` skill first: it covers submitting, waiting, logs and how to size
`--mem` (pilot run, read the report card, scale from it).

- Skills are served by wombat: `curl -s {hub}/skills` (versions). Install or update:
  `curl -s {hub}/skills/install | python3 -`
- Submit: `cd ~/random_stuff/load_balancer && python3 -m lb.submit --push DIR --cpu 2000 --kind FAMILY -- CMD`
- Wait (prints the report card: memory, cores and time booked vs used):
  `python3 -m lb.sched wait <id>`
- Cluster state: `curl -s {hub}/cluster`
"""


def _local_version(name: str) -> str | None:
    try:
        return open(os.path.join(LOCAL, name, STAMP)).read().strip()
    except OSError:
        return None


def stale(idx: dict) -> list[str]:
    """Skills missing here, or older than the hub's."""
    return [s["name"] for s in idx.get("skills", []) if _local_version(s["name"]) != s["version"]]


def notice(hub: str = HUB) -> None:
    """One line on stderr when this machine's skills are missing or out of date. Never
    fails or slows the command by more than ~2 s; checks at most every 6 hours."""
    try:
        st = json.load(open(CHECK_FILE))
    except (OSError, ValueError):
        st = {}
    if time.time() - st.get("at", 0) < CHECK_EVERY_S and not st.get("stale"):
        return
    try:
        idx = json.load(urllib.request.urlopen(hub + "/skills", timeout=2))
        bad = stale(idx)
    except Exception:
        return
    os.makedirs(os.path.dirname(CHECK_FILE), exist_ok=True)
    json.dump({"at": time.time(), "stale": bad}, open(CHECK_FILE, "w"))
    if bad:
        print(f"lb: the cluster's Claude skill(s) {', '.join(bad)} are missing or out of date on this machine. "
              f"Install: curl -s {hub}/skills/install | python3 -   (then restart the Claude session)",
              file=sys.stderr)
