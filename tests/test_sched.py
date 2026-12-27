import os
import tempfile
import unittest

from lb.sched import (DEFAULT_RUN_S, EWMA, History, Job, Node, eligible, estimates,
                      load_speeds, missing_bytes, plan, run_s, wait_s)

NOW = 1000.0
GB = 1_000_000_000


def node(name, speed=1.0, cores=8, mem=16000, **kw):
    cpu = cores * 1000
    kw.setdefault("cpu_free", cpu)
    kw.setdefault("mem_free", mem)
    return Node(name=name, cpu_total=cpu, mem_total=mem, cores=cores, speed=speed, **kw)


def job(id="j", kind="k", **kw):
    return Job(id=id, kind=kind, **kw)


def placed(decisions):
    return {d.job: d.node for d in decisions}


class EftTest(unittest.TestCase):
    def test_picks_fast_laptop(self):
        nodes = [node("wombat", 0.35), node("possum", 1.3), node("emu", 1.0)]
        d = plan([job(est_s=600)], nodes, History(), NOW)
        self.assertEqual(placed(d), {"j": "possum"})
        self.assertAlmostEqual(d[0].est.run, 600 / 1.3)

    def test_waits_for_busy_fast_laptop_when_still_sooner(self):
        # possum is full for 100 s more; the 1000 s job takes 333 s there vs 2857 s on wombat
        possum = node("possum", 3.0, cores=4, cpu_free=0, running=[(NOW + 100, 4000, 0)])
        d = plan([job(est_s=1000)], [node("wombat", 0.35), possum], History(), NOW)
        self.assertIsNone(d[0].node)
        self.assertEqual(d[0].held_for, "possum")
        self.assertAlmostEqual(d[0].est.wait, 100)

    def test_does_not_wait_when_slow_laptop_is_sooner(self):
        possum = node("possum", 3.0, cores=4, cpu_free=0, running=[(NOW + 5000, 4000, 0)])
        d = plan([job(est_s=1000)], [node("wombat", 0.35), possum], History(), NOW)
        self.assertEqual(placed(d), {"j": "wombat"})

    def test_data_locality_beats_raw_speed(self):
        # DESIGN.md: 300 GB of deps cached on wombat at 100 MB/s = 50 min to move;
        # wombat runs it in 40 min, possum in 15 min. Wombat finishes first.
        hist = History({("build", "wombat"): 2400, ("build", "possum"): 900})
        nodes = [node("wombat", 0.35, bw=100e6, cached={"deps@1"}),
                 node("possum", 1.3, bw=100e6)]
        j = job(kind="build", needs={"deps@1": 300 * GB})
        ests = {e.node: e for e in estimates(j, nodes, hist, NOW)}
        self.assertAlmostEqual(ests["possum"].transfer, 3000)
        self.assertEqual(ests["wombat"].transfer, 0)
        self.assertEqual(placed(plan([j], nodes, hist, NOW)), {"j": "wombat"})

    def test_small_dependency_does_not_outweigh_speed(self):
        hist = History({("build", "wombat"): 2400, ("build", "possum"): 900})
        nodes = [node("wombat", 0.35, bw=100e6, cached={"deps@1"}), node("possum", 1.3, bw=100e6)]
        j = job(kind="build", needs={"deps@1": 1 * GB})
        self.assertEqual(placed(plan([j], nodes, hist, NOW)), {"j": "possum"})

    def test_annex_inputs_count_only_where_missing(self):
        j = job(inputs={"a.wav": 3 * GB, "b.wav": 1 * GB},
                input_nodes={"a.wav": {"dingo"}, "b.wav": {"dingo", "koala"}})
        self.assertEqual(missing_bytes(j, node("dingo")), 0)
        self.assertEqual(missing_bytes(j, node("koala")), 3 * GB)
        self.assertEqual(missing_bytes(j, node("emu")), 4 * GB)


