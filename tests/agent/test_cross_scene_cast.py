from pathlib import Path
import sys
import pytest

ops = Path(__file__).resolve().parents[2] / "ops" / "agent"
sys.path[:0] = [str(ops / "montage_intent"), str(ops / "relation_edit")]
from cast_continuity import (
    main_groups,
    shared_roles,
    timeline_coverage,
    validate_cast_proof,
    window_search,
)
from ensemble_review import compatible_cast, scene_rows


def test_current_state_follows_correlated_receipts():
    from model_request import decision_messages

    old = [
        {"role": "assistant", "tool_calls": [{"id": "old"}]},
        {"role": "tool", "tool_call_id": "old", "content": "old version"},
    ]
    now = {"role": "user", "content": "new failed cross-scene observation"}
    msgs = decision_messages(now, old)
    assert msgs[1:-1] == old and msgs[-1] == now and decision_messages(now, []) == [now]


def fixture():
    ref = {
        "scenes": [
            {
                "id": "one",
                "kind": "main",
                "people": ["a", "b", "extra"],
                "a": 0,
                "b": 1,
            },
            {"id": "two", "kind": "main", "people": ["b", "c"], "a": 1, "b": 2},
        ],
        "turns": [{"scene": "one", "speaker": "a", "listener": "b"}],
    }
    rows = [
        {
            "scene": s,
            "role": r,
            "look": a,
            "window": w,
            "frame": f,
            "visible": "faces the other actor",
        }
        for s, r, a, w, f in [
            ("one", "a", "cap", "x", 4),
            ("one", "b", "glasses", "x", 4),
            ("two", "b", "glasses", "y", 9),
            ("two", "c", "coat", "y", 9),
        ]
    ]
    return ref, rows


def test_shared_actor_recast_and_unseen_evidence():
    ref, rows = fixture()
    groups = main_groups(ref)
    assert shared_roles(groups) == ["b"]
    seen = {"x": [4], "y": [9]}
    result = validate_cast_proof(rows, groups, seen, seen, False)
    assert result["looks"]["b"] == "glasses" and result["missing"] == []
    for update in ({"look": "hat"}, {"window": "z"}, {"frame": 10}):
        with pytest.raises(ValueError):
            validate_cast_proof(
                [*rows[:2], dict(rows[2], **update), rows[3]], groups, seen, seen, False
            )
    assert validate_cast_proof(rows[:2], groups, seen, seen, True)["missing"] == [
        ["two", "b"],
        ["two", "c"],
    ]


def test_same_pair_and_disjoint_pair_do_not_satisfy_change():
    groups = main_groups(fixture()[0])
    for second in (["hat", "glasses"], ["coat", "scarf"], []):
        assert (
            compatible_cast(groups, {"one": ["hat", "glasses"], "two": second}) is None
        )
    assert (
        compatible_cast(
            groups, {"one": ["hat", "glasses"], "two": ["coat", "glasses"]}
        )["b"]
        == "glasses"
    )


def test_actual_frame_location_and_full_library_scope():
    ref, rows = fixture()
    cuts = [
        {"source": "x", "start": 0, "frames": 30},
        {"source": "y", "start": 10, "frames": 30},
    ]
    assert timeline_coverage(ref, rows, cuts)[1]["roles_without_exact_anchor"] == [
        "b",
        "c",
    ]
    catalog = {
        k: {"people": actors, "action": "相互交谈", "speech": "说话", "frames": 100}
        for k, actors in [("pool", ["p", "q"]), ("outside", ["q", "r"])]
    }
    assert list(window_search(catalog, ["q", "r"], "交谈")["windows"]) == ["outside"]
    assert window_search(catalog, ["p", "r"], "")["total"] == 0


