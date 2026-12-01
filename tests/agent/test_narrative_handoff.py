from copy import deepcopy
from pathlib import Path
import sys

import pytest

ops = Path(__file__).resolve().parents[2] / "ops/agent"
sys.path[:0] = [
    str(ops / name) for name in ("montage_intent", "relation_edit", "selection_handoff")
]
from cast_continuity import casting_groups, shared_roles
from dialogue_pass import apply_lines, dialogue_gaps, use_full_frame_observations
from handoff import gap_scope
from media_tools import repeated_source_ranges
from reference_local_patch import merge_reread
from selection_trial import validate_bindings
from speaker_focus import attribution, observed_role


def reference():
    scene = {
        "id": "inside",
        "kind": "main",
        "mode": "mixed",
        "people": ["hero"],
        "a": 0,
        "b": 15,
        "goal": "准备出发",
        "evidence": "拿起背包",
        "flex": "道具可换",
    }
    return {
        "checks": [
            {"a": 6, "b": 10.5, "why": "行为"},
            {"a": 15, "b": 21.5, "why": "结果"},
        ],
        "cast": [{"id": "hero", "look": "一名女子"}],
        "scenes": [
            scene,
            dict(scene, id="outside", a=15, b=21.5, mode="visual", goal="行动"),
        ],
        "turns": [
            {
                "a": 1.5,
                "b": 6,
                "text": "出发",
                "evidence": "口型",
                "mode": "dialogue",
                "speaker": "hero",
                "listener": "?",
                "scene": "inside",
            }
        ],
    }


def test_reread_does_not_publish_local_clock_or_erase_unseen_preparation():
    parent = reference()
    new = deepcopy(parent)
    new["scenes"][0]["b"] = new["scenes"][1]["a"] = 4.4
    new["scenes"][1]["b"] = 6.6
    with pytest.raises(ValueError):
        merge_reread(parent, new, parent["checks"], 21.57)
    new = deepcopy(parent)
    new["scenes"][0]["goal"] = "坐在床上"
    new["turns"] = []
    new["scenes"][1]["goal"] = "同一人行走"
    result = merge_reread(parent, new, parent["checks"], 21.57)
    assert result["scenes"][0]["goal"] == parent["scenes"][0]["goal"]
    assert result["scenes"][1]["goal"] == "同一人行走"
    assert result["turns"] == parent["turns"]
    assert shared_roles(casting_groups(result)) == ["hero"]


def test_source_identity_and_candidate_gap_follow_current_selection():
    pool = {"take": {"frames": 20, "people": ["A2", "B4"]}}
    row = {
        "role": "hero",
        "source": "take",
        "frame": 2,
        "actor": "圆耳",
        "actor_id": "A2",
        "evidence": "站立",
    }
    proof = [{"role": "hero", "look": "圆耳"}]
    validate_bindings([row], pool, ["hero"], ["hero"], proof)
    for change in ({"actor_id": "A9"}, {"actor": "圆耳或条纹"}, {"actor_id": ""}):
        with pytest.raises(ValueError):
            validate_bindings([{**row, **change}], pool, ["hero"], ["hero"], proof)
    validate_bindings(
        [
            {
                **row,
                "actor": "条纹",
                "actor_id": "B4",
                "recast_evidence": "第2帧条纹在回答",
            }
        ],
        pool,
        ["hero"],
        ["hero"],
        proof,
    )
    receipt = gap_scope(
        {"picks": [{"id": "s123:1"}], "gap": "s112:9 与本窗不一致，已弃用"}
    )
    assert receipt["outside_selection"] == ["s112:9"]
    assert receipt["selected_mentions"] == []
    note = gap_scope(
        {"picks": [{"id": "s123:1"}], "gap": "s2 已选 s123:1，另弃用 s008:4"},
        [{"id": "s2"}],
    )
    assert note["reference_scene_mentions"] == ["s2"]
    assert note["outside_selection"] == ["s008:4"]
    assert gap_scope({"picks": [{"id": "s123:1"}], "gap": "s123:1 缺少正面"})[
        "selected_mentions"
    ] == ["s123:1"]


