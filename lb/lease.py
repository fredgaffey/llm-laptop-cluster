"""Whole-laptop leases, the part that runs on a master (Mac or deb).

The hub service (lb/sched.py) keeps the lease states; this module does what
needs SSH, Ansible or Claude, none of which the hub has:

  lease     ask the hub, then snapshot a baseline of the laptop (packages,
            units, sysctl, /etc hashes, users, cron, ports, disk) and store
            it on the hub.
  release   the owner says what it left: clean | dirty | wipe.
  reclaim   for every dirty laptop: decide KEEP / RESTORE / WIPE, then act.

Deciding, deterministic first:
  1. The owner said: clean -> KEEP, dirty -> RESTORE, wipe -> WIPE.
  2. The owner said nothing (expired, agent gone): diff now against the
     baseline. Nothing changed -> KEEP. Only things Ansible undoes (added
     packages, Ansible's own files, disk use) -> RESTORE. Anything else
     (kernel, sysctl, apt sources, users, cron, new services or ports, other
     /etc edits, removed packages) -> 3.
  3. A small Claude call (Haiku, on deb: no Claude logins on compute laptops)
     answers KEEP | RESTORE | WIPE. No Claude -> RESTORE.
Acting:
  KEEP     health check -> ready; failing that, RESTORE now.
  RESTORE  lazily: only when the pool is full (or --force). Remove the
           packages added during the lease, re-run the setup plays, health
           check -> ready; failing that -> needs-reinstall.
  WIPE     needs-reinstall at once. TODO(reinstall): boot the USB stick once
           (efibootmgr --bootnext) + reboot; not built yet. Never reboots.
"""
from __future__ import annotations

import os
import re
import shlex
import socket
import subprocess
import sys
import time

from lb import sched

REPO = sched.REPO
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
CLAUDE_HOST = "deb"           # where Claude Code is logged in (DESIGN.md "Where Claude Code runs")
MIN_FREE_GB = 20
HOG_PCT = 50.0
DISK_GROWTH_GB = 20

# ---------------------------------------------------------------- baseline
BASELINE_SCRIPT = r"""
set +e
sec() { echo "### $1"; }
sec kernel; uname -r
sec dpkg; dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' 2>/dev/null | awk '$1=="ii"{print $2}' | sort
sec units-enabled; systemctl list-unit-files --state=enabled --no-legend --plain 2>/dev/null | awk '{print $1}' | sort
sec units-running; systemctl list-units --type=service --state=running --no-legend --plain 2>/dev/null | awk '{print $1}' | sort
sec sysctl; sysctl -a 2>/dev/null | sort
sec etc; find /etc -xdev -type f ! -name 'shadow*' ! -name 'gshadow*' ! -name 'ssh_host_*_key' \
    ! -path '/etc/nomad-acl/*' ! -path '/etc/lb-sched/*' -print0 2>/dev/null | sort -z \
  | xargs -0 sha256sum 2>/dev/null | awk '{print $2" "substr($1,1,16)}'
sec users; getent passwd | cut -d: -f1,3,6,7 | sort
sec cron; for u in $(ls /var/spool/cron/crontabs 2>/dev/null); do crontab -l -u "$u" 2>/dev/null | grep -v '^#' | sed "s|^|$u: |"; done
sec ports; ss -ltnH 2>/dev/null | awk '{print $4}' | sort -u
sec apt; cat /etc/apt/sources.list /etc/apt/sources.list.d/* 2>/dev/null | grep -v '^#' | sed '/^$/d' | sort
sec disk; df -BG --output=used / | tail -1 | tr -dc 0-9; echo
"""

SECTIONS = ("kernel", "dpkg", "units-enabled", "units-running", "sysctl", "etc", "users",
            "cron", "ports", "apt", "disk")

# sysctl keys that change on their own
SYSCTL_NOISE = re.compile(
    r"^(kernel\.random\.|kernel\.ns_last_pid|kernel\.pty\.nr|kernel\.tainted|kernel\.sched_|"
    r"fs\.(dentry-state|inode-nr|inode-state|file-nr|aio-nr|pipe-user-pages|quota\.)|"
    r"net\.netfilter\.nf_conntrack_count|net\.ipv[46]\.(tcp_mem|udp_mem)|"
    r"net\.ipv[46]\.(conf|neigh)\.(veth|docker|br-|tailscale|vnet|virbr)|"
    r"dev\.cdrom\.|kernel\.perf_event_max|vm\.stat_|fs\.binfmt_misc|"
    r"net\.ipv4\.tcp_(fastopen_key|bpf)|kernel\.hostname|kernel\.watchdog)")
