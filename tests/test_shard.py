import os
import tempfile
import threading
import time
import unittest

from lb.shard import (Host, Item, Placement, SshRunner, WorkQueue, decide_slots, expand,
                      parse_hosts, read_inventory, run_all, summary)

INVENTORY = """\
[linux]
deb ansible_host=100.1.1.1 role=daily hub=true
wombat ansible_host=100.1.1.2 role=compute   # comment
possum ansible_host=100.1.1.3 role=compute

[mac]
mac ansible_connection=local role=daily

[all:vars]
ansible_user=fred
"""


class FakeRunner:
    """run(host, command) -> (rc, output); `rule(host, command)` decides the rc."""

    def __init__(self, rule=lambda host, cmd: 0, delay=0.0):
        self.rule, self.delay = rule, delay
        self.calls = []
        self.lock = threading.Lock()

    def run(self, host, command, timeout=None, cd=True):
        with self.lock:
            self.calls.append((host.name, command))
        time.sleep(self.delay)
        return self.rule(host.name, command), f"{host.name}: {command}\n"


def hosts(**slots):
    return [Host(n, n, slots=s) for n, s in slots.items()]


def quiet(*a):
    pass


class InventoryTest(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".ini")
        with os.fdopen(fd, "w") as f:
            f.write(INVENTORY)

    def tearDown(self):
        os.unlink(self.path)

    def test_default_is_compute_hosts(self):
        hs = parse_hosts(None, read_inventory(self.path))
        self.assertEqual([(h.name, h.target) for h in hs],
                         [("wombat", "fred@100.1.1.2"), ("possum", "fred@100.1.1.3")])

    def test_explicit_hosts_and_slots(self):
        hs = parse_hosts("possum:6,deb,newbox", read_inventory(self.path))
        self.assertEqual([(h.name, h.addr, h.slots) for h in hs],
                         [("possum", "100.1.1.3", 6), ("deb", "100.1.1.1", 0),
                          ("newbox", "newbox", 0)])


class SlotsTest(unittest.TestCase):
    def test_free_cores(self):
        self.assertEqual(decide_slots(Host("p", "p", nproc=14, load=0.2)), 14)
        self.assertEqual(decide_slots(Host("p", "p", nproc=14, load=6)), 8)
        self.assertEqual(decide_slots(Host("w", "w", nproc=8, load=20)), 1)

    def test_threads_per_item_and_fixed(self):
        self.assertEqual(decide_slots(Host("p", "p", nproc=14), threads=4), 3)
        self.assertEqual(decide_slots(Host("p", "p", nproc=14, slots=2)), 2)


class ExpandTest(unittest.TestCase):
    def test_placeholders(self):
        self.assertEqual(expand("pytest {item} # {index} {host}", "tests/a b.py", 3, "possum"),
                         "pytest 'tests/a b.py' # 3 possum")
        self.assertEqual(expand("x --shard={raw}/4", "2", 2, "w"), "x --shard=2/4")

    def test_other_braces_untouched(self):
        self.assertEqual(expand("awk '{print $1}' ${HOME} {item}", "f", 1, "h"),
                         "awk '{print $1}' ${HOME} f")


class WrapTest(unittest.TestCase):
    def test_cd_timeout_mem(self):
        r = SshRunner("~/work/proj x", mem="5G")
        s = r.wrap("echo hi", 60)
        self.assertTrue(s.startswith("mkdir -p \"$HOME\"/'work/proj x' && cd "))
        self.assertIn("timeout -k 10 60 systemd-run --user --scope", s)
        self.assertIn("MemoryMax=5G", s)
        self.assertTrue(s.endswith("bash -c 'echo hi'"))