def test_visible_unbound_performer_conflicts_and_gestures_cannot_loop():
    roles = {"hero": "C001圆耳"}
    seen = observed_role("带条纹的帽子", roles)
    assert seen != "hero" and seen != "?"
    cuts = [{"source": "x", "start": 0, "frames": 4}] * 3
    cuts += [{"source": "x", "start": 0, "frames": 2}]
    slots = {
        "m": {"actor": "hero", "source": "x", "start": 0, "end": 4, "stable": True}
    }
    looks = {"m": {"primary": seen, "replay_motion": "visible_restart"}}
    use_full_frame_observations(slots, looks)
    rows = [{"role": "hero", "out": [0, 14]}]
    assert attribution(rows, cuts, slots, looks)[0]["conflict"] == 14
    assert repeated_source_ranges(cuts)[0] == {
        "out": [0, 14],
        "source": "x",
        "start": 0,
        "period": 4,
        "full_cycles": 3,
        "tail": 2,
    }
    assert not slots["m"]["loopable"]
    with pytest.raises(ValueError):
        apply_lines(
            cuts, rows, [{"line": 1, "slot": "m"}], slots, {"x": {"frames": 4}}, 14
        )
    looks["m"].update(primary="hero", replay_motion="stationary_speech")
    use_full_frame_observations(slots, looks)
    assert (
        apply_lines(
            cuts, rows, [{"line": 1, "slot": "m"}], slots, {"x": {"frames": 4}}, 14
        )
        == cuts
    )


def test_proven_reaction_cut_accepted_but_conflict_or_visible_restart_is_pending():
    scores = [{"line": 1, "role": "hero", "expected_frames": 0}]
    focus = [{"line": 1, "clear": 0, "conflict": 0}]
    reaction = {
        "line": 1,
        "use": "reaction",
        "attributed_role": "hero",
        "restart": "natural",
    }
    assert dialogue_gaps(scores, focus, {}) == [1]
    assert dialogue_gaps(scores, focus, {}, [reaction]) == []
    assert dialogue_gaps(scores, focus, {}, [{**reaction, "restart": "visible"}]) == [1]
    assert dialogue_gaps(scores, [{**focus[0], "conflict": 10}], {}, [reaction]) == [1]


def test_out_of_scope_gap_clock_can_keep_legacy_records_without_new_fields():
    ref = reference()
    for s in ref["scenes"]:
        del s["mode"]
    result = merge_reread(ref, deepcopy(ref), ref["checks"], 21.57)
    assert result["scenes"] == ref["scenes"]


def test_case_allocation_preserves_calls_for_dialogue_and_unspent_for_other_film(
    tmp_path, monkeypatch
):
    from model_request import Gateway
    from request_budget import BudgetExceeded
    from types import SimpleNamespace
    import json
    import model_request

    for k in ("MONTAGE_SSH", "MONTAGE_SYNC", "MONTAGE_HOST", "MONTAGE_REMOTE_DIR"):
        monkeypatch.setenv(k, "stub")
    monkeypatch.setenv("MONTAGE_BATCH_DB", str(tmp_path / "batch.db"))
    monkeypatch.setenv("MONTAGE_BATCH_CALLS", "3")
    monkeypatch.setenv("MONTAGE_BATCH_TOKENS", "60000")
    monkeypatch.setenv("MONTAGE_CASE_DB", str(tmp_path / "film1.db"))
    monkeypatch.setenv("MONTAGE_CASE_CALLS", "1")
    monkeypatch.setenv("MONTAGE_CASE_TOKENS", "30000")
    sent = []

    def send(*args, **kw):
        sent.append(json.loads(kw["input"])["key"])
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "response": {
                        "model": "glm-5.3-flash",
                        "usage": {"total_tokens": 17},
                        "choices": [{"message": {"content": "ok"}}],
                    }
                }
            ),
        )

    monkeypatch.setattr(model_request.subprocess, "run", send)
    g = Gateway(tmp_path / "edit")
    g.call("first", "glm", "draft")
    with pytest.raises(BudgetExceeded):
        g.call("second", "glm", "new request")
    assert g.batch_budget.snapshot()["remaining_requests"] == 2
    monkeypatch.setenv("MONTAGE_CASE_CALLS", "2")
    g = Gateway(tmp_path / "speech")
    g.call("line", "glm", "watch line")
    g.call("line", "glm", "watch line")
    monkeypatch.setenv("MONTAGE_CASE_DB", str(tmp_path / "film2.db"))
    Gateway(tmp_path / "next").call("first", "glm", "draft")
    assert len(sent) == len(set(sent)) == 3


