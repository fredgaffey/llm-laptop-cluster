"""lb-shard: run a list of work items across the compute laptops over SSH.

    python3 -m lb.shard [options] -c 'COMMAND {item}' [ITEMS_FILE]

Items are lines from ITEMS_FILE (or stdin), or 1..N with --range N. Each
item runs once as COMMAND with these placeholders replaced:

    {item}   the item, shell-quoted          {raw}   the item as written
    {index}  item number, from 1             {host}  the machine running it

It is a work queue: every host gets `slots` workers that each pull the next
item, so faster hosts take more. A failed or timed-out item is retried on a
different host (--retries). A host that stops answering is dropped and its
items go to the others. Each attempt's output is saved under --logs; the end
prints a summary and exits 1 if any item failed.

Commands run as `cd WORKDIR && timeout T bash -c COMMAND` on the host, with
an optional memory cap (--mem 5G -> systemd-run --user --scope MemoryMax).

    -H, --hosts LIST  wombat,possum:6  (name or name:slots; default: every
                      role=compute host in setup/inventory.ini)
    --workdir DIR     remote folder (default ~/work/<name>)
    --threads N       threads one item uses; slots = free cores // N
    --setup CMD       run once per host first (in WORKDIR); a host whose
                      setup fails is left out
    --push DIR        rsync this local folder into WORKDIR before --setup
    --collect PATH    after the run, rsync WORKDIR/PATH from each host to
                      --to DIR/<host>/
    --cleanup CMD     run once per host at the end
    --rm-workdir      rm -rf WORKDIR on each host at the end (only under ~/work/)
    --coord NAME      post START/STOP lines to ~/usage-coord/log.md as NAME
    --dry-run         show the plan, run nothing

Example (20 tiny items across wombat and possum, then tidy up):

    seq 20 | python3 -m lb.shard -n shard-smoke -c 'sleep 1; hostname' --rm-workdir

Later this becomes one Nomad batch job per item via lb-submit; see the
shard-compute skill.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INVENTORY = os.path.join(REPO, "setup", "inventory.ini")
COORD_LOG = os.path.expanduser("~/usage-coord/log.md")
UNREACHABLE = 255   # ssh's own exit code for connection failures
TIMEOUT_RC = 124    # coreutils timeout
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]


# ---------------------------------------------------------------- hosts
@dataclass
class Host:
    name: str
    addr: str
    user: str = "fred"
    slots: int = 0          # 0 = decide from nproc and load
    nproc: int = 0
    load: float = 0.0

    @property
    def target(self) -> str:
        return f"{self.user}@{self.addr}"


def read_inventory(path: str = INVENTORY) -> dict[str, dict[str, str]]:
    """setup/inventory.ini -> {name: {ansible_host, role, ...}}."""
    hosts: dict[str, dict[str, str]] = {}
    default_user = "fred"
    with open(path) as f:
        lines = f.read().splitlines()
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if line.startswith("ansible_user="):
            default_user = line.split("=", 1)[1]
    section = ""
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("["):
            section = line.strip("[]")
            continue
        if ":vars" in section:
            continue
        name, *pairs = line.split()
        attrs = dict(p.split("=", 1) for p in pairs if "=" in p)
        attrs.setdefault("ansible_user", default_user)
        hosts[name] = attrs
    return hosts


def leased_hosts() -> dict[str, str]:
    """Laptops under a whole-laptop lease (or dirty after one), from lb-sched:
    name -> "state (owner)". Empty if the scheduler can't be reached."""
    try:
        from lb import sched
        return {l["node"]: f"{l['state']} ({l['owner']})"
                for l in sched.api("GET", "/leases", timeout=5)}
    except (Exception, SystemExit) as e:
        print(f"lb-shard: couldn't ask lb-sched about leases ({e}); using every host", file=sys.stderr)
        return {}