class BookingTest(unittest.TestCase):
    def setUp(self):
        # One fast laptop, busy for 100 s; one very slow one.
        self.fast = node("fast", 3.0, cores=2, cpu_free=0, mem=8000,
                         running=[(NOW + 100, 2000, 0)])
        self.slow = node("slow", 0.1, cores=2, mem=8000)

    def test_booking_blocks_later_job_that_would_collide(self):
        big = job("big", est_s=600, cpu=2000, priority=5)        # waits 100 s for fast
        long = job("long", est_s=3000, cpu=2000, submitted=1)    # would run past t+100
        d = {x.job: x for x in plan([big, long], [self.fast, self.slow], History(), NOW)}
        self.assertEqual(d["big"].held_for, "fast")
        # "long" can't start on fast before big's booking ends (100 + 200 s)
        self.assertEqual(d["long"].held_for, "fast")
        self.assertAlmostEqual(d["long"].est.wait, 300)

    def test_wait_s_respects_booking(self):
        n = node("n", cores=2, cpu_free=2000, held=[(NOW + 100, NOW + 400, 2000, 0)])
        self.assertEqual(wait_s(job(cpu=2000), n, NOW, 50), 0)       # fits before it
        self.assertEqual(wait_s(job(cpu=2000), n, NOW, 150), 400)    # collides: after it
        self.assertEqual(wait_s(job(cpu=1000), n, NOW, 50), 0)

    def test_backfill_short_job_before_booking(self):
        # fast frees 1 core at +100 and the rest at +500. "big" (2 cores) books +500.
        fast = node("fast", 3.0, cores=2, cpu_free=0, mem=8000,
                    running=[(NOW + 100, 1000, 0), (NOW + 500, 1000, 0)])
        big = job("big", est_s=600, cpu=2000, priority=5)
        short = job("short", est_s=300, cpu=1000, submitted=1)     # 100 s on fast
        too_long = job("long", est_s=1500, cpu=1000, submitted=2)  # 500 s on fast
        d = {x.job: x for x in plan([big, short, too_long], [fast], History(), NOW)}
        self.assertEqual(d["big"].held_for, "fast")
        self.assertAlmostEqual(d["big"].est.wait, 500)
        self.assertAlmostEqual(d["short"].est.wait, 100)        # backfills the gap
        self.assertGreaterEqual(d["long"].est.wait, 500 + 200)  # only after big

    def test_free_now_fits_beside_booking(self):
        n = node("n", cores=4, cpu_free=4000, held=[(NOW + 10, NOW + 1000, 2000, 0)])
        d = plan([job(est_s=5000, cpu=2000)], [n], History(), NOW)
        self.assertEqual(placed(d), {"j": "n"})

    def test_dispatch_in_pass_uses_capacity(self):
        # 2 one-core jobs, one 1-core fast laptop: second waits there or goes slow
        fast = node("fast", 2.0, cores=1)
        slow = node("slow", 0.1, cores=1)
        d = plan([job("a", est_s=100, submitted=0), job("b", est_s=100, submitted=1)],
                 [fast, slow], History(), NOW)
        self.assertEqual(d[0].node, "fast")
        self.assertEqual(d[1].held_for, "fast")      # 50 + 50 s beats 1000 s on slow
        self.assertAlmostEqual(d[1].est.finish, 100)

    def test_overdue_running_job_still_holds_resources(self):
        n = node("n", cores=1, cpu_free=0, running=[(NOW - 30, 1000, 0)])
        d = plan([job(est_s=100)], [n], History(), NOW)
        self.assertIsNone(d[0].node)
        self.assertGreater(d[0].est.wait, 0)


class PriorityTest(unittest.TestCase):
    def test_highest_priority_then_oldest(self):
        n = node("only", cores=1)
        q = [job("old-low", est_s=10, submitted=1), job("new-high", est_s=10, priority=9, submitted=5),
             job("older-high", est_s=10, priority=9, submitted=2)]
        d = plan(q, [n], History(), NOW)
        self.assertEqual([x.job for x in d], ["older-high", "new-high", "old-low"])
        self.assertEqual(d[0].node, "only")
        self.assertIsNone(d[1].node)


