import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ops = Path(__file__).resolve().parents[2] / "ops/agent"
sys.path[:0] = [str(ops / name) for name in ("montage_intent", "selection_handoff")]
from text_cast_search import source_range, validate_plan


@pytest.fixture
def example():
    w = {"source": "test.mp4", "source_sha": "test", "start": 0, "end": 4}
    catalog = SimpleNamespace(
        windows={
            "x:1": w,
            "x:2": dict(w, start=39, end=44),
            "y:1": dict(w, start=45, end=47),
        }
    )
    choices = {"first": {"x:1", "x:2"}, "second": {"y:1"}}
    ref = {
        "scenes": [
            {"id": "first", "roles": ["A", "B"]},
            {"id": "second", "roles": ["B", "C"]},
        ]
    }
    plan = {
        "gag_bridge": "保留原来的误解和回话",
        "scenes": [
            {
                "id": "first",
                "cast": {"A": "red", "B": "blue"},
                "first": "x:1",
                "last": "x:2",
            },
            {
                "id": "second",
                "cast": {"B": "blue", "C": "green"},
                "first": "y:1",
                "last": "y:1",
            },
        ],
    }
    return catalog, choices, ref, plan


def test_same_role_across_partner_change_and_long_source(example):
    catalog, choices, ref, plan = example
    assert validate_plan(plan, ref, catalog, choices)
    assert source_range(catalog, choices, plan["scenes"][0])[2:] == (0, 44)


@pytest.mark.parametrize(
    "cast", [{"B": "purple", "C": "green"}, {"B": "blue", "C": "red"}]
)
def test_replacement_or_reused_actor(example, cast):
    catalog, choices, ref, plan = example
    plan["scenes"][1]["cast"] = cast
    with pytest.raises(ValueError):
        validate_plan(plan, ref, catalog, choices)


def test_missing_scene(example):
    catalog, choices, ref, plan = example
    plan["scenes"].pop()
    assert not validate_plan(plan, ref, catalog, choices)


@pytest.mark.parametrize(("first", "last"), [("x:2", "x:1"), ("x:1", "y:1")])
def test_invalid_export_range(example, first, last):
    catalog, choices, ref, plan = example
    plan["scenes"][0].update(first=first, last=last)
    with pytest.raises(ValueError):
        validate_plan(plan, ref, catalog, choices)
