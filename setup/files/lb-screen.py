#!/usr/bin/env python3
"""Info screen for a compute laptop's console (tty1): its name in big letters,
what it is, and live status. Run by lb-screen.service; refreshes every 15 s."""
import glob, json, os, re, socket, subprocess, time, urllib.request

FONT = {  # 5-row block letters
    "A": [" ### ", "#   #", "#####", "#   #", "#   #"], "B": ["#### ", "#   #", "#### ", "#   #", "#### "],
    "C": [" ####", "#    ", "#    ", "#    ", " ####"], "D": ["#### ", "#   #", "#   #", "#   #", "#### "],
    "E": ["#####", "#    ", "#### ", "#    ", "#####"], "F": ["#####", "#    ", "#### ", "#    ", "#    "],
    "G": [" ####", "#    ", "#  ##", "#   #", " ####"], "H": ["#   #", "#   #", "#####", "#   #", "#   #"],
    "I": ["#####", "  #  ", "  #  ", "  #  ", "#####"], "J": ["#####", "   # ", "   # ", "#  # ", " ##  "],
    "K": ["#   #", "#  # ", "###  ", "#  # ", "#   #"], "L": ["#    ", "#    ", "#    ", "#    ", "#####"],
    "M": ["#   #", "## ##", "# # #", "#   #", "#   #"], "N": ["#   #", "##  #", "# # #", "#  ##", "#   #"],
    "O": [" ### ", "#   #", "#   #", "#   #", " ### "], "P": ["#### ", "#   #", "#### ", "#    ", "#    "],
    "Q": [" ### ", "#   #", "# # #", "#  # ", " ## #"], "R": ["#### ", "#   #", "#### ", "#  # ", "#   #"],
    "S": [" ####", "#    ", " ### ", "    #", "#### "], "T": ["#####", "  #  ", "  #  ", "  #  ", "  #  "],
    "U": ["#   #", "#   #", "#   #", "#   #", " ### "], "V": ["#   #", "#   #", "#   #", " # # ", "  #  "],
    "W": ["#   #", "#   #", "# # #", "## ##", "#   #"], "X": ["#   #", " # # ", "  #  ", " # # ", "#   #"],
    "Y": ["#   #", " # # ", "  #  ", "  #  ", "  #  "], "Z": ["#####", "   # ", "  #  ", " #   ", "#####"],
    "-": ["     ", "     ", "#####", "     ", "     "], " ": ["     "] * 5,
}


def big(word):
    rows = ["  ".join(FONT.get(c, FONT[" "])[i] for c in word.upper()) for i in range(5)]
    return [r.replace("#", "\u2588") for r in rows]


def sh(cmd):
    try:
        return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ""


def read(p, default=""):
    try:
        return open(p).read().strip()
    except OSError:
        return default


def static():
    model = read("/sys/class/dmi/id/product_name")
    cpu = re.sub(r"\(R\)|\(TM\)|CPU|with Radeon Graphics|\s+@.*", "", sh("lscpu | sed -n 's/^Model name: *//p'"))
    cpu = re.sub(r"\s+", " ", cpu).strip()
    mem = round(int(re.search(r"MemTotal:\s+(\d+)", read("/proc/meminfo")).group(1)) / 1048576)
    disk = sh("lsblk -dno SIZE,TYPE | awk '$2==\"disk\"{print $1}' | sort -h | tail -1")
    serial = read("/sys/class/dmi/id/product_serial")
    return model, cpu, os.cpu_count(), mem, disk, serial


def live():
    addrs = []
    for line in sh("ip -4 -o addr show").splitlines():
        p = line.split()
        if p[1] != "lo":
            kind = "Tailscale" if p[1].startswith("tailscale") else "Wi-Fi" if p[1].startswith("wl") else "Wired"
            addrs.append(f"{kind} {p[3].split('/')[0]}")
    load = read("/proc/loadavg").split()[:3]
    temps = [int(read(t, "0")) for t in glob.glob("/sys/class/thermal/thermal_zone*/temp")]
    temp = f"{max(temps) // 1000} C" if temps else "?"
    cap = read(glob.glob("/sys/class/power_supply/BAT*/capacity")[0]) if glob.glob("/sys/class/power_supply/BAT*/capacity") else "?"
    ac = "on charger" if any(read(p) == "1" for p in glob.glob("/sys/class/power_supply/A*/online")) else "ON BATTERY"
    m = read("/proc/meminfo")
    avail = int(re.search(r"MemAvailable:\s+(\d+)", m).group(1)) / 1048576
    free_disk = sh("df -h / | awk 'NR==2{print $4}'")
    jobs = sh("pgrep -c -f 'nomad.*executor' || true") or "0"
    up = sh("uptime -p").replace("up ", "")
    return addrs, load, temp, cap, ac, avail, free_disk, jobs, up, temps


