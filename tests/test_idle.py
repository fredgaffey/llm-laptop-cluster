"""lb.idle: the daily-laptop watcher's state machine and process finding."""
import unittest

from lb.idle import (DEFAULTS, Obs, Policy, apply_fake, descendants, job_pids, parse_hid_idle,
                     parse_logind)

AWAY = DEFAULTS["idle_after_s"] + 1


class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.p = Policy()

    def test_no_jobs_states(self):
        self.assertEqual(self.p.step(0, Obs(idle_s=5), False).state, "active")
        d = self.p.step(0, Obs(idle_s=AWAY), False)
        self.assertEqual((d.state, d.available, d.action), ("idle", True, None))
        self.assertFalse(self.p.step(0, Obs(idle_s=AWAY, on_ac=False), False).available)
        # Fred's GPU training doesn't keep CPU jobs off (it's GPU-bound) ...
        b = self.p.step(0, Obs(idle_s=AWAY, gpu="python pid 1, 7.5 GB"), False)
        self.assertEqual((b.state, b.available), ("idle", True))
        # ... it only keeps --gpu jobs off
        ok, why = self.p.gpu_ok(Obs(idle_s=5, gpu="python pid 1, 7.5 GB"))
        self.assertFalse(ok)
        self.assertIn("GPU", why)
        self.assertTrue(self.p.gpu_ok(Obs(idle_s=5))[0])          # keyboard use doesn't matter
        self.assertFalse(self.p.gpu_ok(Obs(idle_s=AWAY, mem_free_gb=2))[0])
        self.assertEqual(self.p.step(0, Obs(idle_s=AWAY, mem_free_gb=3), False).state, "blocked")
        self.assertEqual(self.p.step(0, Obs(idle_s=AWAY, disk_free_gb=2), False).state, "blocked")

    def test_threshold_is_config(self):
        p = Policy({"idle_after_s": 60})
        self.assertTrue(p.step(0, Obs(idle_s=61), False).available)

    def test_return_pauses_at_once_then_resumes_when_away_again(self):
        self.assertEqual(self.p.step(0, Obs(idle_s=AWAY), True).state, "idle")
        d = self.p.step(2, Obs(idle_s=1, cpu_pct=10), True)
        self.assertEqual((d.state, d.available, d.action), ("paused", False, "pause"))
        d = self.p.step(4, Obs(idle_s=3, cpu_pct=10), True)
        self.assertEqual((d.state, d.action), ("paused", None))       # only once
        # light use for a while: stays paused
        d = self.p.step(600, Obs(idle_s=100, cpu_pct=15), True)
        self.assertEqual(d.state, "paused")
        d = self.p.step(1300, Obs(idle_s=AWAY), True)
        self.assertEqual((d.state, d.available, d.action), ("idle", True, "resume"))
        self.assertFalse(self.p.paused)

    def test_heavy_cpu_for_30s_preempts(self):
        self.p.step(0, Obs(idle_s=1, cpu_pct=90), True)                  # pause
        self.assertEqual(self.p.step(10, Obs(idle_s=1, cpu_pct=90), True).state, "paused")
        self.assertEqual(self.p.step(29, Obs(idle_s=1, cpu_pct=90), True).action, None)
        d = self.p.step(31, Obs(idle_s=1, cpu_pct=90), True)
        self.assertEqual((d.state, d.action), ("preempting", "preempt"))
        self.assertIn("CPU", d.reason)

    def test_cpu_spike_resets(self):
        self.p.step(0, Obs(idle_s=1, cpu_pct=90), True)
        self.p.step(20, Obs(idle_s=1, cpu_pct=5), True)                   # back to light
        self.assertEqual(self.p.step(40, Obs(idle_s=1, cpu_pct=90), True).state, "paused")
        self.assertEqual(self.p.step(70, Obs(idle_s=1, cpu_pct=90), True).action, "preempt")

    def test_low_ram_or_gpu_preempts_even_when_away(self):
        p = Policy()
        self.assertEqual(p.step(0, Obs(idle_s=AWAY, mem_free_gb=2), True).action, "pause")
        self.assertEqual(p.step(31, Obs(idle_s=AWAY, mem_free_gb=2), True).action, "preempt")
        p = Policy()        # CPU jobs keep running beside Fred's GPU work
        p.step(0, Obs(idle_s=AWAY, gpu="python pid 9, 6 GB"), True)
        d = p.step(30, Obs(idle_s=AWAY, gpu="python pid 9, 6 GB"), True)
        self.assertIsNone(d.action)

    def test_long_pause_preempts(self):
        self.p.step(0, Obs(idle_s=1, cpu_pct=5), True)
        self.assertEqual(self.p.step(1799, Obs(idle_s=300, cpu_pct=5), True).state, "paused")
        d = self.p.step(1800, Obs(idle_s=300, cpu_pct=5), True)
        self.assertEqual((d.state, d.action), ("preempting", "preempt"))
        self.p.preempted()
        self.assertEqual(self.p.step(1802, Obs(idle_s=302), False).state, "active")

    def test_jobs_gone_resets(self):
        self.p.step(0, Obs(idle_s=1), True)
        self.assertTrue(self.p.paused)
        self.p.step(5, Obs(idle_s=1), False)
        self.assertFalse(self.p.paused)

    def test_fake(self):
        o = apply_fake(Obs(idle_s=3, cpu_pct=1), {"idle_s": 900, "cpu_pct": 95})
        self.assertEqual((o.idle_s, o.cpu_pct), (900, 95))