def test_narrative_carry_can_share_cast_without_asserting_real_person_identity():
    from handoff import reference_record
    from reference_understanding import check_narrative_cast

    r = reference()
    r["cast"][0].update(narrative_role="hero", casting_evidence="拿起装备")
    r["cast"].append(
        {
            "id": "masked",
            "look": "戴头盔，看不清脸",
            "narrative_role": "hero",
            "casting_evidence": "拿起装备后切到使用它的行动",
        }
    )
    r["scenes"][1]["people"] = ["masked"]
    check_narrative_cast(r)
    out = reference_record(r)
    assert out["scenes"][1]["people"] == ["hero"]
    assert r["scenes"][1]["people"] == ["masked"]
    assert len(out["cast"]) == 1 and len(out["observed_cast"]) == 2
    r["scenes"][1]["people"] = ["hero", "masked"]
    with pytest.raises(ValueError):
        reference_record(r)


def test_partner_change_and_bound_search_are_not_conflated():
    from handoff import reference_record
    from cast_continuity import window_search

    r = reference()
    r["cast"] = [
        dict(id=k, look=k, narrative_role=k, casting_evidence="与另一位交谈")
        for k in "abc"
    ]
    r["scenes"][0]["people"] = ["a", "b"]
    r["scenes"][1]["people"] = ["b", "c"]
    r["turns"] = []
    out = reference_record(r)
    assert [s["people"] for s in out["scenes"]] == [["a", "b"], ["b", "c"]]
    windows = {"w": {"people": ["P1"], "action": "步行", "speech": "", "frames": 30}}
    result = window_search(
        windows, ["b"], "走", bindings=[{"role": "b", "actor_id": "P1"}]
    )
    assert result["total"] == 1 and result["bound_catalog_actors"] == {"b": "P1"}
    assert (
        window_search(windows, ["c"], "走", bindings=[{"role": "c", "actor_id": "?"}])[
            "total"
        ]
        is None
    )


def test_explicit_self_reference_is_an_unambiguous_id_normalization():
    from reference_understanding import normalize_record

    r = reference()
    r["cast"][0].update(narrative_role="自己", casting_evidence="本人准备并出发")
    changes = normalize_record(r, "structured", 21.57)
    assert r["cast"][0]["narrative_role"] == "hero"
    assert any(row["from"] == "自己" for row in changes)


def test_authoritative_throttle_reconciles_three_budgets_without_refunding_calls(
    tmp_path, monkeypatch
):
    import json
    from model_request import Gateway
    from request_budget import RATE_LIMITED, RequestBudget, response_status

    for name in ("MONTAGE_SSH", "MONTAGE_SYNC", "MONTAGE_HOST", "MONTAGE_REMOTE_DIR"):
        monkeypatch.setenv(name, "stub")
    for name in ("CASE", "BATCH"):
        monkeypatch.setenv(f"MONTAGE_{name}_DB", str(tmp_path / (name + ".db")))
        monkeypatch.setenv(f"MONTAGE_{name}_CALLS", "2")
        monkeypatch.setenv(f"MONTAGE_{name}_TOKENS", "100")
    gw = Gateway(tmp_path / "selection")
    stage = RequestBudget(gw.root / "budget.sqlite", "handoff-", 2, 100)
    for budget in (stage, gw.case_budget, gw.batch_budget):
        budget.reserve("attempt", 90)
        budget.settle("attempt", None, "unknown_usage")
    error = {"error": {"code": 429, "message": json.dumps({"error": {"code": "1302"}})}}
    folder = gw.root / "ledger/handoff-page"
    folder.mkdir(parents=True)
    (folder / "request.json").write_text(
        json.dumps({"key": "attempt", "engine": "glm"})
    )
    (folder / "response.json").write_text(json.dumps({"response": error}))
    gw.set_budget("handoff-", 2, 100)
    gw.set_budget("handoff-", 2, 100)
    for budget in (stage, gw.case_budget, gw.batch_budget):
        snap = budget.snapshot()
        assert (snap["remaining_requests"], snap["remaining_unreserved_tokens"]) == (
            1,
            100,
        )
        assert (snap["unsettled_requests"], snap["rate_limited_requests"]) == (0, 1)
        with budget.connect() as db:
            assert db.execute(
                "SELECT used,status FROM attempts WHERE key='attempt'"
            ).fetchone() == (None, RATE_LIMITED)
    assert (
        response_status({"error": {"code": 429, "message": "gateway error"}})
        == "unknown_usage"
    )
    assert response_status({**error, "usage": {"total_tokens": 7}}) == "received"