def test_frame_based_readout_and_read_only_batch(tmp_path):
    import json
    from types import SimpleNamespace
    from action_io import fn, native_action
    from cast_continuity import parallel_search

    rows = [
        {
            "id": "main_12",
            "partners": [{"look": "cap", "frame": 12}],
            "interaction": "turns to partner",
        }
    ]
    assert scene_rows(rows, {"main": [12]})[0]["id"] == "main"
    with pytest.raises(ValueError):
        scene_rows(rows, {"main": [13]})
    spec = fn(
        "search_windows",
        "search",
        {
            "actors": {"type": "array", "items": {"type": "string"}},
            "query": {"type": "string"},
            "offset": {"type": "integer"},
        },
    )
    calls = [
        {
            "id": i,
            "type": "function",
            "function": {
                "name": "search_windows",
                "arguments": json.dumps({"actors": [i], "query": "", "offset": 0}),
            },
        }
        for i in ("a", "b")
    ]
    gate = SimpleNamespace(
        root=tmp_path,
        call=lambda *a, **kw: {
            "choices": [
                {"message": {"tool_calls": calls}, "finish_reason": "tool_calls"}
            ]
        },
    )
    name, args, _ = native_action(gate, "reads", "task", [spec], batch_searches=True)
    assert name == "parallel_search"
    assert list(parallel_search({}, args["queries"])["individual_results"]) == [
        "a",
        "b",
    ]


def test_pool_duration_counts_distinct_source_frames():
    from cast_continuity import pool_duration

    ref, rows = fixture()
    rows.append(dict(rows[0], window="z"))
    pool = {
        "x": {"source_sha": "same", "frames": 15, "origin_seconds": 0},
        "z": {"source_sha": "same", "frames": 15, "origin_seconds": 0.2},
    }
    info = pool_duration(ref, rows, pool)[0]
    assert info["maximum_distinct_frames_in_witnessed_windows"] == 21
    assert info["shortfall_without_reuse_or_other_windows"] == 9


def test_two_actor_search_exposes_usable_pairs_and_preserves_broad_matches():
    from cast_continuity import search_memory

    def clip(people, action):
        return {"people": people, "action": action, "speech": "", "frames": 125}

    windows = {
        "crowd": clip(["p", "q", "r"], "拿手机写字"),
        "pair": clip(["p", "q"], "面对面对话"),
        "other": clip(["p", "r"], "两人相视"),
        "adjacent": clip(["p", "q"], "伸手取手机"),
    }
    query = {"actors": ["p", "q"], "query": "写字手机", "offset": 0}
    r = window_search(windows, **query)
    assert list(r["windows"]) == ["pair", "adjacent", "crowd"]
    history = [
        {
            "tool": "parallel_search",
            "args": {
                "queries": [{"args": query}, {"args": dict(query, actors=["p", "r"])}]
            },
        }
    ]
    state = search_memory(history, windows, {"other": {}}, [{"source": "other"}])
    assert state[0]["now_in_pool"] == [] and state[1]["actually_cut"] == ["other"]


def test_retrieved_visual_evidence_uses_latest_successful_receipt(
    tmp_path, monkeypatch
):
    import importlib.util
    from types import SimpleNamespace

    monkeypatch.setitem(
        sys.modules, "start", SimpleNamespace(r=tmp_path, lib={}, ask=None)
    )
    spec = importlib.util.spec_from_file_location(
        "retrieved_assets", ops / "relation_edit/assets.py"
    )
    assets = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(assets)
    seen = []

    def decode(path, frames):
        seen.append((path.name, frames))
        return frames

    def board(cells, dest, columns):
        assert len(cells) == 8 and columns == 5
        dest.write_bytes(b"sheet")

    monkeypatch.setattr(assets, "indexed_frames", decode)
    monkeypatch.setattr(assets, "board", board)
    events = [
        {"tool": "add_windows", "result": {"available": ["old"]}},
        {"tool": "add_windows", "result": {"available": ["a", "b"]}},
        {"tool": "add_windows", "result": {"error": "rejected"}},
    ]
    pool = {"a": {"path": "a.mp4", "frames": 9}, "b": {"path": "b.mp4", "frames": 3}}
    assert assets.recently_added_frames(tmp_path, [], pool) == ([], {})
    paths, keys = assets.recently_added_frames(tmp_path, events, pool)
    assert keys == {"a": [0, 2, 4, 6, 8], "b": [0, 1, 2]} and paths[0].is_file()
    assert assets.recently_added_frames(tmp_path, events, pool) == (paths, keys)
    assert seen == [("a.mp4", keys["a"]), ("b.mp4", keys["b"])]
