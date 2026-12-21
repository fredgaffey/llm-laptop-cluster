"""lb-submit: queue a command on the hub scheduler (lb.sched), which runs it as
a Nomad batch job on the laptop where it should finish first.

    lb-submit [options] -- <command ...>

    -n NAME          job name (default: first word of the command)
    --kind KIND      what sort of job this is, for learned run times
                     (default: the name). Same kind = same sort of work.
    --est SECONDS    rough run time on an average laptop (first runs only;
                     after that the scheduler uses what it has learned)
    --timeout T      kill the job if one attempt runs longer than T (seconds, or
                     30m / 2h / 1d; max 7d). Default max(4 x --est, 2h), or 12h with
                     no --est; --gpu jobs default to at least 24h. No retry.
    --priority N     -100..100, higher runs first (default 0)
    --needs KEY:BYTES  a dependency/cache the job uses (e.g.
                     hbc2js-deps@3f2a:2G). Laptops that already hold KEY
                     skip the transfer; after a run there, they hold it.
                     Repeatable. BYTES takes K/M/G/T suffixes.
    --wait           block until the job finishes; print exit + output tail
    --cpu MHZ        CPU to reserve (default 1000)
    --mem MB         memory to reserve (default 1024)
    --gpu            needs the NVIDIA GPU (deb's RTX 4070): one GPU job at a time,
                     never paused for keyboard use, requeued if Fred's own GPU work starts
    --os OS          linux (default) | darwin | any. Only darwin/any jobs can
                     go to the Mac (idle-only, arm64, no CPU cap, low priority)
    --arch ARCH      amd64 | arm64 | any (default any)
    -i PATH          an input file in the shared annex (repeatable). The job
                     prefers machines that already hold the most input bytes,
                     and fetches only what is missing before it starts.
    --battery-ok     may keep running on a laptop that goes onto battery
    --dry-run        print the request instead of sending it
    --direct         skip the scheduler: send straight to Nomad (spread
                     placement, input-byte affinities)

Every job gets the battery rule (it only lands on machines whose
meta.accepts is "any" or this machine's name) and lb_origin = this machine.
Commands run as fred, in the annex folder (~/lb-data) on whichever machine.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import secrets
import shlex
import socket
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


def input_info(paths: list[str], records: list[dict] | None = None) -> tuple[dict[str, int], dict[str, list[str]]]:
    """Sizes and holders of each input for the scheduler: from git-annex
    whereis when the annex is here, else the local file size (holders unknown)."""
    if records is None:
        try:
            records = whereis(paths)
        except (OSError, subprocess.CalledProcessError):
            records = []
    sizes: dict[str, int] = {}
    holders: dict[str, list[str]] = {}
    for rec in records:
        f = rec.get("file", "")
        sizes[f] = key_size(rec.get("key", ""))
        holders[f] = sorted({loc.get("description", "").strip("[] ") for loc in rec.get("whereis", [])} - {""})
    for p in paths:
        if p not in sizes:
            full = p if os.path.isabs(p) else os.path.join(ANNEX, p)
            sizes[p] = os.path.getsize(full) if os.path.isfile(full) else 0
    return sizes, holders


def parse_bytes(s: str) -> int:
    m = re.fullmatch(r"\s*([\d.]+)\s*([KMGT]?)i?B?\s*", s, re.I)
    if not m:
        raise ValueError(f"not a size: {s!r}")
    return int(float(m.group(1)) * 1000 ** " KMGT".index(m.group(2).upper() or " "))


def parse_needs(items: list[str]) -> dict[str, int]:
    """KEY:BYTES -> {KEY: bytes}. The key may itself contain colons."""
    out = {}
    for it in items:
        key, sep, size = it.rpartition(":")
        if not sep or not key:
            raise ValueError(f"--needs wants KEY:BYTES, got {it!r}")
        out[key] = parse_bytes(size)
    return out


def local_origin() -> str:
    """This machine's name for the battery rule (its inventory name on the
    compute laptops; short hostname elsewhere)."""
    return socket.gethostname().split(".")[0].lower()


# ---------------------------------------------------------------- job
def default_owner() -> str:
    """Fair-share owner: $LB_OWNER, else the git repo this runs in, else the host."""
    if os.environ.get("LB_OWNER"):
        return os.environ["LB_OWNER"]
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        if top:
            return os.path.basename(top)
    except (OSError, subprocess.SubprocessError):
        pass
    return socket.gethostname().split(".")[0]


PUSH_MAX = 600_000      # bytes of .tar.gz: rides inside the job (the hub takes <= 1 MB per job)
PUSH_SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"}


def push_command(folder: str, command: list[str]) -> list[str]:
    """Wrap `command` so it runs inside a fresh copy of `folder` on whichever laptop
    the job lands: the folder travels in the job itself as a base64 tar.gz, is
    unpacked into ~/work/push-XXXX, and is deleted when the command ends (print
    results to stdout, fetch them with `lb.sched logs <id>`)."""
    import io, tarfile
    folder = os.path.abspath(os.path.expanduser(folder))
    if not os.path.isdir(folder):
        raise SystemExit(f"--push: {folder} is not a folder")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        def keep(ti):
            parts = set(ti.name.split("/"))
            return None if parts & PUSH_SKIP else ti
        tar.add(folder, arcname=".", filter=keep)
    data = buf.getvalue()
    if len(data) > PUSH_MAX:
        raise SystemExit(f"--push: {folder} is {len(data) // 1000} KB packed (limit {PUSH_MAX // 1000} KB). "
                         "Push only the source (move data and build output out of it), or use a git repo.")
    b64 = base64.b64encode(data).decode()
    unpack = ('mkdir -p ~/work && d=$(mktemp -d ~/work/push-XXXXXX) && cd "$d" && '
              f'printf %s {b64} | base64 -d | tar xzf - && '
              '"$@"; rc=$?; cd ~/work; rm -rf "$d"; exit $rc')
    return ["bash", "-c", unpack, "lb-push", *command]


def perf_command(command: list[str]) -> list[str]:
    """Timing-sensitive job: on a hybrid Intel CPU (P + E cores) run only on the
    performance-core threads (/sys/devices/cpu_core/cpus), so a perf budget isn't a
    P/E-core lottery. The first stderr line says where it ran."""
    pin = ('p=$(cat /sys/devices/cpu_core/cpus 2>/dev/null); '
           'if [ -n "$p" ] && command -v taskset >/dev/null; then '
           'echo "lb --perf: $(hostname) is hybrid (P+E cores): pinned to P-core threads $p" >&2; '
           'exec taskset -c "$p" "$@"; fi; '
           'echo "lb --perf: $(hostname): all cores alike, not pinned" >&2; exec "$@"')
    return ["bash", "-c", pin, "lb-perf", *command]


MEM_HEADROOM_MB = 256


def mem_limit_mb(mem: int) -> int:
    """cgroup MemoryMax for a --mem request: the request plus 10% (at least 256 MB),
    so a job at its estimate doesn't die over page cache or allocator slack."""
    return int(mem + max(MEM_HEADROOM_MB, mem * 0.1))