class EligibleTest(unittest.TestCase):
    def test_mem_too_big(self):
        self.assertFalse(eligible(job(mem=12000), node("emu", mem=7300)))
        d = plan([job(mem=12000)], [node("emu", mem=7300)], History(), NOW)
        self.assertIsNone(d[0].node)
        self.assertIsNone(d[0].held_for)

    def test_gpu(self):
        self.assertFalse(eligible(job(gpu=True), node("possum")))
        self.assertTrue(eligible(job(gpu=True), node("deb", gpu=True)))

    def test_cpu_jobs_leave_room_for_a_queued_gpu_job(self):
        # 3 earlier CPU jobs would fill deb's memory; the later GPU job must still start
        cpu = [job(id=f"c{i}", mem=5000, submitted=NOW - 100 + i) for i in range(3)]
        g = job(id="g", gpu=True, mem=10000, submitted=NOW)
        d = plan(cpu + [g], [node("deb", gpu=True, mem=16000)], History(), NOW)
        p = placed(d)
        self.assertEqual(p.get("g"), "deb")
        self.assertEqual(sum(1 for k, v in p.items() if k != "g" and v == "deb"), 1)

    def test_exclusive_waits_for_an_empty_laptop_and_fills_it(self):
        busy = node("possum", cores=8, mem=16000, cpu_free=7000, mem_free=15000,
                    running=[(NOW + 600, 1000, 1000)])
        free = node("emu", cores=8, mem=16000)
        d = plan([job(id="x", exclusive=True), job(id="y", submitted=NOW + 1)], [busy, free], History(), NOW)
        p = placed(d)
        self.assertEqual(p["x"], "emu")
        self.assertEqual(p["y"], "possum")       # y can't share emu with x

    def test_exclusive_fits_when_measured_free_ram_is_below_the_total(self):
        # placement caps mem_free at measured free RAM minus headroom: an idle 16 GB
        # laptop shows ~14.8 GB free, and a 14 GB exclusive job must still start there
        idle = node("numbat", cores=8, mem=15703, mem_free=13858)
        p = placed(plan([job(id="x", exclusive=True, mem=13500)], [idle], History(), NOW))
        self.assertEqual(p.get("x"), "numbat")

    def test_room_held_for_gpu_job_while_gpu_busy(self):
        deb = node("deb", gpu=True, mem=16000, role="daily", cpu_ok=True, gpu_ok=False)
        cpu = [job(id=f"c{i}", mem=5000, daily=True, submitted=NOW - 100 + i) for i in range(3)]
        g = job(id="g", gpu=True, mem=10000, submitted=NOW)
        p = placed(plan(cpu + [g], [deb], History(), NOW))
        self.assertEqual(sum(1 for k, v in p.items() if k != "g" and v == "deb"), 1)   # 10 GB kept free

    def test_battery_rule(self):
        on_batt = node("deb", accepts="deb")
        self.assertFalse(eligible(job(origin="freds-mac"), on_batt))
        self.assertTrue(eligible(job(origin="deb"), on_batt))
        self.assertTrue(eligible(job(origin="freds-mac", battery_ok=True), on_batt))

    def test_avoid_failed_laptop(self):
        d = plan([job(avoid={"possum"})], [node("possum", 2.0), node("emu")], History(), NOW)
        self.assertEqual(placed(d), {"j": "emu"})


