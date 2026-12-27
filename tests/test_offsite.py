import json, os, shutil, sqlite3, subprocess

import pytest

from lb import offsite

S1, S2 = "20260101-0330", "20260102-0330"


@pytest.fixture
def home(tmp_path, monkeypatch):
    for k, v in dict(CONF="c.json", KEY="key", STATE="state.json", CLOUD="Cloud/", UPLOADED="uploaded").items():
        monkeypatch.setattr(offsite, k, str(tmp_path / v) + ("/" if v.endswith("/") else ""))
    monkeypatch.setenv("RCLONE_CONFIG", str(tmp_path / "rclone.conf"))
    (tmp_path / "Cloud/OneDrive-Me").mkdir(parents=True)
    src = tmp_path / "src"
    src.mkdir()
    make(src, S1)

    def ssh(host, cmd, timeout=60, **kw):       # wombat is up, deb is not
        return subprocess.run(["bash", "-c", cmd if host == "wombat" else "exit 255"], **kw)
    monkeypatch.setattr(offsite, "ssh", ssh)
    monkeypatch.setattr(offsite, "SOURCES", [("wombat", str(src)), ("deb", str(src))])
    return tmp_path


def make(d, stamp):
    for n in ("sched", "ledger"):
        c = sqlite3.connect(d / f"{n}-{stamp}.db")
        c.execute("create table t(x)")
        c.execute("insert into t values(?)", (stamp + n,))
        c.commit()
        c.close()
    (d / f"vapid-{stamp}.pem").write_text("k")


def says(home, code, text=""):
    p = home / "uploaded"
    p.write_text(f"#!/bin/sh\necho '{text}'\nexit {code}\n")
    p.chmod(0o755)


def state(home, name):
    return json.loads((home / "state.json").read_text())[name]


def test_newest_set_needs_both_databases():
    assert offsite.newest_set([f"sched-{S1}.db", f"ledger-{S1}.db", f"sched-{S2}.db"])[0] == S1
    assert offsite.newest_set(["notes.txt"]) is None


def test_expired_keeps_newest_and_ignores_other_files():
    names = [f"{n}-{s}.db.gz" for n in ("sched", "ledger") for s in (S1, S2)] + ["offsite-key.txt", "holiday.jpg"]
    assert offsite.expired(names, 1) == [f"ledger-{S1}.db.gz", f"sched-{S1}.db.gz"]
    assert offsite.expired(names, 2) == [] and offsite.expired(names, 0) == []


rclone = pytest.mark.skipif(not shutil.which("rclone"), reason="needs rclone")


@rclone
def test_own_storage_copy_prune_restore(home):
    offsite.add("nas", ":local:" + str(home / "nas"), 1, True)
    assert offsite.run() == 0 and state(home, "nas")["done"] == S1
    make(home / "src", S2)
    assert offsite.run() == 0
    assert sorted(os.listdir(home / "nas")) == [f"ledger-{S2}.db.gz", f"sched-{S2}.db.gz", f"vapid-{S2}.pem.gz"]
    offsite.restore("nas", str(home / "back"))
    assert sqlite3.connect(home / f"back/sched-{S2}.db").execute("select x from t").fetchone()[0] == S2 + "sched"


@rclone
def test_onedrive_is_encrypted_and_done_only_when_uploaded(home, monkeypatch):
    offsite.add("nas", ":local:" + str(home / "nas"), 7, True)
    offsite.add("od", "OneDrive-Me", 7, False)
    assert (home / "nas/offsite-key.txt").read_text() == (home / "key").read_text()
    says(home, 0)
    assert offsite.run("od") == 0
    assert "done" not in state(home, "od")              # just written: not believed yet
    raw = (home / f"Cloud/OneDrive-Me/lb-backups/vapid-{S1}.pem.gz.bin").read_bytes()
    assert raw.startswith(b"RCLONE")
    t = offsite.time.time() + 700
    monkeypatch.setattr(offsite.time, "time", lambda: t)
    says(home, 1)
    assert offsite.run("od") == 0 and "done" not in state(home, "od")
    says(home, 2, "Code=58")
    assert offsite.run("od") == 1 and "refused" in state(home, "od")["error"]
    says(home, 0)
    assert offsite.run("od") == 0 and state(home, "od")["done"] == S1 and "error" not in state(home, "od")
    offsite.restore("od", str(home / "back"))
    assert (home / f"back/vapid-{S1}.pem").read_text() == "k"


@rclone
def test_signed_out_account_is_not_recreated_and_others_still_run(home):
    offsite.add("od", "OneDrive-Me", 7, False)
    offsite.add("nas", ":local:" + str(home / "nas"), 7, True)
    shutil.rmtree(home / "Cloud/OneDrive-Me")
    assert offsite.run() == 1
    assert "not signed in" in state(home, "od")["error"] and state(home, "nas")["done"] == S1
    assert not (home / "Cloud/OneDrive-Me").exists()


@rclone
def test_damaged_database_is_never_sent(home):
    (home / f"src/sched-{S1}.db").write_bytes(b"SQLite format 3\0" + b"x" * 5000)
    offsite.add("nas", ":local:" + str(home / "nas"), 7, True)
    assert offsite.run() == 1
    assert state(home, "nas")["error"]          # `status` and the alert say why
    assert not (home / "nas").exists()


@rclone
def test_empty_database_is_never_sent(home):
    db = home / f"src/ledger-{S1}.db"           # what backup.yml makes when ledger.sqlite is missing
    db.unlink()
    subprocess.run(["sqlite3", str(home / "missing.sqlite"), f".backup {db}"], check=True)
    assert db.exists()
    offsite.add("nas", ":local:" + str(home / "nas"), 7, True)
    assert offsite.run() == 1
    assert "empty" in state(home, "nas")["error"] and "done" not in state(home, "nas")


def test_alerts_after_three_days(home):
    (home / "c.json").write_text(json.dumps({"nas": {"path": "x:", "keep": 7}}))
    st, day = {}, 86400
    assert offsite.alerts(st, 100 * day) == []
    assert offsite.alerts(st, 102 * day) == []
    assert offsite.alerts(st, 104 * day)[0]["node"] == "nas"
    (home / "state.json").write_text(json.dumps({"nas": {"done_at": 103 * day}}))
    assert offsite.alerts(st, 104 * day) == []


@rclone
def test_key_reaches_own_storage_added_after_the_cloud(home):
    offsite.add("od", "OneDrive-Me", 7, False)
    offsite.add("nas", ":local:" + str(home / "nas"), 7, True)
    assert (home / "nas/offsite-key.txt").read_text() == (home / "key").read_text()


@rclone
def test_onedrive_set_with_a_vanished_file_is_sent_again(home, monkeypatch):
    offsite.add("od", "OneDrive-Me", 7, False)
    says(home, 0)
    assert offsite.run() == 0
    gone = home / f"Cloud/OneDrive-Me/lb-backups/sched-{S1}.db.gz.bin"
    gone.unlink()
    t = offsite.time.time() + 700
    monkeypatch.setattr(offsite.time, "time", lambda: t)
    assert offsite.run() == 1 and "done" not in state(home, "od")
    assert offsite.run() == 0 and gone.exists()
