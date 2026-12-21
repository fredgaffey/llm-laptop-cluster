"""Rolling reboot: restart the laptops that need it, one at a time, without
killing a job or taking more than one laptop out of the pool.

For each laptop that has /var/run/reboot-required (or the ones named):
  1. maintenance on it: no new jobs; running ones finish normally
  2. once it is empty, reboot it (Ansible's reboot module waits for it to return)
  3. lb.doctor on it, then maintenance done: it takes jobs again
A laptop whose jobs don't finish within --drain (default 4 h) is skipped.

    python3 -m lb.rollreboot [--become FILE] [--drain 4h] [laptop ...]
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

from lb import doctor, sched

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def needs_reboot(host: str) -> bool:
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host,
                        "test -e /var/run/reboot-required && echo yes"],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    return r.stdout.strip() == "yes"


def say(*a) -> None:
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def one(host: str, become: str | None, drain_s: float) -> bool:
    m = sched.api("POST", "/maint", {"node": host, "task": "rolling reboot (kernel/security updates)",
                                     "due": time.time() - 60, "lead_s": 0, "every_s": None})[0]
    mid = m["id"]
    say(host, f"draining (maintenance #{mid}, {m['running_jobs']} job(s) to finish)")
    t0 = time.time()
    try:
        while True:
            st = next((x for x in sched.api("GET", "/maint") if x["id"] == mid), None)
            if st and st["state"] == "ready":
                break
            if time.time() - t0 > drain_s:
                say(host, "still busy after", sched.fmt_s(drain_s), "- skipping it this round")
                sched.api("POST", f"/maint/{mid}/cancel", {"note": "rolling reboot: drain took too long"})
                return False
            time.sleep(60)
        say(host, "empty: rebooting")
        sched.api("POST", f"/maint/{mid}/start", {"note": "rebooting"})
        cmd = ["ansible", host, "-b", "-m", "ansible.builtin.reboot", "-a", "reboot_timeout=900"]
        if become:
            cmd += ["-e", "@" + become]
        r = subprocess.run(cmd, cwd=os.path.join(HERE, "setup"), capture_output=True, text=True, timeout=1200)
        if r.returncode != 0:
            say(host, "REBOOT FAILED - left in maintenance, check it:", (r.stdout + r.stderr)[-400:])
            return False
        time.sleep(30)          # let services settle (nomad, lb-screen, watchdog loader)
        res = doctor.probe(host)
        if res["down"] or res["failed"]:
            say(host, "back, but the doctor says:", res.get("why") or ", ".join(res["failed"]),
                "- left in maintenance (run: python3 -m lb.doctor --fix", host + ")")
            return False
        sched.api("POST", f"/maint/{mid}/done", {"note": "rebooted, doctor ok"})
        say(host, "back and healthy: taking jobs again")
        return True
    except BaseException:
        say(host, f"interrupted: maintenance #{mid} left as is (python3 -m lb.sched maint cancel {mid})")
        raise


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lb-rollreboot")
    ap.add_argument("hosts", nargs="*")
    ap.add_argument("--become", default=os.environ.get("LB_BECOME"))
    ap.add_argument("--drain", default="4h", help="give up on a laptop whose jobs run longer than this")
    args = ap.parse_args(argv)
    hosts = args.hosts or [h for h in doctor.LAPTOPS if needs_reboot(h)]
    if not hosts:
        say("no laptop needs a reboot")
        return 0
    say("will reboot, one at a time:", ", ".join(hosts))
    ok = [h for h in hosts if one(h, args.become, sched.parse_duration(args.drain))]
    say("done:", f"{len(ok)}/{len(hosts)} rebooted", ("skipped " + ", ".join(set(hosts) - set(ok))) if len(ok) < len(hosts) else "")
    return 0 if len(ok) == len(hosts) else 1


if __name__ == "__main__":
    sys.exit(main())