class LoadTest(unittest.TestCase):
    def test_outside_load_slows_estimate(self):
        idle = node("a", cores=4)
        busy = node("b", cores=4, idle_frac=0.125)       # half a core left
        speeds = {"a": 1, "b": 1}
        j = job(est_s=100, cpu=1000)
        self.assertAlmostEqual(run_s(j, idle, History(), speeds), 100)
        self.assertAlmostEqual(run_s(j, busy, History(), speeds), 200)
        d = plan([j], [busy, idle], History(), NOW)
        self.assertEqual(d[0].node, "a")

    def test_slowdown_is_capped(self):
        dead = node("a", cores=4, idle_frac=0.0)
        self.assertAlmostEqual(run_s(job(est_s=100), dead, History(), {}), 400)

    def test_cores_not_mhz(self):
        # emu: 6 cores but 14250 MHz in Nomad; half busy = 3 idle cores, enough for 2
        emu = Node("emu", 14250, 7000, 14250, 7000, cores=6, idle_frac=0.5)
        self.assertAlmostEqual(run_s(job(est_s=100, cpu=2000), emu, History(), {}), 100)


class HistoryTest(unittest.TestCase):
    def test_ewma(self):
        h = History()
        h.add("k", "n", 100)
        self.assertEqual(h.get("k", "n"), 100)
        h.add("k", "n", 200)
        self.assertAlmostEqual(h.get("k", "n"), (1 - EWMA) * 100 + EWMA * 200)

    def test_own_history_beats_hint(self):
        h = History({("k", "n"): 50})
        self.assertAlmostEqual(run_s(job(est_s=999), node("n", 2.0), h, {}), 50)

    def test_cross_laptop_scaling_by_speed(self):
        # seen 300 s on wombat (speed 0.5) = 150 s at speed 1.0 -> 50 s on possum (3.0)
        h = History({("k", "wombat"): 300})
        speeds = {"wombat": 0.5, "possum": 3.0}
        self.assertAlmostEqual(run_s(job(est_s=999), node("possum", 3.0), h, speeds), 50)

    def test_history_from_down_laptop_normalised_by_its_speed(self):
        h = History({("k", "wombat"): 300})
        ests = estimates(job(), [node("possum", 3.0)], h, NOW, speeds={"wombat": 0.5})
        self.assertAlmostEqual(ests[0].run, 50)

    def test_hint_then_default(self):
        self.assertAlmostEqual(run_s(job(est_s=100), node("n", 2.0), History(), {}), 50)
        self.assertAlmostEqual(run_s(job(), node("n", 2.0), History(), {}), DEFAULT_RUN_S / 2)

    def test_learning_moves_placement(self):
        # Hint says equal; history shows kind runs 4x faster on emu than on possum
        h = History({("k", "possum"): 400, ("k", "emu"): 100})
        d = plan([job(est_s=100)], [node("possum", 1.3), node("emu", 1.0)], h, NOW)
        self.assertEqual(placed(d), {"j": "emu"})


