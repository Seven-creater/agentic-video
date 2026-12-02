from ops.agent.performance_evidence import performance_options, trace, visible_run


def test_aliases_share_actual_pts_but_stable_reactions_can_return():
    pool = {k: {"source_sha": "f"} for k in ["wide", "close", "reverse"]}
    maps = {
        k: {"time_base": "1/60", "pts": list(range(start, start + 60, 2))}
        for k, start in [("wide", 10), ("close", 10), ("reverse", 90)]
    }
    cuts = [
        {"shot": k, "offset": 0, "frames": 20}
        for k in ("wide", "close", "reverse", "close")
    ]
    ledger = trace(cuts, pool, maps, [("close", 0, 20)])
    assert [row["repeated"] for row in ledger] == [0, 20, 0, 20]
    assert [row["unapproved"] for row in ledger] == [0, 20, 0, 0]


def test_a_single_visible_sample_cannot_establish_an_exchange():
    rows = [
        {"t": t, "ids": ids} for t, ids in [(0, ["a"]), (15, ["a", "b"]), (30, ["b"])]
    ]
    assert visible_run(rows, ["a", "b"]) == 0
    rows.extend([{"t": t, "ids": ["a", "b"]} for t in (60, 75, 90)])
    assert visible_run(rows, ["a", "b"]) == 30
    spans = [
        {
            "shot": "s:1",
            "a": 0,
            "b": 120,
            "kind": "stable_close",
            "ids": ["a"],
            "evidence": "listens",
        }
    ]
    pool = {"s:1": {"source_sha": "f"}}
    maps = {"s:1": {"pts": list(range(120)), "time_base": "1/30"}}
    phase = {"start": 0, "end": 90}
    assert not performance_options(spans, pool, maps, phase, ["a", "b"], [], [])
    spans[0].update(ids=["a", "b"], kind="exchange")
    plans = performance_options(
        spans, pool, maps, phase, ["a", "b"], [{"a": 30}, {"a": 60}], []
    )
    assert any(len(p) == 1 for p in plans)
    for plan in plans:
        assert sum(c["frames"] for c in plan) == 90
        assert sum(v["unapproved"] for v in trace(plan, pool, maps)) == 0


def test_restore_only_missing_rows_and_match_whole_identifiers():
    from ops.agent.performance_evidence import recover_samples

    rows = [
        {"t": 0, "ids": [], "action": "未知"},
        {"t": 15, "ids": ["V2"], "action": "kept"},
    ]
    raw = [
        {"frame": "0", "identity": "V10 V2", "action": "look"},
        {"frame": "15", "identity": "V1", "action": "wrong"},
    ]
    recovered = recover_samples(rows, raw, ["V1", "V2", "V10"])
    assert recovered == [{"t": 0, "ids": ["V2", "V10"], "action": "look"}, rows[1]]
