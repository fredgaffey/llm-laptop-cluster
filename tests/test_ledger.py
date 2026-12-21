import unittest

from lb.ledger import LEASE, Ledger, Store, advice, parse_event, recent_rate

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