class QueueTest(unittest.TestCase):
    def test_all_items_run_once(self):
        r = FakeRunner()
        q = run_all([str(i) for i in range(30)], hosts(a=3, b=2), r, "echo {item}", say=quiet)
        self.assertEqual(len(q.results), 30)
        self.assertFalse(q.failed())
        self.assertEqual(sorted(c[1] for c in r.calls), sorted(f"echo {i}" for i in range(30)))

    def test_fast_host_takes_more(self):
        speed = {"fast": 0.002, "slow": 0.03}

        class Timed(FakeRunner):
            def run(self, host, command, timeout=None, cd=True):
                time.sleep(speed[host.name])
                return super().run(host, command, timeout, cd)
        q = run_all([str(i) for i in range(40)], hosts(fast=1, slow=1), Timed(), "{item}",
                    say=quiet)
        per = {h: sum(r.host == h for r in q.attempts) for h in ("fast", "slow")}
        self.assertGreater(per["fast"], per["slow"] * 2)

    def test_failure_retried_on_other_host(self):
        r = FakeRunner(lambda h, c: 1 if h == "bad" else 0)
        q = run_all(["x"], hosts(bad=1), r, "{item}", retries=1, say=quiet)
        self.assertEqual(q.failed()[0].status, "fail")      # only host: tried twice, gives up
        self.assertEqual(len(q.attempts), 2)

        q = WorkQueue(["x"], ["bad", "good"], retries=1)
        item = q.take("bad")
        from lb.shard import Result
        q.finish(Result(item, "bad", "fail", 1, 0.1))
        self.assertIsNone(Placement().pick("bad", q.pending, q.alive))  # good hasn't tried
        self.assertIs(q.take("good"), item)

    def test_real_failure_is_reported(self):
        r = FakeRunner(lambda h, c: 3 if c == "boom" else 0)
        q = run_all(["ok1", "boom", "ok2"], hosts(a=1, b=1), r, "{raw}", retries=1, say=quiet)
        self.assertEqual([f.item.text for f in q.failed()], ["boom"])
        self.assertEqual({a.host for a in q.attempts if a.item.text == "boom"}, {"a", "b"})
        self.assertIn("FAILED 2", summary(q, hosts(a=1, b=1), 1.0))

    def test_timeout_status(self):
        r = FakeRunner(lambda h, c: 124)
        q = run_all(["x"], hosts(a=1), r, "{item}", retries=0, say=quiet)
        self.assertEqual(q.failed()[0].status, "timeout")

    def test_unreachable_host_dropped_items_move(self):
        r = FakeRunner(lambda h, c: 255 if h == "down" else 0, delay=0.001)
        q = run_all([str(i) for i in range(10)], hosts(down=2, up=1), r, "{item}", say=quiet)
        self.assertFalse(q.failed())
        self.assertEqual({res.host for res in q.results.values()}, {"up"})
        self.assertNotIn("down", q.alive)

    def test_all_hosts_down(self):
        r = FakeRunner(lambda h, c: 255)
        q = run_all(["1", "2", "3"], hosts(a=1, b=1), r, "{item}", say=quiet)
        self.assertEqual(len(q.failed()), 3)
        self.assertTrue(all(f.status in ("unreachable", "no-hosts") for f in q.failed()))

    def test_remote_exit_255_but_host_up_is_a_failure(self):
        r = FakeRunner(lambda h, c: 255 if c == "x" else 0)
        q = run_all(["x"], hosts(a=1), r, "{raw}", retries=0, say=quiet)
        self.assertEqual(q.failed()[0].status, "fail")
        self.assertIn("a", q.alive)

    def test_logs_written(self):
        with tempfile.TemporaryDirectory() as d:
            q = run_all(["hello"], hosts(a=1), FakeRunner(), "echo {item}", logdir=d, say=quiet)
            log = q.results[1].log
            self.assertTrue(log.startswith(d))
            with open(log) as f:
                self.assertIn("a: echo hello", f.read())

    def test_placement_is_swappable(self):
        class OnlyB(Placement):
            def pick(self, host, pending, alive):
                return pending[0] if host == "b" and pending else None
        q = run_all(["1", "2", "3"], hosts(a=2, b=1), FakeRunner(), "{item}",
                    placement=OnlyB(), say=quiet)
        self.assertEqual({r.host for r in q.results.values()}, {"b"})


class ItemTest(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(Item(1, "x").tried, set())


if __name__ == "__main__":
    unittest.main()
