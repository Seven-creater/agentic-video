import pytest

from omni_story.agent.reference_scene import (
    checked_passage,
    checked_picture,
    use_dialogue_sheet,
)


def inputs():
    lines = [
        {"start": i, "end": i + 0.7, "text": t}
        for i, t in enumerate(["几点钟", "七点", "真的", "没错"])
    ]
    sheet = {
        "reference_sha256": "sha",
        "ending": "确认",
        "omitted": "之后换场",
        "rows": [
            {"id": i + 1, "role": r, "source_text": c["text"], "text": c["text"] + "。"}
            for i, (r, c) in enumerate(
                zip(["甲", "乙", "甲", "乙"], lines, strict=True)
            )
        ],
    }
    return lines, sheet


def test_checked_script_preserves_source_order_repetition_and_speakers():
    lines, sheet = inputs()
    plan, updated = use_dialogue_sheet(sheet, lines, {"甲", "乙"}, "sha", "没错")
    assert [t["role"] for t in plan["turns"]] == ["甲", "乙", "甲", "乙"]
    assert plan["matched_chars"] == plan["source_chars"] == plan["adapted_chars"]
    assert updated[1]["text"] == "七点"
    with pytest.raises(ValueError, match="指纹"):
        use_dialogue_sheet(sheet, lines, {"甲", "乙"}, "different", "没错")
    with pytest.raises(ValueError, match="收句"):
        use_dialogue_sheet(sheet, lines, {"甲", "乙"}, "sha", "真的")
    sheet["rows"].pop(2)
    with pytest.raises(ValueError, match="编号"):
        use_dialogue_sheet(sheet, lines, {"甲", "乙"}, "sha", "没错")


def test_free_proposal_cannot_write_a_new_confrontation_in_a_locked_passage():
    lines, _ = inputs()
    proposed = {
        "ending": "停下",
        "omitted": "换场",
        "turns": [
            {"first": 1, "last": 1, "role": "甲", "text": "你骗人", "replace": []}
        ],
    }
    with pytest.raises(ValueError, match="替换表"):
        checked_passage(proposed, lines, {"甲", "乙"})
    proposed["turns"][0]["text"] = "几点钟？"
    with pytest.raises(ValueError, match="首句"):
        checked_passage(proposed, lines, {"甲", "乙"}, whole=True)


def test_edit_respects_locked_recording_length_and_single_use_source():
    clock = [{"id": 1, "frames": 11}, {"id": 2, "frames": 10}]
    evidence = {"door": {"frames": 12}, "visitor": {"frames": 10}}
    raw = {
        "turns": [
            {
                "id": 1,
                "why": "开门",
                "use": [
                    {"shot": "door", "offset": 1, "available": 5},
                    {"shot": "visitor", "offset": 0},
                ],
            },
            {"id": 2, "why": "听者", "use": [{"shot": "door", "offset": 2}]},
        ]
    }
    cuts = checked_picture(raw, clock, evidence, {})["cuts"]
    assert sum(c["frames"] for c in cuts[:2]) == 11 and cuts[-1]["frames"] == 10
    with pytest.raises(ValueError, match="一次性"):
        checked_picture(
            raw,
            clock,
            evidence,
            {
                "origins": {"door": ["A", 0], "visitor": ["B", 0]},
                "protected": [["A", 2, 5]],
            },
        )
    raw["turns"][0]["use"].pop()
    with pytest.raises(ValueError, match="实际要11帧"):
        checked_picture(raw, clock, evidence, {})


def test_edit_groups_receive_previous_picks_and_keep_all_locked_turns(tmp_path):
    from omni_story.agent.reference_scene import choose_picture

    clock = [
        {"id": i, "role": "甲", "text": "在这里", "frames": 7} for i in range(1, 11)
    ]
    evidence = {
        "x": {"action": "侧身听", "frames": 16, "observation": "在原地", "receipt": "r"}
    }
    calls = []

    class Model:
        def ask(self, stage, task, inputs, validate, budget):
            ids = [row[0] for row in inputs["frozen_turns"]]
            calls.append((ids, [r["id"] for r in inputs["previous_cuts"]]))
            return validate(
                {
                    "turns": [
                        {"id": i, "why": "听者", "use": [{"shot": "x", "offset": 1}]}
                        for i in ids
                    ]
                }
            )

    limits = {"origins": {"x": ["video", 100]}, "protected": []}
    plan = choose_picture(tmp_path, Model(), clock, evidence, {"甲": "长发"}, limits)
    assert calls == [
        ([1, 2, 3, 4], []),
        ([5, 6, 7, 8], [1, 2, 3, 4]),
        ([9, 10], list(range(1, 9))),
    ]
    assert len(plan["cuts"]) == 10


def test_fallback_only_offers_source_windows_outside_protected_actions():
    from omni_story.agent.reference_scene import choose_legal_windows

    group = [{"id": 7, "role": "甲", "text": "怎么回事", "frames": 10}]
    evidence = {
        k: {"frames": 12, "action": "同一人回头"}
        for k in ("window", "alias", "reverse")
    }
    limits = {
        "origins": {"window": ["A", 0], "alias": ["A", 1], "reverse": ["B", 0]},
        "protected": [["A", 4, 10]],
    }

    class Model:
        def ask(self, stage, task, inputs, validate, budget):
            assert list(inputs["windows"]) == ["reverse@0"]
            return validate(
                {"turns": [{"id": 7, "windows": ["reverse@0"], "why": "听者"}]}
            )

    rows = choose_legal_windows(Model(), group, evidence, {"甲": "长发"}, limits, [])
    assert rows[0]["use"] == [{"shot": "reverse", "offset": 0, "available": 12}]
