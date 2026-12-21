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
        req = urllib.request.Request(f"{url}/hw/{name}", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=3).read()
    except Exception:
        pass


def main():
    name = socket.gethostname().split(".")[0]
    model, cpu, threads, mem, disk, serial = static()
    while True:
        addrs, load, temp, cap, ac, avail, free_disk, jobs, up, temps = live()
        report(name, load, temps, cap, ac, avail, free_disk)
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