# /etc files the setup plays write (a change there is put back by RESTORE)
ANSIBLE_ETC = {
    "/etc/nomad.d/nomad.hcl", "/etc/systemd/system/nomad.service.d/lb-user.conf",
    "/etc/sudoers.d/lb-fred", "/etc/default/grub.d/90-lb-consoleblank.cfg", "/etc/acpi/lb-lid.sh",
    "/etc/acpi/events/lb-lid", "/etc/default/apport", "/etc/systemd/logind.conf.d/lb-lid.conf",
    "/etc/hosts", "/etc/hostname", "/etc/lb-password-set",
}
ANSIBLE_ETC_PREFIX = ("/etc/netplan/", "/etc/ssh/ssh_known_hosts", "/etc/avahi/")
# /etc files that change by themselves or as a side effect of installing packages
ETC_NOISE = {"/etc/ld.so.cache", "/etc/adjtime", "/etc/.pwd.lock"}
ETC_NOISE_PREFIX = ("/etc/apparmor.d/cache/", "/etc/ssl/certs/", "/etc/cups/subscriptions")


def parse(text: str) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {s: set() for s in SECTIONS}
    cur = None
    for line in text.splitlines():
        if line.startswith("### "):
            cur = line[4:].strip()
            out.setdefault(cur, set())
        elif cur and line.strip():
            out[cur].add(line.rstrip())
    return out


def diff(base: dict[str, set[str]], now: dict[str, set[str]]) -> dict[str, tuple[list[str], list[str]]]:
    """section -> (added, removed) lines; only sections that differ."""
    out = {}
    for s in SECTIONS:
        a, b = base.get(s, set()), now.get(s, set())
        if s == "sysctl":
            a = {x for x in a if not SYSCTL_NOISE.match(x)}
            b = {x for x in b if not SYSCTL_NOISE.match(x)}
        if a != b:
            out[s] = (sorted(b - a), sorted(a - b))
    return out


def _etc_changes(d) -> tuple[set[str], set[str], set[str]]:
    """/etc paths added, modified, removed (from 'path hash' lines)."""
    added, removed = d.get("etc", ([], []))
    new = {x.rsplit(" ", 1)[0] for x in added}
    old = {x.rsplit(" ", 1)[0] for x in removed}
    return new - old, new & old, old - new


def classify(d: dict[str, tuple[list[str], list[str]]]) -> tuple[str, list[str]]:
    """'empty' | 'restore' | 'unclear', with reasons. Deterministic."""
    unclear, restore = [], []
    for sec, why in (("kernel", "kernel changed"), ("sysctl", "sysctl settings changed"),
                     ("apt", "apt sources changed"), ("users", "users changed"),
                     ("cron", "crontabs changed")):
        if sec in d:
            unclear.append(f"{why}: {', '.join((d[sec][0] + d[sec][1])[:5])}")
    pk_add, pk_del = d.get("dpkg", ([], []))
    if pk_add:
        restore.append(f"{len(pk_add)} package(s) added: {', '.join(pk_add[:8])}")
    if pk_del:
        unclear.append(f"{len(pk_del)} package(s) removed: {', '.join(pk_del[:8])}")
    for sec in ("units-enabled", "units-running"):
        add, rem = d.get(sec, ([], []))
        if add:
            unclear.append(f"new {sec.split('-')[1]} services: {', '.join(add[:8])}")
        if rem:
            nomad_only = all(u.startswith("nomad") for u in rem)
            (restore if nomad_only else unclear).append(f"{sec.split('-')[1]} services gone: {', '.join(rem[:8])}")
    p_add, _ = d.get("ports", ([], []))
    if p_add:
        unclear.append(f"new listening ports: {', '.join(p_add[:8])}")
    e_new, e_mod, e_del = _etc_changes(d)
    for path in sorted(e_new | e_mod | e_del):
        if path in ETC_NOISE or path.startswith(ETC_NOISE_PREFIX):
            continue
        if path in ANSIBLE_ETC or path.startswith(ANSIBLE_ETC_PREFIX):
            restore.append(f"setup file changed: {path}")
        elif path in e_new and pk_add:
            restore.append(f"new {path} (likely from an added package)")
        else:
            unclear.append(f"/etc changed outside setup: {path}"
                           + (" (removed)" if path in e_del else " (new)" if path in e_new else ""))
    if "disk" in d:
        try:
            grow = int((d["disk"][0] or ["0"])[0]) - int((d["disk"][1] or ["0"])[0])
        except ValueError:
            grow = 0
        if grow >= DISK_GROWTH_GB:
            restore.append(f"disk use +{grow} GB")
    if unclear:
        return "unclear", unclear[:20] + restore[:10]
    if restore:
        return "restore", restore[:20]
    return "empty", ["no changes since the lease started"]