def oom_guard(mem: int) -> str:
    """Runs inside the job's scope as `bash -c GUARD lb-guard CMD...`."""
    return (
        'trap \'kill -TERM "$c" 2>/dev/null\' TERM INT HUP\n'
        'cg=$(sed -n "s/^0:://p" /proc/self/cgroup 2>/dev/null); ev="/sys/fs/cgroup$cg/memory.events"\n'
        'oomn() { awk \'$1=="oom_kill"{print $2}\' "$ev" 2>/dev/null || echo 0; }\n'
        '"$@" & c=$!\n'
        # A worker killed for memory often leaves its parent waiting forever (Python's
        # Pool, many test runners): if the job is still running 60 s after a memory
        # kill, stop it rather than let it hang until its timeout.
        '( seen=; while kill -0 "$c" 2>/dev/null; do sleep 5\n'
        '    if [ "$(oomn)" -gt 0 ]; then seen=${seen:-$(date +%s)}\n'
        '      [ $(( $(date +%s) - seen )) -ge 60 ] && { echo "lb: job still running 60 s after a memory kill: stopping it" >&2; kill -TERM "$c" 2>/dev/null; sleep 10; kill -KILL "$c" 2>/dev/null; }\n'
        '    fi; done ) & w=$!\n'
        'while :; do wait "$c"; rc=$?; kill -0 "$c" 2>/dev/null || break; done\n'
        'kill "$w" 2>/dev/null\n'
        # Leave nothing behind: whatever the job started is still in this scope.
        'for p in $(cat "/sys/fs/cgroup$cg/cgroup.procs" 2>/dev/null); do [ "$p" = $$ ] || kill -KILL "$p" 2>/dev/null; done\n'
        'n=$(oomn)\n'
        'if [ "${n:-0}" -gt 0 ]; then\n'
        f'  echo "lb: killed: used more than its --mem {int(mem)} MB (limit {mem_limit_mb(mem)} MB; '
        '$n process(es) killed by the memory limit). Resubmit with a bigger --mem, or size worker pools '
        'from \\$LB_CPUS, not nproc/os.cpus()" >&2\n'
        '  [ "$rc" -eq 0 ] || exit 137\n'
        'fi\n'
        'exit "$rc"\n')


