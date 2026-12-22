import json
import os
import sqlite3
import tempfile
import unittest

from lb import agents as A
from lb import agenthook as H


def mkdb():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    return db


class BoardTest(unittest.TestCase):
    def test_beat_registers_and_updates(self):
        db = mkdb()
        A.beat(db, {"sid": "s1", "host": "mac", "project": "hbc2js", "prompt": "fix the ladder"})
        A.beat(db, {"sid": "s1", "state": "idle", "summary": "ladder at 21 rungs",
                    "chat": [{"role": "user", "text": "fix the ladder"}, {"role": "assistant", "text": "done"}]})
        [a] = A.board(db)
        self.assertEqual((a["project"], a["title"], a["summary"], a["state"], a["prompts"]),
                         ("hbc2js", "fix the ladder", "ladder at 21 rungs", "idle", 1))
        self.assertNotIn("chat", a)
        self.assertEqual([m["text"] for m in A.chat(db, "s1")["chat"]], ["fix the ladder", "done"])

    def test_messages_are_delivered_once(self):
        db = mkdb()
        A.beat(db, {"sid": "s1"})
        A.message(db, "s1", "please stop job x", "fred")
        self.assertEqual(A.board(db)[0]["pending"], 1)
        self.assertEqual(A.beat(db, {"sid": "s1", "take": False})["messages"], [])   # Stop loop guard
        got = A.beat(db, {"sid": "s1"})["messages"]
        self.assertEqual([m["text"] for m in got], ["please stop job x"])
        self.assertEqual(A.beat(db, {"sid": "s1"})["messages"], [])
        with self.assertRaises(LookupError):
            A.message(db, "nobody", "hi", "fred")

    def test_busy_sessions_first_and_stale_marked(self):
        db = mkdb()
        A.beat(db, {"sid": "old", "state": "working"})
        db.execute("UPDATE agents SET last_seen=last_seen-3600 WHERE sid='old'")
        A.beat(db, {"sid": "idle1", "state": "idle"})
        A.beat(db, {"sid": "busy", "state": "working"})
        b = A.board(db)
        self.assertEqual([a["sid"] for a in b], ["busy", "old", "idle1"])
        self.assertEqual(b[1]["state"], "stale")


class HookTest(unittest.TestCase):
    def test_reads_text_messages_from_a_transcript(self):
        lines = [
            {"type": "user", "message": {"role": "user", "content": "hello"}, "timestamp": "t1"},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"},
                                                          {"type": "tool_use", "name": "Bash"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "out"}]}},
            {"type": "user", "message": {"content": "<system-reminder>x</system-reminder>"}},
            {"type": "user", "isMeta": True, "message": {"content": "meta"}},
            {"type": "summary", "summary": "s"},
        ]
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            f.write("\n".join(json.dumps(l) for l in lines) + "\nnot json\n")
        try:
            self.assertEqual([(m["role"], m["text"]) for m in H.read_chat(f.name)],
                             [("user", "hello"), ("assistant", "hi")])
        finally:
            os.unlink(f.name)
        self.assertEqual(H.read_chat("/nonexistent"), [])
