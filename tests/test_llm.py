import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from lb import llm, llm_run


class ClientTest(unittest.TestCase):
    def test_parse_takes_the_last_result_line_only(self):
        good = {"ok": True, "answer": "LBLLM {\"ok\": false}\nLBLLM x"}
        out = "noise\n" + llm_run.MARK + json.dumps({"ok": False}) + "\n" + llm_run.MARK + json.dumps(good) + "\n"
        self.assertEqual(llm.parse(out), good)
        self.assertIsNone(llm.parse("no result here"))
        self.assertIsNone(llm.parse(llm_run.MARK + "{cut"))

    def test_secrets_ignored_files_and_links_stay_home(self):
        with tempfile.TemporaryDirectory() as d:
            for n in (".env", ".env.example", "a.py", "server.key", "junk.log", "node_modules/x.js", "sub/b.py"):
                os.makedirs(os.path.dirname(os.path.join(d, n)), exist_ok=True)
                open(os.path.join(d, n), "w").close()
            os.symlink("/etc/passwd", os.path.join(d, "link"))
            send, held = llm.project_files(d)
            self.assertEqual(send, [".env.example", "a.py", "junk.log", "sub/b.py"])
            self.assertEqual(held, [".env", "server.key"])
            subprocess.run(["git", "init", "-q", d], check=True)
            with open(os.path.join(d, ".gitignore"), "w") as f:
                f.write("*.log\n")
            self.assertNotIn("junk.log", llm.project_files(d)[0])

    def test_models_fit_the_laptops(self):
        for name, m in llm.MODELS.items():
            self.assertLess(llm.mem_mb(m["size"], 16384), llm.MEM_MAX, name)
            self.assertEqual(len(m["sha256"]), 64)

    def test_add_refuses_what_cannot_run(self):
        for name, src in (("x", "http://evil/x.gguf"), ("Bad Name", "hf:a/b/c.gguf"), ("x", "hf:a/b/c.bin"),
                          ("x", "hf:a/b/m-00001-of-00002.gguf")):
            with self.assertRaises(SystemExit):
                llm.add(name, src)

    def test_submit_sends_a_copy_and_returns_the_id(self):
        seen = {}

        def fake(cmd, **kw):
            if "lb.submit" not in cmd:
                return subprocess.CompletedProcess(cmd, 128, b"", b"")      # git: not a repo
            d = cmd[cmd.index("--push") + 1]
            seen.update(cmd=cmd, spec=json.load(open(os.path.join(d, "spec.json"))),
                        files=sorted(os.listdir(os.path.join(d, "project"))))
            return subprocess.CompletedProcess(cmd, 0, "queued llm-agent-small-abc123\n", "")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(llm.subprocess, "run", fake):
            open(os.path.join(d, "a.py"), "w").close()
            self.assertEqual(llm.submit("agent", "hi", model="small", folder=d, owner="t"), "llm-agent-small-abc123")
        self.assertEqual(seen["files"], ["a.py"])
        self.assertEqual((seen["spec"]["prompt"], seen["spec"]["model"]["name"]), ("hi", "small"))
        self.assertEqual(seen["cmd"][-2:], ["python3", "llm_run.py"])


