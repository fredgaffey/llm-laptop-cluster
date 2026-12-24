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

    def test_return_keeps_jobs_running_but_takes_no_new_ones(self):
        self.assertEqual(self.p.step(0, Obs(idle_s=AWAY), True).state, "idle")
        d = self.p.step(2, Obs(idle_s=1, cpu_pct=90), True)          # Fred back, even busy
        self.assertEqual((d.state, d.available, d.action), ("active", False, None))   # no freezing
        d = self.p.step(3600, Obs(idle_s=1, cpu_pct=90), True)       # for an hour: still not moved
        self.assertIsNone(d.action)
        d = self.p.step(4300, Obs(idle_s=AWAY), True)
        self.assertEqual((d.state, d.available, d.action), ("idle", True, None))

    def test_unfit_machine_moves_jobs_after_a_while(self):
        p = Policy()
        d = p.step(0, Obs(idle_s=AWAY, mem_free_gb=2), True)
        self.assertEqual((d.state, d.action), ("blocked", None))
        self.assertEqual(p.step(31, Obs(idle_s=AWAY, mem_free_gb=2), True).action, "preempt")
        p = Policy()        # a short dip doesn't
        p.step(0, Obs(idle_s=AWAY, mem_free_gb=2), True)
        p.step(20, Obs(idle_s=AWAY), True)
        self.assertIsNone(p.step(40, Obs(idle_s=AWAY, mem_free_gb=2), True).action)
        p = Policy()        # CPU jobs keep running beside Fred's GPU work
        p.step(0, Obs(idle_s=AWAY, gpu="python pid 9, 6 GB"), True)
        self.assertIsNone(p.step(30, Obs(idle_s=AWAY, gpu="python pid 9, 6 GB"), True).action)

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


class GpuHoldTest(unittest.TestCase):
    """After someone else uses deb's GPU, it isn't offered again for gpu_hold_s
    (24 Dec 2026: a requeued job landed back in 30 s and fought Fred's job)."""
    def test_hold_after_outside_use(self):
        from lb import idle
        w = object.__new__(idle.Watcher)
        w.cfg = dict(idle.DEFAULTS) if hasattr(idle, "DEFAULTS") else dict(idle.CFG)
        w.policy = idle.Policy(w.cfg)
        w.gpu_allocs, w.gpu_pressure_since, w.gpu_busy_at, w.last_preempt_try = [], None, 0.0, 0.0
        obs = lambda gpu: idle.Obs(idle_s=9999, cpu_pct=0, mem_free_gb=20, disk_free_gb=100, gpu=gpu, on_ac=True)
        w.gpu_tick(1000.0, obs("python pid 1, 0.7 GB"), set())
        self.assertFalse(w.gpu_state[0])
        w.gpu_tick(1100.0, obs(None), set())            # free again, but only 100 s later
        self.assertFalse(w.gpu_state[0])
        self.assertIn("offered again in", w.gpu_state[1])
        w.gpu_tick(1000.0 + w.cfg["gpu_hold_s"] + 1, obs(None), set())
        self.assertTrue(w.gpu_state[0])
