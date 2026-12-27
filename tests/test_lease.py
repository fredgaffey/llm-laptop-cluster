"""Whole-laptop leases: the baseline diff classifier, the decision order
(owner > deterministic > Claude > RESTORE), and the hub's lease states."""
import os
import tempfile
import unittest
from unittest import mock

from lb import lease as L
from lb import sched
from tests.test_sched_service import FakeNomad, nomad_node

BASE = """### kernel
6.8.0-50-generic
### dpkg
bash
git-annex
nomad
### units-enabled
nomad.service
ssh.service
### units-running
nomad.service
ssh.service
### sysctl
kernel.random.entropy_avail = 256
vm.swappiness = 60
### etc
/etc/hosts aaaa
/etc/nomad.d/nomad.hcl bbbb
/etc/ssh/sshd_config cccc
/etc/ld.so.cache dddd
### users
fred:1000:/home/fred:/bin/bash
### cron
### ports
100.1.1.1:4646
### apt
deb http://archive.ubuntu.com/ubuntu noble main
### disk
40
"""


def changed(**edits):
    """BASE with sections replaced/extended: edits = {section: (add, remove)}."""
    p = L.parse(BASE)
    for sec, (add, rem) in edits.items():
        p[sec] = (p[sec] - set(rem)) | set(add)
    return p


class ClassifyTest(unittest.TestCase):
    def cls(self, **edits):
        return L.classify(L.diff(L.parse(BASE), changed(**edits)))

    def test_nothing_changed(self):
        self.assertEqual(self.cls()[0], "empty")

    def test_noise_ignored(self):
        level, _ = self.cls(sysctl=(["kernel.random.entropy_avail = 3000"], ["kernel.random.entropy_avail = 256"]),
                            etc=(["/etc/ld.so.cache eeee"], ["/etc/ld.so.cache dddd"]),
                            disk=(["45"], ["40"]))
        self.assertEqual(level, "empty")

    def test_added_packages_restore(self):
        level, why = self.cls(dpkg=(["ffmpeg", "libx264"], []),
                              etc=(["/etc/ffmpeg/x.conf ffff", "/etc/ld.so.cache eeee"], ["/etc/ld.so.cache dddd"]))
        self.assertEqual(level, "restore")
        self.assertIn("2 package(s) added", why[0])

    def test_ansible_file_edit_restore(self):
        self.assertEqual(self.cls(etc=(["/etc/nomad.d/nomad.hcl zzzz"], ["/etc/nomad.d/nomad.hcl bbbb"]))[0],
                         "restore")

    def test_nomad_stopped_restore(self):
        self.assertEqual(self.cls(**{"units-running": ([], ["nomad.service"])})[0], "restore")

    def test_big_disk_growth_restore(self):
        self.assertEqual(self.cls(disk=(["90"], ["40"]))[0], "restore")

    def test_unclear_cases(self):
        cases = {
            "kernel": dict(kernel=(["6.11.0-custom"], ["6.8.0-50-generic"])),
            "sysctl": dict(sysctl=(["vm.swappiness = 10"], ["vm.swappiness = 60"])),
            "etc outside setup": dict(etc=(["/etc/ssh/sshd_config 9999"], ["/etc/ssh/sshd_config cccc"])),
            "new etc file without packages": dict(etc=(["/etc/profile.d/x.sh 1111"], [])),
            "new service": dict(**{"units-enabled": (["evil.service"], [])}),
            "apt source": dict(apt=(["deb http://ppa.example/x noble main"], [])),
            "user": dict(users=(["bob:1001:/home/bob:/bin/bash"], [])),
            "cron": dict(cron=(["root: * * * * * /x"], [])),
            "port": dict(ports=(["0.0.0.0:8080"], [])),
            "removed package": dict(dpkg=([], ["git-annex"])),
        }
        for name, edits in cases.items():
            with self.subTest(name):
                self.assertEqual(self.cls(**edits)[0], "unclear")


