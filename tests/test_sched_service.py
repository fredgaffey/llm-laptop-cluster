"""The scheduler service against a fake Nomad: dispatch, tracking, learning,
retry on another laptop, cancel, and the HTTP API's auth."""
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

from lb import sched
from lb.sched import Scheduler, nomad_job, nomad_time, node_from_nomad

T0 = "2026-12-21T05:00:00.250000000Z"
T1 = "2026-12-21T05:00:10.250000000Z"


def nomad_node(name, cores, mhz, mem, reserved_cpu=0, reserved_mem=0):
    return {"ID": f"id-{name}", "Name": name, "Status": "ready", "SchedulingEligibility": "eligible",
            "Drain": False,
            "NodeResources": {"Cpu": {"CpuShares": mhz, "TotalCpuCores": cores},
                              "Memory": {"MemoryMB": mem}},
            "ReservedResources": {"Cpu": {"CpuShares": reserved_cpu}, "Memory": {"MemoryMB": reserved_mem}}}


class FakeNomad:
    addr = "http://nomad.test:4646"
    token = "t"

    def __init__(self, nodes):
        self.nodes = nodes
        self.jobs = {}          # id -> {"job":..., "node":..., "allocs": [...]}
        self.purged = []
        self.idle = {}          # node name -> idle %

    def submit(self, job):
        j = job["Job"]
        node = next(c["RTarget"] for c in j["Constraints"] if c["LTarget"] == "${node.unique.name}")
        self.jobs[j["ID"]] = {"job": j, "node": node, "allocs": []}
        return {"EvalID": "eval-1234"}

    def start(self, nomad_id):
        rec = self.jobs[nomad_id]
        res = rec["job"]["TaskGroups"][0]["Tasks"][0]["Resources"]
        rec["allocs"] = [{"ID": "alloc-" + nomad_id, "JobID": nomad_id, "NodeID": f"id-{rec['node']}",
                          "CreateIndex": 1, "DesiredStatus": "run", "ClientStatus": "running",
                          "AllocatedResources": {"Tasks": {"main": {"Cpu": {"CpuShares": res["CPU"]},
                                                                    "Memory": {"MemoryMB": res["MemoryMB"]}}}},
                          "TaskStates": {"main": {"StartedAt": T0}}}]

    def end(self, nomad_id, code=0):
        a = self.jobs[nomad_id]["allocs"][0]
        a["ClientStatus"] = "complete" if code == 0 else "failed"
        a["TaskStates"]["main"] = {"StartedAt": T0, "FinishedAt": T1,
                                   "Events": [{"Type": "Terminated", "Details": {"exit_code": str(code)}}]}

    def purge(self, job_id):
        self.purged.append(job_id)
        self.jobs.pop(job_id, None)

    def raw(self, method, path, body=None, timeout=10):
        return b"hello from the job\n"

    def _req(self, method, path, body=None, timeout=10):
        if path.startswith("/v1/nodes"):
            return self.nodes
        if path.startswith("/v1/allocations"):
            return [a for r in self.jobs.values() for a in r["allocs"]]
        if path.startswith("/v1/node/"):
            return {"Meta": {"accepts": "any"}}
        if path.startswith("/v1/client/stats"):
            name = path.split("node_id=id-")[1]
            return {"CPU": [{"Idle": self.idle.get(name, 100)}] * 4}
        if path.startswith("/v1/job/"):
            jid = urllib.parse.unquote(path.split("/")[3])
            if jid not in self.jobs:
                raise urllib.error.HTTPError(path, 404, "not found", {}, None)
            return self.jobs[jid]["allocs"]
        raise AssertionError(path)



