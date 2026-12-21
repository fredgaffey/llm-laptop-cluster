"""lb-submit: send a command to the pool as a Nomad batch job.

    lb-submit [options] -- <command ...>

    -n NAME          job name (default: first word of the command)
    --cpu MHZ        CPU to reserve (default 1000)
    --mem MB         memory to reserve (default 1024)
    --gpu            needs one NVIDIA GPU
    -i PATH          an input file in the shared annex (repeatable). The job
                     prefers machines that already hold the most input bytes,
                     and fetches only what is missing before it starts.
    --battery-ok     may keep running on a laptop that goes onto battery
    --dry-run        print the job instead of sending it

Every job gets the battery rule (it only lands on machines whose
meta.accepts is "any" or this machine's name) and lb_origin = this machine.
Commands run as fred, in the annex folder (~/lb-data) on whichever machine.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import time

from lb.nomad import Nomad

ANNEX = os.path.expanduser(os.environ.get("LB_ANNEX", "~/lb-data"))
DATACENTER = "home"


# ---------------------------------------------------------------- data gravity
def key_size(key: str) -> int:
    """git-annex keys carry the size: SHA256E-s12345--abc.txt -> 12345."""
    m = re.search(r"-s(\d+)--", key)
    return int(m.group(1)) if m else 0


def bytes_by_node(whereis: list[dict]) -> dict[str, int]:
    """Sum input bytes per machine from `git annex whereis --json` records.

    Each annex repo's description is its machine name (setup sets this).
    """
    held: dict[str, int] = {}
    for rec in whereis:
        size = key_size(rec.get("key", ""))
        for loc in rec.get("whereis", []):
            name = loc.get("description", "").strip("[] ")
            if name:
                held[name] = held.get(name, 0) + size
    return held


def affinities(held: dict[str, int]) -> list[dict]:
    """One soft preference per machine, weighted by its share of the bytes."""
    total = sum(held.values())
    if total == 0:
        return []
    out = []
    for node, b in sorted(held.items(), key=lambda kv: -kv[1]):
        w = round(100 * b / total)
        if w > 0:
            out.append({"LTarget": "${node.unique.name}", "Operand": "=",
                        "RTarget": node, "Weight": w})
    return out


def whereis(paths: list[str]) -> list[dict]:
    if not paths:
        return []
    out = subprocess.run(["git", "annex", "whereis", "--json", "--", *paths],
                         cwd=ANNEX, capture_output=True, text=True, check=True).stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()]


# ---------------------------------------------------------------- job
def build_job(*, name: str, command: list[str], origin: str, cpu: int = 1000, mem: int = 1024,
              gpu: bool = False, inputs: list[str] | None = None, battery_ok: bool = False,
              held: dict[str, int] | None = None, job_id: str | None = None) -> dict:
    inputs = inputs or []
    if inputs:
        # Inputs live in the annex; a machine without it cannot run this job.
        script = ("set -e\ncd ~/lb-data || { echo 'no ~/lb-data annex on '$(hostname) >&2; exit 1; }\n"
                  "git annex get -- " + " ".join(shlex.quote(p) for p in inputs) + "\n")
    else:
        # No inputs: run in the annex if this machine has one, else in ~/work.
        script = "set -e\nif [ -d ~/lb-data ]; then cd ~/lb-data; else mkdir -p ~/work && cd ~/work; fi\n"
    script += "exec " + shlex.join(command) + "\n"

    resources: dict = {"CPU": cpu, "MemoryMB": mem}
    if gpu:
        resources["Devices"] = [{"Name": "nvidia/gpu", "Count": 1}]

    meta = {"lb_origin": origin, "lb_command": shlex.join(command)}
    if battery_ok:
        meta["lb_battery_ok"] = "true"

    job_id = job_id or f"{name}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    return {"Job": {
        "ID": job_id,
        "Name": name,
        "Type": "batch",
        "Datacenters": [DATACENTER],
        "Meta": meta,
        "Constraints": [{"LTarget": "${meta.accepts}", "Operand": "regexp",
                         "RTarget": f"^(any|{re.escape(origin)})$"}],
        "Affinities": affinities(held or {}),
        "TaskGroups": [{
            "Name": "main",
            "Count": 1,
            "Tasks": [{
                "Name": "main",
                "Driver": "raw_exec",
                "Config": {"command": "/bin/bash", "args": ["-lc", script]},
                "Resources": resources,
            }],
        }],
    }}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lb-submit", usage="lb-submit [options] -- command ...")
    ap.add_argument("-n", "--name")
    ap.add_argument("--cpu", type=int, default=1000)
    ap.add_argument("--mem", type=int, default=1024)
    ap.add_argument("--gpu", action="store_true")
    ap.add_argument("-i", "--input", action="append", default=[])
    ap.add_argument("--battery-ok", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--origin", help="override this machine's Nomad name")
    ap.add_argument("command", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        ap.error("give a command after --")

    nomad = Nomad()
    origin = args.origin or nomad.self_name()
    name = args.name or re.sub(r"[^a-z0-9-]", "-", os.path.basename(command[0]).lower())
    job = build_job(name=name, command=command, origin=origin, cpu=args.cpu, mem=args.mem,
                    gpu=args.gpu, inputs=args.input, battery_ok=args.battery_ok,
                    held=bytes_by_node(whereis(args.input)))
    if args.dry_run:
        print(json.dumps(job, indent=2))
        return 0
    res = nomad.submit(job)
    print(f"submitted {job['Job']['ID']} (eval {res.get('EvalID', '?')})")
    print(f"  watch: nomad job status {job['Job']['ID']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
