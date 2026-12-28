"""A released laptop goes back to the pool by itself, held folders and all (lb/returns.py);
memory is booked tighter and a memory kill is run again once; stale file labels are dropped."""
import json
import os
import shutil
import subprocess
import time
from unittest import mock

import pytest

from lb import clusterview, janitor, returns, sched
from lb import lease as L
from tests.test_lease import BASE
from tests.test_sched_service import FakeNomad, nomad_node

look = returns.look                    # conftest turns the background one off
GB = 1024


def out(state=BASE, held="", health="ts-ok\n300\n"):
    return f"#### held\n{held}#### health\n{health}#### state\n{state}#### end\nprobe-ok\n"


@pytest.fixture
def hub(tmp_path):
    nomad = FakeNomad([nomad_node("emu", 6, 14250, 7000), nomad_node("possum", 4, 4000, 15000)])
    orig = nomad._req

    def req(method, path, body=None, timeout=10):
        for n in nomad.nodes:
            if method == "POST" and n["ID"] in path:
                if "/drain" in path:
                    n["Drain"] = body.get("DrainSpec") is not None
                if "/eligibility" in path:
                    n["SchedulingEligibility"] = body["Eligibility"]
                return {}
        return orig(method, path, body, timeout)
    nomad._req = req
    with mock.patch.object(sched, "load_speeds", return_value={}):
        s = sched.Scheduler(str(tmp_path / "db"), nomad)
    return s


def released(hub, state=None, base=BASE):
    hub.lease({"node": "emu", "reason": "tests", "owner": "agentA", "seconds": 86400}, "t")
    if base:
        hub.put_baseline("emu", base)
    hub.db().execute("UPDATE leases SET state='leased'")
    return hub.release("emu", state)["id"]


def run(hub, lid, text=None, **p):
    with mock.patch.object(hub, "probe", return_value={"ok": True, "output": text, **p}):
        look(hub, lid)
    return hub.db().execute("SELECT * FROM leases WHERE id=?", (lid,)).fetchone()


def kinds(hub):
    return {a["kind"]: a for a in hub.alerts() if a["kind"].startswith("lease")}


# ------------------------------------------------------------------ release -> pool
def test_goes_back_with_held_folders_packages_and_services(hub):
    state = BASE.replace("nomad\n", "nomad\nffmpeg\n", 1).replace(
        "### ports\n", "### ports\n0.0.0.0:8080\n").replace("/etc/hosts aaaa", "/etc/hosts aaaa\n/etc/ffmpeg.conf ffff")
    r = run(hub, released(hub, "dirty"), out(state, "held vm-images\nheld notes.txt\n"))
    assert r["state"] == "ready" and r["restored"] and "held for agentA: vm-images, notes.txt" in r["note"]
    assert hub.nomad.nodes[0]["SchedulingEligibility"] == "eligible" and not kinds(hub)
    # the same owner can carry on later: a plain new lease
    assert hub.lease({"node": "emu", "owner": "agentA", "reason": "more"}, "t")["state"] == "draining"


@pytest.mark.parametrize("change,word", [
    (("6.8.0-50-generic", "6.11.0-custom"), "kernel"), (("vm.swappiness = 60", "vm.swappiness = 1"), "kernel settings"),
    (("### cron\n", "### cron\nroot: * * * * * /x\n"), "scheduled jobs"), (("fred:1000", "bob:1001:/:/bin/sh\nfred:1000"), "users"),
    (("nomad.hcl bbbb", "nomad.hcl zzzz"), "system files"), (("git-annex\n", ""), "packages removed"),
    (("noble main", "noble main\ndeb http://ppa.example x main"), "package sources")])
def test_what_could_break_jobs_waits_for_a_person_and_alerts_once(hub, change, word):
    lid = released(hub)
    r = run(hub, lid, out(BASE.replace(*change)))
    assert r["state"] == "dirty" and word in r["needs"]
    assert hub.nomad.nodes[0]["SchedulingEligibility"] == "ineligible"
    assert word in kinds(hub)["lease"]["text"] and "Needs a person" in hub.leases_view()[0]["title"]
    with mock.patch.object(hub, "push_all") as push:
        now = time.time()
        hub.alert_tick(now)
        hub.alert_tick(now + 5 * 3600)
        assert push.call_count == 1
    # put right by hand: the next look takes it back and the alert goes
    assert run(hub, lid, out())["state"] == "ready" and not kinds(hub)