def report(name, load, temps, cap, ac, avail, free_disk):
    """Tell lb-sched (dashboard) how this laptop is: numbers only, best effort."""
    url = os.environ.get("LB_SCHED_URL")
    if not url:
        return
    try:
        free_gb = float(sh("df -BG --output=avail / | tail -1").strip().rstrip("G") or 0)
        body = {"load1": float(load[0]), "temp_c": max(temps) // 1000 if temps else None,
                "battery": int(cap) if cap.isdigit() else None, "on_ac": ac == "on charger",
                "mem_avail_gb": round(avail, 1), "disk_free_gb": free_gb,
                "mem_total_gb": round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30, 1)}
        try:    # SSH logins open now: a leased laptop nobody uses gets a warning (lb/returns.py)
            body["logins"] = sum("SERVICE=ssh" in read(p) for p in glob.glob("/run/systemd/sessions/*[0-9]"))
        except OSError:
            pass
        try:    # BOINC (filler, setup/boinc.yml): its cores and memory are free for lb jobs
            b = json.load(open("/run/lb/boinc.json"))
            if time.time() - b.get("at", 0) < 60:
                body.update(boinc_mem_gb=b.get("boinc_mem_gb"))
        except (OSError, ValueError):
            pass
        req = urllib.request.Request(f"{url}/hw/{name}", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=3).read()
    except Exception:
        pass


SECRETISH = re.compile(r"((?:token|key|secret|password|passwd|auth)[=:]\s*)\S+|[A-Za-z0-9_\-]{40,}", re.I)


def procs_report(limit=25):
    """Top processes by CPU and by memory, each tagged with its lb job (from the
    Nomad environment it inherited). Command lines are cut short and masked."""
    out = []
    hz = os.sysconf("SC_CLK_TCK")
    up = float(read("/proc/uptime", "0 0").split()[0])
    rows = sh("ps -eo pid=,user:16=,pcpu=,rss=,etimes=,args= --sort=-pcpu").splitlines()
    by_mem = sh("ps -eo pid= --sort=-rss").split()[:limit]
    want = {r.split()[0] for r in rows[:limit]} | set(by_mem)
    for r in rows:
        f = r.split(None, 5)
        if len(f) < 6 or f[0] not in want:
            continue
        job = ""
        try:
            env = open(f"/proc/{f[0]}/environ", "rb").read().split(b"\0")
            for e in env:
                if e.startswith(b"NOMAD_JOB_ID="):
                    job = e.split(b"=", 1)[1].decode(errors="replace")[:80]
                    break
        except OSError:
            pass
        out.append({"pid": int(f[0]), "user": f[1], "cpu_pct": float(f[2]), "rss_mb": round(int(f[3]) / 1024),
                    "age_s": int(f[4]), "job": job,
                    "cmd": SECRETISH.sub(lambda m: (m.group(1) or "") + "***", f[5])[:200]})
    return out


def disk_report():
    """Free space per filesystem, and what takes the space (folders >= 50 MB, two
    levels under home, plus /opt /var /tmp). Run at low priority, every 30 min."""
    dfs = []
    for ln in sh("df -BM --output=target,size,used,avail -x tmpfs -x devtmpfs -x squashfs -x overlay -x efivarfs").splitlines()[1:]:
        t, size, used, avail = ln.split()
        dfs.append({"mount": t, "size_mb": int(size[:-1]), "used_mb": int(used[:-1]), "free_mb": int(avail[:-1])})
    tree = []
    for base, depth in (("/home", 3), ("/opt", 2), ("/var", 2), ("/tmp", 1)):
        for ln in sh(f"nice -n 19 ionice -c3 du -xm --max-depth={depth} {base} 2>/dev/null").splitlines():
            try:
                mb, path = ln.split("\t", 1)
            except ValueError:
                continue
            if int(mb) >= 50:
                tree.append({"path": path, "mb": int(mb)})
    tree.sort(key=lambda e: e["path"])
    return {"df": dfs, "tree": tree}


def inspect_report(name, kind, data):
    url = os.environ.get("LB_SCHED_URL")
    if not url:
        return
    try:
        req = urllib.request.Request(f"{url}/inspect/{name}/{kind}", data=json.dumps(data).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=5).read()
    except Exception:
        pass


def main():
    name = socket.gethostname().split(".")[0]
    model, cpu, threads, mem, disk, serial = static()
    last_procs = last_disk = 0.0
    while True:
        addrs, load, temp, cap, ac, avail, free_disk, jobs, up, temps = live()
        report(name, load, temps, cap, ac, avail, free_disk)
        now = time.time()
        try:            # best effort: never let a report take the console screen down
            if now - last_procs >= 60:
                last_procs = now
                inspect_report(name, "procs", {"procs": procs_report()})
            if now - last_disk >= 1800:
                last_disk = now
                inspect_report(name, "disk", disk_report())
        except Exception:
            pass
        try:
            cols = os.get_terminal_size().columns
        except OSError:
            cols = 80
        out = ["", *("  " + r for r in big(name)), "",
               f"  This laptop is:  {name.upper()}", ""]
        out += [f"  {model}",
                f"  {cpu}  ·  {threads} threads  ·  {mem} GB RAM  ·  {disk} SSD",
                f"  S/N {serial}" if serial else "",
                "",
                "  " + "   ".join(addrs),
                f"  ssh {name}.local",
                "",
                f"  load {' '.join(load)}   temp {temp}   battery {cap}% {ac}",
                f"  RAM free {avail:.1f} GB   disk free {free_disk}   jobs running {jobs}",
                f"  up {up}   ·   {time.strftime('%a %d %b %H:%M')}",
                "",
                "  Compute laptop in the home cluster. Log in: Ctrl+Alt+F2."]
        os.write(1, ("\033[?25l\033[H\033[2J" + "\n".join(line[:cols] for line in out) + "\n").encode())
        time.sleep(15)


if __name__ == "__main__":
    main()
