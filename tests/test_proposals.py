import sqlite3
import unittest

from lb import proposals as P


class ProposalsTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row

    def test_parse_keeps_only_safe_commands(self):
        out = ("possum's nomad is wedged.\nPROPOSE: sudo systemctl restart nomad\n"
               "PROPOSE: `python3 -m lb.sched cancel job-1a2b`\nPROPOSE: sudo reboot\n"
               "PROPOSE: rm -rf /var/lib/lb-sched\nPROPOSE: sudo systemctl restart nomad; rm -rf /\n")
        self.assertEqual(P.parse(out), ["sudo systemctl restart nomad", "python3 -m lb.sched cancel job-1a2b"])

    def test_flow_pending_alert_approve_done(self):
        pid = P.add(self.db, "nomad wedged", ["sudo systemctl restart nomad"])["id"]
        self.assertTrue(P.add(self.db, "again", ["sudo systemctl restart nomad"]).get("dup"))
        self.assertEqual(len(P.alerts(self.db)), 1)
        self.assertIn("ACTION PROPOSED", P.alerts(self.db)[0]["text"])
        P.decide(self.db, pid, True, "dash:fred")
        self.assertEqual(P.alerts(self.db), [])
        with self.assertRaises(ValueError):
            P.decide(self.db, pid, False, "dash:fred")       # already decided
        P.done(self.db, pid, "exit 0")
        self.assertEqual(P.listing(self.db)[0]["state"], "done")

    def test_add_refuses_unsafe(self):
        with self.assertRaises(ValueError):
            P.add(self.db, "x", ["sudo reboot"])