def test_owner_said_clean_is_trusted_but_health_still_counts(hub):
    lid = released(hub, "clean", base=None)
    assert "GB free" in run(hub, lid, out("", health="ts-ok\n5\n"))["needs"]
    assert run(hub, lid, out(""))["state"] == "ready"


def test_wipe_and_no_baseline_need_a_person(hub):
    lid = released(hub, base=None)
    assert "nothing was recorded" in run(hub, lid, out())["needs"]
    hub.db().execute("UPDATE leases SET owner_state='wipe'")
    hub.step()
    assert hub.lease_row("emu")["state"] == "needs-reinstall" and "reinstall" in kinds(hub)["lease"]["text"]


def test_laptop_vanishes_during_the_check_then_comes_back(hub):
    lid = released(hub)
    hub.step()

    def gone(*a, **k):
        hub.nomad.nodes[0]["Status"] = "down"
        raise OSError("connection lost")
    with mock.patch.object(hub, "probe", side_effect=gone):
        look(hub, lid)
    r = hub.lease_row("emu")
    assert r["state"] == "dirty" and r["needs"] is None and "connection lost" in r["note"]
    for _ in range(4):                                   # still off: the DOWN alert covers it, no second one
        hub.step()
        look(hub, lid)
    assert hub.lease_row("emu")["state"] == "dirty" and "lease" not in kinds(hub)
    hub.nomad.nodes[0]["Status"] = "ready"
    assert run(hub, lid, out())["state"] == "ready"


def test_vanishes_between_the_check_and_ready(hub):
    lid = released(hub)

    def probe(*a, **k):
        hub.nomad.nodes[0]["Status"] = "down"
        return {"ok": True, "output": out()}
    with mock.patch.object(hub, "probe", side_effect=probe):
        look(hub, lid)
    assert hub.lease_row("emu")["state"] == "dirty"


def test_laptop_on_but_check_keeps_failing_tells_a_person(hub):
    lid = released(hub)
    hub.step()
    for i in range(returns.TRIES):
        assert not kinds(hub)
        run(hub, lid, ok=False, error="probe job did not finish in time")
    assert "did not finish" in kinds(hub)["lease"]["text"]


def test_hub_or_mac_stopped_halfway(hub):
    lid = released(hub)
    hub.set_state(hub.lease_row("emu"), "restoring", note=returns.LOOKING)       # the hub died in its look
    returns.tick(hub, time.time())
    assert hub.lease_row("emu")["state"] == "dirty"
    hub.restoring("emu")                                                          # a restore run from the Mac
    returns.tick(hub, time.time() + 3600)
    assert hub.lease_row("emu")["state"] == "restoring"
    returns.tick(hub, time.time() + returns.STUCK_S + 60)
    assert hub.lease_row("emu")["state"] == "dirty"
    with mock.patch.object(returns, "look") as again:
        hub._returning.clear()
        returns.tick(hub, time.time())
        time.sleep(0.1)
        again.assert_called_once_with(hub, lid)


def test_a_restore_started_during_the_check_wins(hub):
    lid = released(hub)

    def probe(*a, **k):
        hub.restoring("emu")
        return {"ok": True, "output": out()}
    with mock.patch.object(hub, "probe", side_effect=probe):
        look(hub, lid)
    assert hub.lease_row("emu")["state"] == "restoring"


def test_look_runs_through_a_real_probe_job(hub):
    lid = released(hub)
    submit = hub.nomad.submit

    def go(job):
        submit(job)
        hub.nomad.start(job["Job"]["ID"])
        hub.nomad.end(job["Job"]["ID"])
    with mock.patch.object(hub.nomad, "submit", side_effect=go), \
            mock.patch.object(hub.nomad, "raw", return_value=out().encode()):
        look(hub, lid)
    assert hub.lease_row("emu") is None and hub.nomad.purged


@pytest.mark.skipif(subprocess.run(["bash", "-c", "find . -maxdepth 0 -newerct @0"], capture_output=True).returncode != 0
                    or not shutil.which("getent"), reason="needs GNU find and getent (the laptops have them)")