class SpeedsTest(unittest.TestCase):
    def test_load_speeds_median_one(self):
        with tempfile.TemporaryDirectory() as d:
            r = os.path.join(d, "results-20260101-0000")
            os.makedirs(r)
            for host, one, allc, n in [("a", 1.0, 4.0, 4), ("b", 2.0, 8.0, 4), ("c", 4.0, 16.0, 4)]:
                with open(os.path.join(r, host + ".txt"), "w") as f:
                    f.write(f"host {host}\nnproc {n}\ncpu1_gbs {one}\n")
                    f.write(f"all_w0 gbs={allc * 2} temp=1\nall_w1 gbs={allc} temp=1\ndone 1\n")
            s = load_speeds(d)
            self.assertEqual(s["b"], 1.0)
            self.assertAlmostEqual(s["a"], 0.5)
            self.assertAlmostEqual(s["c"], 2.0)

    def test_newest_finished_run_per_laptop(self):
        def write(d, host, one, done=True):
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, host + ".txt"), "w") as f:
                f.write(f"host {host}\nnproc 1\ncpu1_gbs {one}\nall_w0 gbs={one}\n" + ("done 1\n" if done else ""))
        with tempfile.TemporaryDirectory() as d:
            old, new, newer = (os.path.join(d, f"results-2026010{i}-0000") for i in (1, 2, 3))
            for h in "abc":
                write(old, h, 1.0)
            write(new, "c", 4.0)              # c re-benchmarked: now 4x
            write(newer, "a", 9.0, done=False)  # unfinished: a keeps its old result
            write(newer, "d", 1.0, done=False)  # new laptop, only partial: used
            s = load_speeds(d)
            self.assertEqual(s, {"a": 1.0, "b": 1.0, "c": 4.0, "d": 1.0})

    def test_no_bench(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(load_speeds(d), {})


if __name__ == "__main__":
    unittest.main()


class FairShareTest(unittest.TestCase):
    """Equal priority: the owner who has used least recently goes first;
    priority still beats fair share."""

    def nodes(self, slots=2):
        return [Node("n1", cpu_free=1000 * slots, mem_free=8000, cpu_total=1000 * slots, mem_total=8000)]

    def test_light_owner_goes_before_heavy(self):
        q = [Job("heavy-1", "k", owner="heavy", submitted=1, est_s=60),
             Job("light-1", "k", owner="light", submitted=2, est_s=60)]
        d = plan(q, self.nodes(1), History(), 0.0, usage={"heavy": 36000.0, "light": 0.0})
        placed = [x.job for x in d if x.node]
        self.assertEqual(placed, ["light-1"])

    def test_one_owner_cannot_take_every_slot_in_a_pass(self):
        q = [Job(f"a{i}", "k", owner="a", submitted=i, est_s=60) for i in range(4)]
        q += [Job("b0", "k", owner="b", submitted=10, est_s=60)]
        d = plan(q, self.nodes(2), History(), 0.0, usage={})
        placed = {x.job for x in d if x.node}
        self.assertIn("b0", placed)          # b gets one of the two slots despite submitting last

    def test_priority_beats_fair_share(self):
        q = [Job("heavy-urgent", "k", owner="heavy", priority=5, submitted=2, est_s=60),
             Job("light", "k", owner="light", submitted=1, est_s=60)]
        d = plan(q, self.nodes(1), History(), 0.0, usage={"heavy": 1e6})
        self.assertEqual([x.job for x in d if x.node], ["heavy-urgent"])


class OsAndDailyTest(unittest.TestCase):
    def test_linux_jobs_never_go_to_the_mac(self):
        mac = node("freds-macbook-pro", 3.0, os="darwin", arch="arm64", role="daily")
        nodes = [node("wombat", 0.35), mac]
        self.assertEqual(placed(plan([job(est_s=600)], nodes, History(), NOW)), {"j": "wombat"})
        self.assertEqual(placed(plan([job(est_s=600, os="any", daily=True)], nodes, History(), NOW)),
                         {"j": "freds-macbook-pro"})
        self.assertEqual(placed(plan([job(est_s=600, os="darwin", daily=True)], [node("possum", 3.0), mac],
                                     History(), NOW)), {"j": "freds-macbook-pro"})
        self.assertFalse(eligible(job(os="any", arch="amd64", daily=True), mac))
        self.assertTrue(eligible(job(os="any", arch="arm64", daily=True), mac))

    def test_daily_ignores_accepts_tag(self):
        # deb's Nomad meta accepts is "idle-only" (no ordinary job matches it in
        # Nomad); lb-sched gates it with the idle watcher instead.
        deb = node("deb", 1.6, role="daily", accepts="idle-only")
        self.assertTrue(eligible(job(origin="freds-macbook-pro", daily=True), deb))
        self.assertFalse(eligible(job(origin="x"), node("w", accepts="w")))

    def test_daily_loses_near_ties(self):
        # same finish time: the compute laptop wins
        nodes = [node("deb", 1.0, role="daily"), node("possum", 1.0)]
        self.assertEqual(placed(plan([job(est_s=600)], nodes, History(), NOW)), {"j": "possum"})
        # but a much faster daily laptop still wins (for a job that opted in)
        nodes = [node("deb", 2.0, role="daily"), node("possum", 1.0)]
        self.assertEqual(placed(plan([job(est_s=600, daily=True)], nodes, History(), NOW)), {"j": "deb"})
        # and a job that didn't opt in never goes there
        self.assertEqual(placed(plan([job(est_s=600)], nodes, History(), NOW)), {"j": "possum"})

    def test_estimated_speeds_fill_gaps(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "results-1"))
            for host, g in (("a", 1.0), ("b", 2.0), ("c", 3.0)):
                with open(os.path.join(d, "results-1", f"{host}.txt"), "w") as f:
                    f.write(f"host {host}\nnproc 4\ncpu1_gbs {g}\nall_w0 gbs={4 * g}\ndone 1\n")
            with open(os.path.join(d, "estimated.txt"), "w") as f:
                f.write("# guesses\nmac 1.6  # M5\na 9.0\n")
            up = os.path.join(d, "up")
            os.makedirs(os.path.join(up, "results-idle"))
            with open(os.path.join(up, "results-idle", "c.txt"), "w") as f:
                f.write("host c\nnproc 4\ncpu1_gbs 4.0\nall_w0 gbs=16\ndone 1\n")
            s = load_speeds(d)
            self.assertEqual((s["mac"], s["a"], s["b"]), (1.6, 0.5, 1.0))    # measured beats guess
            self.assertEqual(load_speeds(d, [up])["c"], 2.0)                 # uploaded run is newer