class ParseTest(unittest.TestCase):
    def test_hid_idle(self):
        self.assertAlmostEqual(parse_hid_idle('  | |   "HIDIdleTime" = 2500000000\n'), 2.5)
        self.assertIsNone(parse_hid_idle("nothing"))

    def test_logind(self):
        self.assertEqual(parse_logind("IdleHint=no\nIdleSinceHintMonotonic=0\n", 10**9), 0.0)
        self.assertAlmostEqual(parse_logind("IdleHint=yes\nIdleSinceHintMonotonic=4000000\n", 10_000_000), 6.0)
        self.assertIsNone(parse_logind("", 1))


class PidsTest(unittest.TestCase):
    ROWS = [
        (100, 1, 501, "/Users/fred/.local/bin/nomad agent -config=x"),
        (200, 100, 501, '/Users/fred/.local/bin/nomad executor {"LogFile":"/d/alloc/aaaa-1111/main/executor.out"}'),
        (201, 200, 501, "/bin/bash -lc eval ..."),
        (202, 201, 501, "python3 work.py"),
        (203, 202, 501, "python3 worker"),
        (300, 100, 501, '/Users/fred/.local/bin/nomad executor {"LogFile":"/d/alloc/bbbb-2222/main/executor.out"}'),
        (301, 300, 501, "sleep 100"),
        (400, 1, 501, "/Applications/Safari"),            # Fred's own: never
        (401, 202, 0, "sudo something"),                   # not fred's: can't touch anyway
    ]

    def test_descendants(self):
        self.assertEqual(descendants(self.ROWS, {200}), {201, 202, 203, 401})

    def test_only_this_allocs_processes_never_nomad_or_fred(self):
        pids = job_pids(["aaaa-1111"], rows=self.ROWS, uid=501, environ_scan=False)
        self.assertEqual(pids, {201, 202, 203})
        both = job_pids(["aaaa-1111", "bbbb-2222"], rows=self.ROWS, uid=501, environ_scan=False)
        self.assertEqual(both, {201, 202, 203, 301})
        self.assertEqual(job_pids([], rows=self.ROWS, uid=501), set())
        self.assertEqual(job_pids(["cccc"], rows=self.ROWS, uid=501, environ_scan=False), set())


if __name__ == "__main__":
    unittest.main()