def test_cut_review_scopes_extra_scenes_and_preserves_local_interval():
    from edit import scoped_findings

    rows = [
        {"id": "s1", "frame": [0, 185], "status": "gap", "seen": "手臂反复从头抬起"},
        {"id": "s2", "frame": None, "status": "gap", "seen": "本段未见"},
    ]
    (observed,) = scoped_findings(rows, {"s1": [0, 185]}, 245)
    assert observed["evidence_out"] == [245, 430] and observed["status"] == "gap"
    encoded = dict(rows[0], frame="[0,185]")
    assert scoped_findings([encoded], {"s1": [0, 185]}, 245) == [observed]
    with pytest.raises(ValueError):
        scoped_findings([dict(rows[0], frame=[0, 186])], {"s1": [0, 185]}, 245)
    with pytest.raises(ValueError):
        scoped_findings(
            [dict(rows[0], frame=None, status="supported")], {"s1": [0, 185]}, 245
        )
    with pytest.raises(ValueError):
        scoped_findings(rows[1:], {"s1": [0, 185]}, 245)


def test_same_image_repeated_classifications_preserve_evidence_and_reject_conflicts(
    tmp_path,
):
    import json
    from types import SimpleNamespace
    from action_io import UnresolvedDraft, fn, native_action

    categories = {"role": "甲", "motion": "speech", "stable": True, "why": "开口"}
    schema = fn("record_mouths", "观察", {"image_1": {"type": "object"}})

    def ask(second):
        choices = [
            {
                "id": str(i),
                "type": "function",
                "function": {
                    "name": "record_mouths",
                    "arguments": json.dumps({"image_1": row}),
                },
            }
            for i, row in enumerate((categories, second))
        ]
        gate = SimpleNamespace(
            root=tmp_path,
            call=lambda *a, **kw: {
                "choices": [
                    {"finish_reason": "tool_calls", "message": {"tool_calls": choices}}
                ]
            },
        )
        return native_action(
            gate,
            "key",
            "observe",
            [schema],
            attempts=1,
            split_observation="record_mouths",
        )

    _, args, original = ask(dict(categories, why="闭口再张开"))
    assert (
        args["image_1"]["why"] == "开口 / 闭口再张开"
        and len(original["tool_calls"]) == 2
    )
    with pytest.raises(UnresolvedDraft):
        ask(dict(categories, motion="other"))


def test_rejected_mouth_observation_stays_unknown_and_does_not_abort_window(
    tmp_path, monkeypatch
):
    import numpy as np
    import speech_evidence as se
    from types import SimpleNamespace
    from action_io import UnresolvedDraft
    from media_tools import read

    frames = np.zeros((8, 40, 40, 3), dtype=np.uint8)
    monkeypatch.setattr(se, "sampled_frames", lambda *a, **k: frames)
    monkeypatch.setattr(se, "major_picture_changes", lambda f: [])
    monkeypatch.setattr(
        se,
        "candidates",
        lambda *args: [(0, 8, {0: [1, 1, 2], 3: [1, 1, 3], 7: [1, 1, 2]})],
    )
    monkeypatch.setattr(se, "witness_frames", lambda points: list(points))
    monkeypatch.setattr(se, "sheet", lambda *args: None)

    def reject(*a, **kw):
        raise UnresolvedDraft({"error": "两个分类冲突"}, [])

    monkeypatch.setattr(se, "native_action", reject)
    result = se.scan_window(
        "example",
        {"path": "unused", "frames": 8},
        tmp_path,
        {"a": "圆耳"},
        SimpleNamespace(root=tmp_path),
    )
    assert result["slots"] == [] and result["observations"][0]["motion"] == "unknown"
    assert (
        read(tmp_path / "example-receipt-0.json")["rejection"]["error"]
        == "两个分类冲突"
    )


def test_replay_rating_grounds_failure_in_two_output_intervals():
    from evaluate_case import ground_replay_rating

    item = {"status": "fail", "evidence": "没有复刻原片地标"}
    ground_replay_rating(item, {"status": "not_applicable"}, 20)
    assert item["status"] == "unknown" and "地标" in item["raw_judge_evidence"]
    valid = {"status": "fail", "output_intervals_s": [[1.0, 1.5], [2.0, 2.5]]}
    ground_replay_rating(valid, {"status": "not_applicable"}, 20)
    assert valid["status"] == "fail"
    ground_replay_rating(
        item, {"status": "fail", "checked": [{"motion": "restart"}]}, 20
    )
    assert item["status"] == "fail" and item["checked"]