def parse_hosts(spec: str | None, inventory: dict[str, dict[str, str]]) -> list[Host]:
    """'wombat,possum:6' -> Hosts. None -> every role=compute host."""
    if not spec:
        names = [n for n, a in inventory.items() if a.get("role") == "compute"]
        return [Host(n, inventory[n].get("ansible_host", n), inventory[n]["ansible_user"])
                for n in names]
    out = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        name, _, slots = part.partition(":")
        attrs = inventory.get(name, {})
        out.append(Host(name, attrs.get("ansible_host", name),
                        attrs.get("ansible_user", "fred"), int(slots) if slots else 0))
    return out


def decide_slots(host: Host, threads: int = 1) -> int:
    """Free cores // threads per item, at least 1. Respects a fixed --hosts x:N."""
    if host.slots:
        return host.slots
    free = max(1, host.nproc - round(host.load)) if host.nproc else 2
    return max(1, free // max(1, threads))


# ---------------------------------------------------------------- running
class SshRunner:
    """Runs shell snippets on a host over SSH. Returns (rc, output)."""

    def __init__(self, workdir: str, mem: str | None = None):
        self.workdir = workdir
        self.mem = mem

    def wrap(self, command: str, timeout: float | None, cd: bool = True) -> str:
        inner = ["bash", "-c", command]
        if self.mem:
            inner = ["systemd-run", "--user", "--scope", "--quiet",
                     "-p", f"MemoryMax={self.mem}", "-p", "MemorySwapMax=0", *inner]
        if timeout:
            inner = ["timeout", "-k", "10", str(int(timeout)), *inner]
        wd = self.remote_dir()
        pre = f"mkdir -p {wd} && cd {wd} && " if cd else ""
        return pre + "exec " + shlex.join(inner)

    def remote_dir(self) -> str:
        """WORKDIR for the remote shell: ~/x -> "$HOME"/x, quoted."""
        if self.workdir.startswith("~/"):
            return '"$HOME"/' + shlex.quote(self.workdir[2:])
        return shlex.quote(self.workdir)

    def push(self, host: Host, src: str, excludes: list[str]) -> tuple[int, str]:
        rc, out = self.run(host, "true", 60)          # creates WORKDIR
        if rc:
            return rc, out
        return self.rsync(src.rstrip("/") + "/", f"{host.target}:{self.workdir}/", excludes)

    def run(self, host: Host, command: str, timeout: float | None = None,
            cd: bool = True) -> tuple[int, str]:
        remote = self.wrap(command, timeout, cd)
        try:
            p = subprocess.run(["ssh", *SSH_OPTS, host.target, remote],
                               capture_output=True, text=True,
                               timeout=(timeout + 60) if timeout else None)
        except subprocess.TimeoutExpired as e:
            out = (e.stdout or b"")
            out = out.decode(errors="replace") if isinstance(out, bytes) else out
            return TIMEOUT_RC, out + "\n[lb-shard: ssh did not return after the timeout]\n"
        return p.returncode, p.stdout + p.stderr

    def probe(self, host: Host) -> tuple[int, str]:
        return self.run(host, "nproc; cut -d' ' -f1 /proc/loadavg", timeout=20, cd=False)

    def rsync(self, src: str, dst: str, excludes: list[str] = ()) -> tuple[int, str]:
        cmd = ["rsync", "-az", "-e", "ssh " + " ".join(SSH_OPTS)]
        for x in excludes:
            cmd += ["--exclude", x]
        p = subprocess.run([*cmd, src, dst], capture_output=True, text=True)
        return p.returncode, p.stdout + p.stderr


def expand(template: str, item: str, index: int, host: str) -> str:
    """Fill {item} {raw} {index} {host}. Other braces (awk, ${VAR}) are left alone."""
    return (template.replace("{item}", shlex.quote(item)).replace("{raw}", item)
            .replace("{index}", str(index)).replace("{host}", host))


# ---------------------------------------------------------------- the queue
@dataclass
class Item:
    index: int
    text: str
    attempts: int = 0                       # failed tries so far
    tried: set = field(default_factory=set)  # hosts it failed on


@dataclass
class Result:
    item: Item
    host: str
    status: str        # ok | fail | timeout | unreachable | no-hosts
    rc: int
    seconds: float
    log: str = ""


class Placement:
    """Which pending item a free worker on `host` should run next (or None).

    This is the one place that decides placement, so a smarter policy can
    replace it: the planned hub scheduler picks the host with the earliest
    estimated FINISH (queue wait + moving missing data/deps + run time there;
    DESIGN.md, "Placement: earliest finish time"). Subclass and override
    pick(); WorkQueue calls it under its lock.

    Default: plain work queue. First item in order that has not already
    failed on this host, unless every live host has tried it.
    """

    def pick(self, host: str, pending, alive: set) -> Item | None:
        for item in pending:
            if host not in item.tried or not (alive - item.tried):
                return item
        return None


class WorkQueue:
    """Hands items to host workers; retries failures on a different host.

    take(host) blocks until there is an item this host should run, and
    returns None once everything is finished (or the host is down).
    """

    def __init__(self, items: list[str], hosts: list[str], retries: int = 1,
                 placement: Placement | None = None):
        self.placement = placement or Placement()
        self.pending = collections.deque(Item(i + 1, t) for i, t in enumerate(items))
        self.alive = set(hosts)
        self.retries = retries
        self.inflight = 0
        self.results: dict[int, Result] = {}
        self.attempts: list[Result] = []
        self.cond = threading.Condition()

    def take(self, host: str) -> Item | None:
        with self.cond:
            while True:
                if host not in self.alive:
                    return None
                item = self.placement.pick(host, self.pending, self.alive)
                if item is not None:
                    self.pending.remove(item)
                    self.inflight += 1
                    return item
                if not self.pending and self.inflight == 0:
                    return None
                self.cond.wait(timeout=1)

    def finish(self, res: Result) -> None:
        with self.cond:
            self.inflight -= 1
            self.attempts.append(res)
            item = res.item
            if res.status == "ok":
                self.results[item.index] = res
            elif res.status == "unreachable":
                self._host_down(res.host)
                self.pending.appendleft(item)    # not the item's fault
                self._fail_if_no_hosts()
            else:
                item.attempts += 1
                item.tried.add(res.host)
                if item.attempts <= self.retries:
                    self.pending.append(item)
                else:
                    self.results[item.index] = res
            self.cond.notify_all()

    def host_down(self, host: str) -> None:
        with self.cond:
            self._host_down(host)
            self._fail_if_no_hosts()
            self.cond.notify_all()

    def _host_down(self, host: str) -> None:
        self.alive.discard(host)

    def _fail_if_no_hosts(self) -> None:
        if self.alive:
            return
        while self.pending:
            item = self.pending.popleft()
            self.results[item.index] = Result(item, "-", "no-hosts", -1, 0.0)

    def failed(self) -> list[Result]:
        return [r for _, r in sorted(self.results.items()) if r.status != "ok"]


def worker(q: WorkQueue, host: Host, runner, template: str, timeout: float | None,
           logdir: str | None, say=print) -> None:
    while (item := q.take(host.name)) is not None:
        cmd = expand(template, item.text, item.index, host.name)
        t0 = time.monotonic()
        rc, out = runner.run(host, cmd, timeout)
        secs = time.monotonic() - t0
        status = "ok" if rc == 0 else "timeout" if rc == TIMEOUT_RC else "fail"
        if rc == UNREACHABLE:
            prc, _ = runner.run(host, "true", timeout=20, cd=False)
            if prc == UNREACHABLE:
                status = "unreachable"
        log = ""
        if logdir:
            log = os.path.join(logdir, f"{item.index:04d}-try{item.attempts + 1}-{host.name}.log")
            with open(log, "w") as f:
                f.write(f"# item {item.index}: {item.text}\n# host {host.name}  rc {rc}  "
                        f"{secs:.1f}s  {status}\n# $ {cmd}\n{out}")
        if status != "ok":
            say(f"  {status}: item {item.index} ({item.text!r}) on {host.name}, rc {rc}")
        q.finish(Result(item, host.name, status, rc, secs, log))


def run_all(items: list[str], hosts: list[Host], runner, template: str, *,
            timeout: float | None = None, retries: int = 1, logdir: str | None = None,
            placement: Placement | None = None, say=print) -> WorkQueue:
    """Run every item; hosts must already have their slots set."""
    q = WorkQueue(items, [h.name for h in hosts], retries, placement)
    threads = [threading.Thread(target=worker, daemon=True,
                                args=(q, h, runner, template, timeout, logdir, say))
               for h in hosts for _ in range(h.slots)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return q


def summary(q: WorkQueue, hosts: list[Host], wall: float) -> str:
    rows = []
    for h in hosts:
        mine = [r for r in q.attempts if r.host == h.name]
        ok = sum(r.status == "ok" for r in mine)
        busy = sum(r.seconds for r in mine)
        rows.append(f"  {h.name:<12} {h.slots:>5} {len(mine):>8} {ok:>5} {len(mine) - ok:>5} "
                    f"{busy:>9.1f}")
    done = sum(r.status == "ok" for r in q.results.values())
    lines = [f"  {'host':<12} {'slots':>5} {'attempts':>8} {'ok':>5} {'bad':>5} {'busy s':>9}",
             *rows, f"items: {done} ok, {len(q.failed())} failed; wall {wall:.1f}s"]
    for r in q.failed():
        lines.append(f"  FAILED {r.item.index}: {r.item.text!r} ({r.status} on {r.host}) {r.log}")
    return "\n".join(lines)


# ---------------------------------------------------------------- per-host steps
def per_host(hosts: list[Host], fn) -> dict[str, tuple[int, str]]:
    """Run fn(host) for every host in parallel."""
    out: dict[str, tuple[int, str]] = {}

    def one(h: Host) -> None:
        out[h.name] = fn(h)
    ts = [threading.Thread(target=one, args=(h,)) for h in hosts]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return out


def coord(name: str | None, text: str) -> None:
    if not name or not os.path.exists(COORD_LOG):
        return
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(COORD_LOG, "a") as f:
        f.write(f"{now} {name}: {text}\n")


def read_items(args) -> list[str]:
    if args.range:
        return [str(i) for i in range(1, args.range + 1)]
    src = open(args.items) if args.items and args.items != "-" else sys.stdin
    with src:
        return [ln.rstrip("\n") for ln in src if ln.strip() and not ln.lstrip().startswith("#")]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lb-shard", description=__doc__.split("\n\n")[0])
    ap.add_argument("items", nargs="?", help="file with one item per line (default stdin)")
    ap.add_argument("-c", "--command", required=True, help="template with {item} etc.")
    ap.add_argument("-n", "--name", default=os.path.basename(os.getcwd()),
                    help="project name: workdir ~/work/<name> and log label")
    ap.add_argument("-H", "--hosts")
    ap.add_argument("--inventory", default=INVENTORY)
    ap.add_argument("--workdir")
    ap.add_argument("--range", type=int, metavar="N", help="items are 1..N (for --shard=i/N)")
    ap.add_argument("--threads", type=int, default=1)
    ap.add_argument("--timeout", type=float, default=3600, help="seconds per item (0 = none)")
    ap.add_argument("--retries", type=int, default=1)
    ap.add_argument("--mem", help="memory cap per item, e.g. 5G")
    ap.add_argument("--setup")
    ap.add_argument("--push", metavar="DIR")
    ap.add_argument("--exclude", action="append",
                    default=[".git", "node_modules", ".venv", "__pycache__", "*.pyc"])
    ap.add_argument("--collect", metavar="PATH")
    ap.add_argument("--to", default="shard-results")
    ap.add_argument("--cleanup")
    ap.add_argument("--rm-workdir", action="store_true")
    ap.add_argument("--logs", help="local folder for per-item logs (default shard-logs/<time>)")
    ap.add_argument("--coord", metavar="NAME", help="post START/STOP to ~/usage-coord/log.md")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    workdir = args.workdir or f"~/work/{args.name}"
    if args.rm_workdir and not re.match(r"^~/work/[^/]+", workdir.rstrip("/")):
        ap.error("--rm-workdir only removes folders under ~/work/<something>")
    items = read_items(args)
    if not items:
        ap.error("no items")
    hosts = parse_hosts(args.hosts, read_inventory(args.inventory))
    leased = leased_hosts()
    if not args.hosts:      # a leased laptop belongs to its owner: leave it out
        for h in hosts:
            if h.name in leased:
                print(f"lb-shard: skipping {h.name}: {leased[h.name]}", file=sys.stderr)
        hosts = [h for h in hosts if h.name not in leased]
    else:
        for h in hosts:
            if h.name in leased:
                print(f"lb-shard: warning: {h.name} is {leased[h.name]}; using it because -H named it",
                      file=sys.stderr)
    if not hosts:
        ap.error("no hosts (none given, and no role=compute hosts in the inventory)")
    runner = SshRunner(workdir, args.mem)

    if args.dry_run:
        print(f"{len(items)} items -> {', '.join(h.name + '(' + h.target + ')' for h in hosts)}")
        print(f"workdir {workdir}; first item on {hosts[0].name}:")
        print("  ssh", hosts[0].target, shlex.quote(runner.wrap(
            expand(args.command, items[0], 1, hosts[0].name), args.timeout or None)))
        return 0

    # 1. who is up, how big, how busy
    for name, (rc, out) in per_host(hosts, runner.probe).items():
        h = next(x for x in hosts if x.name == name)
        nums = out.split()
        if rc != 0 or len(nums) < 2:
            print(f"{name}: unreachable, skipped ({out.strip()[:80]})")
            h.slots = -1
            continue
        h.nproc, h.load = int(nums[0]), float(nums[1])
        h.slots = decide_slots(h, args.threads)
        busy = "  BUSY: someone else is running here" if h.load > 0.5 * h.nproc else ""
        print(f"{name}: {h.nproc} cpus, load {h.load:.1f} -> {h.slots} slots{busy}")
    hosts = [h for h in hosts if h.slots > 0]

    # 2. code/data in, setup
    if args.push:
        hosts = _keep(hosts, per_host(hosts, lambda h: runner.push(h, args.push, args.exclude)),
                      "push")
    if args.setup:
        hosts = _keep(hosts, per_host(hosts, lambda h: runner.run(h, args.setup, args.timeout or None)),
                      "setup")
    if not hosts:
        print("no hosts left to run on")
        return 1

    logdir = args.logs or os.path.join("shard-logs", time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(logdir, exist_ok=True)
    where = ", ".join(f"{h.name}x{h.slots}" for h in hosts)
    coord(args.coord, f"START lb-shard {len(items)} items on {where} in {workdir}")
    print(f"running {len(items)} items on {where}; logs in {logdir}")
    t0 = time.monotonic()
    try:
        q = run_all(items, hosts, runner, args.command, timeout=args.timeout or None,
                    retries=args.retries, logdir=logdir)
    finally:
        # 3. results out, tidy up (even after Ctrl-C)
        if args.collect:
            for h in hosts:
                dst = os.path.join(args.to, h.name) + "/"
                os.makedirs(dst, exist_ok=True)
                rc, out = runner.rsync(f"{h.target}:{workdir}/{args.collect}", dst)
                if rc:
                    print(f"{h.name}: collect failed: {out.strip()[:200]}")
        if args.cleanup:
            _keep(hosts, per_host(hosts, lambda h: runner.run(h, args.cleanup, 600)), "cleanup")
        if args.rm_workdir:
            _keep(hosts, per_host(hosts, lambda h: runner.run(
                h, f"rm -rf -- {runner.remote_dir()}", 600, cd=False)), "rm-workdir")
    wall = time.monotonic() - t0
    print(summary(q, hosts, wall))
    bad = len(q.failed())
    coord(args.coord, f"STOP lb-shard {len(items) - bad}/{len(items)} ok on {where}, "
                      f"{wall:.0f}s{', workdir removed' if args.rm_workdir else ''}")
    return 1 if bad else 0


def _keep(hosts: list[Host], res: dict[str, tuple[int, str]], step: str) -> list[Host]:
    keep = []
    for h in hosts:
        rc, out = res.get(h.name, (1, "no result"))
        if rc == 0:
            keep.append(h)
        else:
            print(f"{h.name}: {step} failed (rc {rc}), leaving it out:\n{out.strip()[-500:]}")
    return keep


if __name__ == "__main__":
    sys.exit(main())
