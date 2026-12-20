"""lb-power: the battery rule, run on every laptop.

Every 15 s it checks whether the laptop is on AC power, and tells Nomad:

- on AC:      node meta accepts = "any"          (take anyone's jobs)
- on battery: node meta accepts = "<this node>"  (only jobs started here)

Jobs carry `constraint ${meta.accepts} regexp ^(any|<origin>)$` (lb-submit
adds it), so that tag alone stops new foreign jobs landing here.

Jobs already running from other laptops are stopped (Nomad reschedules them
elsewhere) once the laptop has been on battery for GRACE seconds, so a
wiggled plug costs nothing. A job whose meta has lb_battery_ok = "true" is
never stopped.

    python3 -m lb.power            # run forever
    python3 -m lb.power --once     # one check, print what it would do
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import platform
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field

GRACE = 60
INTERVAL = 15
ACTIVE = {"pending", "running"}


# ---------------------------------------------------------------- power
def parse_pmset(text: str) -> bool:
    """macOS `pmset -g batt`: first line names the power source."""
    first = text.splitlines()[0] if text else ""
    return "Battery Power" not in first


def linux_on_ac(root: str = "/sys/class/power_supply") -> bool:
    """On AC if any mains or USB-C supply is online, or there is no battery."""
    supplies = []
    for d in glob.glob(f"{root}/*"):
        try:
            kind = open(f"{d}/type").read().strip()
        except OSError:
            continue
        online = None
        try:
            online = open(f"{d}/online").read().strip() == "1"
        except OSError:
            pass
        supplies.append((kind, online))
    if any(k in ("Mains", "USB") and on for k, on in supplies):
        return True
    return not any(k == "Battery" for k, _ in supplies)


def on_ac() -> bool:
    if platform.system() == "Darwin":
        out = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True).stdout
        return parse_pmset(out)
    return linux_on_ac()


# ---------------------------------------------------------------- policy
def job_origin(alloc: dict) -> str | None:
    return ((alloc.get("Job") or {}).get("Meta") or {}).get("lb_origin")


def battery_ok(alloc: dict) -> bool:
    return ((alloc.get("Job") or {}).get("Meta") or {}).get("lb_battery_ok") == "true"


@dataclass
class Policy:
    node: str
    grace: float = GRACE
    battery_since: float | None = field(default=None)

    def step(self, now: float, ac: bool, allocs: list[dict]) -> tuple[str, list[str]]:
        """Returns (accepts tag, alloc IDs to stop)."""
        if ac:
            self.battery_since = None
            return "any", []
        if self.battery_since is None:
            self.battery_since = now
        if now - self.battery_since < self.grace:
            return self.node, []
        stop = [
            a["ID"] for a in allocs
            if a.get("ClientStatus") in ACTIVE
            and a.get("DesiredStatus", "run") == "run"
            and job_origin(a) != self.node
            and not battery_ok(a)
        ]
        return self.node, stop


# ---------------------------------------------------------------- nomad
class Nomad:
    def __init__(self, addr: str | None = None, token: str | None = None):
        self.addr = (addr or os.environ.get("NOMAD_ADDR") or "http://127.0.0.1:4646").rstrip("/")
        if token is None:
            token = os.environ.get("NOMAD_TOKEN")
        if token is None:
            path = os.path.expanduser("~/.config/lb/nomad.token")
            token = open(path).read().strip() if os.path.exists(path) else ""
        self.token = token

    def _req(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.addr + path, data=data, method=method)
        if self.token:
            req.add_header("X-Nomad-Token", self.token)
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
        return json.loads(raw) if raw else None

    def node_id(self) -> str:
        return self._req("GET", "/v1/agent/self")["stats"]["client"]["node_id"]

    def node_name(self, node_id: str) -> str:
        """The Nomad node name (inventory name), which job origins must match."""
        return self._req("GET", f"/v1/node/{node_id}")["Name"]

    def allocations(self, node_id: str) -> list[dict]:
        return self._req("GET", f"/v1/node/{node_id}/allocations") or []

    def set_accepts(self, node_id: str, value: str) -> None:
        env = dict(os.environ, NOMAD_ADDR=self.addr)
        if self.token:
            env["NOMAD_TOKEN"] = self.token
        subprocess.run(["nomad", "node", "meta", "apply", "-node-id", node_id, f"accepts={value}"],
                       check=True, capture_output=True, env=env)

    def stop_alloc(self, alloc_id: str) -> None:
        self._req("POST", f"/v1/allocation/{alloc_id}/stop", {})


# ---------------------------------------------------------------- main
def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lb-power")
    ap.add_argument("--once", action="store_true", help="check once and print, change nothing")
    ap.add_argument("--node", default=os.environ.get("LB_NODE"),
                    help="node name; default: ask Nomad (must match job origins)")
    args = ap.parse_args(argv)

    if args.once:
        ac = on_ac()
        node = args.node or socket.gethostname().split(".")[0]
        print(f"node={node} on_ac={ac} accepts={'any' if ac else node}")
        return 0

    nomad = Nomad()
    while True:  # wait for Nomad, then learn this node's id and name
        try:
            node_id = nomad.node_id()
            node = args.node or nomad.node_name(node_id)
            break
        except Exception as e:
            log(f"waiting for Nomad: {e}")
            time.sleep(INTERVAL)
    log(f"lb-power on node {node} ({node_id})")
    policy = Policy(node)
    current = None
    while True:
        try:
            ac = on_ac()
            allocs = [] if ac else nomad.allocations(node_id)
            accepts, stop = policy.step(time.monotonic(), ac, allocs)
            if accepts != current:
                nomad.set_accepts(node_id, accepts)
                log(f"{'AC' if ac else 'battery'}: accepts={accepts}")
                current = accepts
            for a in stop:
                nomad.stop_alloc(a)
                log(f"battery: stopped foreign alloc {a} (Nomad reschedules it)")
        except Exception as e:  # keep running through Nomad restarts, network blips
            log(f"error: {e}")
            current = None  # re-apply the tag once Nomad is back
        time.sleep(INTERVAL)


if __name__ == "__main__":
    sys.exit(main())
