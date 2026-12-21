"""The scheduler service against a fake Nomad: dispatch, tracking, learning,
retry on another laptop, cancel, and the HTTP API's auth."""
import json
import os
import tempfile
import threading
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

    def test_failure_retries_elsewhere_then_fails(self):
        jid = self.s.enqueue({"command": ["false"], "est_s": 100}, "tester")["id"]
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