class RunnerTest(unittest.TestCase):
    def fake_sudo(self, d):
        """`sudo ... box ROOT SUB CMD` runs CMD in ROOT/SUB, without the sandbox."""
        with open(os.path.join(d, "sudo"), "w") as f:
            f.write('#!/bin/bash\na=("$@"); n=$#; cd "${a[n-3]}/${a[n-2]}" && exec bash -c "${a[n-1]}"\n')
        os.chmod(os.path.join(d, "sudo"), 0o755)
        p = mock.patch.dict(os.environ, PATH=d + ":" + os.environ["PATH"])
        p.start()
        self.addCleanup(p.stop)

    def test_endless_output_is_not_all_kept(self):
        with tempfile.TemporaryDirectory() as d:
            self.fake_sudo(d)
            os.mkdir(os.path.join(d, "work"))
            code, out = llm_run.box(d, "cat; head -c 30000000 /dev/zero; echo; echo end; exit 3", stdin="start\n")
            self.assertEqual((code, out[:6], out[-4:]), (3, "start\n", "end\n"))
            self.assertLess(len(out), 5_000_000)

    def test_patch_keeps_bytes_that_are_not_utf8(self):
        with tempfile.TemporaryDirectory() as d:
            self.fake_sudo(d)
            for sub, text in (("orig", b"caf\xe9\none\n"), ("work", b"caf\xe9\ntwo\n"), ("mine", b"caf\xe9\none\n")):
                os.mkdir(os.path.join(d, sub))
                with open(os.path.join(d, sub, "a.txt"), "wb") as f:
                    f.write(text)
            srv = mock.Mock()
            srv.chat.return_value = ({"content": "done", "finish": "stop"}, 10)
            res = llm_run.agent(srv, {"prompt": "x", "steps": 1, "ctx": 1000}, d)
            back = llm.parse(llm_run.MARK + json.dumps(res))
            with mock.patch("builtins.print"):
                llm.show({"job": "j", **back}, True, os.path.join(d, "p.patch"))
            p = subprocess.run(["git", "apply", "-p2", "../p.patch"], cwd=os.path.join(d, "mine"),
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(os.path.join(d, "mine", "a.txt"), "rb") as f:
                self.assertEqual(f.read(), b"caf\xe9\ntwo\n")

    def test_file_tool(self):
        with tempfile.TemporaryDirectory() as d:
            def tool(**a):
                p = subprocess.run(["python3", "-I", "-c", llm_run.FILE_TOOL], input=json.dumps(a), text=True,
                                   capture_output=True, cwd=d)
                return p.returncode, p.stdout + p.stderr
            self.assertEqual(tool(op="write", path="s/a.txt", content="one\ntwo\ntwo\n")[0], 0)
            self.assertEqual(tool(op="edit", path="s/a.txt", old="one", new="1")[0], 0)
            code, out = tool(op="edit", path="s/a.txt", old="two", new="2")
            self.assertEqual((code, "2 times" in out), (1, True))
            self.assertEqual(tool(op="read", path="s/a.txt", start=2)[1], "two\ntwo\n")

    def test_edit_keeps_crlf(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.txt")
            with open(path, "wb") as f:
                f.write(b"one\r\ntwo\r\nthree\r\n")
            subprocess.run(["python3", "-I", "-c", llm_run.FILE_TOOL], check=True, capture_output=True, text=True, cwd=d,
                           input=json.dumps({"op": "edit", "path": "a.txt", "old": "one\ntwo", "new": "1\n2"}))
            with open(path, "rb") as f:
                self.assertEqual(f.read(), b"1\r\n2\r\nthree\r\n")

    def test_bad_tool_calls_become_messages_not_crashes(self):
        with mock.patch.object(llm_run, "box", side_effect=AssertionError("must not run")):
            for name, raw in (("rm", "{}"), ("bash", "{"), ("bash", "{}"), ("bash", "[]"), ("write_file", '{"path": "a"}')):
                self.assertTrue(llm_run.run_tool("/x", name, raw).startswith("error"), (name, raw))

    def test_no_sandbox_means_no_run(self):
        for reply in ((1, "sudo: a password is required"), (0, "65534\nBAD-net\nboxed\n"), (0, "1000\nboxed\n")):
            with mock.patch.object(llm_run, "box", return_value=reply), self.assertRaises(SystemExit) as e:
                llm_run.check_box("/x")
            self.assertEqual(e.exception.code, 75)
        with mock.patch.object(llm_run, "box", return_value=(0, "65534\nboxed\n")):
            llm_run.check_box("/x")

    def test_fetch_checks_the_hash_and_reuses_the_file(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(llm_run, "SPARE_DISK", 0):
            src = os.path.join(d, "src")
            with open(src, "wb") as f:
                f.write(b"model")
            sha = hashlib.sha256(b"model").hexdigest()

            class Reply:
                status = 200

                def __init__(self):
                    self.f = open(src, "rb")

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    self.f.close()

                def read(self, n=-1):
                    return self.f.read(n)
            with mock.patch.object(llm_run.urllib.request, "urlopen", side_effect=lambda *a, **k: Reply()) as u:
                for _ in range(2):
                    self.assertEqual(llm_run.fetch("http://x", sha, 5, d + "/c/m"), d + "/c/m")
                self.assertEqual(u.call_count, 1)
                with self.assertRaises(SystemExit) as e:
                    llm_run.fetch("http://x", "0" * 64, 5, d + "/c/bad")
                self.assertEqual(e.exception.code, 75)
                self.assertFalse(os.path.exists(d + "/c/bad") or os.path.exists(d + "/c/bad.part"))

    def test_old_tool_output_goes_first(self):
        msgs = [{"role": "tool", "content": "x" * 500} for _ in range(6)]
        llm_run.trim(msgs, 100, 1000)
        self.assertTrue(all(len(m["content"]) == 500 for m in msgs))
        llm_run.trim(msgs, 900, 1000)
        self.assertEqual([len(m["content"]) == 500 for m in msgs], [False] * 2 + [True] * 4)


if __name__ == "__main__":
    unittest.main()
