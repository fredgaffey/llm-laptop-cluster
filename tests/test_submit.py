import re
import unittest

from lb.submit import affinities, build_job, bytes_by_node, key_size

# Shape of `git annex whereis --json` output, one record per file.
WHEREIS = [
    {"file": "audio/a.wav", "key": "SHA256E-s3000000--aa.wav",
     "whereis": [{"description": "deb", "here": False, "uuid": "u1"},
                 {"description": "[freds-macbook-pro]", "here": True, "uuid": "u2"}]},
    {"file": "audio/b.wav", "key": "SHA256E-s1000000--bb.wav",
     "whereis": [{"description": "deb", "here": False, "uuid": "u1"}]},
]


class GravityTest(unittest.TestCase):
    def test_key_size(self):
        self.assertEqual(key_size("SHA256E-s3000000--aa.wav"), 3000000)
        self.assertEqual(key_size("URL--http://x"), 0)

    def test_bytes_by_node(self):
        self.assertEqual(bytes_by_node(WHEREIS), {"deb": 4000000, "freds-macbook-pro": 3000000})

    def test_affinities_weighted_by_share(self):
        aff = affinities({"deb": 4000000, "freds-macbook-pro": 3000000})
        self.assertEqual([(a["RTarget"], a["Weight"]) for a in aff],
                         [("deb", 57), ("freds-macbook-pro", 43)])

    def test_no_inputs_no_affinities(self):
        self.assertEqual(affinities({}), [])


class JobTest(unittest.TestCase):
    def job(self, **kw):
        base = dict(name="train", command=["python3", "train.py", "--lr", "1e-3"],
                    origin="freds-macbook-pro", job_id="train-1")
        base.update(kw)
        return build_job(**base)["Job"]

    def test_battery_rule_constraint(self):
        c = self.job()["Constraints"][0]
        self.assertEqual(c["LTarget"], "${meta.accepts}")
        pat = re.compile(c["RTarget"])
        self.assertTrue(pat.match("any"))
        self.assertTrue(pat.match("freds-macbook-pro"))
        self.assertFalse(pat.match("deb"))            # deb on battery: not ours
        self.assertFalse(pat.match("freds-macbook-pro-2"))

    def test_origin_and_battery_ok_meta(self):
        self.assertEqual(self.job()["Meta"]["lb_origin"], "freds-macbook-pro")
        self.assertNotIn("lb_battery_ok", self.job()["Meta"])
        self.assertEqual(self.job(battery_ok=True)["Meta"]["lb_battery_ok"], "true")

    def test_script_fetches_inputs_then_runs_quoted_command(self):
        task = self.job(inputs=["audio/my file.wav"])["TaskGroups"][0]["Tasks"][0]
        script = task["Config"]["args"][1]
        self.assertIn("git annex get -- 'audio/my file.wav'\n", script)
        self.assertTrue(script.endswith("exec python3 train.py --lr 1e-3\n"))
        self.assertEqual(task["Driver"], "raw_exec")

    def test_gpu_device(self):
        res = self.job(gpu=True)["TaskGroups"][0]["Tasks"][0]["Resources"]
        self.assertEqual(res["Devices"], [{"Name": "nvidia/gpu", "Count": 1}])
        self.assertNotIn("Devices", self.job()["TaskGroups"][0]["Tasks"][0]["Resources"])


if __name__ == "__main__":
    unittest.main()


class SchedClientTest(unittest.TestCase):
    def test_parse_needs(self):
        from lb.submit import parse_needs
        self.assertEqual(parse_needs(["deps@1:2G", "a:b:500", "m:1.5M"]),
                         {"deps@1": 2_000_000_000, "a:b": 500, "m": 1_500_000})
        with self.assertRaises(ValueError):
            parse_needs(["nosize"])

    def test_input_info_from_whereis(self):
        from lb.submit import input_info
        sizes, holders = input_info(["audio/a.wav", "audio/b.wav"], WHEREIS)
        self.assertEqual(sizes, {"audio/a.wav": 3000000, "audio/b.wav": 1000000})
        self.assertEqual(holders["audio/a.wav"], ["deb", "freds-macbook-pro"])

    def test_dry_run_spec(self):
        import contextlib
        import io
        import json
        from lb.submit import main
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["--dry-run", "--kind", "unit", "--est", "30", "--priority", "5",
                  "--needs", "deps@1:1G", "--origin", "mac", "--", "pytest", "-q"])
        spec = json.loads(out.getvalue())
        self.assertEqual((spec["kind"], spec["est_s"], spec["priority"], spec["needs"], spec["command"]),
                         ("unit", 30.0, 5, {"deps@1": 1_000_000_000}, ["pytest", "-q"]))
