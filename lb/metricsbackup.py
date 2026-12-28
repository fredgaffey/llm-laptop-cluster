#!/usr/bin/env python3
"""Backup of the measurement database, pulled by deb (setup/metrics.yml, hourly timer).

    python3 -m lb.metricsbackup pull                       when the last good one is over 20 h old
    python3 -m lb.metricsbackup restore DEST [--stamp S]   a working database folder from a backup

Made for a slow link: finished files are sent once, the live database only where its blocks
changed since the last copy, all compressed, and a broken transfer carries on where it stopped.
Every file is checked against the checksum wombat recorded before the backup counts as good.
DEST/parquet holds the files, DEST/<stamp>/ each generation: the last 14, and the first of each
month for a year. A file goes only when no kept generation lists it.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request

from lb.metricsdb import fsync, sha256

EVERY_S = 20 * 3600
KEEP, KEEP_MONTHS = 14, 12
# -I: always compare the contents; same size and time doesn't mean same database
RSYNC = ["rsync", "-t", "-I", "-z", "--partial", "--inplace", "--timeout=120", "--bwlimit=2000"]


def run(cmd: list[str]) -> str:
    return subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=6 * 3600).stdout


class Backup:
    def __init__(self, dest: str, src: str = "wombat:/var/lib/lb-metrics", run=run):
        self.dest, self.src, self.run = os.path.realpath(os.path.expanduser(dest)), src, run
        os.makedirs(self.dest + "/parquet", exist_ok=True)

    def stamps(self) -> list[str]:
        return sorted(os.path.basename(os.path.dirname(p)) for p in glob.glob(f"{self.dest}/[0-9]*/manifest.json"))

    def manifest(self, stamp: str) -> dict:
        with open(f"{self.dest}/{stamp}/manifest.json") as f:
            return json.load(f)

    def newest(self) -> str:
        host, _, path = self.src.rpartition(":")
        out = self.run([*(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", host] if host else []), "ls", f"{path}/snap"])
        got = sorted(x for x in out.split() if x[:1].isdigit())
        if not got:
            raise OSError("wombat has no snapshot yet")
        return got[-1]

    def fetch(self, what: str, to: str) -> None:
        self.run([*RSYNC, "--no-whole-file", f"{self.src}/{what}", to])

    def pull(self) -> dict:
        stamp = self.newest()
        if stamp in self.stamps():
            return {"snapshot": stamp, "new": False, **self.size(stamp)}
        inc = self.dest + "/incoming"
        os.makedirs(inc, exist_ok=True)
        self.fetch(f"snap/{stamp}/manifest.json", inc + "/manifest.json")
        with open(inc + "/manifest.json") as f:
            m = json.load(f)
        for f in m["files"]:                    # finished files never change: only new or damaged ones
            p = f"{self.dest}/parquet/{f['path']}"
            if not (os.path.exists(p) and os.path.getsize(p) == f["bytes"] and sha256(p) == f["sha256"]):
                self.fetch(f"parquet/{f['path']}", p + ".part")
                if sha256(p + ".part") != f["sha256"]:
                    os.unlink(p + ".part")
                    raise OSError(f"{f['path']}: arrived damaged, will be sent again")
                os.replace(p + ".part", p)
        old = self.stamps()
        if old and not os.path.exists(inc + "/live.db"):        # start from the last copy: only changes travel
            shutil.copyfile(f"{self.dest}/{old[-1]}/live.db", inc + "/live.db")
        self.fetch(f"snap/{stamp}/live.db", inc + "/live.db")
        if sha256(inc + "/live.db") != m["live_sha256"]:
            os.unlink(inc + "/live.db")
            raise OSError("live.db arrived damaged, will be sent again")
        c = sqlite3.connect(inc + "/live.db")
        ok = c.execute("PRAGMA quick_check").fetchone()[0]
        c.close()
        if ok != "ok":
            raise OSError("live.db fails SQLite's own check")
        fsync(inc + "/live.db")
        os.rename(inc, f"{self.dest}/{stamp}")
        self.prune()
        return {"snapshot": stamp, "new": True, **self.size(stamp)}

    def size(self, stamp: str) -> dict:
        m = self.manifest(stamp)
        return {"files": len(m["files"]) + 1, "bytes": sum(f["bytes"] for f in m["files"]) + os.path.getsize(f"{self.dest}/{stamp}/live.db")}

    def prune(self) -> None:
        all_ = self.stamps()
        first = {}
        for s in all_:
            first.setdefault(s[:6], s)
        keep = set(all_[-KEEP:]) | set(sorted(first.values())[-KEEP_MONTHS:])
        for s in set(all_) - keep:
            shutil.rmtree(f"{self.dest}/{s}")
        used = {f["path"] for s in keep for f in self.manifest(s)["files"]}
        for p in glob.glob(self.dest + "/parquet/*.parquet"):
            if os.path.basename(p) not in used:
                os.unlink(p)

    def restore(self, to: str, stamp: str | None = None) -> dict:
        """A database folder that lb-metrics can start on, every file checked on the way."""
        stamp = stamp or self.stamps()[-1]
        m = self.manifest(stamp)
        if os.path.exists(to) and os.listdir(to):
            raise ValueError(f"{to} isn't empty")
        os.makedirs(to + "/parquet", exist_ok=True)
        for src, dst, digest in [(f"{stamp}/live.db", "live.db", m["live_sha256"])] + \
                [(f"parquet/{f['path']}", f"parquet/{f['path']}", f["sha256"]) for f in m["files"]]:
            shutil.copyfile(f"{self.dest}/{src}", f"{to}/{dst}")
            if sha256(f"{to}/{dst}") != digest:
                raise OSError(f"{src}: damaged in the backup; try an older --stamp")
        return {"snapshot": stamp, "files": len(m["files"]) + 1}


def main() -> int:
    ap = argparse.ArgumentParser(prog="lb-metrics-backup")
    ap.add_argument("cmd", choices=["pull", "restore"])
    ap.add_argument("to", nargs="?")
    ap.add_argument("--dir", default="~/backups/lb-metrics")
    ap.add_argument("--stamp")
    ap.add_argument("--src", default="wombat:/var/lib/lb-metrics")
    ap.add_argument("--report", default=os.environ.get("LB_METRICS_URL"))
    a = ap.parse_args()
    b = Backup(a.dir, a.src)
    if a.cmd == "restore":
        print(b.restore(a.to, a.stamp))
        return 0
    good = b.dest + "/last-good"
    if os.path.exists(good) and time.time() - os.path.getmtime(good) < EVERY_S:
        return 0
    res = b.pull()
    if a.report:
        urllib.request.urlopen(urllib.request.Request(a.report + "/backup-ok", data=json.dumps(res).encode(), method="POST"), timeout=60).read()
    with open(good, "w") as f:
        json.dump(res, f)
    print(res)
    return 0


if __name__ == "__main__":
    sys.exit(main())
