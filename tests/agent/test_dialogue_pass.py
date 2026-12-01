from pathlib import Path
import json
import sys

import pytest

ops = Path(__file__).resolve().parents[2] / "ops/agent"
sys.path[:0] = [str(ops / "relation_edit"), str(ops / "montage_intent")]
from dialogue_pass import apply_lines
from media_tools import expand
from omni_story.agent.tool_contract import call_receipts


def test_loop_on_exact_line_preserves_other_source_frames_and_short_tail():
    pool = {"old": {"frames": 12}, "talk": {"frames": 9}}
    parent = [{"source": "old", "start": 0, "frames": 12}]
    line = [{"role": "actor", "out": [2, 10]}]
    slots = {
        "M": {
            "actor": "actor",
            "source": "talk",
            "start": 3,
            "end": 6,
            "loopable": True,
        }
    }
    act = [{"line": 1, "uses": [{"slot": "M"}]}]
    cuts = apply_lines(parent, line, act, slots, pool, 12)
    assert expand(cuts) == [("old", 0), ("old", 1)] + [
        ("talk", n) for n in [3, 4, 5, 3, 4, 5, 3, 4]
    ] + [("old", 10), ("old", 11)]
    for invalid in (
        dict(slots["M"], actor="listener"),
        dict(slots["M"], loopable=False),
    ):
        with pytest.raises(ValueError):
            apply_lines(parent, line, act, {"M": invalid}, pool, 12)
    with pytest.raises(ValueError):
        apply_lines(parent, line, act * 2, slots, pool, 12)


def test_batch_receipts_bound_to_original_ids_and_missing_result_explicit():
    message = {"tool_calls": [{"id": "b"}, {"id": "a"}, {"id": "c"}]}
    history = call_receipts(
        message, {"individual_results": {"a": {"source": "A"}, "b": {"source": "B"}}}
    )
    assert [json.loads(r["content"]) for r in history[1:]] == [
        {"source": "B"},
        {"source": "A"},
        {"executed": False, "error": "missing_individual_receipt"},
    ]


def test_decorated_identity_does_not_confuse_changed_physical_traits():
    from cast_continuity import validate_cast_proof

    rows = [
        {
            "scene": "s",
            "role": "r",
            "look": "蓝耳",
            "window": "x",
            "frame": 0,
            "visible": "正在交谈",
        },
        {
            "scene": "t",
            "role": "r",
            "look": "蓝耳（同一外观）",
            "window": "y",
            "frame": 1,
            "visible": "转向另一人",
        },
    ]
    groups = {"s": ["r"], "t": ["r"]}
    seen = {"x": [0], "y": [1]}
    assert validate_cast_proof(rows, groups, seen, seen, False)["looks"] == {
        "r": "蓝耳"
    }
    with pytest.raises(ValueError):
        validate_cast_proof(
            [rows[0], dict(rows[1], look="蓝耳（右耳有斑点）")],
            groups,
            seen,
            seen,
            False,
        )


def test_flat_calls_preserve_order_and_exact_remainder():
    old = [{"source": "a", "start": 0, "frames": 8}]
    pool = {"a": {"frames": 10}}
    slots = {"X": {"source": "a", "actor": "r", "start": 1, "end": 4, "loopable": True}}
    lines = [{"role": "r", "out": [0, 8]}]
    flat = [{"line": 1, "slot": "X"}, {"line": 1, "slot": "X"}]
    grouped = [{"line": 1, "uses": [{"slot": "X", "frames": 3}, {"slot": "X"}]}]
    assert apply_lines(old, lines, flat, slots, pool, 8) == apply_lines(
        old, lines, grouped, slots, pool, 8
    )
    with pytest.raises(ValueError):
        apply_lines(old, lines, [flat[0], grouped[0]], slots, pool, 8)


def test_primary_speaker_requires_unambiguous_whole_picture():
    from speaker_focus import attribution

    cuts = [{"source": "clip", "start": 0, "frames": 7}]
    lines = [{"role": "a", "out": [0, 7]}]
    slots = {
        "X": {"source": "clip", "start": 0, "end": 5},
        "Y": {"source": "clip", "start": 3, "end": 6},
    }
    looks = {"X": {"primary": "a"}, "Y": {"primary": "b"}}
    assert attribution(lines, cuts, slots, looks) == [
        {"line": 1, "clear": 3, "conflict": 3, "uncovered": 1}
    ]


def test_read_only_disjoint_observation_proposals_merge_atomically(tmp_path):
    from types import SimpleNamespace
    from action_io import fn, native_action, UnresolvedDraft

    schema = fn(
        "observe_images",
        "observe",
        {"image1": {"type": "integer"}, "image2": {"type": "integer"}},
    )

    def ask(parts, enabled):
        calls = [
            {
                "id": str(i),
                "type": "function",
                "function": {"name": "observe_images", "arguments": json.dumps(v)},
            }
            for i, v in enumerate(parts)
        ]
        gate = SimpleNamespace(
            root=tmp_path,
            call=lambda *args, **kwargs: {
                "choices": [
                    {"finish_reason": "tool_calls", "message": {"tool_calls": calls}}
                ]
            },
        )
        return native_action(
            gate, "key", "observe", [schema], attempts=1, split_observation=enabled
        )

    name, args, msg = ask([{"image1": 3}, {"image2": 7}], "observe_images")
    assert (
        name == "observe_images"
        and args == {"image1": 3, "image2": 7}
        and len(msg["tool_calls"]) == 2
    )
    for parts, enabled in [
        ([{"image1": 3}, {"image2": 7}], None),
        ([{"image1": 3}, {"image1": 7}], "observe_images"),
        ([{"image1": 3}, {"extra": 7}], "observe_images"),
    ]:
        with pytest.raises(UnresolvedDraft):
            ask(parts, enabled)


def test_range_patch_uses_model_cut_points_and_preserves_neighboring_frames():
    from dialogue_pass import apply_ranges, range_tool, edit_capacity

    parent = [{"source": "old", "start": 0, "frames": 16}]
    lines = [{"role": "a", "out": [3, 9]}, {"role": "b", "out": [11, 14]}]
    slots = {"M": {"actor": "a", "source": "new", "start": 2, "end": 5, "loopable": False}}
    pool = {"old": {"frames": 16}, "new": {"frames": 8}}
    args = {"line": 1, "start": 8, "end": 10, "slot": "M", "source_start": 3}
    args2 = dict(args, start=4, end=5, source_start=2)
    before = expand(parent)
    after = expand(apply_ranges(parent, lines, [args, args2], slots, pool, 16))
    assert after == before[:4] + [("new", 2)] + before[5:8] + [("new", 3), ("new", 4)] + before[10:]
    cap = edit_capacity(lines, slots)
    assert cap[0]["missing_frames"] == 3
    assert range_tool(0, cap)[0]["function"]["name"] == "patch_dialogue_ranges"
    assert not range_tool(0, cap[1:])
    for bad in [[dict(args, start=10)], [dict(args, end=12)], [dict(args, source_start=5)],
                [dict(args, start=3)], [args, args], [dict(args, line=2, start=11, end=12)]]:
        with pytest.raises(ValueError):
            apply_ranges(parent, lines, bad, slots, pool, 16)
    assert expand(parent) == before
