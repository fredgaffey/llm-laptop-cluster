"""lb doctor: check every compute laptop's setup in one go, and say how to fix it.

    python3 -m lb.doctor              # table of problems (exit 1 if any)
    python3 -m lb.doctor --json       # for agents
    python3 -m lb.doctor --fix        # re-run the playbooks that fix what failed

Each check is one line of shell run over SSH; a laptop that doesn't answer is
reported as down. koala came back from a crash without its FEA tools and sat
idle behind exit-75 marks: this is the check that catches that.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAPTOPS = ["wombat", "possum", "dingo", "koala", "emu", "numbat"]

# name -> (shell check that prints "ok" when fine, playbook that fixes it)
CHECKS: dict[str, tuple[str, str]] = {
    "nomad": ("systemctl is-active -q nomad && echo ok", "nomad.yml"),
    "lb-screen": ("systemctl is-active -q lb-screen && echo ok", "screen.yml"),
    "janitor timer": ("systemctl is-active -q lb-janitor.timer && echo ok", "janitor.yml"),
    "watchdog armed": ("[ \"$(cat /sys/class/watchdog/watchdog0/state 2>/dev/null)\" = active ] && echo ok", "watchdog.yml"),
    "panic reboots": ("[ \"$(sysctl -n kernel.panic)\" -gt 0 ] && echo ok", "watchdog.yml"),
    "wifi power save off": ("for i in $(ls /sys/class/net | grep '^wl'); do /usr/sbin/iw dev $i get power_save | grep -q off || exit; done; echo ok",
                            "watchdog.yml"),
    "criu": ("getcap /usr/sbin/criu 2>/dev/null | grep -q checkpoint_restore && echo ok", "criu.yml"),
    "FEA tools": ("command -v ccx >/dev/null && command -v gmsh >/dev/null && echo ok", "libs.yml"),
    "python venv": ("/opt/lb/venv/bin/python -c 'import numpy, scipy, torch' 2>/dev/null && echo ok", "libs.yml"),
    # apt-cache reads the package sources without root and errors on a broken or
    # duplicated one (possum had the CRIU PPA twice, Dec 2026)
    "apt sources ok": ("! timeout 20 apt-cache policy 2>&1 | grep -q '^E:' && echo ok", ""),
    "disk > 50 GB": ("[ $(df -BG --output=avail / | tail -1 | tr -dc 0-9) -gt 50 ] && echo ok", ""),
    "no failed units": ("[ $(systemctl --failed --no-legend | wc -l) -eq 0 ] && echo ok", ""),
    "no reboot pending": ("[ ! -e /var/run/reboot-required ] && echo ok", ""),
}


def probe(host: str, timeout: float = 40) -> dict:
    script = "; ".join(f"echo \"{name}=$({cmd})\"" for name, (cmd, _) in CHECKS.items())
    script += "; echo \"clock=$(date +%s.%N)\""
    t0 = time.time()
    try:
        local = host == socket.gethostname().split(".")[0]       # wombat checking itself
        out = subprocess.run(["bash", "-s"] if local else
                             ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, "bash", "-s"],
                             input=script + "\n", capture_output=True, text=True, timeout=timeout).stdout
    except subprocess.TimeoutExpired:
        return {"host": host, "down": True, "why": "timed out"}
    t1 = time.time()
    res = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if not res:
        return {"host": host, "down": True, "why": "no answer over SSH"}
    fails = [n for n in CHECKS if res.get(n, "").strip() != "ok"]
    out = {"host": host, "down": False, "failed": fails}
    try:
        out["clock_skew_s"] = round(float(res["clock"]) - (t0 + t1) / 2, 1)
    except (KeyError, ValueError):
        pass
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lb-doctor")
    ap.add_argument("hosts", nargs="*", default=LAPTOPS)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--fix", action="store_true", help="run the playbooks for what failed (asks sudo via the become file)")
    ap.add_argument("--become", default=os.environ.get("LB_BECOME"), help="Ansible vars file with the sudo password")
    ap.add_argument("--report", metavar="SCHED_URL",
                    help="send each laptop's result to lb-sched (dashboard cards, /cluster): wombat's cron does this")
    args = ap.parse_args(argv)
    with concurrent.futures.ThreadPoolExecutor(len(args.hosts)) as ex:
        results = list(ex.map(probe, args.hosts))
    # Clocks: against the laptops' median, not this machine (whose own clock may be off).
    skews = sorted(r["clock_skew_s"] for r in results if "clock_skew_s" in r)
    mid = skews[len(skews) // 2] if skews else 0.0
    for r in results:
        if "clock_skew_s" in r:
            r["clock_skew_s"] = round(r["clock_skew_s"] - mid, 1)
    bad = [r for r in results if r["down"] or r["failed"] or abs(r.get("clock_skew_s", 0)) > 30]
    if args.report:
        import urllib.request
        for r in results:
            if r["down"]:
                continue        # lb-sched has its own down alert
            req = urllib.request.Request(f"{args.report}/inspect/{r['host']}/health", method="POST",
                                         data=json.dumps({**r, "fix": {n: CHECKS[n][1] for n in r["failed"]}}).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                urllib.request.urlopen(req, timeout=10).read()
            except Exception as e:
                print("report failed:", r["host"], e, file=sys.stderr)
    if args.json:
        print(json.dumps(results, indent=1))
    else:
        for r in results:
            if r["down"]:
                print(f"{r['host']:<8} DOWN ({r['why']})")
            elif r["failed"] or abs(r.get("clock_skew_s", 0)) > 30:
                extra = [f"clock off {r['clock_skew_s']:+.0f} s"] if abs(r.get("clock_skew_s", 0)) > 30 else []
                print(f"{r['host']:<8} " + ", ".join(r["failed"] + extra))
            else:
                print(f"{r['host']:<8} ok")
    if args.fix and bad:
        fixes: dict[str, set[str]] = {}
        for r in bad:
            for name in r.get("failed", []):
                pb = CHECKS[name][1]
                if pb:
                    fixes.setdefault(pb, set()).add(r["host"])
        for pb, hosts in sorted(fixes.items()):
            cmd = ["ansible-playbook", pb, "--limit", ",".join(sorted(hosts))]
            if args.become:
                cmd += ["-e", "@" + args.become]
            print("fix:", " ".join(cmd), flush=True)
            subprocess.run(cmd, cwd=os.path.join(HERE, "setup"))
        manual = sorted({f"{r['host']}: {n}" for r in bad for n in r.get("failed", []) if not CHECKS[n][1]})
        if manual:
            print("needs a person/agent:", "; ".join(manual))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
