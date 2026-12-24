import json
import tempfile
import subprocess
import os
import base64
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



def decoded(task: dict) -> str:
    """The job script (shipped base64-encoded as a Nomad template file)."""
    return base64.b64decode(task["Templates"][0]["EmbeddedTmpl"]).decode()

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
    def test_mem_limit_in_scope(self):
        import base64, re as _re
        from lb.submit import build_job, mem_limit_mb
        for cpu_limit in (1.0, None):
            j = build_job(name="t", command=["true"], origin="x", cpu=1000, mem=5000, cpu_limit=cpu_limit)
            script = decoded((j.get("Job") or j)["TaskGroups"][0]["Tasks"][0])
            self.assertIn("-p MemoryMax=5500M -p MemorySwapMax=0", script)
            self.assertIn("exec nice", script)
        self.assertEqual(mem_limit_mb(1024), 1280)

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
        script = decoded(task)
        self.assertIn("git annex get -- 'audio/my file.wav'\n", script)
        self.assertTrue(script.endswith('exec nice -n "$N" python3 train.py --lr 1e-3\n'))
        self.assertEqual(task["Driver"], "raw_exec")

    def test_no_dollar_brace_reaches_nomad(self):
        # Nomad expands ${...} in task config: the user's script must not contain it raw.
        job = self.job(command=["bash", "-c", 'echo "${#HOME} ${NOPE:-x}"'])
        task = job["TaskGroups"][0]["Tasks"][0]
        self.assertNotIn("${", json.dumps(task["Config"]))
        self.assertNotIn("${", json.dumps(job["Meta"]))
        self.assertIn('${#HOME}', decoded(task))

    def test_launcher_runs_dollar_brace_script_in_bash(self):
        job = self.job(command=["bash", "-c", 'echo "len=${#X} def=${NOPE:-fb}"'], cpu_limit=None)
        task = job["TaskGroups"][0]["Tasks"][0]
        launcher = task["Config"]["args"][1]
        with tempfile.TemporaryDirectory() as home:
            with open(os.path.join(home, "lb-job.b64"), "w") as f:
                f.write(task["Templates"][0]["EmbeddedTmpl"])
            out = subprocess.run(["bash", "-c", launcher], capture_output=True, text=True,
                                 env={"PATH": os.environ["PATH"], "HOME": home, "X": "abcd", "NOMAD_TASK_DIR": home})
        self.assertEqual(out.stdout.strip(), "len=4 def=fb", out.stderr)

    def test_big_push_keeps_every_argument_small(self):
        # Linux refuses any single argument over 128 KB; a 300 KB push used to fail.
        from lb.submit import push_command
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as home:
            with open(os.path.join(src, "blob.bin"), "wb") as f:
                f.write(os.urandom(300_000))
            job = self.job(command=push_command(src, ["bash", "-c", "wc -c < blob.bin"]), cpu_limit=None)
            task = job["TaskGroups"][0]["Tasks"][0]
            self.assertTrue(all(len(a) < 100_000 for a in task["Config"]["args"]))
            script = decoded(task)
            for line in script.splitlines():
                if line.startswith("exec "):
                    self.assertLess(len(line), 100_000)
            with open(os.path.join(home, "lb-job.b64"), "w") as f:
                f.write(task["Templates"][0]["EmbeddedTmpl"])
            out = subprocess.run(["bash", "-c", task["Config"]["args"][1]], capture_output=True, text=True,
                                 env={"PATH": os.environ["PATH"], "HOME": home, "NOMAD_TASK_DIR": home})
            self.assertEqual(out.stdout.strip(), "300000", out.stderr)
            self.assertEqual([n for n in os.listdir(os.path.join(home, "work")) if n.startswith(".lbpush")], [])

    def test_cpu_cap_default_and_off(self):
        capped = decoded(self.job(cpu=4000, cpu_limit=4.0)["TaskGroups"][0]["Tasks"][0])
        self.assertIn("CPUQuota=400%", capped)
        self.assertNotIn("CPUQuota", decoded(self.job(cpu_limit=None)["TaskGroups"][0]["Tasks"][0]))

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


class WrapperSetETest(unittest.TestCase):
    """The job wrapper runs under `set -e`: a `X=$(cmd)` whose cmd fails ends it before
    the job starts, silently, on every laptop where cmd fails (22 Dec: a missing
    ~/.config/lb/job-cpuweight made every compute-laptop job exit 1 in 0 s)."""

    def test_every_command_substitution_assignment_has_a_fallback(self):
        import base64, re
        from unittest import mock
        from lb import submit
        # The memory guard is its own `bash -c` without set -e: leave it out
        with mock.patch.object(submit, "oom_guard", lambda *a, **k: "true"):
            blob = json.dumps(submit.build_job(name="t", command=["true"], origin="x"))
        scripts = []
        for m in re.findall(r"[A-Za-z0-9+/=]{200,}", blob):
            try:
                t = base64.b64decode(m).decode()
            except Exception:
                continue
            if "set -e" in t:
                scripts.append(t)
        self.assertTrue(scripts, "wrapper script not found in the job")
        bad = [l.strip() for s in scripts for l in s.splitlines()
               if re.match(r"\s*\w+=\$\(", l) and "||" not in l]
        self.assertEqual(bad, [], "under set -e these end the wrapper when the command fails")


class PypiCacheTest(unittest.TestCase):
    def test_wrapper_uses_cache_only_on_a_fast_200(self):
        import base64, json, re
        from lb import submit as S
        t = json.dumps(S.build_job(name="t", command=["true"], origin="x"))
        w = next(d for m in re.findall(r'[A-Za-z0-9+/=]{200,}', t)
                 for d in [base64.b64decode(m).decode("utf8", "replace")] if "PIP_INDEX_URL" in d)
        self.assertIn('[ "${T%% *}" = 200 ]', w)
        self.assertIn("-m 1", w)