def test_single_lead_visual_transition_reports_actual_time_of_other_scene_witness():
    from cast_continuity import timeline_coverage

    ref = {
        "scenes": [
            {
                "id": "one",
                "kind": "main",
                "mode": "visual",
                "people": ["p"],
                "a": 0,
                "b": 2,
            },
            {
                "id": "two",
                "kind": "main",
                "mode": "visual",
                "people": ["p"],
                "a": 2,
                "b": 3,
            },
        ]
    }
    cuts = [
        {"source": "room", "start": 0, "frames": 30},
        {"source": "field", "start": 0, "frames": 60},
    ]
    proof = [
        {
            "scene": "two",
            "role": "p",
            "window": "field",
            "frame": 10,
            "visible": "主角跑动",
        }
    ]
    first, second = timeline_coverage(ref, proof, cuts)
    assert first["other_scene_anchors_used_here"][0]["output_frame"] == 40
    assert not second["other_scene_anchors_used_here"]


def test_small_confirmed_subspan_does_not_qualify_the_whole_spoken_line():
    scores = [{"line": 1, "role": "p", "expected_frames": 0}]
    focus = [{"line": 1, "clear": 11, "conflict": 0, "uncovered": 129}]
    assert dialogue_gaps(scores, focus, {"1": [{"output_frames": [87, 90, 94]}]}) == [1]
    assert (
        dialogue_gaps(
            scores,
            focus,
            {"1": [{"output_frames": [87, 90, 94]}]},
            [
                {
                    "line": 1,
                    "use": "speaker",
                    "attributed_role": "p",
                    "restart": "natural",
                }
            ],
        )
        == []
    )


def test_qwen_invalid_media_fails_before_opening_ledger():
    from model_request import Gateway

    gateway = object.__new__(Gateway)
    with pytest.raises(ValueError, match="未发出请求"):
        gateway.call("trial", "qwen", "review", [Path("a.mp4"), Path("b.mp4")])


def test_source_identity_and_search_prerequisites_are_distinct():
    from speaker_focus import observed_role
    from cast_continuity import candidate_access

    actors = {"lead": "C001 白色圆耳", "partner": "C002 蓝头饰"}
    assert (
        observed_role("白色圆耳（站在铁栏杆后，嘴部逐帧有张合变化，似在讲话）", actors)
        == "lead"
    )
    assert observed_role("白色圆耳（站在蓝头饰旁边的另一位）", actors).startswith(
        "unbound:"
    )
    receipt = candidate_access(
        {"windows": {"a": {}, "b": {}}}, {"a": {}}, "add_windows"
    )
    assert receipt["already_available"] == ["a"]
    assert receipt["inspection_example"]["args"] == {"ids": ["b"]}


def test_read_batch_keeps_valid_sibling_and_original_call_ids(tmp_path):
    import json
    from action_io import fn, native_action
    from omni_story.agent.tool_contract import call_receipts
    from types import SimpleNamespace

    schema = fn("browse_scene", "read", {"scene": {"type": "string", "enum": ["w"]}})
    calls = [
        {
            "id": str(i),
            "function": {
                "name": "browse_scene",
                "arguments": json.dumps({"scene": scene}),
            },
        }
        for i, scene in enumerate(["w", "nonexistent"])
    ]
    gateway = SimpleNamespace(
        root=tmp_path,
        call=lambda *a, **kw: {"choices": [{"message": {"tool_calls": calls}}]},
    )
    name, jobs, msg = native_action(
        gateway, "read", "", [schema], batch_reads=("browse_scene",)
    )
    assert name == "browse_scene_batch" and jobs["jobs"][0]["args"] == {"scene": "w"}
    assert "error" in jobs["jobs"][1]
    result = {"individual_results": {"0": {"frames": 42}, "1": {"executed": False}}}
    assert [json.loads(v["content"]) for v in call_receipts(msg, result)[1:]] == [
        {"frames": 42},
        {"executed": False},
    ]


def test_experience_retrieval_uses_actual_edit_gap():
    from omni_story.agent.experience import context

    items = [
        {
            "ref": f"p{i}",
            "revision": i,
            "kind": "skill",
            "track": "stable",
            "stage": "dialogue",
            "cues": [cue],
            "steps": [{"tool": "look", "action": cue}],
        }
        for i, cue in enumerate(("动作重播", "换演员"))
    ]
    snap = {"track": "stable", "records": items}
    assert context(snap, "dialogue", "同一个动作又从头放了一遍")["skill"]["ref"] == "p0"
    assert context(snap, "dialogue", "人物不连续")["skill"]["ref"] == "p1"
    assert "skill" not in context(snap, "dialogue", "人物在进门")
