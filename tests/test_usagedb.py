import sqlite3
from lb import usagedb


def db():
    d = sqlite3.connect(":memory:")
    usagedb.init(d)
    return d


def test_prices_then_and_now():
    d = db()
    usagedb.insert(d, "mac", [{"id": "a", "ts": 1000, "model": "claude-opus-5-5-20261001", "output": 1_000_000},
                              {"id": "b", "ts": 3000, "model": "claude-opus-5-5", "output": 1_000_000}])
    # a price change at t=2000: output 20 -> 10
    d.execute("INSERT INTO prices VALUES ('claude-opus-5-5', 2000, 4, 5, 8, 0.2, 10, NULL, NULL, 2, 'test')")
    rows = dict((r[0], (r[1], r[2])) for r in d.execute("SELECT msg_id, usd_then, usd_now FROM message_cost"))
    assert rows["a"] == (20.0, 10.0)      # priced at its own time, and at today's price
    assert rows["b"] == (10.0, 10.0)


def test_resend_is_idempotent_and_breakdown():
    d = db()
    r = [{"id": "x", "ts": 100, "model": "claude-sonnet-5-5", "input": 1_000_000, "project": "p1"}]
    usagedb.insert(d, "deb", r)
    usagedb.insert(d, "deb", r)
    out = usagedb.breakdown(d, ["model", "machine"], 0, 1e12)
    assert out["rows"] == [["claude-sonnet-5-5", "deb", 1, 1_000_000, 0, 0, 0, 2.0, 2.0]]
    assert usagedb.breakdown(d, [], 0, 1e12)["rows"] == [[1, 1_000_000, 0, 0, 0, 2.0, 2.0]]


def test_haiku_long_context_and_family_fallback():
    d = db()
    usagedb.insert(d, "m", [{"id": "h", "ts": 1, "model": "claude-haiku-5-5", "input": 200_000},
                            {"id": "o", "ts": 1, "model": "claude-opus-9-unknown", "output": 1}])
    v = dict(d.execute("SELECT msg_id, usd_then FROM message_cost").fetchall())
    assert abs(v["h"] - 0.1) < 1e-9            # 200k * $0.50/M (5x above 100k)
    assert d.execute("SELECT price_key FROM messages WHERE msg_id='o'").fetchone()[0] == "claude-opus-5-5"


def test_readonly_query_rejects_writes(tmp_path):
    p = str(tmp_path / "x.db")
    d = sqlite3.connect(p); usagedb.init(d); d.close()
    assert usagedb.readonly_query(p, "select count(*) n from messages")["rows"] == [[0]]
    for bad in ("delete from messages", "select 1; drop table messages"):
        try:
            usagedb.readonly_query(p, bad); assert False
        except ValueError:
            pass


def test_unpriced_model_counts_zero():
    d = db()
    usagedb.insert(d, "m", [{"id": "k", "ts": 5, "model": "moonshotai/kimi-k3", "output": 10}])
    assert usagedb.breakdown(d, ["family"], 0, 1e12)["rows"][0][-2:] == [0.0, 0.0]
