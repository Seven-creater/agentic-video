from copy import deepcopy
from pathlib import Path
import sys
import pytest

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "ops/agent/montage_intent")
)
from cue_timeline import casting, menu, stage, compile_plan
from media_tools import expand

SOURCES = {"a": {"frames": 12}, "b": {"frames": 15}}
LINES = [
    {"role": "A", "out": [2, 7]},
    {"role": "B", "out": [9, 13]},
    {"role": "A", "out": [17, 29]},
]
ROLES, IDS = casting(LINES, [{"participants": ["A", "B", "旁观者"]}])
EMPTY = {"bindings": {}, "cues": {}}


def window(source, start, end):
    return {"source": source, "start": start, "end": end}


def actor(role, source):
    return {
        "role": role,
        "appearance": "可见的动画人物",
        "shots": [window(source, 1, 5), window(source, 7, 12)],
    }


def test_actor_id_supports_multiple_windows_and_listeners():
    plan, errors = stage(
        EMPTY, {"bindings": [actor("R1", "a"), actor("R2", "b")]}, ROLES, IDS, SOURCES
    )
    assert (
        not errors
        and "R3" not in plan["bindings"]
        and len(plan["bindings"]["R1"]["shots"]) == 2
    )
    cuts, _ = compile_plan(plan, LINES, IDS, 31, SOURCES)
    assert (
        len(expand(cuts)) == 31
        and expand(cuts)[9][0] == "b"
        and expand(cuts)[17][0] == "a"
    )


def test_independent_valid_fields_survive_a_bad_range_and_targeted_repair():
    good = actor("R1", "a")
    bad = actor("R2", "b")
    bad["shots"][0]["end"] = 16
    plan, errors = stage(EMPTY, {"bindings": [good, bad]}, ROLES, IDS, SOURCES)
    assert (
        "R2" in str(errors)
        and "15" in str(errors)
        and plan["bindings"] == {"R1": good}
        and not EMPTY["bindings"]
    )
    updated, errors = stage(plan, {"bindings": [actor("R2", "b")]}, ROLES, IDS, SOURCES)
    assert not errors and updated["bindings"]["R1"] == good


def test_local_cue_edit_preserves_unrelated_source_frames():
    plan, _ = stage(
        EMPTY, {"bindings": [actor("R1", "a"), actor("R2", "b")]}, ROLES, IDS, SOURCES
    )
    original = deepcopy(plan)
    patched, errors = stage(
        plan, {"cues": [{"cue": 2, "shots": [window("a", 3, 6)]}]}, ROLES, IDS, SOURCES
    )
    old = expand(compile_plan(plan, LINES, IDS, 31, SOURCES)[0])
    new = expand(compile_plan(patched, LINES, IDS, 31, SOURCES)[0])
    assert (
        not errors
        and plan == original
        and old[:9] == new[:9]
        and old[17:] == new[17:]
        and old[9:17] != new[9:17]
    )


def test_closed_source_read_is_not_advertised_and_review_is_independent():
    def names(current, slots, review):
        return [
            t["function"]["name"] for t in menu(SOURCES, ROLES, current, slots, review)
        ]

    assert names(False, 0, 1) == ["edit_dialogue"]
    assert names(True, 0, 1) == ["edit_dialogue", "watch_cues", "finish"]
    assert "inspect_source" in names(False, 1, 1)


def test_schema_accepts_only_current_role_and_source_ids():
    from omni_story.agent.tool_contract import Rejected, validate

    schema = menu(SOURCES, ROLES, False, 1, 1)[0]["function"]["parameters"]
    with pytest.raises(Rejected):
        validate(schema, {"bindings": [actor("R1→蓝猫", "a")]})
    validate(schema, {"bindings": [actor("R1", "a")]})