class HelpersTest(unittest.TestCase):
    def test_learned_run(self):
        self.assertEqual(sched.learned_run(100, 20), 80)      # plausible transfer: subtract
        self.assertEqual(sched.learned_run(4, 100), 4)        # transfer can't have happened: all of it
        self.assertEqual(sched.learned_run(100, 0), 100)

    def test_nomad_time(self):
        self.assertAlmostEqual(nomad_time(T1) - nomad_time(T0), 10.0)
        self.assertIsNone(nomad_time("0001-01-01T00:00:00Z"))
        self.assertIsNone(nomad_time(None))

    def test_node_from_nomad_reserved_allocs_and_outside_load(self):
        n = nomad_node("wombat", 8, 8000, 7627, reserved_cpu=1000, reserved_mem=1024)
        alloc = {"JobID": "other", "AllocatedResources": {"Tasks": {"main": {
            "Cpu": {"CpuShares": 2000}, "Memory": {"MemoryMB": 1000}}}}}
        # 50% idle over 8 cores = 4 busy; Nomad accounts for 2 of them -> 2 outside
        node = node_from_nomad(n, {"Meta": {"accepts": "any"}}, [alloc], {"CPU": [{"Idle": 50}] * 8},
                               now=0, ours={}, speed=0.4, cached={"k"})
        self.assertEqual((node.cpu_total, node.mem_total), (7000, 6603))
        self.assertEqual((node.cpu_free, node.mem_free), (5000, 5603))
        self.assertEqual(node.running, [(sched.FOREIGN_END_S, 2000, 1000)])
        self.assertAlmostEqual(node.idle_frac, 0.75)
        self.assertEqual(node.cores, 8)

    def test_cpu_in_core_units(self):
        # emu: 6 cores = 14250 MHz. A foreign 2375 MHz alloc is one core; a
        # 1-core job is sent to Nomad as 2375 MHz.
        n = nomad_node("emu", 6, 14250, 7321)
        alloc = {"JobID": "x", "AllocatedResources": {"Tasks": {"main": {
            "Cpu": {"CpuShares": 2375}, "Memory": {"MemoryMB": 100}}}}}
        node = node_from_nomad(n, {}, [alloc], {"CPU": [{"Idle": 100 - 100 / 6}] * 6}, 0, {}, 1.0, set())
        self.assertEqual((node.cpu_total, node.cpu_free), (6000, 5000))
        self.assertAlmostEqual(node.idle_frac, 1.0)       # the busy core is Nomad's own
        row = {"id": "x-1", "name": "x", "kind": "k", "command": json.dumps(["true"]), "origin": "mac",
               "cpu": 1000, "mem": 256, "gpu": 0, "inputs": "{}", "battery_ok": 0}
        res = nomad_job(row, "emu", "lbs-x-1-1", node.mhz_per_core)["Job"]["TaskGroups"][0]["Tasks"][0]["Resources"]
        self.assertEqual(res["CPU"], 2375)

    def test_nomad_job_pinned_no_restarts(self):
        row = {"id": "x-1", "name": "x", "kind": "k", "command": json.dumps(["echo", "hi"]), "origin": "mac",
               "cpu": 500, "mem": 256, "gpu": 0, "inputs": "{}", "battery_ok": 0}
        j = nomad_job(row, "possum", "lbs-x-1-1")["Job"]
        self.assertIn({"LTarget": "${node.unique.name}", "Operand": "=", "RTarget": "possum"}, j["Constraints"])
        self.assertEqual(j["ID"], "lbs-x-1-1")
        self.assertEqual(j["TaskGroups"][0]["RestartPolicy"]["Attempts"], 0)
        self.assertEqual(j["TaskGroups"][0]["ReschedulePolicy"]["Attempts"], 0)
        self.assertEqual(j["Meta"]["lb_sched_id"], "x-1")


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # The fake allocations "started" at a fixed 2026 time: never let the default time limit fire.
        patch = mock.patch.object(sched, "TIMEOUT_MIN_S", 100 * 365 * 86400)
        patch.start()
        self.addCleanup(patch.stop)
        self.nomad = FakeNomad([nomad_node("fast", 4, 4000, 8000), nomad_node("slow", 4, 4000, 8000)])
        with mock.patch.object(sched, "load_speeds", return_value={"fast": 2.0, "slow": 0.5}):
            self.s = Scheduler(os.path.join(self.tmp.name, "db"), self.nomad)

    def tearDown(self):
        self.tmp.cleanup()

    def row(self, jid):
        return self.s.db().execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()

    def test_lifecycle_learns_and_caches(self):
        jid = self.s.enqueue({"command": ["echo", "hi"], "kind": "echo", "est_s": 100,
                              "needs": {"deps@1": 5}}, "tester")["id"]
        self.s.step()
        r = self.row(jid)
        self.assertEqual((r["state"], r["node"]), ("dispatched", "fast"))
        self.nomad.start(r["nomad_id"])
        self.s.step()
        self.assertEqual(self.row(jid)["state"], "running")
        self.nomad.end(r["nomad_id"])
        self.s.step()
        r2 = self.row(jid)
        self.assertEqual((r2["state"], r2["exit_code"]), ("done", 0))
        self.assertAlmostEqual(r2["run_s"], 10.0)
        self.assertIn("hello", r2["stdout_tail"])
        self.assertEqual(self.nomad.purged, [r["nomad_id"]])
        self.assertAlmostEqual(self.s.history().get("echo", "fast"), 10.0)
        self.assertEqual(self.s.cached(), {"fast": {"deps@1"}})
        # next job of the kind: estimated from history (10 s here, 40 s on slow)
        jid2 = self.s.enqueue({"command": ["echo"], "kind": "echo"}, "tester")["id"]
        self.s.step()
        est = json.loads(self.row(jid2)["estimates"])
        self.assertEqual({e["node"]: e["run"] for e in est}, {"fast": 10.0, "slow": 40.0})

    def test_mem_learned_from_peaks(self):
        for peak in (500, 800, 650):
            jid = self.s.enqueue({"command": ["x"], "kind": "k", "mem": 4000}, "t")["id"]
            self.s.db().execute("UPDATE jobs SET state='done', peak_mb=?, finished=? WHERE id=?", (peak, 1.0 * peak, jid))
        self.s.db().commit()
        auto = self.s.enqueue({"command": ["x"], "kind": "k", "mem": 1024, "mem_auto": True}, "t")
        self.assertEqual(self.row(auto["id"])["mem"], int(800 * 1.25) + 128)
        self.assertIn("learned", auto["notes"][0])
        big = self.s.enqueue({"command": ["x"], "kind": "k", "mem": 9000}, "t")
        self.assertEqual(self.row(big["id"])["mem"], 9000)
        self.assertIn("peaked at 800 MB", big["notes"][0])
        fresh = self.s.enqueue({"command": ["x"], "kind": "new", "mem": 1024, "mem_auto": True}, "t")
        self.assertEqual((self.row(fresh["id"])["mem"], fresh["notes"]), (1024, []))

    def test_cant_run_marks_lapse_on_setup_or_age(self):
        jid = self.s.enqueue({"command": ["x"], "kind": "k"}, "t")["id"]
        now = 1_000_000.0
        self.s.db().execute("UPDATE jobs SET cannot=?, cannot_at=? WHERE id=?",
                            ('["fast", "slow"]', json.dumps({"fast": now - 60, "slow": now - 7 * 3600}), jid))
        self.s.db().commit()
        self.assertEqual(self.s.cannot_now(self.row(jid), now), {"fast"})          # slow: too old
        with mock.patch("time.time", return_value=now):
            self.s.forgive("fast")                                                  # fast re-set-up
        self.assertEqual(self.s.cannot_now(self.row(jid), now), set())

    @mock.patch.object(sched, "LEARNED_BOOKING", True)
    def test_learned_peak_is_booked_but_limit_kept(self):
        for peak in (900, 1000, 1100):
            jid = self.s.enqueue({"command": ["x"], "kind": "fea", "mem": 8000}, "t")["id"]
            self.s.db().execute("UPDATE jobs SET state='done', peak_mb=?, finished=? WHERE id=?", (peak, 1.0, jid))
        self.s.db().commit()
        jid = self.s.enqueue({"command": ["x"], "kind": "fea", "mem": 8000}, "t")["id"]
        self.s.step()
        r = self.row(jid)
        self.assertEqual(r["state"], "dispatched")
        self.assertEqual((r["mem"], r["mem_book"]), (8000, int(1100 * 1.25) + 128))

    def test_new_kind_borrows_family_peak(self):
        for k, peak in (("fea-h17_tw1.0", 4000), ("fea-h17_tw1.2", 5300), ("fea-h10_tw1.0", 3900),
                        ("feather", 99999)):
            jid = self.s.enqueue({"command": ["x"], "kind": k}, "t")["id"]
            self.s.db().execute("UPDATE jobs SET state='done', peak_mb=?, finished=1 WHERE id=?", (peak, jid))
        self.s.db().commit()
        n, peak = self.s.mem_peaks("fea-h17_tw1.4")
        self.assertEqual((n, peak), (3, 5300))          # family "fea" (h17 alone has 2); not "feather"

    def test_memory_kills_set_a_floor(self):
        for peak in (100, 110, 120):
            jid = self.s.enqueue({"command": ["x"], "kind": "flex_a"}, "t")["id"]
            self.s.db().execute("UPDATE jobs SET state='done', peak_mb=?, finished=? WHERE id=?",
                                (peak, time.time(), jid))
        jid = self.s.enqueue({"command": ["x"], "kind": "flex_a", "mem": 4000}, "t")["id"]
        self.s.db().execute("UPDATE jobs SET state='failed', peak_mb=4400, finished=?, error=? WHERE id=?",
                            (time.time(), "killed: used more than its --mem 4000 MB (...)", jid))
        self.s.db().commit()
        self.assertEqual(self.s.mem_peaks("flex_a"), (3, 4400))

    @mock.patch.object(sched, "LEARNED_BOOKING", True)
    def test_cpu_booked_from_measured_use(self):
        for used in (0.9, 1.1, 1.3):
            jid = self.s.enqueue({"command": ["x"], "kind": "thin", "cpu": 4000}, "t")["id"]
            self.s.db().execute("UPDATE jobs SET state='done', cores_used=?, finished=1 WHERE id=?", (used, jid))
        self.s.db().commit()
        self.assertEqual(self.s.cpu_fit("thin", 8), 1500)          # 1.3 * 1.15 -> 1.5 cores
        jid = self.s.enqueue({"command": ["x"], "kind": "thin", "cpu": 4000}, "t")["id"]
        self.s.step()
        self.assertEqual(self.s._book_cpu.get(jid), 1500)
        self.assertEqual(self.row(jid)["cpu"], 4000)                # its cap stays what it asked

    def test_bump_moves_a_queued_job_to_the_front(self):
        jid = self.s.enqueue({"command": ["x"], "priority": -5}, "t")["id"]
        self.s.db().execute("UPDATE jobs SET held_for='x' WHERE id=?", (jid,)); self.s.db().commit()
        self.s.bump(jid, "dash:fred")
        r = self.row(jid)
        self.assertEqual((r["priority"], r["held_for"]), (100, None))
        self.s.step()
        with self.assertRaises(ValueError):          # only queued jobs
            self.s.bump(jid, "dash:fred")

    def test_edit_changes_a_queued_job_in_place(self):
        jid = self.s.enqueue({"command": ["x"], "owner": "asr", "mem": 1000, "nodes_hint": None}, "t")["id"]
        with self.assertRaises(ValueError):          # owner must match
            self.s.edit(jid, {"owner": "other", "mem": 2000}, "t")
        with self.assertRaises(ValueError):          # unknown field
            self.s.edit(jid, {"owner": "asr", "priority": 50}, "t")
        with self.assertRaises(ValueError):          # bad size
            self.s.edit(jid, {"owner": "asr", "mem": 5}, "t")
        out = self.s.edit(jid, {"owner": "asr", "mem": 2000, "est_s": 60, "command": ["y", "z"], "group": "g2"}, "t")
        r = self.row(jid)
        self.assertEqual((r["mem"], r["est_s"], json.loads(r["command"]), r["grp"]), (2000, 60, ["y", "z"], "g2"))
        self.assertEqual(out["changed"], ["command", "est_s", "group", "mem"])
        self.s.step()                                # dispatched: no longer editable
        with self.assertRaises(ValueError):
            self.s.edit(jid, {"owner": "asr", "mem": 3000}, "t")

    def test_move_reorders_an_owners_queue(self):
        ids = [self.s.enqueue({"command": ["x"], "owner": "asr"}, "t")["id"] for _ in range(4)]
        def order():
            return [r["id"] for r in self.s.db().execute(
                "SELECT id FROM jobs WHERE state='queued' ORDER BY priority DESC, submitted, id")]
        self.s.edit(ids[3], {"owner": "asr", "before": ids[0]}, "t")
        self.assertEqual(order(), [ids[3], ids[0], ids[1], ids[2]])
        self.s.edit(ids[0], {"owner": "asr", "before": ids[2]}, "t")      # between two jobs
        self.assertEqual(order(), [ids[3], ids[1], ids[0], ids[2]])
        self.s.edit(ids[3], {"owner": "asr", "after": ids[2]}, "t")
        self.assertEqual(order(), [ids[1], ids[0], ids[2], ids[3]])
        other = self.s.enqueue({"command": ["x"], "owner": "someone"}, "t")["id"]
        with self.assertRaises(ValueError):          # not across owners
            self.s.edit(ids[1], {"owner": "asr", "before": other}, "t")

    def test_again_reruns_a_finished_job_with_the_same_command(self):
        jid = self.s.enqueue({"command": ["echo", "hi"], "cpu": 2000, "mem": 1500, "group": "g"}, "t")["id"]
        with self.assertRaises(ValueError):          # still queued
            self.s.again(jid, "dash:fred")
        self.s.cancel(jid)
        new = self.s.again(jid, "dash:fred")["id"]
        r = self.row(new)
        self.assertNotEqual(new, jid)
        self.assertEqual((json.loads(r["command"]), r["cpu"], r["mem"], r["grp"], r["state"]),
                         (["echo", "hi"], 2000, 1500, "g", "queued"))

    def _filler_on_fast(self, cores):
        with open(os.path.join(self.s.state_dir, "filler.json"), "w") as f:
            json.dump({"command": ["boinc"], "mem": 1000, "nodes": {"fast": cores}}, f)
        self.s.step()
        r = self.s.db().execute("SELECT * FROM jobs WHERE filler=1").fetchone()
        self.assertEqual((r["state"], r["node"], r["priority"]), ("dispatched", "fast", -100))
        self.nomad.start(r["nomad_id"])
        self.s.step()
        return r["id"]

    def test_filler_keeps_running_when_a_job_fits_beside_it(self):
        fid = self._filler_on_fast(2)
        jid = self.s.enqueue({"command": ["x"], "cpu": 1000, "mem": 1000, "node": "fast"}, "t")["id"]
        self.s.step()
        self.assertEqual(self.row(jid)["state"], "dispatched")
        self.assertEqual(self.row(fid)["state"], "running")

    def test_filler_gives_way_to_a_job_that_needs_its_room(self):
        fid = self._filler_on_fast(3)
        jid = self.s.enqueue({"command": ["x"], "cpu": 3000, "mem": 1000, "node": "fast"}, "t")["id"]
        self.s.step()
        self.assertEqual(self.row(jid)["state"], "dispatched")
        f = self.row(fid)
        self.assertEqual((f["state"], f["attempts"]), ("queued", 0))     # requeued, no attempt used
        self.assertIn("gave way", f["why"])
        self.s.step()
        self.assertEqual(self.row(fid)["state"], "queued")               # held while the job settles

    def test_filler_booked_below_its_ask_is_credited_back_at_its_booking(self):
        self.s.step()
        self.s.put_hw("fast", {"mem_avail_gb": 6.0})
        with open(os.path.join(self.s.state_dir, "filler.json"), "w") as f:
            json.dump({"mem": 1000, "nodes": {"fast": 8}}, f)          # asks more cores than fast has
        self.s._fed_at = 0
        self.s.step()
        r = self.s.db().execute("SELECT * FROM jobs WHERE filler=1").fetchone()
        # booked at the 4 cores fast has, not the 8 asked: step() credits back cpu_book
        self.assertEqual((r["state"], r["cpu"], r["cpu_book"]), ("dispatched", 8000, 4000))

    def test_filler_only_takes_room_that_is_really_free(self):
        self.s.step()
        self.s.put_hw("fast", {"mem_avail_gb": 1.0})     # measured: 1 GB free on fast
        with open(os.path.join(self.s.state_dir, "filler.json"), "w") as f:
            json.dump({"nodes": {"fast": 2}}, f)
        self.s._fed_at = 0
        self.s.step()
        r = self.s.db().execute("SELECT state, why FROM jobs WHERE filler=1").fetchone()
        self.assertEqual(r["state"], "queued")
        self.assertIn("spare cores", r["why"])

    def _tight_ram(self, boinc_gb):
        self.s.step()                                   # learn the laptops first
        for n in self.s.all_nodes:
            self.s.put_hw(n.name, {"mem_avail_gb": 2.0, "boinc_mem_gb": boinc_gb})
        jid = self.s.enqueue({"command": ["x"], "kind": "k", "mem": 4000}, "t")["id"]
        self.s.step()
        return self.row(jid)["state"]

    def test_boinc_memory_counts_as_free(self):
        self.assertEqual(self._tight_ram(0), "queued")        # 2 GB really free: a 4 GB job waits
        self.s.db().execute("DELETE FROM jobs"); self.s.db().commit()
        self.assertNotEqual(self._tight_ram(6.0), "queued")   # BOINC holds 6 GB it will give back

    def test_pressure_pause_resumes_same_mem_booked_in_full(self):
        jid = self.s.enqueue({"command": ["x"], "kind": "k", "mem": 3000, "est_s": 100}, "t")["id"]
        self.s.step()
        r = self.row(jid)
        self.nomad.start(r["nomad_id"])
        self.nomad.end(r["nomad_id"], code=sched.EXIT_PAUSED)
        self.nomad.raw = lambda *a, **k: (b"lb: paused for laptop memory: 300 MB left; this job used 2100 MB "
                                          b"(booked 1500 MB)\nlb: paused for memory: snapshot\n")
        self.s.step()
        r = self.row(jid)
        self.assertEqual(r["resume"], 1)
        self.assertEqual(r["mem"], 3000)                 # unchanged: it was within its --mem
        self.assertEqual(r["only"], "fast")              # snapshot is on that laptop
        self.assertNotIn(jid, [k for k, v in self.s._book.items() if v < 3000])   # no learned discount

    def restart(self):
        with mock.patch.object(sched, "load_speeds", return_value={"fast": 2.0, "slow": 0.5}):
            self.s = Scheduler(os.path.join(self.tmp.name, "db"), self.nomad)

    def test_restart_while_a_finished_job_is_recorded_does_not_run_it_again(self):
        jid = self.s.enqueue({"command": ["x"], "est_s": 100}, "t")["id"]
        self.s.step()
        nid = self.row(jid)["nomad_id"]
        self.nomad.start(nid)
        self.s.step()
        self.nomad.end(nid)
        purge = self.nomad.purge

        def killed(job_id):
            purge(job_id)
            raise SystemExit("systemctl restart lb-sched")
        with mock.patch.object(self.nomad, "purge", killed), self.assertRaises(SystemExit):
            self.s.step()
        self.restart()
        self.s.step()
        self.assertEqual((self.row(jid)["state"], self.row(jid)["attempts"]), ("done", 1))

    def _lost_after(self, run_s):
        jid = self.s.enqueue({"command": ["x"], "est_s": 7200}, "t")["id"]
        self.s.step()
        r = self.row(jid)
        self.nomad.start(r["nomad_id"])
        self.s.step()
        self.s.db().execute("UPDATE jobs SET started=? WHERE id=?", (time.time() - run_s, jid))
        self.s.db().commit()
        a = self.nomad.jobs[r["nomad_id"]]["allocs"][0]
        a["ClientStatus"], a["DesiredStatus"] = "lost", "stop"
        self.s.step()
        return jid, r["node"]

    def test_lost_job_waits_for_its_laptop_and_resumes_from_snapshot(self):
        for n in self.s.all_nodes:
            n.role = "compute"
        jid, node = self._lost_after(3600)
        r = self.row(jid)
        self.assertEqual((r["state"], r["only"]), ("queued", node))
        self.assertTrue(r["back_by"])
        self.s.step()
        self.assertEqual(self.row(jid)["state"], "queued")          # held: not placed meanwhile
        self.assertEqual(self.s.snapshots_back(node, [jid])["resume"], [jid])
        r = self.row(jid)
        self.assertEqual((r["resume"], r["only"], r["back_by"]), (1, node, None))

    def test_lost_job_without_snapshot_runs_anywhere(self):
        for n in self.s.all_nodes:
            n.role = "compute"
        jid, node = self._lost_after(3600)
        self.assertEqual(self.s.snapshots_back(node, [])["fresh"], [jid])
        self.assertEqual((self.row(jid)["only"], self.row(jid)["resume"]), (None, 0))

    def test_lost_job_waits_for_its_snapshot_after_a_restart_too(self):
        real = self.s.step

        def step():         # the laptop died and lb-sched restarted before it saw that
            if any(a["ClientStatus"] == "lost" for j in self.nomad.jobs.values() for a in j["allocs"]):
                self.s.db().execute("UPDATE seen SET role='compute'")
                self.nomad.nodes[0]["Status"] = "down"
                self.restart()
                self.s.step()
            else:
                real()
        self.s.step = step
        jid, node = self._lost_after(3600)
        self.assertEqual((self.row(jid)["state"], self.row(jid)["only"]), ("queued", node))
        self.assertTrue(self.row(jid)["back_by"])

    def test_job_paused_for_memory_after_a_restart_still_fits_its_laptop(self):
        jid = self.s.enqueue({"command": ["x"], "kind": "k", "mem": 5500, "est_s": 100}, "t")["id"]
        self.s.step()
        r = self.row(jid)
        self.nomad.start(r["nomad_id"])
        self.nomad.end(r["nomad_id"], code=sched.EXIT_PAUSED)
        self.nomad.raw = lambda *a, **k: b"lb: paused for memory: snapshot\n"
        self.restart()
        self.s.step()
        self.assertLessEqual(self.row(jid)["mem"], int((8000 - 1536) / 1.1))      # else it waits there for ever

    def test_short_lost_job_does_not_wait(self):
        for n in self.s.all_nodes:
            n.role = "compute"
        jid, _ = self._lost_after(60)
        self.assertFalse(self.row(jid)["back_by"])

    def test_snapshots_unwanted_only_for_finished_or_unknown_jobs(self):
        live = self.s.enqueue({"command": ["x"]}, "t")["id"]
        gone = self.s.enqueue({"command": ["x"]}, "t")["id"]
        self.s.db().execute("UPDATE jobs SET state='failed' WHERE id=?", (gone,))
        self.s.db().commit()
        self.assertEqual(sorted(self.s.snapshots_unwanted("fast", [live, gone, "nosuch-1"])["drop"]),
                         sorted([gone, "nosuch-1"]))

    def test_peak_recorded_from_guard_line(self):
        self.assertEqual(sched.PEAK_RE.findall("x\nlb: peak memory 812 MB (booked 4000 MB)\n"), ["812"])

    def test_failure_retries_elsewhere_then_fails(self):
        jid = self.s.enqueue({"command": ["false"], "est_s": 100, "retries": 1}, "tester")["id"]
        self.s.step()
        first = self.row(jid)
        self.nomad.start(first["nomad_id"])
        self.nomad.end(first["nomad_id"], code=3)
        self.s.step()                    # tracked as failed, requeued, dispatched again
        second = self.row(jid)
        self.assertEqual(second["state"], "dispatched")
        self.assertEqual(second["node"], "slow")
        self.assertEqual(json.loads(second["tried"]), ["fast"])
        self.nomad.start(second["nomad_id"])
        self.nomad.end(second["nomad_id"], code=3)
        self.s.step()
        last = self.row(jid)
        self.assertEqual((last["state"], last["exit_code"]), ("failed", 3))
        self.assertIsNone(self.s.history().get("default", "fast"))

    def test_cancel_purges_only_our_job(self):
        jid = self.s.enqueue({"command": ["sleep", "100"]}, "tester")["id"]
        self.s.step()
        nid = self.row(jid)["nomad_id"]
        self.assertTrue(nid.startswith("lbs-"))
        self.s.cancel(jid)
        self.assertEqual(self.row(jid)["state"], "cancelled")
        self.assertEqual(self.nomad.purged, [nid])
        self.s.purge("someone-elses-job")
        self.assertEqual(self.nomad.purged, [nid])

    def test_outside_load_steers_away(self):
        self.s.speeds = {"fast": 2.0, "slow": 1.0}
        jid = self.s.enqueue({"command": ["x"], "est_s": 100}, "t")["id"]
        self.nomad.idle["fast"] = 0        # fast's CPU fully used by something Nomad can't see
        self.s.step()                      # fast: 50 s / 0.25 share = 200 s; slow: 100 s
        self.assertEqual(self.row(jid)["node"], "slow")

    def test_bad_spec(self):
        with self.assertRaises(ValueError):
            self.s.enqueue({"command": []}, "t")
        with self.assertRaises(ValueError):
            self.s.enqueue({"command": ["x"], "priority": 1000}, "t")