class DecideTest(unittest.TestCase):
    def setUp(self):
        self.api = mock.patch.object(sched, "api").start()
        self.snap = mock.patch.object(L, "snapshot").start()
        mock.patch.object(L, "ssh", return_value=mock.Mock(stdout="journal lines")).start()
        mock.patch.object(sched, "coord_log").start()
        self.addCleanup(mock.patch.stopall)
        self.api.return_value = {"text": BASE}

    def test_owner_word_first(self):
        for said, want in (("clean", "KEEP"), ("dirty", "RESTORE"), ("wipe", "WIPE")):
            self.assertEqual(L.decide("emu", {"owner_state": said})[0], want)
        self.snap.assert_not_called()

    def test_no_word_unchanged_keep(self):
        self.snap.return_value = BASE
        judge = mock.Mock()
        self.assertEqual(L.decide("emu", {"owner": "a"}, judge)[0], "KEEP")
        judge.assert_not_called()

    def test_no_word_packages_restore_without_claude(self):
        self.snap.return_value = BASE.replace("nomad\n", "nomad\nffmpeg\n", 1)
        judge = mock.Mock()
        self.assertEqual(L.decide("emu", {"owner": "a"}, judge)[0], "RESTORE")
        judge.assert_not_called()

    def test_unclear_asks_claude(self):
        self.snap.return_value = BASE.replace("6.8.0-50-generic", "6.11.0-custom")
        judge = mock.Mock(return_value=("WIPE", "custom kernel"))
        decision, why = L.decide("emu", {"owner": "a"}, judge)
        self.assertEqual(decision, "WIPE")
        self.assertIn("custom kernel", why)
        self.assertIn("kernel changed", judge.call_args[0][3][0])

    def test_unclear_without_claude_restores(self):
        self.snap.return_value = BASE.replace("6.8.0-50-generic", "6.11.0-custom")
        self.assertEqual(L.decide("emu", {"owner": "a"}, lambda *a: None)[0], "RESTORE")

    def test_claude_output_parsing(self):
        for out, want in (("RESTORE: added docker\n", ("RESTORE", "added docker")),
                          ("**WIPE** - new kernel", ("WIPE", "new kernel")),
                          ("I think maybe", None)):
            with self.subTest(out):
                got = L.claude_judge("emu", {"owner": "a"}, {}, [], "", runner=lambda p, o=out: o)
                self.assertEqual(got, want)


class LeaseStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        nodes = [nomad_node("wombat", 4, 4000, 8000), nomad_node("emu", 6, 14250, 7000),
                 nomad_node("possum", 4, 4000, 8000)]
        nodes[0]["Address"] = "nomad.test"          # /v1/nodes has Address, not HTTPAddr
        for n in nodes[1:]:
            n["Address"] = "10.0.0.9"
        self.nomad = FakeNomad(nodes)
        self.calls = []
        orig = self.nomad._req

        def req(method, path, body=None, timeout=10):
            if method == "POST" and ("/drain" in path or "/eligibility" in path or "/client/metadata" in path):
                self.calls.append((path, body))
                if "/drain" in path:
                    nid = path.split("/")[3]
                    for n in self.nomad.nodes:
                        if n["ID"] == nid:
                            n["Drain"] = body.get("DrainSpec") is not None
                return {}
            return orig(method, path, body, timeout)
        self.nomad._req = req
        with mock.patch.object(sched, "load_speeds", return_value={}):
            self.s = sched.Scheduler(os.path.join(self.tmp.name, "db"), self.nomad)

    def test_lease_lifecycle(self):
        r = self.s.lease({"node": "emu", "seconds": 3600, "reason": "kernel work", "owner": "agentA"}, "tok")
        self.assertEqual(r["state"], "draining")
        self.assertIsNone(r["warning"])
        self.assertTrue(any("/drain" in p for p, _ in self.calls))
        self.assertIn(("/v1/client/metadata?node_id=id-emu", {"Meta": {"lb_lease": "agentA"}}), self.calls)
        # the scheduler places nothing there
        jid = self.s.enqueue({"command": ["x"], "est_s": 10}, "t")["id"]
        self.s.step()
        self.assertNotEqual(self.s.db().execute("SELECT node FROM jobs WHERE id=?", (jid,)).fetchone()[0], "emu")
        self.nomad.nodes[1]["Drain"] = False          # Nomad finished draining
        self.s.step()
        self.assertEqual(self.s.lease_row("emu")["state"], "leased")
        before = self.s.lease_row("emu")["expires"]
        self.assertAlmostEqual(self.s.extend("emu", 7200)["expires"], before + 7200, delta=1)
        self.assertEqual(self.s.release("emu", "dirty")["state"], "dirty")
        # someone else can't have it; the same owner can, as it is
        with self.assertRaises(ValueError):
            self.s.lease({"node": "emu", "owner": "agentB", "reason": "x"}, "tok")
        self.assertEqual(self.s.lease({"node": "emu", "owner": "agentA", "reason": "again"}, "tok")["state"], "leased")
        self.s.release("emu")
        self.s.decide("emu", "RESTORE", "owner said dirty")
        self.assertEqual(self.s.reclaim_view()["dirty"][0]["decision"], "RESTORE")
        self.s.restoring("emu")
        self.assertEqual(self.s.ready("emu", "test")["state"], "ready")
        self.assertIsNone(self.s.lease_row("emu"))
        self.assertIn(("/v1/node/id-emu/eligibility", {"Eligibility": "eligible"}), self.calls)

    def test_lease_asked_for_mid_step_is_not_leased_while_jobs_still_drain(self):
        orig = self.nomad._req

        def req(method, path, body=None, timeout=10):
            if path.startswith("/v1/nodes?"):
                before = [dict(n) for n in orig(method, path, body, timeout)]
                if not self.s.lease_row("emu"):         # the agent's request lands just after this list was made
                    self.s.lease({"node": "emu", "reason": "x", "owner": "a"}, "t")
                return before
            return orig(method, path, body, timeout)
        self.nomad._req = req
        self.s.all_nodes = [mock.Mock(role="compute")]
        with mock.patch.object(self.s, "track"):
            self.s.step()
        self.assertEqual(self.s.lease_row("emu")["state"], "draining")
        self.nomad.nodes[1]["Drain"] = False
        self.s.step()
        self.assertEqual(self.s.lease_row("emu")["state"], "leased")

    def test_server_lease_warns(self):
        r = self.s.lease({"node": "wombat", "reason": "x", "owner": "a"}, "t")
        self.assertIn("never stop", r["warning"])

    def test_no_cap_but_expiry_required(self):
        for n in ("emu", "possum", "wombat"):
            self.s.lease({"node": n, "reason": "x", "owner": "a", "seconds": 600}, "t")
        with self.assertRaises(ValueError):
            self.s.extend("emu", 30 * 86400)
        with self.assertRaises(ValueError):
            self.s.lease({"node": "emu", "seconds": 8 * 86400}, "t")

    def test_expiry_makes_dirty_without_owner_word(self):
        self.s.lease({"node": "emu", "reason": "x", "owner": "a", "seconds": 60}, "t")
        self.s.db().execute("UPDATE leases SET expires=0")
        self.s.step()
        r = self.s.lease_row("emu")
        self.assertEqual((r["state"], r["owner_state"]), ("dirty", None))
        self.assertIn("expired", r["note"])

    def test_wipe_goes_needs_reinstall(self):
        self.s.lease({"node": "emu", "reason": "x", "owner": "a"}, "t")
        self.s.release("emu", "wipe")
        self.assertEqual(self.s.decide("emu", "WIPE", "owner said wipe")["state"], "needs-reinstall")
        self.assertIn(("/v1/node/id-emu/eligibility", {"Eligibility": "ineligible"}), self.calls)

    def test_baseline_round_trip(self):
        self.s.lease({"node": "emu", "reason": "x", "owner": "a"}, "t")
        self.s.put_baseline("emu", BASE)
        self.assertEqual(self.s.get_baseline("emu"), BASE)

    def test_pool_full_signal(self):
        self.s.lease({"node": "emu", "reason": "x", "owner": "a"}, "t")
        self.s.lease({"node": "possum", "reason": "x", "owner": "a"}, "t")
        self.s.release("emu")
        # one 4-core job fills wombat (the only clean laptop); a second can't start; queued > 2 min
        for i in range(2):
            self.s.enqueue({"command": ["x"], "cpu": 4000, "est_s": 600}, "t")
        self.s.db().execute("UPDATE jobs SET submitted=submitted-1000")
        self.s.step()             # first starts on wombat, second must wait: starved
        v = self.s.reclaim_view()
        self.assertTrue(v["pool_full"])
        self.assertEqual([d["node"] for d in v["dirty"]], ["emu"])


if __name__ == "__main__":
    unittest.main()
