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
