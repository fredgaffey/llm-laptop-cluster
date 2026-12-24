import json
import os
import tempfile
import unittest
from unittest import mock

from lb import skills as S


class SkillsTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.root, "demo"))
        open(os.path.join(self.root, "demo", "SKILL.md"), "w").write("---\nname: demo\n---\nhi\n")
        os.makedirs(os.path.join(self.root, "notaskill"))

    def test_index_versions_change_with_content(self):
        a = S.index(self.root)["skills"]
        self.assertEqual([s["name"] for s in a], ["demo"])
        open(os.path.join(self.root, "demo", "SKILL.md"), "a").write("more\n")
        self.assertNotEqual(a[0]["version"], S.index(self.root)["skills"][0]["version"])

    def test_read_refuses_paths_outside_the_skill(self):
        self.assertIn(b"hi", S.read("demo", "SKILL.md", self.root))
        open(os.path.join(self.root, "notaskill", "secret"), "w").write("x")
        for bad in ("../notaskill/secret", "/etc/passwd", "../../etc/passwd"):
            with self.assertRaises(LookupError):
                S.read("demo", bad, self.root)
        with self.assertRaises(LookupError):
            S.read("..", "etc/passwd", self.root)

    def test_stale_compares_local_stamp(self):
        idx = S.index(self.root)
        local = tempfile.mkdtemp()
        with mock.patch.object(S, "LOCAL", local):
            self.assertEqual(S.stale(idx), ["demo"])              # missing
            os.makedirs(os.path.join(local, "demo"))
            open(os.path.join(local, "demo", S.STAMP), "w").write(idx["skills"][0]["version"])
            self.assertEqual(S.stale(idx), [])

    def test_installer_and_snippet_name_the_hub(self):
        self.assertIn("http://hub:1", S.installer("http://hub:1"))
        compile(S.installer("http://hub:1"), "installer", "exec")
        self.assertIn("shard-compute", S.claude_md("http://hub:1"))
