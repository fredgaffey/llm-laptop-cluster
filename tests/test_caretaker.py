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

    def test_a_hanging_fix_is_reported_and_the_check_goes_on(self):
        self.run_cmd.side_effect = self.C.subprocess.TimeoutExpired("systemctl", 300)
        self.C.run_approved()
        self.assertIn("300", self.done[0])
        self.assertNotIn("caretaker stopped", self.done[0])

    def test_a_claude_timeout_counts_as_looked_at(self):
        from unittest import mock
        self.run_cmd.side_effect = self.C.subprocess.TimeoutExpired("claude", 1800)
        alert = {"node": "emu", "kind": "disk", "text": "emu disk"}
        with mock.patch.object(self.C, "get", lambda url, *a: {"alerts": [alert]} if url.endswith("/alerts") else {}), \
                mock.patch.object(self.C, "run_approved"), mock.patch.object(self.C, "fallback_probe"), \
                mock.patch("builtins.open", self.token_open(open)):
            self.assertEqual(self.C.main([]), 1)
        self.assertIn("emu:disk", self.C.load_state()["seen"])

    @staticmethod
    def token_open(real):
        import io
        return lambda p, *a, **kw: io.StringIO("tok") if p == "/etc/lb/claude.token" else real(p, *a, **kw)

    def test_lost_report_is_resent_without_running_the_fix_again(self):
        self.down = 30
        self.C.run_approved()
        self.assertEqual(self.done, [])
        self.C.run_approved()
        self.assertEqual(self.run_cmd.call_count, 1)
        self.assertIn("exit 0", self.done[0])


class AlertKeyTest(unittest.TestCase):
    """/alerts entries have node and kind, no key: every alert used to count as the same one."""
    DOWN = {"node": "koala", "kind": "down", "level": "critical", "text": "koala is DOWN"}
    DISK = {"node": "emu", "kind": "disk", "level": "warning", "text": "emu disk nearly full"}

    PROP = {"node": "caretaker", "kind": "proposal3", "level": "warning", "text": "ACTION PROPOSED: x"}

    def prompts(self, *rounds):
        """main() once per list of alerts, a minute apart: what Claude was asked each time (None: not called)."""
        import io, tempfile
        from unittest import mock
        from lb import caretaker as C
        out, real = [], open
        with tempfile.TemporaryDirectory() as d, mock.patch.object(C, "STATE", d + "/s.json"),                 mock.patch.object(C, "run_approved"), mock.patch.object(C, "fallback_probe"),                 mock.patch.object(C, "nomad_token", return_value="t"),                 mock.patch("builtins.open", lambda p, *a, **k: io.StringIO("t") if str(p).startswith("/etc/lb")
                           else real(p, *a, **k)),                 mock.patch.object(C.subprocess, "run") as run, mock.patch.object(C.time, "time") as clock:
            run.return_value = mock.Mock(returncode=0, stdout="looked", stderr="")
            C.save_state({"daily": 1e9})
            for i, alerts in enumerate(rounds):
                clock.return_value = 1e9 + 60 * i
                run.reset_mock()
                with mock.patch.object(C, "get", lambda url, *a: {"alerts": alerts} if url.endswith("/alerts") else {}):
                    C.main([])
                out.append(run.call_args[0][0][2] if run.called else None)
        return out

    def test_a_second_alert_within_the_hour_is_still_new(self):
        first, same, second = self.prompts([self.DOWN], [self.DOWN], [self.DOWN, self.DISK])
        self.assertIn("koala is DOWN", first)
        self.assertIsNone(same)
        self.assertIn("unhandled alerts: emu disk", second or "")

    def test_its_own_waiting_proposal_does_not_wake_it(self):
        self.assertEqual(self.prompts([self.PROP]), [None])


class RanRecordTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        from unittest import mock
        from lb import caretaker as C
        self.C, self.mock = C, mock
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = mock.patch.object(C, "STATE", d.name + "/s.json")
        p.start()
        self.addCleanup(p.stop)

    def test_a_failed_write_keeps_the_old_record(self):
        self.C.save_state({"ran": {"1:5.0": "exit 0"}})

        def full(obj, f, **kw):
            f.write('{"ran"')
            raise OSError(28, "No space left on device")
        with self.mock.patch.object(self.C.json, "dump", full), self.assertRaises(OSError):
            self.C.save_state({"ran": {"1:5.0": "exit 0"}, "seen": {}})
        self.assertEqual(self.C.load_state(), {"ran": {"1:5.0": "exit 0"}})

    def test_a_second_caretaker_does_not_run_the_same_fix(self):
        C, runs, reply = self.C, [], []

        def fix(*a, **kw):
            runs.append(a)
            if len(runs) == 1:          # `--force` by hand while the timer's run is busy: its state is older
                C.save_state({})
                reply.append(C.main(["--force"]))
            return self.mock.Mock(returncode=0, stdout="", stderr="")

        def get(url, token=None, body=None):
            if url.endswith("/proposals"):
                return [{"id": 1, "state": "approved", "decided_at": 5.0, "cmds": ["python3 -m lb.sched cancel j"]}]
            return {}
        with self.mock.patch.object(C, "get", get), self.mock.patch.object(C, "nomad_token", return_value="t"), \
                self.mock.patch.object(C.subprocess, "run", fix), \
                self.mock.patch.object(C, "fallback_probe", return_value="fresh"), \
                self.mock.patch.object(C, "decide", return_value=None):
            C.main([])
        self.assertEqual(len(runs), 1)
