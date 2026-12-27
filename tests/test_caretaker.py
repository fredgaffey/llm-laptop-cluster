import unittest

from lb.caretaker import decide

NOW = 1_000_000.0
A = [{"key": "emu:hot", "text": "emu is hot"}]


class DecideTest(unittest.TestCase):
    def test_quiet_cluster_costs_nothing(self):
        self.assertIsNone(decide([], {"daily": NOW - 60}, {"five": 10, "week": 10}, NOW, False))

    def test_new_alert_calls_once_an_hour(self):
        self.assertIn("emu is hot", decide(A, {"daily": NOW}, {"five": 10, "week": 10}, NOW, False))
        seen = {"daily": NOW, "seen": {"emu:hot": NOW - 600}}
        self.assertIsNone(decide(A, seen, {"five": 10, "week": 10}, NOW, False))
        seen["seen"]["emu:hot"] = NOW - 3700
        self.assertIsNotNone(decide(A, seen, {"five": 10, "week": 10}, NOW, False))

    def test_daily_check_up(self):
        self.assertIn("daily", decide([], {"daily": NOW - 90000}, {"five": 10, "week": 10}, NOW, False))

    def test_leaves_room_for_fred(self):
        self.assertIsNone(decide(A, {}, {"five": 75, "week": 10}, NOW, False))
        self.assertIsNone(decide(A, {}, {"five": 10, "week": 95}, NOW, False))
        self.assertIsNotNone(decide(A, {}, {"five": 75, "week": 10}, NOW, True))     # --force


class FallbackProbeTest(unittest.TestCase):
    def test_fresh_reading_means_no_probe(self):
        from unittest import mock
        from lb import caretaker as C
        with mock.patch.object(C, "get", return_value={"accounts": {"default": {"age_s": 30}}}), \
                mock.patch("lb.ledger.probe_event") as probe:
            self.assertEqual(C.fallback_probe(0), "fresh")
            probe.assert_not_called()

    def test_old_reading_is_replaced(self):
        from unittest import mock
        from lb import caretaker as C
        with mock.patch.object(C, "get", return_value={"accounts": {"default": {"age_s": 50000}}}), \
                mock.patch("lb.ledger.probe_event", return_value={"type": "rate_limit_event"}), \
                mock.patch("lb.ledger.send_reading") as send, \
                mock.patch("builtins.open", mock.mock_open(read_data="tok\n")):
            self.assertEqual(C.fallback_probe(0), "probed")
            self.assertEqual(send.call_args[0][1:3], ("tok", "default"))


class RunApprovedTest(unittest.TestCase):
    """An approved lb-sched restart takes the scheduler away just as its result is reported
    (27 Dec 2026: the report was lost, so the restart ran again every 10 minutes)."""

    def setUp(self):
        import tempfile
        from unittest import mock
        from lb import caretaker as C
        self.C, self.down, self.done = C, 0, []
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        ok = mock.Mock(returncode=0, stdout="", stderr="")
        for p in (mock.patch.object(C, "STATE", d.name + "/s.json"), mock.patch.object(C, "get", self.get),
                  mock.patch.object(C, "nomad_token", return_value="t"), mock.patch.object(C.time, "sleep")):
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(C.subprocess, "run", return_value=ok)
        self.run_cmd = p.start()
        self.addCleanup(p.stop)

    def get(self, url, token=None, body=None):
        if url.endswith("/proposals"):
            return [{"id": 1, "state": "approved", "decided_at": 5.0, "cmds": ["sudo systemctl restart lb-sched"]}]
        if self.down:
            self.down -= 1
            raise OSError("connection refused")
        self.done.append(body["result"])
        return {}

    def test_report_waits_for_the_restarted_scheduler(self):
        self.down = 3
        self.C.run_approved()
        self.assertEqual(len(self.done), 1)
        self.assertIn("exit 0", self.done[0])

    def test_lost_report_is_resent_without_running_the_fix_again(self):
        self.down = 30
        self.C.run_approved()
        self.assertEqual(self.done, [])
        self.C.run_approved()
        self.assertEqual(self.run_cmd.call_count, 1)
        self.assertIn("exit 0", self.done[0])
