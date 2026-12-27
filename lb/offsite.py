#!/usr/bin/env python3
"""Copies of the cluster's nightly databases on storage outside the cluster: the NAS and any OneDrive account.

Runs on the Mac (launchd lb.offsite, hourly). wombat makes the backups (setup/backup.yml); this takes the newest
set (from wombat, else deb), gzips it, sends it to every destination, reads it back and compares sha256.

  python3 -m lb.offsite status            what each destination has
  python3 -m lb.offsite run               copy now whatever is missing
  python3 -m lb.offsite accounts          OneDrive accounts signed in on this Mac
  python3 -m lb.offsite add NAME DEST [KEEP]
      DEST: OneDrive-Personal (a name from `accounts`), or any rclone path (mynas:Share/folder, myremote:folder).
      OneDrive and other cloud copies are encrypted (rclone crypt); add --plain for storage you own, like the NAS.
  python3 -m lb.offsite remove NAME       stop using it (files already there stay)
  python3 -m lb.offsite restore NAME DIR  newest set back, unpacked (then setup/RESTORE-wombat-db.md)

Destinations: ~/.config/lb/offsite.json. Encryption key: ~/.config/lb/offsite-key; without it cloud copies are unreadable.
"""
import fcntl, gzip, hashlib, json, os, re, secrets, shutil, sqlite3, subprocess, sys, tempfile, time

HOME = os.path.expanduser("~")
CONF = HOME + "/.config/lb/offsite.json"
KEY = HOME + "/.config/lb/offsite-key"
STATE = HOME + "/.cache/lb/offsite.json"
CLOUD = HOME + "/Library/CloudStorage/"
UPLOADED = HOME + "/.local/share/lb/file-uploaded"      # setup/files/file-uploaded.swift
SOURCES = [("wombat", "/var/backups/lb"), ("deb", "backups/lb")]
NAME = re.compile(r"^(sched|ledger|vapid)-(\d{8}-\d{4})\.(db|pem)$")
STALE_S = 3 * 86400


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump(data, f, indent=1)
    os.replace(path + ".tmp", path)


def log(*a):
    print(time.strftime("%F %T"), *a, flush=True)


def rclone(*args, timeout=3600, **kw):
    exe = shutil.which("rclone") or "/opt/homebrew/bin/rclone"
    return subprocess.run([exe, *args, "--contimeout", "20s", "--timeout", "2m", "--retries", "2"],
                          capture_output=True, timeout=timeout, **kw)


def need(r, what):
    if r.returncode:
        raise RuntimeError(f"{what}: {r.stderr.decode(errors='replace').strip()[-300:]}")
    return r.stdout