def test_mark_script_holds_what_changed(tmp_path):
    work = tmp_path / "work"
    (work / "old").mkdir(parents=True)
    time.sleep(1.1)
    since = int(time.time())
    time.sleep(1.1)
    (work / "new dir").mkdir()
    (work / "f.bin").write_text("x")
    s = "WHO=me\n" + returns.MARK_SCRIPT.replace("@SINCE", f"@{since}")
    r = subprocess.run(["bash", "-c", s], env={**os.environ, "HOME": str(tmp_path)}, capture_output=True, text=True)
    assert sorted(r.stdout.splitlines()) == ["held f.bin", "held new dir"], r.stderr
    assert (work / "new dir/.lb-held").read_text() == "me\n" and not (work / "old/.lb-held").exists()


def test_command_is_valid_bash_and_clean_marks_nothing(hub):
    released(hub, "dirty")
    r = hub.lease_row("emu")
    for r in (r, {**dict(r), "owner_state": "clean"}):
        c = returns.command(r)
        assert subprocess.run(["bash", "-n"], input=c, text=True, capture_output=True).returncode == 0
        assert ("find" in c.split("#### health")[0]) == (r["owner_state"] != "clean")


def test_restore_keeps_the_data_of_removed_packages():
    with mock.patch.object(sched, "api", return_value={"text": BASE}), mock.patch.object(L, "ssh") as ssh, \
            mock.patch.object(L, "snapshot", return_value=BASE.replace("nomad\n", "nomad\npostgresql\n", 1)), \
            mock.patch.object(L.subprocess, "call", return_value=0), mock.patch.object(L, "check_and_ready", return_value=True):
        ssh.return_value = mock.Mock(returncode=0)
        assert L.restore("emu")
    assert "remove postgresql" in ssh.call_args[0][1] and "purge" not in ssh.call_args[0][1]


# ------------------------------------------------------------------ unused leases
def test_unused_lease_warns_early_and_keeps_the_laptop(hub):
    hub.lease({"node": "emu", "reason": "x", "owner": "a", "seconds": 86400}, "t")
    hub.db().execute("UPDATE leases SET state='leased', created=created-90000")
    hub.step()
    hub.put_hw("emu", {"load1": 0.1, "logins": 1})
    assert not kinds(hub)
    hub.db().execute("UPDATE leases SET active=active-20000")
    hub.put_hw("emu", {"load1": 0.1, "logins": 0})
    assert "nobody has used it" in kinds(hub)["lease-idle"]["text"]
    assert hub.lease_row("emu")["state"] == "leased" and hub.leases_view()[0]["idle_s"] > 19000
    hub.put_hw("emu", {"load1": 0.1})                    # an older report without logins: no false warning
    assert not kinds(hub)


# ------------------------------------------------------------------ memory
def past(hub, kind, peaks, mem=8000):
    for i, p in enumerate(peaks):
        hub.db().execute("INSERT INTO jobs (id, kind, state, mem, peak_mb, finished) VALUES (?,?,'done',?,?,?)",
                         (f"{kind}-{i}", kind, mem, p, float(i + 1)))


def test_booking_is_the_highest_of_the_last_ten_peaks(hub):
    past(hub, "fea", [7000] + [1000] * 9 + [1200])       # the 7000 is 11 runs ago
    assert hub.mem_fit("fea") == int(1200 * 1.25) + 128 and hub.mem_fit("new") is None
    hub.db().execute("INSERT INTO jobs (id, kind, state, mem, finished, error) VALUES ('k','fea','failed',4000,?,?)",
                     (time.time(), sched.OOM_ERROR + " 4000 MB"))
    assert hub.mem_fit("fea") == int(4000 * 1.25) + 128


def test_tighter_booking_ignores_one_odd_run_and_unknown_kinds_book_all(hub, monkeypatch):
    monkeypatch.setattr(sched, "MEM_FIT_SHARE", 0.9)      # off by default
    monkeypatch.setattr(sched, "MEM_FIT_MARGIN", 1.15)
    past(hub, "fea", [1000] * 19 + [7000])
    assert hub.mem_fit("fea") == 1278 and hub.mem_fit("new") is None
    a = hub.enqueue({"command": ["x"], "kind": "fea", "mem": 5000}, "t")["id"]
    b = hub.enqueue({"command": ["x"], "kind": "new", "mem": 5000}, "t")["id"]
    hub.step()
    got = {r["id"]: (r["mem"], r["mem_book"]) for r in hub.db().execute("SELECT * FROM jobs WHERE state='dispatched'")}
    assert got == {a: (5000, 1278), b: (5000, 5000)}


