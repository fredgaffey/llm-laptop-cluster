"""lb-janitor: keep a compute laptop's disk tidy. The laptops are scratch space,
not data stores: what jobs leave behind and download is deleted once unused.

Rules (Fred, Dec 2026):
  normal     once a day: anything unused for MAX_AGE_DAYS (14) goes
  low disk   free < LOW_FREE_GB (50): unused for 2 days goes, oldest first, until
             FREE_TARGET_GB (80) is free
  critical   free < CRITICAL_FREE_GB (20): items marked keep go too, oldest first
  keep       a `.lb-keep` file in a folder keeps it (and everything under it),
             except when critical or untouched for KEEP_MAX_AGE_DAYS (90)
  held       a `.lb-held` file in a folder (or NAME.lb-held next to a file): someone's
             leftovers from a lease (lb/returns.py). Never deleted, however full the disk
Then it tells the scheduler which `--needs` files it remembers seeing are gone.

What it looks at:
  ~/work          each entry is one item (a job's folder): age = newest use inside
  ~/.cache        whole entries (two levels down, or each entry of uv's, pip's,
                  Hugging Face's and torch's stores): all re-downloadable
Never: ~/.cache/ms-playwright and other setup-installed tools, ~/.cache/lb (the
job guard's memory snapshots, cleaned by the guard), anything a running process
has as its working folder or open.

    python3 -m lb.janitor [--dry-run] [--force]    (hourly by lb-janitor.timer)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
import urllib.request

HOME = os.path.expanduser("~")
MAX_AGE_DAYS = 14
LOW_AGE_DAYS = 2
KEEP_MAX_AGE_DAYS = 90
LOW_FREE_GB = 50
FREE_TARGET_GB = 80
CRITICAL_FREE_GB = 20
KEEP_MARK = ".lb-keep"
HELD_MARK = ".lb-held"
PLACES = os.path.join(HOME, ".cache", "lb", "labels.json")     # --needs label -> where its files were seen
NEVER = ("ms-playwright", "lb", "pypoetry/virtualenvs")      # under ~/.cache
STORES = ("uv/archive-v0", "uv/wheels-v5", "uv/sdists-v9", "huggingface/hub",
          "torch/hub", "pip/http-v2", "pip/wheels")          # their entries are the items
STAMP = os.path.join(HOME, ".cache", "lb", "janitor-last")
DAY = 86400


def free_gb(path: str = HOME) -> float:
    return shutil.disk_usage(path).free / 2**30


def last_use(path: str) -> tuple[float, int]:
    """(newest access/change time anywhere inside, total bytes)."""
    try:
        st = os.lstat(path)
    except OSError:
        return 0.0, 0
    newest, size = max(st.st_atime, st.st_mtime), st.st_size
    if os.path.isdir(path) and not os.path.islink(path):
        for root, dirs, files in os.walk(path):
            for name in dirs + files:
                try:
                    s = os.lstat(os.path.join(root, name))
                except OSError:
                    continue
                newest = max(newest, s.st_atime, s.st_mtime)
                size += s.st_size
    return newest, size


def in_use() -> set[str]:
    """Working folders and open files of every running process we can see."""
    used = set()
    for pid in os.listdir("/proc") if os.path.isdir("/proc") else []:
        if not pid.isdigit():
            continue
        for link in ("cwd",):
            try:
                used.add(os.readlink(f"/proc/{pid}/{link}"))
            except OSError:
                pass
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    used.add(os.readlink(f"/proc/{pid}/fd/{fd}"))
                except OSError:
                    pass
        except OSError:
            pass
    return used


def busy(path: str, used: set[str]) -> bool:
    p = path.rstrip("/") + "/"
    return any(u == path or u.startswith(p) for u in used)


def kept(path: str, top: str) -> bool:
    """A .lb-keep in this item or any folder between it and its root."""
    d = path if os.path.isdir(path) else os.path.dirname(path)
    top = top.rstrip("/")
    while True:
        if os.path.exists(os.path.join(d, KEEP_MARK)):
            return True
        if d == top or len(d) <= len(top):
            return False
        d = os.path.dirname(d)


def held(path: str) -> bool:
    """Someone's: a held mark on it, above it or anywhere inside it. Can't tell = held."""
    p = path
    while len(p) > len(HOME):
        if os.path.exists(p + HELD_MARK) or os.path.exists(os.path.join(p, HELD_MARK)):
            return True
        p = os.path.dirname(p)
    if path.endswith(HELD_MARK):
        return True
    bad: list = []
    if os.path.isdir(path) and not os.path.islink(path):
        for _, _, files in os.walk(path, onerror=bad.append):
            if any(f.endswith(HELD_MARK) for f in files):
                return True
    return bool(bad)


def find_labels(labels: list[str], places: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """(where each label's files are, labels whose files were seen before and are gone).
    A job names its labels freely, so a place is the shortest path under ~/work or ~/.cache
    with every word of the label in it (speedasr-model-s4@1f2e -> speedasr-cache/model-s4.tar).
    One never found is in neither: the scheduler forgets it after 14 unused days."""
    paths = []
    for top in ("work", ".cache"):
        base = os.path.join(HOME, top)
        for root, dirs, files in os.walk(base):
            depth = root[len(base):].count(os.sep)
            dirs[:] = [d for d in dirs if not d.startswith("push-")] if depth < 3 else []
            paths += [os.path.join(root, x) for x in dirs + files]
            if len(paths) > 50000:
                break
    words = [(p, set(re.split(r"[/.-]+", p[len(HOME):].lower()))) for p in sorted(paths, key=len)]
    seen, gone = {}, []
    for label in labels:
        p = places.get(label)
        if not (p and os.path.exists(p)):
            want = set(re.split(r"[/.-]+", label.split("@")[0].lower())) - {"", "cache"}
            p = next((q for q, w in words if want and want <= w), None)
        if p:
            seen[label] = p
        elif label in places:
            gone.append(label)
    return seen, gone


def check_labels(url: str | None) -> list[str]:
    """Tell the scheduler which files it believes are here have been deleted."""
    if not url:
        return []

    def ask(body: dict) -> list[str]:
        req = urllib.request.Request(f"{url}/inspect/{os.uname().nodename.split('.')[0]}/labels",
                                     data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
        return json.loads(urllib.request.urlopen(req, timeout=10).read()).get("labels") or []
    try:
        labels = ask({})
        try:
            with open(PLACES) as f:
                places = json.load(f)
        except (OSError, ValueError):
            places = {}
        seen, gone = find_labels(labels, places)
        if gone:
            ask({"gone": gone})
        os.makedirs(os.path.dirname(PLACES), exist_ok=True)
        with open(PLACES + ".new", "w") as f:       # only after the scheduler heard: else asked again next time
            json.dump(seen, f)
        os.replace(PLACES + ".new", PLACES)
        return gone
    except Exception:
        return []


def candidates(now: float) -> list[dict]:
    items = []
    work = os.path.join(HOME, "work")
    if os.path.isdir(work):
        for name in os.listdir(work):
            p = os.path.join(work, name)
            t, size = last_use(p)
            items.append({"path": p, "unit": "work", "age_d": (now - t) / DAY, "bytes": size,
                          "keep": kept(p, work)})
    cache = os.path.join(HOME, ".cache")
    if os.path.isdir(cache):
        # Whole entries, never single files inside one (a half-deleted package in a
        # cache can break the next install): each folder two levels down, or for the
        # content-addressed stores below, each entry in the store.
        units = []
        for top in os.listdir(cache):
            tp = os.path.join(cache, top)
            if top in NEVER or not os.path.isdir(tp) or os.path.islink(tp):
                if os.path.isfile(tp):
                    units.append(tp)
                continue
            for sub in os.listdir(tp):
                sp = os.path.join(tp, sub)
                if f"{top}/{sub}" in NEVER:
                    continue
                if f"{top}/{sub}" in STORES and os.path.isdir(sp):
                    units += [os.path.join(sp, e) for e in os.listdir(sp)]
                else:
                    units.append(sp)
        for p in units:
            t, size = last_use(p)
            items.append({"path": p, "unit": "cache", "age_d": (now - t) / DAY, "bytes": size,
                          "keep": kept(p, cache)})
    for it in items:
        it["held"] = held(it["path"])
    return items


def plan(items: list[dict], free: float, daily: bool) -> tuple[str, list[dict]]:
    if free < CRITICAL_FREE_GB:
        mode = "critical"
    elif free < LOW_FREE_GB:
        mode = "low"
    elif daily:
        mode = "normal"
    else:
        return "skip", []
    out = []
    for it in sorted(items, key=lambda i: -i["age_d"]):          # oldest first
        if it.get("held"):
            continue
        if it["keep"]:
            ok = it["age_d"] >= KEEP_MAX_AGE_DAYS or (mode == "critical" and it["age_d"] >= LOW_AGE_DAYS)
        else:
            ok = it["age_d"] >= (MAX_AGE_DAYS if mode == "normal" else LOW_AGE_DAYS)
        if ok:
            out.append(it)
    if mode in ("low", "critical"):                               # only as much as needed
        need = (FREE_TARGET_GB - free) * 2**30
        cut, got = [], 0
        for it in out:
            if got >= need:
                break
            cut.append(it)
            got += it["bytes"]
        out = cut
    return mode, out


def remove(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            os.remove(path)
        except OSError:
            pass


def prune_empty(root: str) -> None:
    for d, dirs, files in os.walk(root, topdown=False):
        if d != root and not dirs and not files and not os.path.basename(d).startswith(".lb"):
            try:
                os.rmdir(d)
            except OSError:
                pass


def orphan_snapshots(url: str | None, dry_run: bool) -> list[str]:
    """Memory snapshots (~/.cache/lb/snap/<job>) whose job lb-sched says is over:
    remove them. Only ones untouched for 30 min and with no live process."""
    root = os.path.join(HOME, ".cache", "lb", "snap")
    if not url or not os.path.isdir(root):
        return []
    now, ids = time.time(), []
    for d in os.listdir(root):
        p = os.path.join(root, d)
        if not os.path.isdir(p) or now - os.path.getmtime(p) < 1800:
            continue
        try:
            os.kill(int(open(os.path.join(p, "pid")).read()), 0)
            continue                                   # its job is still running
        except (OSError, ValueError):
            pass
        ids.append(d)
    if not ids:
        return []
    try:
        name = os.uname().nodename.split(".")[0]
        req = urllib.request.Request(f"{url}/inspect/{name}/snapdirs", data=json.dumps({"jobs": ids}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        drop = json.loads(urllib.request.urlopen(req, timeout=10).read()).get("drop") or []
    except Exception:
        return []
    for d in drop:
        if d in ids and not dry_run:
            shutil.rmtree(os.path.join(root, d), ignore_errors=True)
    return [d for d in drop if d in ids]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lb-janitor")
    ap.add_argument("--dry-run", action="store_true", help="list what would go; delete nothing")
    ap.add_argument("--force", action="store_true", help="run the daily pass now")
    args = ap.parse_args(argv)
    now = time.time()
    try:
        daily = args.force or now - os.path.getmtime(STAMP) > 20 * 3600
    except OSError:
        daily = True
    free = free_gb()
    items = candidates(now)
    mode, todo = plan(items, free, daily)
    used = in_use() if todo else set()
    todo = [it for it in todo if not busy(it["path"], used)]
    if not args.dry_run:
        for it in todo:
            if not held(it["path"]):               # marked since the list was made
                remove(it["path"])
        if mode != "skip":
            prune_empty(os.path.join(HOME, ".cache"))
            os.makedirs(os.path.dirname(STAMP), exist_ok=True)
            open(STAMP, "w").close()
    report = {"at": now, "mode": mode, "dry_run": args.dry_run, "free_gb_before": round(free, 1),
              "free_gb_after": round(free_gb(), 1), "deleted": len(todo),
              "deleted_mb": round(sum(i["bytes"] for i in todo) / 2**20),
              "biggest": [{"path": i["path"], "mb": round(i["bytes"] / 2**20), "age_d": round(i["age_d"], 1)}
                          for i in sorted(todo, key=lambda i: -i["bytes"])[:15]]}
    url = os.environ.get("LB_SCHED_URL")
    report["held"] = [{"path": i["path"], "mb": round(i["bytes"] / 2**20)} for i in items if i["held"]][:50]
    report["labels_gone"] = check_labels(url) if mode != "skip" and not args.dry_run else []
    report["snapshots_removed"] = orphan_snapshots(url, args.dry_run)
    print(json.dumps(report, indent=1))
    if url and mode != "skip" and not args.dry_run:
        try:
            name = os.uname().nodename.split(".")[0]
            req = urllib.request.Request(f"{url}/inspect/{name}/janitor", data=json.dumps(report).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=5).read()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