def build_job(*, name: str, command: list[str], origin: str, cpu: int = 1000, mem: int = 1024,
              gpu: bool = False, inputs: list[str] | None = None, battery_ok: bool = False,
              held: dict[str, int] | None = None, job_id: str | None = None,
              cpu_limit: float | None = 1.0, os: str = "linux", cores: float | None = None) -> dict:
    """cpu_limit: hard CPU cap in cores (systemd user scope CPUQuota); None = no cap.
    Callers pass the requested cores; the default 1.0 matches cpu=1000.
    os: linux | darwin | any, a constraint on Nomad's ${attr.kernel.name}.

    Niceness: a node may hold ~/.config/lb/job-nice (the daily laptops do: 10),
    so jobs there yield to their user. On macOS there is no systemd, so no hard
    CPU cap: jobs run niced at a lower QoS clamp (~/.config/lb/job-qos: utility
    by default, or background = efficiency cores only), and lb.idle pauses them
    the moment the user comes back."""
    inputs = inputs or []
    if inputs:
        # Inputs live in the annex; a machine without it cannot run this job.
        script = ("set -e\ncd ~/lb-data || { echo 'no ~/lb-data annex on '$(hostname) >&2; exit 1; }\n"
                  "git annex get -- " + " ".join(shlex.quote(p) for p in inputs) + "\n")
    else:
        # No inputs: run in the annex if this machine has one, else in ~/work.
        script = "set -e\nif [ -d ~/lb-data ]; then cd ~/lb-data; else mkdir -p ~/work && cd ~/work; fi\n"
    # What this job booked, for sizing worker pools: use $LB_CPUS, never nproc / os.cpus()
    # (those report the whole laptop; the CPU quota is invisible to them). Thread-pool
    # libraries default to it too.
    # cores = what was booked (--cpu / 1000); `cpu` here may already be Nomad MHz.
    ncpu = max(1, int(-(-(cores if cores is not None else cpu / 1000) // 1)))
    script += (f"export LB_CPUS={ncpu} LB_MEM_MB={int(mem)}\n"
               "export OMP_NUM_THREADS=${OMP_NUM_THREADS:-$LB_CPUS} OPENBLAS_NUM_THREADS=${OPENBLAS_NUM_THREADS:-$LB_CPUS} "
               "MKL_NUM_THREADS=${MKL_NUM_THREADS:-$LB_CPUS}\n")
    # Fred's shared libraries on the compute laptops (setup/libs.yml): the venv's
    # python3 first; Node and Rust only fill gaps (a job's own node wins).
    script += ("[ -d /opt/lb/venv ] && export PATH=/opt/lb/venv/bin:$PATH:/opt/lb/node/bin:$HOME/.cargo/bin\n")
    script += ("if [ \"$(uname -s)\" = Darwin ]; then\n"
               "  N=$(cat ~/.config/lb/job-nice 2>/dev/null || echo 10)\n"
               "  Q=$(cat ~/.config/lb/job-qos 2>/dev/null || echo utility)\n"
               "  exec nice -n \"$N\" taskpolicy -c \"$Q\" " + shlex.join(command) + "\n"
               "fi\n"
               "N=$(cat ~/.config/lb/job-nice 2>/dev/null || echo 0)\n")
    # Confine the job in a systemd scope: CPU capped at the cores it asked for (so
    # `make -j$(nproc)` can't take the whole laptop) and memory at its --mem plus
    # headroom (an over-user is OOM-killed alone, exit 137, instead of starving
    # its neighbours). Needs fred's systemd user manager (lingering); without it,
    # run unconfined rather than fail.
    # OOMPolicy=continue: the kernel kills only the biggest process, instead of systemd
    # stopping the whole scope with SIGTERM (exit 143, no reason given). A tiny guard
    # shell inside the scope waits for the job, passes on stop signals, and reads the
    # scope's oom_kill counter, so a memory kill is always reported as one (the
    # scheduler then does not retry it: it would fail the same way anywhere).
    props = [f"-p MemoryMax={mem_limit_mb(mem)}M", "-p MemorySwapMax=0", "-p OOMPolicy=continue"]
    if cpu_limit:
        props.insert(0, f"-p CPUQuota={max(int(round(cpu_limit * 100)), 10)}%")
    script += ("export XDG_RUNTIME_DIR=/run/user/$(id -u)\n"
               "if [ -S \"$XDG_RUNTIME_DIR/systemd/private\" ] && command -v systemd-run >/dev/null; then\n"
               f"  exec nice -n \"$N\" systemd-run --user --scope --quiet --collect {' '.join(props)} -- "
               + "bash -c " + shlex.quote(oom_guard(mem)) + " lb-guard " + shlex.join(command) + "\nfi\n")
    script += "exec nice -n \"$N\" " + shlex.join(command) + "\n"
    # Nomad expands ${...} anywhere in a job's config, which mangled scripts like
    # `echo ${#HOME}`. Ship the script base64-encoded: base64 never contains "$".
    b64 = base64.b64encode(script.encode()).decode()
    launcher = f"eval \"$(printf %s {b64} | base64 -d)\""

    resources: dict = {"CPU": cpu, "MemoryMB": mem}
    if gpu:
        resources["Devices"] = [{"Name": "nvidia/gpu", "Count": 1}]
    constraints = [{"LTarget": "${meta.accepts}", "Operand": "regexp",
                    "RTarget": f"^(any|{re.escape(origin)})$"}]
    if os != "any":
        constraints.append({"LTarget": "${attr.kernel.name}", "Operand": "=", "RTarget": os})

    meta = {"lb_origin": origin,
            "lb_command_b64": base64.b64encode(shlex.join(command).encode()).decode()}
    if battery_ok:
        meta["lb_battery_ok"] = "true"

    job_id = job_id or f"{name}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    return {"Job": {
        "ID": job_id,
        "Name": name,
        "Type": "batch",
        "Datacenters": [DATACENTER],
        "Meta": meta,
        "Constraints": constraints,
        "Affinities": affinities(held or {}),
        "TaskGroups": [{
            "Name": "main",
            "Count": 1,
            "Tasks": [{
                "Name": "main",
                "Driver": "raw_exec",
                "Config": {"command": "/bin/bash", "args": ["-lc", launcher]},
                "Resources": resources,
            }],
        }],
    }}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lb-submit", usage="lb-submit [options] -- command ...")
    ap.add_argument("-n", "--name")
    ap.add_argument("--kind")
    ap.add_argument("--est", type=float, help="seconds on an average laptop")
    ap.add_argument("--timeout", metavar="DURATION",
                    help="kill the job if one attempt runs longer (seconds, or 30m / 2h / 1d; max 7d). "
                         "Default: max(4 x --est, 2h) with --est, else 12h; --gpu at least 24h")
    ap.add_argument("--priority", type=int, default=0)
    ap.add_argument("--needs", action="append", default=[], metavar="KEY:BYTES")
    ap.add_argument("--cpu", type=int, default=1000)
    ap.add_argument("--mem", type=int, default=1024)
    ap.add_argument("--node", metavar="LAPTOP",
                    help="run only on this laptop (repro/debugging of a host-specific bug); "
                         "it waits for that laptop, never runs elsewhere")
    ap.add_argument("--perf", action="store_true",
                    help="timing-sensitive: on hybrid CPUs (possum, dingo, numbat, koala) run only on the "
                         "4 P-core threads; ask --cpu <= 4000. stderr's first line says where it ran")
    ap.add_argument("--push", metavar="DIR",
                    help="send this small folder with the job (<=600 KB packed; skips .git, node_modules, "
                         "venvs); the command runs inside a fresh copy of it")
    ap.add_argument("--group", help="tag a batch (e.g. gate-b1286a87): lb.sched wait/status/cancel --group")
    ap.add_argument("--daily", action="store_true",
                    help="may also run on the Mac/deb while Fred is away (job must bring its own setup)")
    ap.add_argument("--retries", type=int, default=0,
                    help="re-run a non-zero exit on another laptop up to N times (default 0: a non-zero "
                         "exit is the job's result; a lost laptop or a signal kill is always retried once)")
    ap.add_argument("--owner", help="who this is for, for fair share "
                    "(default: $LB_OWNER, else this git repo's name, else the hostname)")
    ap.add_argument("--no-cpu-limit", action="store_true",
                    help="don't cap the job at --cpu cores (default: capped)")
    ap.add_argument("--gpu", action="store_true")
    ap.add_argument("--os", choices=["linux", "darwin", "any"], default="linux",
                    help="where it may run: linux (default), darwin (the Mac), any")
    ap.add_argument("--arch", choices=["amd64", "arm64", "any"], default="any")
    ap.add_argument("-i", "--input", action="append", default=[])
    ap.add_argument("--battery-ok", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--direct", action="store_true", help="bypass the scheduler, submit to Nomad")
    ap.add_argument("--wait", action="store_true", help="wait for the job and print its output")
    ap.add_argument("--origin", help="override this machine's name")
    ap.add_argument("command", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        ap.error("give a command after --")
    try:
        needs = parse_needs(args.needs)
    except ValueError as e:
        ap.error(str(e))

    origin = args.origin or local_origin()
    name = args.name or re.sub(r"[^a-z0-9-]", "-", os.path.basename(command[0]).lower())
    if args.perf:
        if args.cpu > 4000:
            print("lb.submit: --perf pins to 4 P-core threads on hybrid laptops; --cpu above 4000 just waits", file=sys.stderr)
        command = perf_command(command)
    if args.push:
        command = push_command(args.push, command)

    if args.direct and args.gpu:
        raise SystemExit("--gpu needs the scheduler (it checks deb's GPU is free): drop --direct")
    if args.direct:
        nomad = Nomad()
        job = build_job(name=name, command=command, origin=origin, cpu=args.cpu, mem=args.mem,
                        gpu=args.gpu, inputs=args.input, battery_ok=args.battery_ok,
                        held=bytes_by_node(whereis(args.input)),
                        cpu_limit=None if args.no_cpu_limit else args.cpu / 1000, os=args.os)
        if args.dry_run:
            print(json.dumps(job, indent=2))
            return 0
        res = nomad.submit(job)
        print(f"submitted {job['Job']['ID']} to Nomad directly (eval {res.get('EvalID', '?')})")
        return 0

    from lb import sched
    timeout_s = sched.parse_duration(args.timeout) if args.timeout else None
    sizes, holders = input_info(args.input) if args.input else ({}, {})
    spec = {"name": name, "kind": args.kind or name, "command": command, "cpu": args.cpu,
            "mem": args.mem, "gpu": args.gpu, "priority": args.priority, "est_s": args.est,
            "origin": origin, "battery_ok": args.battery_ok, "inputs": sizes,
            "input_nodes": holders, "needs": needs,
            "cpu_limit": None if args.no_cpu_limit else "cores",
            "owner": args.owner or default_owner(), "os": args.os, "arch": args.arch,
            "retries": args.retries, "daily": args.daily, "group": args.group,
            "node": args.node, "timeout_s": timeout_s}
    if args.dry_run:
        print(json.dumps(spec, indent=2))
        return 0
    res = sched.api("POST", "/jobs", spec)
    print(f"queued {res['id']}")
    for e in res.get("estimates", [])[:3]:
        print(f"  {e['node']:<8} finish ~{sched.fmt_s(e['finish'])} "
              f"(wait {sched.fmt_s(e['wait'])} + move {sched.fmt_s(e['transfer'])} + run {sched.fmt_s(e['run'])})")
    if args.wait:
        return sched.main(["wait", res["id"]])
    print(f"  python3 -m lb.sched wait {res['id']}    # or: status, show, cancel")
    return 0


if __name__ == "__main__":
    sys.exit(main())