def end(hub, jid, stderr, code=137):
    r = hub.db().execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    hub.nomad.start(r["nomad_id"])
    hub.nomad.end(r["nomad_id"], code)
    with mock.patch.object(hub, "save_logs", return_value={"stdout": "", "stderr": stderr}):
        hub.track(time.time())
    return hub.db().execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()


def test_memory_kill_is_run_again_once_with_more_then_fails_loudly(hub):
    past(hub, "fea", [1000] * 5)
    jid = hub.enqueue({"command": ["x"], "kind": "fea", "mem": 3000}, "t")["id"]
    hub.step()
    r = end(hub, jid, sched.OOM_MARK + " 3000 MB\n")
    assert (r["state"], r["mem"]) == ("queued", 6000)
    hub.step()
    r = hub.db().execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    assert (r["state"], r["mem_book"]) == ("dispatched", 6000)         # all of it booked, not the learned 1378
    r = end(hub, jid, sched.OOM_MARK + " 6000 MB\n")
    assert r["state"] == "failed" and sched.OOM_ERROR in r["error"]


def test_kill_because_the_laptop_ran_short_books_the_full_mem_next_time(hub):
    past(hub, "fea", [1000] * 5)
    jid = hub.enqueue({"command": ["x"], "kind": "fea", "mem": 3000}, "t")["id"]
    hub.step()
    assert end(hub, jid, "Killed\n")["state"] == "queued"
    hub.step()
    r = hub.db().execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    assert (r["mem"], r["mem_book"]) == (3000, 3000)


# ------------------------------------------------------------------ janitor: held things, labels
def test_held_is_never_deleted_even_when_full_and_old(tmp_path, monkeypatch):
    monkeypatch.setattr(janitor, "HOME", str(tmp_path))
    monkeypatch.setattr(janitor, "STAMP", str(tmp_path / ".cache/lb/janitor-last"))
    monkeypatch.setattr(janitor, "free_gb", lambda *a: 1.0)
    for d in ("work/a/deep/er", "work/b", "work/c", ".cache/x/y/z"):
        (tmp_path / d).mkdir(parents=True)
        (tmp_path / d / "f").write_text("data")
    (tmp_path / "work/a/deep/er/.lb-held").write_text("agentA")
    (tmp_path / "work/note").write_text("n")
    (tmp_path / "work/note.lb-held").write_text("agentA")
    (tmp_path / ".cache/x/y/z/.lb-held").write_text("agentA")
    old = time.time() - 200 * 86400
    for root, dirs, files in os.walk(tmp_path, topdown=False):
        for n in dirs + files:
            os.utime(os.path.join(root, n), (old, old))
    assert janitor.main(["--force"]) == 0
    assert sorted(os.listdir(tmp_path / "work")) == ["a", "note", "note.lb-held"]
    assert (tmp_path / ".cache/x/y/z/f").exists()


def test_labels_found_by_name_and_reported_once_gone(tmp_path, monkeypatch):
    monkeypatch.setattr(janitor, "HOME", str(tmp_path))
    f = tmp_path / "work/speedasr-cache/model-s4.tar"
    f.parent.mkdir(parents=True)
    f.write_text("x")
    (tmp_path / "work/push-abc").mkdir()
    (tmp_path / "work/push-abc/other-tool").write_text("")
    labels = ["speedasr-model-s4@1f2e", "other-tool", "abook-kokoro"]
    seen, gone = janitor.find_labels(labels, {})
    assert seen == {"speedasr-model-s4@1f2e": str(f)} and gone == []         # never seen: not called gone
    f.unlink()
    assert janitor.find_labels(labels, seen) == ({}, ["speedasr-model-s4@1f2e"])


def test_hub_forgets_gone_and_long_unused_labels(hub):
    hub.step()
    now = time.time()
    for key, age in (("a@1", 1), ("b", 1), ("old", 15)):
        hub.db().execute("INSERT INTO cache VALUES ('emu',?,5,?)", (key, now - age * 86400))
    assert hub.cached() == {"emu": {"a@1", "b"}}
    ask = lambda body: clusterview.put(hub, "emu", "labels", json.dumps(body).encode())["labels"]
    assert set(ask({})) == {"a@1", "b", "old"}
    assert set(ask({"gone": ["a@1", 7]})) == {"b", "old"} and hub.cached() == {"emu": {"b"}}
