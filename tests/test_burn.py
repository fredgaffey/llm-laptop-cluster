from lb.burn import decide

H = 3600
NOW = 1_000_000.0


def test_waits_until_needed_plus_half_a_day():
    # 55 % used, 50 h to reset: 45 % left = ~3.2 blocks = 16 h, +12 h margin = start in ~22 h
    d = decide(NOW, 55, NOW + 50 * H, 20, NOW + 2 * H, fred_rate=0)
    assert not d["active"] and 21 < d["starts_in_h"] < 23


def test_paces_to_end_of_block():
    # 30 % used of the 5 h block, 2 h left: (97-30)/2 = 33.5 %/h; Fred idle; 8 %/h per agent -> 3 (cap)
    d = decide(NOW, 80, NOW + 10 * H, 30, NOW + 2 * H, fred_rate=0)
    assert d["active"] and d["agents"] == 3
    # near the end, little room: (97-90)/1 = 7 %/h -> 0 agents
    assert decide(NOW, 80, NOW + 10 * H, 90, NOW + 1 * H, fred_rate=0)["agents"] == 0


def test_fred_comes_first():
    d = decide(NOW, 80, NOW + 10 * H, 30, NOW + 2 * H, fred_rate=20)   # 33.5 - 20 = 13.5 -> 1
    assert d["agents"] == 1
    d = decide(NOW, 80, NOW + 10 * H, 30, NOW + 2 * H, fred_rate=40)
    assert d["agents"] == 0 and "paused" in d["why"]


def test_stops_when_week_spent():
    assert decide(NOW, 99, NOW + 10 * H, 10, NOW + 3 * H, fred_rate=0)["agents"] == 0


def test_no_block_running_starts_fresh():
    d = decide(NOW, 80, NOW + 10 * H, 50, NOW - 60, fred_rate=0)    # old block expired
    assert d["active"] and d["hours_to_five_reset"] == 5.0