class RatioToEstTest(unittest.TestCase):
    def test_own_est_scaled_by_learned_ratio(self):
        from lb.sched import run_s, RATIO_SUFFIX
        h = History()
        h.add("k" + RATIO_SUFFIX, "a", 2.0)     # this kind takes 2x its --est on a
        h.add("k", "a", 50.0)                   # blurred absolute average
        n = node("a", 1.0)
        self.assertAlmostEqual(run_s(job(est_s=30), n, h, {}), 60.0, delta=1)
        self.assertAlmostEqual(run_s(job(est_s=600), n, h, {}), 1200.0, delta=40)   # many runs: ~2x
        self.assertAlmostEqual(run_s(job(), n, h, {}), 50.0, delta=1)   # no --est: absolute

    def test_one_short_run_barely_rescales_a_long_job(self):
        from lb.sched import run_s, RATIO_SUFFIX
        h = History({("k" + RATIO_SUFFIX, "a"): 0.22}, {("k" + RATIO_SUFFIX, "a"): 1})
        # a 7.5 h job after one 10-min test that ran at 0.22x its --est:
        # 25 % weight on the ratio -> ~0.8x, not 0.22x
        got = run_s(job(est_s=27000), node("a", 1.0), h, {})
        self.assertGreater(got, 0.75 * 27000)


class NodePinTest(unittest.TestCase):
    def test_pinned_job_only_goes_to_its_laptop(self):
        from lb.sched import eligible, plan, History
        a, b = node("fast", speed=2.0), node("slow", speed=0.5)
        j = job(est_s=100, only="slow")
        self.assertFalse(eligible(j, a))
        self.assertTrue(eligible(j, b))
        d = plan([j], [a, b], History(), 0.0, {}, None)[0]
        self.assertEqual(d.node, "slow")


class ReportCardTest(unittest.TestCase):
    def test_flags_what_was_badly_off(self):
        from lb.sched import report_card
        c = report_card(dict(state="done", mem=9000, peak_mb=4000, cpu=4000, cores_used=0.9, est_s=300, run_s=1200))
        text = " ".join(c["loud"])
        self.assertIn("MEMORY OVER-BOOKED", text)
        self.assertIn("CORES OVER-BOOKED", text)
        self.assertIn("TIME ESTIMATE OFF", text)
        self.assertEqual(c["next"], {"mem": 5128, "cpu": 1000, "est": 1200})

    def test_under_booked_and_too_big(self):
        from lb.sched import report_card
        c = report_card(dict(state="done", mem=6666, peak_mb=14150))
        self.assertTrue(any("UNDER-BOOKED" in x for x in c["loud"]))
        self.assertTrue(any("TOO BIG FOR ANY LAPTOP" in x for x in c["loud"]))

    def test_quiet_when_close(self):
        from lb.sched import report_card
        self.assertEqual(report_card(dict(state="done", mem=1500, peak_mb=1100, cpu=1000, cores_used=1.0,
                                          est_s=60, run_s=70))["loud"], [])


