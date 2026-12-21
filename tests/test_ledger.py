import unittest

from lb.ledger import LEASE, PRIOR_PER_AGENT, Ledger, Store, advice, fit_rate_model, parse_event, recent_rate

# Real event captured 2026-12-21 ~11:00 Sydney.
EVENT = {"type": "rate_limit_event", "rate_limit_info": {
    "status": "allowed", "resetsAt": 1797823200, "rateLimitType": "five_hour",
    "unifiedWindows": {"five_hour": {"utilization": 0.33, "resetsAt": 1797823200, "status": "allowed"},
                       "seven_day": {"utilization": 0.33, "resetsAt": 1797890400, "status": "allowed"}}}}
RESET = 1797823200
NOW = RESET - 3 * 3600  # 3 h before the 5-hour reset


class ParseTest(unittest.TestCase):
    def test_real_event(self):
        r = parse_event(EVENT)
        self.assertEqual(r["five_hour"], {"pct": 33.0, "resets_at": RESET, "status": "allowed"})
        self.assertEqual(r["seven_day"]["pct"], 33.0)

    def test_not_an_event(self):
        self.assertIsNone(parse_event({"type": "assistant"}))


class PacingTest(unittest.TestCase):
    def test_recent_rate(self):
        hist = [(NOW - 1200, 20.0, RESET, 30, 0), (NOW, 26.0, RESET, 31, 0)]
        self.assertEqual(recent_rate(hist, NOW), 18.0)  # 6% in 20 min

    def test_rate_ignores_previous_window(self):
        hist = [(NOW - 1200, 95.0, RESET - 18000, 30, 0), (NOW - 600, 2.0, RESET, 31, 0), (NOW, 5.0, RESET, 31, 0)]
        self.assertEqual(recent_rate(hist, NOW), 18.0)

    def test_needs_spread_of_readings(self):
        self.assertIsNone(recent_rate([(NOW - 60, 20.0, RESET, 0, 0), (NOW, 21.0, RESET, 0, 0)], NOW))

    def test_calibrated_target(self):
        # 34% left in 3 h needs ~11.3%/h; 2 slots made 12%/h -> 6%/h each -> 1 slot.
        a = advice(66.0, RESET, 12.0, 2, NOW)
        self.assertEqual(a["needed_pct_per_h"], 11.3)
        self.assertEqual(a["target_slots"], 1)
        self.assertFalse(a["new_agents_ok"])

    def test_room_to_grow(self):
        a = advice(30.0, RESET, 6.0, 1, NOW)  # need 23.3%/h, 6%/h per slot -> 3
        self.assertEqual(a["target_slots"], 3)
        self.assertTrue(a["new_agents_ok"])

    def test_thresholds(self):
        self.assertFalse(advice(91.0, RESET, 5.0, 2, NOW)["new_agents_ok"])
        self.assertTrue(advice(97.5, RESET, 5.0, 2, NOW)["stop_now"])


def h(minute, pct, agents):
    return (NOW + minute * 60, pct, RESET, 0, 0, agents)


class ModelTest(unittest.TestCase):
    def test_recovers_base_and_per_agent(self):
        # base 10 %/h, 5 %/h per agent; agent count varies 0..4
        hist, pct = [], 0.0
        for k, agents in enumerate([0, 2, 4, 1, 3, 0]):
            hist.append(h(10 * k, pct, agents))
            pct += (10 + 5 * agents) / 6  # 10 minutes at that rate
        hist.append(h(60, pct, 0))
        base, per = fit_rate_model(hist)
        self.assertAlmostEqual(base, 10, delta=1.5)
        self.assertAlmostEqual(per, 5, delta=1)

    def test_constant_agents_uses_prior(self):
        hist = [h(0, 10, 2), h(10, 13, 2), h(20, 16, 2), h(30, 19, 2)]
        base, per = fit_rate_model(hist)
        self.assertEqual(per, PRIOR_PER_AGENT)
        self.assertEqual(base, 2.0)  # 18 %/h - 2 * 8

    def test_target_subtracts_base(self):
        # need ~22%/h; base 14; 4%/h per agent -> 2 agents
        a = advice(34.0, RESET, 40.0, 4, NOW, model=(14.0, 4.0))
        self.assertEqual(a["target_slots"], 2)
        self.assertFalse(a["new_agents_ok"])

    def test_base_alone_too_high_means_zero_agents(self):
        self.assertEqual(advice(34.0, RESET, 40.0, 2, NOW, model=(30.0, 8.0))["target_slots"], 0)


class ClaimTest(unittest.TestCase):
    def test_claims_count_and_expire(self):
        st = Store(":memory:")
        st.set_claim("hbc2js", 3, "p", NOW)
        st.set_claim("me", 1, "q", NOW - 2000)  # stale
        self.assertEqual(st.agents(NOW), 3)


class SlotTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.ledger = Ledger(self.store, [{"name": "main", "config_dir": "x"},
                                          {"name": "second", "config_dir": "y"}], "t")

    def test_no_reading_no_slot(self):
        self.assertFalse(self.ledger.acquire("me", "p", NOW)["granted"])

    def test_picks_account_with_most_headroom(self):
        self.store.add_reading("main", parse_event(EVENT), NOW, "probe")
        r = dict(parse_event(EVENT)); r["five_hour"] = dict(r["five_hour"], pct=10.0)
        self.store.add_reading("second", r, NOW, "probe")
        self.assertEqual(self.ledger.acquire("me", "p", NOW)["account"], "second")

    def test_lease_expires_without_renewal(self):
        self.store.add_reading("main", parse_event(EVENT), NOW, "probe")
        s = self.ledger.acquire("me", "p", NOW)
        self.assertTrue(s["granted"])
        self.assertEqual(len(self.store.live_slots(NOW + LEASE - 1)), 1)
        self.assertEqual(len(self.store.live_slots(NOW + LEASE + 1)), 0)  # crashed holder: freed

    def test_renew_and_release(self):
        self.store.add_reading("main", parse_event(EVENT), NOW, "probe")
        s = self.ledger.acquire("me", "p", NOW)
        self.assertTrue(self.store.renew(s["slot_id"], NOW + 1000))
        self.assertEqual(len(self.store.live_slots(NOW + 500)), 1)
        self.assertTrue(self.store.release(s["slot_id"]))
        self.assertEqual(self.store.live_slots(NOW), [])


if __name__ == "__main__":
    unittest.main()
