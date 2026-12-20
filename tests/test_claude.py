import datetime as dt
import os
import tempfile
import unittest

from lb.claude import available, carry_session, limit_hit, project_slug, reset_time, strip_resume

TZ = dt.timezone(dt.timedelta(hours=11))  # Sydney in summer
NOW = dt.datetime(2026, 12, 21, 11, 0, tzinfo=TZ)


class DetectTest(unittest.TestCase):
    def test_known_wordings(self):
        for msg in ["Claude AI usage limit reached|1767225600",
                    "You've hit your limit · resets 2:20pm (Australia/Sydney)",
                    "5-hour limit reached ∙ resets 2pm",
                    "Weekly limit reached ∙ resets Dec 22, 9am"]:
            self.assertTrue(limit_hit(msg), msg)

    def test_ordinary_text_is_not_a_limit(self):
        self.assertFalse(limit_hit("Done. Rate limiting added to the API client."))

    def test_reset_epoch(self):
        self.assertEqual(reset_time("usage limit reached|1767225600", NOW).timestamp(), 1767225600)

    def test_reset_later_today(self):
        self.assertEqual(reset_time("resets 2:20pm (Australia/Sydney)", NOW),
                         NOW.replace(hour=14, minute=20))

    def test_reset_already_past_means_tomorrow(self):
        self.assertEqual(reset_time("resets 9am", NOW), NOW.replace(hour=9) + dt.timedelta(days=1))

    def test_noon_and_midnight(self):
        self.assertEqual(reset_time("resets 12pm", NOW).hour, 12)
        self.assertEqual(reset_time("resets 12am", NOW).hour, 0)

    def test_no_time(self):
        self.assertIsNone(reset_time("usage limit reached", NOW))


class AccountsTest(unittest.TestCase):
    def test_skips_cooling_accounts(self):
        accts = [{"name": "a"}, {"name": "b"}, {"name": "c"}]
        state = {"a": {"cool_until": 200}, "c": {"cool_until": 50}}
        self.assertEqual([x["name"] for x in available(accts, state, 100)], ["b", "c"])

    def test_slug_matches_claude_code(self):
        self.assertEqual(project_slug("/Users/fred/random_stuff/load_balancer"),
                         "-Users-fred-random-stuff-load-balancer")

    def test_strip_resume(self):
        self.assertEqual(strip_resume(["-p", "hi", "--resume", "abc", "--resume=x", "-r", "y"]), ["-p", "hi"])

    def test_carry_session(self):
        src, dst = tempfile.mkdtemp(), tempfile.mkdtemp()
        cwd = "/Users/fred/x"
        os.makedirs(f"{src}/projects/{project_slug(cwd)}")
        open(f"{src}/projects/{project_slug(cwd)}/s1.jsonl", "w").write("{}\n")
        self.assertTrue(carry_session("s1", cwd, src, dst))
        self.assertTrue(os.path.exists(f"{dst}/projects/{project_slug(cwd)}/s1.jsonl"))
        self.assertFalse(carry_session("missing", cwd, src, dst))


if __name__ == "__main__":
    unittest.main()