def ssh(host, cmd, timeout=60, **kw):
    return subprocess.run(["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, cmd],
                          timeout=timeout, **kw)


def newest_set(names):
    """(stamp, [files]) of the newest stamp that has both databases, or None."""
    sets = {}
    for n in names:
        m = NAME.match(n)
        if m:
            sets.setdefault(m[2], {})[m[1]] = n
    full = [s for s, f in sets.items() if {"sched", "ledger"} <= set(f)]
    return (max(full), sorted(sets[max(full)].values())) if full else None


def expired(names, keep):
    """Files of all but the newest `keep` sets. Only ever names this tool wrote."""
    by = {}
    for n in names:
        m = re.match(r"^(?:sched|ledger|vapid)-(\d{8}-\d{4})\.(?:db|pem)\.gz$", n)
        if m:
            by.setdefault(m[1], []).append(n)
    return sorted(f for s in sorted(by)[:-keep] for f in by[s]) if keep > 0 else []


def find_source():
    best = None
    for host, path in SOURCES:
        try:
            r = ssh(host, f"ls {path}", capture_output=True, text=True)
        except subprocess.TimeoutExpired:
            continue
        s = newest_set(r.stdout.split()) if r.returncode == 0 else None
        if s and (best is None or s[0] > best[2]):
            best = (host, path, *s)
    return best


def fetch(host, path, files, stage):
    """Compressed on the far side, so little crosses the network. Each database must open and pass its own check here."""
    for f in files:
        gz = os.path.join(stage, f + ".gz")
        with open(gz, "wb") as out:
            if ssh(host, f"nice gzip -c {path}/{f}", timeout=1800, stdout=out).returncode:
                raise RuntimeError(f"could not fetch {f} from {host}")
        if f.endswith(".db"):
            with tempfile.NamedTemporaryFile(dir=stage) as t:
                with gzip.open(gz) as z:
                    shutil.copyfileobj(z, t, 1 << 20)
                t.flush()
                db = sqlite3.connect(f"file:{t.name}?mode=ro&immutable=1", uri=True)
                ok = db.execute("pragma quick_check").fetchone()[0]
                if ok == "ok" and not db.execute("select count(*) from sqlite_master").fetchone()[0]:
                    ok = "empty, no tables"
                db.close()
            if ok != "ok":
                raise RuntimeError(f"{f} is damaged: {ok}")


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def send(dest, stage):
    files = sorted(os.listdir(stage))
    if dest.get("folder"):                      # OneDrive folder: the account must still be there, never recreate it
        root = CLOUD + dest["folder"]
        if not os.path.isdir(root):
            raise RuntimeError(f"{dest['folder']} is not signed in on this Mac")
        os.makedirs(root + "/lb-backups", exist_ok=True)
    need(rclone("copy", stage, dest["path"], "--no-traverse"), "copy")
    got = need(rclone("hashsum", "sha256", dest["path"], "--download", "--include", f"*{stamp_of(files)}*"), "read-back")
    back = {l[66:]: l[:64] for l in got.decode().splitlines()}
    bad = [f for f in files if back.get(f) != sha(os.path.join(stage, f))]
    if bad:
        raise RuntimeError(f"read-back differs: {bad}")
    old = expired(need(rclone("lsf", dest["path"]), "list").decode().splitlines(), dest["keep"])
    for f in old:
        need(rclone("deletefile", dest["path"] + ("" if dest["path"].endswith(":") else "/") + f), "prune")


def stamp_of(files):
    return re.search(r"\d{8}-\d{4}", files[0])[0]


class Gone(RuntimeError):
    """A copy is no longer where it was put: send it again."""


def uploaded(dest, stamp, sent_at, now, count=1):
    """For a OneDrive folder: has this set reached the cloud? Raises if OneDrive refused it.
    Not asked for the first 10 minutes: until OneDrive has tried, it can say "uploaded" about a file it hasn't sent."""
    if now - sent_at < 600:
        return False
    d = CLOUD + dest["folder"] + "/lb-backups"
    files = [os.path.join(d, f) for f in os.listdir(d) if stamp in f]
    if len(files) < count:
        raise Gone(f"the copy is gone from the OneDrive folder ({len(files)} of {count} files left)")
    r = subprocess.run([UPLOADED, *files], capture_output=True, text=True, timeout=60)
    if r.returncode == 2:
        raise RuntimeError(f"OneDrive refused the upload; is the account full? ({r.stdout.strip()[:120]})")
    return r.returncode == 0


def run(only=None):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    lock = open(STATE + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0
    dests, st, bad = load(CONF, {}), load(STATE, {}), 0
    if only and only not in dests:
        sys.exit(f"no destination called {only}")
    src = find_source()
    if src is None:
        log("no backup source reachable (wombat, deb)")
        return 1
    host, path, stamp, files = src
    names = [n for n in dests if not only or n == only]
    todo = [n for n in names if st.get(n, {}).get("sent") != stamp]
    with tempfile.TemporaryDirectory(prefix="lb-offsite-") as stage:
        lost = None
        if todo:
            try:
                fetch(host, path, files, stage)
            except (RuntimeError, OSError, EOFError, sqlite3.Error, subprocess.TimeoutExpired) as e:
                lost = f"nothing to copy: {e}"
        for n in names:
            s = st.setdefault(n, {})
            try:
                if n in todo:
                    if lost:
                        raise RuntimeError(lost)
                    send(dests[n], stage)
                    s.update(sent=stamp, sent_at=time.time(), files=len(files))
                    log(f"{n}: {stamp} copied and read back")
                if s.get("done") != stamp and (not dests[n].get("folder") or uploaded(dests[n], stamp, s["sent_at"], time.time(), s.get("files", 1))):
                    s.update(done=stamp, done_at=time.time())
                    log(f"{n}: {stamp} safe")
                s.pop("error", None)
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
                bad += 1
                s["error"] = str(e)[:300]
                if isinstance(e, Gone):
                    s.pop("sent", None)
                log(f"{n}: {s['error']}")
            save(STATE, st)
    return 1 if bad else 0


def alerts(st, now):
    """For lb.alertwatch: one alert per destination without a finished copy for 3 days. st keeps when we first looked."""
    out, state, first = [], load(STATE, {}), st.setdefault("offsite_since", {})
    dests = load(CONF, {})
    for n in list(first):
        if n not in dests:
            del first[n]
    for n in dests:
        s = state.get(n, {})
        last = s.get("done_at") or first.setdefault(n, now)
        if now - last > STALE_S:
            out.append({"node": n, "kind": "backup", "level": "warning",
                        "text": f"No finished backup of the cluster databases on {n} for {int((now - last) // 86400)} days"
                                + (f": {s['error']}" if s.get("error") else ".") + " See python3 -m lb.offsite status"})
    return out


def accounts():
    return sorted(d for d in os.listdir(CLOUD) if d.startswith("OneDrive"))


def key():
    if not os.path.exists(KEY):
        os.makedirs(os.path.dirname(KEY), exist_ok=True)
        with os.fdopen(os.open(KEY, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(secrets.token_urlsafe(32) + "\n")
    return open(KEY).read().strip()


def add(name, dest, keep, plain):
    if not re.match(r"^[a-z0-9][a-z0-9-]*$", name):
        sys.exit("name: lower-case letters, digits and dashes")
    folder = dest if dest in accounts() else None
    target = CLOUD + folder + "/lb-backups" if folder else dest
    if not folder and ":" not in dest:
        sys.exit(f"{dest}: not an rclone path, and not one of {accounts()}")
    if folder and plain:
        sys.exit("cloud copies are always encrypted")
    if not plain:
        crypt = "lb-offsite-" + name
        hidden = need(rclone("obscure", "-", input=key().encode()), "obscure").decode().strip()
        need(rclone("config", "create", crypt, "crypt", "remote=" + target, "password=" + hidden,
                    "filename_encryption=off", "directory_name_encryption=false", "--no-obscure"), "config")
        target = crypt + ":"
    conf = load(CONF, {})
    if not plain:                               # the key must outlive this Mac: keep a copy on our own storage
        safe = [d["path"] for d in conf.values() if d.get("plain")]
        for p in safe:
            need(rclone("copyto", KEY, p + ("" if p.endswith(":") else "/") + "offsite-key.txt"), "key copy")
        print("key copied to your own storage" if safe else f"WARNING: the only copy of the key is {KEY}; save it elsewhere")
    elif os.path.exists(KEY):                   # cloud copies came first: their key belongs here too
        need(rclone("copyto", KEY, target + ("" if target.endswith(":") else "/") + "offsite-key.txt"), "key copy")
        print("key copied there")
    conf[name] = {"path": target, "keep": keep, **({"folder": folder} if folder else {}), **({"plain": True} if plain else {})}
    save(CONF, conf)
    print(f"added {name}; first copy: python3 -m lb.offsite run {name}")


def status():
    st = load(STATE, {})
    for n, d in load(CONF, {}).items():
        s = st.get(n, {})
        what = "nothing yet" if not s.get("sent") else f"{s['sent']} safe" if s.get("done") == s["sent"] else \
            f"{s['sent']} copied, waiting for OneDrive to upload it (last finished: {s.get('done', 'none')})"
        print(f"{n:20} {what}; keeps {d['keep']} nights; {d.get('folder') or d['path']}"
              + (f"\n{'':20} LAST ERROR: {s['error']}" if s.get("error") else ""))


def restore(name, out):
    d = load(CONF, {})[name]
    names = need(rclone("lsf", d["path"]), "list").decode().splitlines()
    s = newest_set([n[:-3] for n in names if n.endswith(".gz")])
    if not s:
        sys.exit("no complete set there")
    os.makedirs(out, mode=0o700, exist_ok=True)
    need(rclone("copy", d["path"], out, "--include", f"*{s[0]}*"), "copy")
    for f in s[1]:
        gz = os.path.join(out, f + ".gz")
        with gzip.open(gz) as z, open(os.path.join(out, f), "wb") as o:
            shutil.copyfileobj(z, o, 1 << 20)
        os.remove(gz)
    print(f"{s[0]}: {', '.join(s[1])} in {out}")


def main(a):
    plain = "--plain" in a
    a = [x for x in a if x != "--plain"]
    cmd = a[0] if a else "status"
    if cmd == "run":
        return run(*a[1:2])
    if cmd == "status":
        return status()
    if cmd == "accounts":
        return print("\n".join(accounts()))
    if cmd == "add" and len(a) in (3, 4):
        return add(a[1], a[2], int(a[3]) if len(a) == 4 else 7, plain)
    if cmd == "remove" and len(a) == 2:
        conf = load(CONF, {})
        conf.pop(a[1])
        return save(CONF, conf)
    if cmd == "restore" and len(a) == 3:
        return restore(a[1], a[2])
    sys.exit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