class DailyTest(unittest.TestCase):
    """The Mac and deb: in the pool only while their idle watcher says away;
    preemption requeues without using up an attempt."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # The fake allocations "started" at a fixed 2026 time: never let the default time limit fire.
        patch = mock.patch.object(sched, "TIMEOUT_MIN_S", 100 * 365 * 86400)
        patch.start()
        self.addCleanup(patch.stop)
        deb = nomad_node("deb", 8, 8000, 16000)
        mac = nomad_node("freds-macbook-pro", 8, 8000, 16000)
        self.nomad = FakeNomad([nomad_node("slow", 4, 4000, 8000), deb, mac])
        meta = {"deb": ({"role": "daily", "accepts": "idle-only"}, {"kernel.name": "linux", "cpu.arch": "amd64"}),
                "freds-macbook-pro": ({"role": "daily", "accepts": "idle-only"},
                                      {"kernel.name": "darwin", "cpu.arch": "arm64"})}
        orig = self.nomad._req

        def req(method, path, body=None, timeout=10):
            if path.startswith("/v1/node/id-"):
                m, a = meta.get(path.split("/v1/node/id-")[1], ({"accepts": "any", "role": "compute"},
                                                               {"kernel.name": "linux", "cpu.arch": "amd64"}))
                return {"Meta": m, "Attributes": a}
            return orig(method, path, body, timeout)
        self.nomad._req = req
        with mock.patch.object(sched, "load_speeds", return_value={"slow": 0.5, "deb": 2.0,
                                                                   "freds-macbook-pro": 2.0}):
            self.s = Scheduler(os.path.join(self.tmp.name, "db"), self.nomad)

    def tearDown(self):
        self.tmp.cleanup()

    def row(self, jid):
        return self.s.db().execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()

    def test_not_in_pool_without_idle_report(self):
        jid = self.s.enqueue({"command": ["x"], "est_s": 100, "os": "any"}, "t")["id"]
        self.s.step()
        self.assertEqual(self.row(jid)["node"], "slow")
        view = {n["name"]: n for n in self.s.nodes_view()}
        self.assertEqual(view["deb"]["daily"]["state"], "no-report")
        self.assertFalse(view["deb"]["in_pool"])
        self.assertIsNone(view["slow"]["daily"])

    def test_switch_survives_a_reservation_and_a_change_to_another_laptop(self):
        self.s.step()
        self.s.set_daily_mode("deb", "off", "t")
        self.s.set_daily_mode("deb", "reserved", "t", hours=1)
        self.s.set_daily_mode("freds-macbook-pro", "on", "t")
        with mock.patch.object(sched.time, "time", return_value=time.time() + 2 * 3600):    # reservation over
            self.assertEqual(self.s.daily_modes(), {"deb": "off", "freds-macbook-pro": "on"})

    def test_switch_off_moves_jobs_away_and_keeps_them_off(self):
        self.s.daily_report("deb", {"state": "idle", "available": True})
        jid = self.s.enqueue({"command": ["x"], "est_s": 100, "daily": True}, "t")["id"]
        self.s.step()
        self.assertEqual(self.row(jid)["node"], "deb")
        out = self.s.set_daily_mode("deb", "off", "dash:fred")
        self.assertEqual(out["requeued"], [jid])
        self.assertEqual(self.s.daily_report("deb", {"state": "idle", "available": True})["mode"], "off")
        self.s.step()
        self.assertEqual(self.row(jid)["node"], "slow")
        self.s.set_daily_mode("deb", "auto", "dash:fred")
        self.assertEqual(self.s.daily_report("deb", {"state": "idle", "available": True})["mode"], "auto")
        with self.assertRaises(ValueError):
            self.s.set_daily_mode("slow", "off", "dash:fred")    # only daily laptops

    def test_reserved_takes_no_new_jobs_keeps_running_ones_and_expires(self):
        self.s.daily_report("deb", {"state": "idle", "available": True})
        first = self.s.enqueue({"command": ["x"], "est_s": 100, "daily": True}, "t")["id"]
        self.s.step()
        self.assertEqual(self.row(first)["node"], "deb")
        out = self.s.set_daily_mode("deb", "reserved", "agent:hakea", hours=2, note="hakea over SSH")
        self.assertEqual(out["mode"], "reserved")
        self.assertEqual(self.row(first)["node"], "deb")                 # not kicked off
        self.assertNotIn(self.row(first)["state"], ("queued",))
        second = self.s.enqueue({"command": ["x"], "est_s": 100, "daily": True}, "t")["id"]
        self.s.step()
        self.assertNotEqual(self.row(second)["node"], "deb")             # no new jobs there
        view = {n["name"]: n for n in self.s.nodes_view()}
        self.assertEqual(view["deb"]["daily"]["reserved"]["note"], "hakea over SSH")
        # expired: back to auto by itself
        res = self.s.reservations()
        res["deb"]["until"] = time.time() - 1
        self.s._save_reservations(res)
        self.assertEqual(self.s.daily_modes().get("deb", "auto"), "auto")
        with self.assertRaises(ValueError):
            self.s.set_daily_mode("deb", "reserved", "t", hours=100)

    def test_stopped_watcher_shows_stopped_not_silent(self):
        self.s.daily_report("deb", {"state": "stopped", "available": False, "reason": "lb-idle stopped on purpose"})
        self.s.db().execute("UPDATE daily SET at=at-86400 WHERE node='deb'")
        self.s.db().commit()
        v = self.s.daily_view()["deb"]
        self.assertEqual(v["state"], "stopped")
        self.assertIn("on purpose", v["reason"])
        self.assertFalse(v["available"])

    def test_reserve_a_daily_laptop_that_is_away(self):
        self.s.daily_report("deb", {"state": "idle", "available": True})
        with self.s.lock:
            self.s.all_nodes = [n for n in self.s.all_nodes if n.name != "deb"]   # its Nomad client is gone
        self.assertEqual(self.s.set_daily_mode("deb", "reserved", "t", hours=1)["mode"], "reserved")
        self.s.set_daily_mode("deb", "auto", "t")

    def test_active_user_keeps_jobs_off(self):
        self.s.daily_report("deb", {"state": "active", "available": False, "reason": "user active"})
        jid = self.s.enqueue({"command": ["x"], "est_s": 100}, "t")["id"]
        self.s.step()
        self.assertEqual(self.row(jid)["node"], "slow")

    def test_idle_deb_takes_linux_job_mac_only_opted_in(self):
        self.s.daily_report("deb", {"state": "idle", "available": True})
        self.s.daily_report("freds-macbook-pro", {"state": "idle", "available": True})
        lin = self.s.enqueue({"command": ["x"], "est_s": 100, "daily": True}, "t")["id"]
        self.s.step()
        r = self.row(lin)
        self.assertEqual(r["node"], "deb")
        j = self.nomad.jobs[r["nomad_id"]]["job"]
        targets = {c["LTarget"] for c in j["Constraints"]}
        self.assertNotIn("${meta.accepts}", targets)          # deb's accepts=idle-only would block it
        self.assertIn({"LTarget": "${attr.kernel.name}", "Operand": "=", "RTarget": "linux"}, j["Constraints"])
        mac = self.s.enqueue({"command": ["x"], "est_s": 100, "os": "darwin", "daily": True}, "t")["id"]
        self.s.step()
        self.assertEqual(self.row(mac)["node"], "freds-macbook-pro")
        with self.assertRaises(ValueError):
            self.s.enqueue({"command": ["x"], "os": "windows"}, "t")

    def test_stale_report_drops_out(self):
        self.s.daily_report("deb", {"state": "idle", "available": True})
        self.s.db().execute("UPDATE daily SET at=at-100")
        jid = self.s.enqueue({"command": ["x"], "est_s": 100}, "t")["id"]
        self.s.step()
        self.assertEqual(self.row(jid)["node"], "slow")

    def test_preempt_requeues_elsewhere_without_using_an_attempt(self):
        self.s.daily_report("deb", {"state": "idle", "available": True})
        jid = self.s.enqueue({"command": ["x"], "est_s": 100, "retries": 1, "daily": True}, "t")["id"]
        self.s.step()
        first = self.row(jid)
        self.assertEqual((first["node"], first["attempts"]), ("deb", 1))
        self.nomad.start(first["nomad_id"])
        self.s.step()
        self.assertEqual(self.row(jid)["state"], "running")
        res = self.s.preempt("deb", "user CPU 90% for 30s")
        self.assertEqual(res["requeued"], [jid])
        self.assertIn(first["nomad_id"], self.nomad.purged)
        r = self.row(jid)
        self.assertEqual((r["state"], r["attempts"], r["preempted"]), ("queued", 0, 1))
        self.assertIn("preempted on deb", r["error"])
        self.assertEqual(json.loads(r["tried"]), [])       # not a failure: deb isn't avoided later
        self.s.step()                                      # deb is out of the pool now
        r = self.row(jid)
        self.assertEqual((r["state"], r["node"], r["attempts"]), ("dispatched", "slow", 1))
        self.assertEqual(self.s.daily_view()["deb"]["state"], "preempting")
        # a failure afterwards still gets its retry (MAX_ATTEMPTS counts real failures only)
        self.nomad.start(r["nomad_id"])
        self.nomad.end(r["nomad_id"], code=1)
        self.s.daily_report("deb", {"state": "idle", "available": True})
        self.s.step()
        self.assertEqual(self.row(jid)["state"], "dispatched")

    def test_daily_laptop_cannot_be_leased(self):
        self.s.step()
        with self.assertRaises(ValueError):
            self.s.lease({"node": "deb", "reason": "x"}, "t")

    def test_bench_upload_updates_speed(self):
        text = "host deb\nnproc 32\ncpu1_gbs 2.5\nall_w0 gbs=60\ndone 1\n"
        res = self.s.put_bench("deb", text)
        self.assertIn("deb", self.s.speeds)
        self.assertEqual(res["node"], "deb")
        with self.assertRaises(ValueError):
            self.s.put_bench("../x", text)


class ApiAuthTest(unittest.TestCase):
    def test_requires_valid_token(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.object(sched, "load_speeds", return_value={}):
            s = Scheduler(os.path.join(tmp.name, "db"), FakeNomad([]))
        srv = sched.Api(("127.0.0.1", 0), s)
        srv.check_token = lambda tok: "agent" if tok == "good" else None
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        def call(method, path, token=None, body=None):
            req = urllib.request.Request(base + path, method=method,
                                         data=json.dumps(body).encode() if body is not None else None)
            if token:
                req.add_header("X-Nomad-Token", token)
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        self.assertEqual(call("GET", "/health")[0], 200)
        self.assertEqual(call("GET", "/jobs")[0], 401)
        self.assertEqual(call("GET", "/jobs", "bad")[0], 401)
        code, res = call("POST", "/jobs", "good", {"command": ["echo", "hi"], "priority": 3})
        self.assertEqual(code, 201)
        code, one = call("GET", f"/jobs/{res['id']}", "good")
        self.assertEqual((code, one["state"], one["submitter"], one["priority"]), (200, "queued", "agent", 3))
        self.assertEqual(call("POST", "/jobs", "good", {"command": "nope"})[0], 201)  # string -> bash -c
        self.assertEqual(call("POST", "/jobs", "good", {"command": [1]})[0], 400)
        self.assertEqual(call("DELETE", f"/jobs/{res['id']}", "good")[1]["state"], "cancelled")
        self.assertEqual(call("GET", "/jobs/nope", "good")[0], 404)


if __name__ == "__main__":
    unittest.main()


class LogFilesTest(unittest.TestCase):
    """Full job logs on the hub: safe paths, and expiry after LOG_KEEP_S."""

    def test_paths_and_expiry(self):
        import time as _t
        from lb import sched as S
        with tempfile.TemporaryDirectory() as d:
            sch = S.Scheduler.__new__(S.Scheduler)
            sch.state_dir = d
            p = sch.log_path("hbc2js-gate-g01-084570", "stdout")
            self.assertTrue(p.startswith(d))
            for bad in ("../etc/passwd", "a/b", ""):
                with self.assertRaises(ValueError):
                    sch.log_path(bad, "stdout")
            with self.assertRaises(ValueError):
                sch.log_path("ok", "env")
            os.makedirs(os.path.dirname(p))
            open(p, "w").write("x")
            old = sch.log_path("old-job", "stderr")
            open(old, "w").write("y")
            os.utime(old, (_t.time() - S.LOG_KEEP_S - 10,) * 2)
            sch.expire_logs(_t.time())
            self.assertTrue(os.path.exists(p))
            self.assertFalse(os.path.exists(old))


class RetryPolicyTest(unittest.TestCase):
    def test_infra_vs_own_result(self):
        from lb.sched import is_infra_failure
        self.assertFalse(is_infra_failure(1, "failed"))     # failing test: the job's answer
        self.assertFalse(is_infra_failure(2, "failed"))
        self.assertTrue(is_infra_failure(None, "failed"))   # no exit code
        self.assertTrue(is_infra_failure(137, "failed"))    # SIGKILL / OOM
        self.assertTrue(is_infra_failure(0, "lost"))        # laptop vanished


class NoRetryByDefaultTest(ServiceTest):
    def test_plain_nonzero_exit_is_final(self):
        jid = self.s.enqueue({"command": ["false"], "est_s": 100}, "tester")["id"]
        self.s.step()
        first = self.row(jid)
        self.nomad.start(first["nomad_id"])
        self.nomad.end(first["nomad_id"], code=1)
        self.s.step()
        r = self.row(jid)
        self.assertEqual((r["state"], r["attempts"], r["exit_code"]), ("failed", 1, 1))
        log = json.loads(r["attempt_log"])
        self.assertEqual(len(log), 1)
        self.assertFalse(log[0]["retried"])
        self.assertIn("not retried", log[0]["why"])


class CantRunHereAndGroupTest(ServiceTest):
    def test_exit_75_moves_on_and_never_returns(self):
        jid = self.s.enqueue({"command": ["x"], "est_s": 100, "group": "g1"}, "t")["id"]
        self.s.step()
        first = self.row(jid)
        self.nomad.start(first["nomad_id"])
        self.nomad.end(first["nomad_id"], code=75)
        self.s.step()
        r = self.row(jid)
        self.assertEqual(json.loads(r["cannot"]), [first["node"]])
        self.assertNotEqual(r["node"], first["node"])
        self.assertEqual(r["attempts"], 1)          # exit 75 didn't use an attempt
        self.assertEqual(r["grp"], "g1")

    def test_group_cancel(self):
        ids = [self.s.enqueue({"command": ["x"], "est_s": 100, "group": "gc"}, "t")["id"] for _ in range(3)]
        other = self.s.enqueue({"command": ["x"], "est_s": 100}, "t")["id"]
        res = self.s.cancel_group("gc")
        self.assertEqual(sorted(x["id"] for x in res), sorted(ids))
        self.assertEqual(self.row(other)["state"], "queued")


class MaintTest(ServiceTest):
    def test_drain_ready_done_repeat(self):
        import time as _t
        self.s.step()                                  # snapshot nodes
        m = self.s.maint_add({"node": "fast", "task": "bios", "lead_s": 0, "every_s": 86400}, "t")[0]
        self.assertEqual(m["state"], "ready")          # nothing running there
        jid = self.s.enqueue({"command": ["x"], "est_s": 100}, "t")["id"]
        self.s.step()
        self.assertNotEqual(self.row(jid)["node"], "fast")    # drained laptop gets no new job
        self.s.maint_set(m["id"], "start")
        done = self.s.maint_set(m["id"], "done")
        self.assertEqual(done["state"], "done")
        nxt = [x for x in self.s.maint_view() if x["node"] == "fast"]
        self.assertEqual(len(nxt), 1)                  # repeat booked
        self.assertGreater(nxt[0]["due"], _t.time() + 80000)
        self.assertEqual(nxt[0]["state"], "scheduled")


class GpuTest(DailyTest):
    GPU = {"util": 0, "mem_used_gb": 0.3, "mem_total_gb": 8.0, "temp_c": 40, "power_w": 10, "name": "RTX 4070"}

    def test_gpu_job_goes_to_deb_while_user_active_one_at_a_time(self):
        # Fred is at deb (CPU jobs not allowed) but the GPU is free.
        self.s.daily_report("deb", {"state": "active", "available": False, "gpu_stats": self.GPU, "gpu_ok": True})
        a = self.s.enqueue({"command": ["train"], "est_s": 3600, "gpu": True}, "t")["id"]
        b = self.s.enqueue({"command": ["train"], "est_s": 3600, "gpu": True}, "t")["id"]
        cpu = self.s.enqueue({"command": ["x"], "est_s": 100, "daily": True}, "t")["id"]
        self.s.step()
        ra, rb = self.row(a), self.row(b)
        self.assertEqual((ra["state"], ra["node"]), ("dispatched", "deb"))
        self.assertTrue(ra["nomad_id"].startswith("lbs-gpu-"))
        self.assertEqual(rb["state"], "queued")                  # one GPU job at a time
        self.assertNotEqual(self.row(cpu)["node"], "deb")        # user active: no CPU jobs there
        self.s.step()
        self.assertEqual(self.row(b)["state"], "queued")

    def test_gpu_busy_elsewhere_keeps_gpu_jobs_off_and_preempt_gpu_only(self):
        self.s.daily_report("deb", {"state": "idle", "available": True, "gpu_stats": self.GPU, "gpu_ok": False})
        g = self.s.enqueue({"command": ["train"], "est_s": 3600, "gpu": True}, "t")["id"]
        c = self.s.enqueue({"command": ["x"], "est_s": 100, "daily": True, "cpu": 4000}, "t")["id"]
        self.s.step()
        self.assertEqual(self.row(g)["state"], "queued")          # Fred's training has the GPU
        self.assertEqual(self.row(c)["node"], "deb")              # CPU jobs still welcome
        self.s.daily_report("deb", {"state": "idle", "available": True, "gpu_stats": self.GPU, "gpu_ok": True})
        self.s.step()
        self.assertEqual(self.row(g)["node"], "deb")
        res = self.s.preempt("deb", "Fred's CUDA job", which="gpu")
        self.assertEqual(res["requeued"], [g])                    # the CPU job stays
        self.assertEqual(self.row(c)["state"], "dispatched")
        self.assertEqual(self.row(g)["attempts"], 0)

    def test_compute_laptops_never_take_gpu_jobs(self):
        g = self.s.enqueue({"command": ["train"], "est_s": 60, "gpu": True}, "t")["id"]
        self.s.step()
        self.assertEqual(self.row(g)["state"], "queued")


class BigCommandTest(ServiceTest):
    def test_lists_shorten_pushed_folders_single_job_keeps_all(self):
        blob = "H4sI" + "A" * 600_000                      # a pushed folder, as base64
        jid = self.s.enqueue({"command": ["bash", "-c", f"printf %s {blob} | base64 -d"], "est_s": 10}, "t")["id"]
        r = self.s.db().execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        short = self.s.job_view(r)
        self.assertTrue(short["command_shortened"])
        self.assertLess(len(json.dumps(short)), 5000)
        self.assertEqual(self.s.job_view(r, full=True)["command"][2], f"printf %s {blob} | base64 -d")


class DashLoginTest(unittest.TestCase):
    """Tailscale-User-Login counts only on a connection made by root (tailscaled), read from /proc/net/tcp."""

    def login(self, *rows, via="100.70.0.1", whois=None):
        import types
        nodes = [{"Name": "wombat", "Address": "100.79.0.1"}, {"Name": "emu", "Address": "100.79.0.2"},
                 {"Name": "deb", "Address": "100.79.0.3"}]
        db = types.SimpleNamespace(execute=lambda q: [("wombat",), ("emu",)] if "!=" in q else [("deb",)])
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "dash_users.json"), "w") as f:
                json.dump(["fred@example.com"], f)
            with open(os.path.join(d, "tcp"), "w") as f:
                f.write("  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid\n")
                for i, (state, uid) in enumerate(rows):     # 127.0.0.1:40000 -> 127.0.0.1:7490
                    f.write(f"   {i}: 0100007F:9C40 0100007F:1D42 {state} 00000000:00000000 00:00000000 00000000  {uid}  0 1\n")
            h = types.SimpleNamespace(
                headers={"Tailscale-User-Login": "fred@example.com", **({"X-Forwarded-For": via} if via else {})},
                client_address=("127.0.0.1", 40000),
                connection=types.SimpleNamespace(getsockname=lambda: ("127.0.0.1", 7490)),
                server=types.SimpleNamespace(server_address=("127.0.0.1", 7490), sched=types.SimpleNamespace(
                    state_dir=d, raw_nodes=nodes, db=lambda: db)))
            with mock.patch.object(sched, "PROC_TCP", os.path.join(d, "tcp"), create=True), \
                    mock.patch.object(sched, "tailnet_ips", lambda ip: whois or {ip}, create=True):
                return sched.Handler.tailnet_user(h)

    def test_only_the_tailscale_proxy_may_say_who_is_logged_in(self):
        self.assertEqual(self.login(("01", 0)), "dash:fred@example.com")
        self.assertIsNone(self.login(("01", 997)))      # lb-ops or a job with curl -H
        self.assertIsNone(self.login(("05", 0)))        # closed at once: the kernel then lists it as uid 0
        self.assertIsNone(self.login())

    def test_a_request_through_the_proxy_from_a_cluster_laptop_is_not_fred(self):
        root = ("01", 0)        # every laptop is signed in as Fred, so the proxy vouches for their jobs too
        self.assertEqual(self.login(root, via="100.79.0.3"), "dash:fred@example.com")     # deb: his own laptop
        self.assertIsNone(self.login(root, via="100.79.0.1"))       # the caretaker: curl https://wombat...
        self.assertIsNone(self.login(root, via="100.79.0.2"))       # a job on emu
        self.assertIsNone(self.login(root, via="fd7a::2", whois={"fd7a::2", "100.79.0.2"}))      # the same, IPv6
        self.assertEqual(self.login(root, via="fd7a::9", whois={"fd7a::9", "100.70.0.1"}), "dash:fred@example.com")
        self.assertIsNone(self.login(root, via="fd7a::9", whois={"fd7a::9"}))       # can't tell whose it is
        self.assertIsNone(self.login(root, via=None))


class AlertTest(ServiceTest):
    def test_leased_laptop_that_nomad_hears_is_not_down(self):
        import time as _t
        self.s.step()
        name = self.s.all_nodes[0].name
        node = next(n for n in self.s.nomad.nodes if n["Name"] == name)
        node["SchedulingEligibility"] = "ineligible"     # leased: drained, takes no jobs
        node["Drain"] = True
        self.s.db().execute("UPDATE seen SET last_seen=? WHERE node=?", (_t.time() - 3 * 86400, name))
        self.s.db().commit()
        self.s.step()
        self.assertNotIn((name, "down"), {(x["node"], x["kind"]) for x in self.s.alerts()})
        node["Status"] = "down"                           # ...and if it really dies, it is DOWN
        self.s.db().execute("UPDATE seen SET last_seen=? WHERE node=?", (_t.time() - 600, name))
        self.s.db().commit()
        self.s.step()
        self.assertIn((name, "down"), {(x["node"], x["kind"]) for x in self.s.alerts()})

    def test_leased_laptop_on_battery_still_alerts(self):
        self.s.step()
        name = self.s.all_nodes[0].name
        node = next(n for n in self.s.nomad.nodes if n["Name"] == name)
        node["SchedulingEligibility"] = "ineligible"     # leased
        self.s.step()
        self.s.put_hw(name, {"on_ac": False, "battery": 12})
        self.assertIn((name, "battery"), {(x["node"], x["kind"]) for x in self.s.alerts()})
        with mock.patch.object(self.s, "maint_nodes", return_value={name}):     # someone is working on it
            self.assertEqual(self.s.alerts(), [])

    def test_laptop_down_battery_and_push(self):
        import time as _t
        self.s.step()
        names = [n.name for n in self.s.all_nodes]
        self.assertEqual(self.s.alerts(), [])
        # a laptop vanished 10 minutes ago
        self.s.db().execute("INSERT INTO seen VALUES ('koala','compute',?)", (_t.time() - 600,))
        self.s.db().commit()
        a = self.s.alerts()
        self.assertEqual([(x["node"], x["kind"], x["level"]) for x in a], [("koala", "down", "critical")])
        # on battery (charger out) is an alert too
        self.s.put_hw(names[0], {"on_ac": False, "battery": 20, "temp_c": 50})
        kinds = {(x["node"], x["kind"]) for x in self.s.alerts()}
        self.assertIn((names[0], "battery"), kinds)
        # pushes: once when new, not again within the hour, once when cleared
        sent = []
        self.s.push_all = lambda why: sent.append(why) or 1
        self.s.alert_tick(_t.time())
        self.s.alert_tick(_t.time())
        self.assertEqual(len(sent), 1)
        self.s.db().execute("UPDATE seen SET last_seen=? WHERE node='koala'", (_t.time(),))
        self.s.put_hw(names[0], {"on_ac": True, "battery": 80})
        self.s.alert_tick(_t.time())
        self.assertEqual(len(sent), 2)
        self.assertIn("cleared koala:down", sent[1])

    def test_push_subscribe_only_browser_push_services(self):
        with self.assertRaises(ValueError):
            self.s.push_subscribe({"subscription": {"endpoint": "http://169.254.169.254/latest"}})
        r = self.s.push_subscribe({"subscription": {"endpoint": "https://web.push.apple.com/QAbc"}, "label": "iPhone"})
        self.assertEqual(r["devices"], 1)
        self.s.push_subscribe({"subscription": {"endpoint": "https://web.push.apple.com/QAbc"}})
        self.assertEqual(self.s.db().execute("SELECT label FROM push_subs").fetchone()[0], "iPhone")

    def test_vapid_jwt_verifies(self):
        from lb import push
        if push.ec is None:
            self.skipTest("python cryptography not installed here (it is on wombat)")
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        import base64
        v = push.Vapid(os.path.join(self.tmp.name, "v.pem"), "https://example.invalid/")
        tok = v.jwt("https://web.push.apple.com/abc")
        h, b, sig = tok.split(".")
        raw = base64.urlsafe_b64decode(sig + "==")
        der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        v.key.public_key().verify(der, f"{h}.{b}".encode(), ec.ECDSA(hashes.SHA256()))
        self.assertEqual(push.Vapid(os.path.join(self.tmp.name, "v.pem"), "x").public, v.public)  # key persists


class TimeoutDefaultTest(unittest.TestCase):
    def test_defaults(self):
        from lb.sched import default_timeout as dt
        self.assertEqual(dt(None, False), 12 * 3600)
        self.assertEqual(dt(60, False), 2 * 3600)           # 4 x est below the 2 h floor
        self.assertEqual(dt(3 * 3600, False), 12 * 3600)    # 4 x est
        self.assertEqual(dt(None, True), 24 * 3600)         # GPU floor
        self.assertEqual(dt(60, True), 24 * 3600)
        self.assertEqual(dt(10 * 86400, False), 7 * 86400)  # hard cap
        self.assertEqual(dt(10 * 86400, True), 7 * 86400)

    def test_submit_duration_forms(self):
        for text, secs in (("90", 90), ("30m", 1800), ("2h", 7200), ("1d", 86400)):
            self.assertEqual(sched.parse_duration(text), secs)


class TimeoutAndLogsTest(ServiceTest):
    def run_job(self, **spec):
        jid = self.s.enqueue({"command": ["x"], "est_s": 100, **spec}, "t")["id"]
        self.s.step()
        r = self.row(jid)
        self.nomad.start(r["nomad_id"])
        with mock.patch.object(sched.time, "time", return_value=sched.nomad_time(T0) + 5):
            self.s.step()
        self.assertEqual(self.row(jid)["state"], "running")
        return jid, r["nomad_id"]

    def test_limit_stored_and_shown(self):
        mock.patch.object(sched, "TIMEOUT_MIN_S", 2 * 3600).start()
        self.addCleanup(mock.patch.stopall)
        jid = self.s.enqueue({"command": ["x"], "est_s": 100}, "t")["id"]
        self.assertEqual(self.row(jid)["timeout_s"], 2 * 3600)
        jid2 = self.s.enqueue({"command": ["x"], "timeout_s": 30 * 86400}, "t")["id"]
        self.assertEqual(self.row(jid2)["timeout_s"], 7 * 86400)
        gpu = self.s.enqueue({"command": ["x"], "gpu": True, "est_s": 10}, "t")["id"]
        self.assertEqual(self.row(gpu)["timeout_s"], 24 * 3600)
        self.assertEqual(self.s.job_view(self.row(jid))["time_limit"], "2.0h")

    def test_running_past_limit_is_stopped_failed_and_logs_kept(self):
        jid, nid = self.run_job(timeout_s=600)
        started = self.row(jid)["started"]
        saved = []
        self.s.save_logs = lambda job, alloc, attempt=None: saved.append((job, alloc)) or {
            "stdout": "partial out", "stderr": "partial err"}
        with mock.patch.object(sched.time, "time", return_value=started + 599):
            self.s.step()
        self.assertEqual(self.row(jid)["state"], "running")
        with mock.patch.object(sched.time, "time", return_value=started + 601):
            self.s.step()
        r = self.row(jid)
        self.assertEqual(r["state"], "failed")
        self.assertIn("timed out after", r["error"])
        self.assertIn("limit 10.0m", r["error"])
        self.assertIn("resubmit with a bigger --timeout", r["error"])
        self.assertEqual(saved, [(jid, "alloc-" + nid)])
        self.assertEqual(r["stdout_tail"], "partial out")
        self.assertIn(nid, self.nomad.purged)
        with mock.patch.object(sched.time, "time", return_value=started + 700):
            self.s.step()
        self.assertEqual(self.row(jid)["state"], "failed")     # no retry
        self.assertEqual(self.row(jid)["attempts"], 1)

    def test_timeout_ignores_retries(self):
        jid, nid = self.run_job(timeout_s=60, retries=3)
        with mock.patch.object(sched.time, "time", return_value=self.row(jid)["started"] + 61):
            self.s.step()
        self.assertEqual(self.row(jid)["state"], "failed")

    def test_preempt_resets_clock(self):
        jid, nid = self.run_job(timeout_s=600)
        first = self.row(jid)["started"]
        self.s.preempt("fast", "test", "all")
        self.assertIsNone(self.row(jid)["started"])
        self.assertEqual(self.row(jid)["state"], "queued")
        self.assertEqual(self.row(jid)["timeout_s"], 600)

    def test_cancel_keeps_logs_before_purge(self):
        jid, nid = self.run_job()
        order = []
        self.s.save_logs = lambda job, alloc, attempt=None: order.append("save") or {
            "stdout": "so far", "stderr": ""}
        orig = self.nomad.purge
        self.nomad.purge = lambda i: order.append("purge") or orig(i)
        self.s.cancel(jid)
        self.assertEqual(order, ["save", "purge"])
        r = self.row(jid)
        self.assertEqual((r["state"], r["stdout_tail"]), ("cancelled", "so far"))

    def test_cancel_before_alloc_known_does_not_fail(self):
        jid = self.s.enqueue({"command": ["x"], "est_s": 100}, "t")["id"]
        self.s.step()                      # dispatched, no allocation yet
        self.assertEqual(self.s.cancel(jid)["state"], "cancelled")

    def test_cancel_saves_real_log_file(self):
        jid, nid = self.run_job()
        body = b"line 1\nline 2\n"

        class Resp:
            def __init__(s): s.b = body
            def read(s, n=-1):
                d, s.b = s.b, b""
                return d
            def __enter__(s): return s
            def __exit__(s, *a): return False
        with mock.patch.object(sched.urllib.request, "urlopen", lambda *a, **k: Resp()):
            self.s.cancel(jid)
        with open(self.s.log_path(jid, "stdout"), "rb") as f:
            self.assertEqual(f.read(), body)


class DispatchBurstTest(ServiceTest):
    def test_burst_dispatched_in_one_step_and_submit_wakes_loop(self):
        self.assertFalse(self.s.wake.is_set())
        ids = [self.s.enqueue({"command": ["x"], "est_s": 30, "cpu": 100}, "t")["id"] for _ in range(6)]
        self.assertTrue(self.s.wake.is_set())
        self.s.step()
        self.assertEqual({self.row(i)["state"] for i in ids}, {"dispatched"})
        self.assertEqual(len(self.nomad.jobs), 6)

    def test_wait_for_next_wakes_early_but_not_faster_than_gap(self):
        import time as _t
        with mock.patch.object(sched, "LOOP_S", 30.0), mock.patch.object(sched, "COALESCE_S", 0.05), \
                mock.patch.object(sched, "MIN_STEP_GAP_S", 0.3):
            t = _t.time()
            threading.Timer(0.05, self.s.wake.set).start()
            self.s.wait_for_next(t)
            dt = _t.time() - t
            self.assertGreaterEqual(dt, 0.3)
            self.assertLess(dt, 2.0)
            self.assertFalse(self.s.wake.is_set())