# ---------------------------------------------------------------- remote
def ssh(node: str, cmd: str, stdin: str | None = None, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run([*SSH, node, cmd], input=stdin, capture_output=True, text=True, timeout=timeout)


def snapshot(node: str) -> str:
    r = ssh(node, "sudo -n bash -s", BASELINE_SCRIPT, timeout=180)
    if "### etc" not in r.stdout:
        raise RuntimeError(f"baseline on {node} failed: {r.stderr.strip()[-300:]}")
    return r.stdout


# Hogs = busy processes whose own unit is a .service (system or --user),
# other than Nomad: what a lease could leave running. Scopes don't count:
# SSH sessions and `systemd-run --scope` (lb.shard) are other agents' work.
HEALTH_SCRIPT = r"""
tailscale ip -4 >/dev/null 2>&1 && echo ts-ok || echo ts-down
df -BG --output=avail / | tail -1 | tr -dc 0-9; echo
top -b -n 2 -d 2 -w 200 | awk '/^top -/{n++} n==2 && $9+0>HOG_PCT {print $1, $9, $12}' |
while read -r pid pc cmd; do
  cg=$(tail -1 /proc/$pid/cgroup 2>/dev/null | cut -d: -f3)
  unit=${cg##*/}
  case "$unit" in
    nomad*) ;;
    *.service) echo "$cmd pid $pid ${pc}% in $cg" ;;
  esac
done
"""


def health(node: str) -> tuple[bool, list[str]]:
    """Checks over SSH: Tailscale up, disk free, no CPU hogs. The Nomad part
    (client ready + tiny job) is the hub's probe, run by restore_and_check."""
    problems = []
    try:
        r = ssh(node, "bash -s", HEALTH_SCRIPT.replace("HOG_PCT", str(HOG_PCT)), timeout=60)
    except subprocess.TimeoutExpired:
        return False, ["ssh timed out"]
    if r.returncode != 0 and not r.stdout:
        return False, [f"ssh failed: {r.stderr.strip()[-200:]}"]
    lines = r.stdout.splitlines()
    if "ts-ok" not in lines[:1]:
        problems.append("Tailscale not up")
    try:
        free = int(lines[1])
        if free < MIN_FREE_GB:
            problems.append(f"only {free} GB free on /")
    except (IndexError, ValueError):
        problems.append("could not read free disk")
    hogs = [x for x in lines[2:] if x.strip()]
    if hogs:
        problems.append("CPU hogs: " + "; ".join(hogs[:5]))
    return not problems, problems


def owner_log_tail(owner: str, n: int = 15) -> str:
    path = os.path.expanduser("~/usage-coord/log.md")
    try:
        lines = [x for x in open(path) if owner and owner in x]
    except OSError:
        return "(no usage-coord log here)"
    return "".join(lines[-n:]) or "(owner has no lines in usage-coord log)"


def claude_judge(node: str, lease: dict, d: dict, reasons: list[str], journal: str,
                 runner=None) -> tuple[str, str] | None:
    """KEEP | RESTORE | WIPE + one line, from a small Haiku call on deb.
    None if Claude isn't available or answers out of format."""
    body = "\n".join(f"[{s}] +{len(a)} -{len(r)}\n" + "\n".join(["  + " + x for x in a[:25]] +
                                                               ["  - " + x for x in r[:25]])
                     for s, (a, r) in d.items())
    prompt = (
        "You decide what to do with a compute laptop after an agent had it to itself (root, any change).\n"
        "Options: KEEP (fine as is, back into the shared pool), RESTORE (re-run our Ansible setup and remove "
        "added packages; fixes ordinary installs and our own config), WIPE (reinstall the OS: for changes "
        "Ansible can't undo or can't be trusted, e.g. kernel, sysctl, new apt sources, new users, new "
        "services or listeners, odd /etc edits).\n"
        "Answer with exactly one line: KEEP|RESTORE|WIPE: <one-line reason>. No other text.\n\n"
        f"Laptop: {node}. Owner: {lease.get('owner')}. Reason given: {lease.get('reason')}. "
        f"Lease note: {lease.get('note')}.\n"
        f"Deterministic findings: {'; '.join(reasons)}\n\n"
        f"Diff against the start-of-lease baseline:\n{body[:7000]}\n\n"
        f"Owner's coordination log lines:\n{owner_log_tail(lease.get('owner', ''))[:2000]}\n\n"
        f"Journal (warnings) on the laptop, last lines:\n{journal[-2500:]}\n")
    cmd = "claude -p --model haiku --max-turns 1"
    try:
        if runner:
            out = runner(prompt)
        elif socket.gethostname().split(".")[0] == CLAUDE_HOST:
            out = subprocess.run(["bash", "-lc", cmd], input=prompt, capture_output=True, text=True,
                                 timeout=180).stdout
        else:
            out = ssh(CLAUDE_HOST, f"bash -lc {shlex.quote(cmd)}", prompt, timeout=180).stdout
    except Exception as e:
        sched.log("claude unavailable:", e)
        return None
    for line in (out or "").splitlines():
        m = re.match(r"\W*(KEEP|RESTORE|WIPE)\W*[:\-]?\s*(.*)", line.strip())
        if m:
            return m.group(1), m.group(2)[:300] or "(no reason given)"
    sched.log("claude answer out of format:", (out or "")[:200])
    return None


# ---------------------------------------------------------------- flows
def say(msg: str) -> None:
    print(msg, flush=True)
    sched.log(msg)


def lease(node: str, seconds: float, reason: str, owner: str) -> dict:
    r = sched.api("POST", "/leases", {"node": node, "seconds": seconds, "reason": reason, "owner": owner})
    if r.get("note") == "re-leased while dirty":
        return r                     # same owner, setup kept: the old baseline still applies
    try:
        sched.api("POST", f"/leases/{node}/baseline", {"text": snapshot(node)}, timeout=60)
    except Exception as e:
        print(f"warning: no baseline for {node} ({e}); after release it will be RESTOREd or judged",
              file=sys.stderr)
    return r


def decide(node: str, lease_row: dict, judge=claude_judge) -> tuple[str, str]:
    """The decision for a dirty laptop, deterministic first."""
    said = lease_row.get("owner_state")
    if said == "clean":
        return "KEEP", "owner said clean"
    if said == "dirty":
        return "RESTORE", "owner said dirty"
    if said == "wipe":
        return "WIPE", "owner said wipe"
    sched.coord_log(f"lb-sched: lease of {node} by {lease_row.get('owner')} ended without a word "
                    f"({lease_row.get('note')}); checking what changed")
    try:
        base = sched.api("GET", f"/leases/{node}/baseline")["text"]
    except SystemExit:
        base = None
    try:
        now = snapshot(node)
    except Exception as e:
        return "RESTORE", f"could not snapshot ({e}); restore to be safe"
    if base is None:
        d, (level, reasons) = {}, ("unclear", ["no baseline from the start of the lease"])
    else:
        d = diff(parse(base), parse(now))
        level, reasons = classify(d)
    if level == "empty":
        return "KEEP", "; ".join(reasons)
    if level == "restore":
        return "RESTORE", "; ".join(reasons)
    try:
        journal = ssh(node, "sudo -n journalctl -p warning -n 60 --no-pager -o short", timeout=30).stdout
    except Exception:
        journal = ""
    verdict = judge(node, lease_row, d, reasons, journal)
    if verdict is None:
        return "RESTORE", "unclear changes, Claude unavailable: " + "; ".join(reasons)[:400]
    return verdict[0], f"Claude: {verdict[1]} | findings: " + "; ".join(reasons)[:400]


def check_and_ready(node: str, why: str) -> bool:
    """Health (SSH part + hub probe). Assumes the lease is 'restoring'."""
    ok, problems = health(node)
    if ok:
        p = sched.api("POST", f"/leases/{node}/probe", {}, timeout=180)
        if not p.get("ok"):
            ok, problems = False, [f"Nomad probe: {p.get('error')}"]
    if ok:
        sched.api("POST", f"/leases/{node}/ready", {"why": why})
        say(f"{node}: healthy, back in the pool ({why})")
        return True
    say(f"{node}: health check failed: {'; '.join(problems)}")
    return False


def restore(node: str, lease_row: dict | None = None) -> bool:
    """Remove packages added during the lease, re-run the setup plays, check."""
    sched.api("POST", f"/leases/{node}/restore", {})
    try:
        base = sched.api("GET", f"/leases/{node}/baseline")["text"]
        added = diff(parse(base), parse(snapshot(node))).get("dpkg", ([], []))[0]
    except (SystemExit, Exception):
        added = []
    if added:
        say(f"{node}: removing {len(added)} package(s) added during the lease")
        r = ssh(node, "sudo -n DEBIAN_FRONTEND=noninteractive apt-get -y -q purge " +
                " ".join(shlex.quote(p) for p in added), timeout=900)
        if r.returncode != 0:
            say(f"{node}: package removal failed: {r.stderr.strip()[-300:]}")
    say(f"{node}: re-running setup plays (setup/restore.sh)")
    rc = subprocess.call([os.path.join(REPO, "setup", "restore.sh"), node], timeout=3600)
    if rc == 0 and check_and_ready(node, "restored by Ansible"):
        return True
    why = f"restore failed (plays exit {rc})" if rc else "unhealthy after restore"
    sched.api("POST", f"/leases/{node}/needs-reinstall", {"why": why})
    sched.coord_log(f"lb-sched: {node} needs a reinstall ({why})")
    say(f"{node}: needs-reinstall ({why}). TODO: reinstall from its USB stick, then onboard.")
    return False


def keep(node: str, why: str) -> bool:
    sched.api("POST", f"/leases/{node}/restore", {})     # 'restoring' while we check
    if check_and_ready(node, why):
        return True
    say(f"{node}: KEEP failed its health check: restoring now")
    return restore(node)


def reclaim_once(force: bool = False, judge=claude_judge) -> None:
    view = sched.api("GET", "/reclaim")
    for l in view["dirty"]:
        node = l["node"]
        if not l.get("decision"):
            decision, why = decide(node, l, judge)
            sched.api("POST", f"/leases/{node}/decide", {"decision": decision, "why": why})
            sched.coord_log(f"lb-sched: {node} after {l['owner']}'s lease: {decision} ({why[:200]})")
            say(f"{node}: decided {decision}: {why}")
            if decision == "WIPE":
                continue
            l = dict(l, decision=decision, decision_why=why)
        if l["decision"] == "KEEP":
            keep(node, "KEEP: " + (l.get("decision_why") or "")[:200])
        elif l["decision"] == "RESTORE":
            if force or view["pool_full"]:
                restore(node, l)
            else:
                print(f"{node}: RESTORE waits until the pool is full (or --force)")


def main_lease(args) -> int:
    if args.extend:
        r = sched.api("POST", f"/leases/{args.node}/extend", {"seconds": sched.parse_duration(args.duration)})
        print(f"{args.node}: lease now ends {time.strftime('%Y-%m-%d %H:%M', time.localtime(r['expires']))}")
        return 0
    if args.release:
        q = f"?state={args.state}" if args.state else ""
        r = sched.api("DELETE", f"/leases/{args.node}{q}")
        sched.coord_log(f"{r['owner']}: STOP lease of {args.node} (left it {args.state or 'unsaid'})")
        print(f"{args.node}: {r['state']} ({r['note']}). No shared jobs go there until reclaim decides;"
              f" you can lease it again as it is meanwhile.")
        if args.state in ("clean", "wipe"):
            reclaim_once()
        return 0
    if not args.reason:
        raise SystemExit("lb-sched: say why: --reason '...'")
    from lb.submit import local_origin
    owner = args.owner or local_origin()
    r = lease(args.node, sched.parse_duration(args.duration), args.reason, owner)
    sched.coord_log(f"{owner}: START lease of {args.node} for {args.duration} ({args.reason}); whole laptop, sudo OK")
    if r.get("warning"):
        print("\n!!! WARNING: " + r["warning"].upper() + " !!!\n")
    print(f"{args.node} leased to {owner} until {time.strftime('%Y-%m-%d %H:%M', time.localtime(r['expires']))}"
          f" ({r['state']}: Nomad moves running jobs off within {sched.fmt_s(sched.DRAIN_DEADLINE_S)}).")
    print(f"  ssh {args.node}    # yours: sudo, packages, services, config. Don't reboot others' machines.")
    print(f"  python3 -m lb.sched lease --extend {args.node} --for 4h")
    print(f"  python3 -m lb.sched lease --release {args.node} --state clean|dirty|wipe   # say what you left")
    return 0