class UsageLineTest(unittest.TestCase):
    def test_one_line(self):
        from lb.sched import usage_line
        u = {"now": 1000, "accounts": {"default": {"five_hour": {"pct": 99.0, "resets_at": 2800},
             "seven_day": {"pct": 22.0, "resets_at": 1000 + 4 * 86400}, "age_s": 60,
             "advice": {"stop_now": True, "why": "at 99.0% (stop at 97.0%)"}}}}
        line = usage_line(u)
        self.assertTrue(line.startswith("5h 99% (resets 30.0m) | week 22%"), line)
        self.assertIn("STOP", line)
        self.assertEqual(usage_line({}), "5h ? | week ? | no new agents; keep work small")


class FiveForecastTest(unittest.TestCase):
    def test_hit_before_reset(self):
        from lb.sched import usage_line
        u = {"now": 10000, "accounts": {"default": {"five_hour": {"pct": 60.0, "resets_at": 10000 + 4 * 3600},
             "seven_day": {"pct": 20.0, "resets_at": 99999}, "age_s": 10, "advice": {"new_agents_ok": True}}}}
        rows = [[10000 - 3000, 40.0, 1], [10000 - 100, 60.0, 1]]      # ~25%/h
        self.assertIn("5h full in 96.7m", usage_line(u, rows=rows))
        rows = [[10000 - 3000, 59.0, 1], [10000 - 100, 60.0, 1]]      # ~1%/h
        self.assertIn("by reset", usage_line(u, rows=rows))


class StaleUsageTest(unittest.TestCase):
    def test_old_reading_is_unknown_not_ok(self):
        from lb.sched import usage_line
        u = {"now": 100000, "accounts": {"default": {"five_hour": {"pct": 2.0, "resets_at": 100000},
             "seven_day": {"pct": 35.0, "resets_at": 300000}, "age_s": 53000, "advice": {"new_agents_ok": True}}}}
        line = usage_line(u)
        self.assertIn("USAGE UNKNOWN", line)
        self.assertNotIn("OK for new agents", line)


class GrownCardTest(unittest.TestCase):
    def test_frozen_and_resumed_counts_as_under_booked(self):
        from lb.sched import report_card
        j = dict(state="done", mem=1424, peak_mb=928, attempt_log=[
            {"why": "paused for memory at --mem 400 MB; resuming on emu with 1424 MB"}])
        c = report_card(j)
        text = " ".join(c["loud"])
        self.assertIn("--mem 400 MB was too small", text)
        self.assertIn("UNDER-BOOKED: used 928 MB, booked 400 MB", text)
        self.assertEqual(c["next"]["mem"], 1288)


class GroupWaitTest(unittest.TestCase):
    def test_job_moved_to_another_group_does_not_hang_the_wait(self):
        import argparse
        from unittest import mock
        from lb import sched
        lists = [[{"id": "a", "state": "queued"}], []]      # then `lb.sched edit a --group other`

        def api(method, path, *a):
            if path.startswith("/jobs?"):
                return lists.pop(0) if len(lists) > 1 else lists[0]
            return {"id": "a", "state": "done", "exit_code": 0}
        args = argparse.Namespace(id=[], group="g", timeout=0.01, json=True, stderr=False)
        with mock.patch.object(sched, "api", api), mock.patch.object(sched.time, "sleep"), mock.patch("builtins.print"):
            self.assertEqual(sched.cmd_wait(args), 0)
