"""Exercise evidence handoff and advertised edit capacity on the production path."""

from pathlib import Path
import sys

import pytest

OPS = Path(__file__).resolve().parents[2] / "ops/agent"
sys.path[:0] = [str(OPS / "relation_edit"), str(OPS / "montage_intent")]
from dialogue_clock_review import coverage_receipt, dialogue_origins
from dialogue_pass import apply_lines, edit_capacity
from media_tools import expand
from speaker_focus import bind_observations


def test_merged_utterance_keeps_every_upstream_origin():
    reference = {
        "turns": [
            {
                "a": 0,
                "b": 0.2,
                "mode": "dialogue",
                "speaker": "buyer",
                "text": "多少钱",
            },
            {
                "a": 0.2,
                "b": 0.4,
                "mode": "dialogue",
                "speaker": "buyer",
                "text": "一斤",
            },
            {"a": 0.4, "b": 0.5, "mode": "narration", "speaker": "?", "text": "稍后"},
        ]
    }
    origins = dialogue_origins(reference, 15)
    full = [{"out": [0, 12], "role": "buyer"}]
    receipt = coverage_receipt(full, origins, {})
    assert [(r["covered_frames"], r["lines"]) for r in receipt.values()] == [
        (6, [1]),
        (6, [1]),
    ]
    with pytest.raises(ValueError, match="T2"):
        coverage_receipt([{"out": [0, 7], "role": "buyer"}], origins, {})
    with pytest.raises(ValueError, match="T1"):
        coverage_receipt([{"out": [0, 12], "role": "seller"}], origins, {})
    facts = {
        key: {
            "kind": "reattributed",
            "why": "回看该段发现原标记写反",
            "frame": row["out"][0],
        }
        for key, row in origins.items()
    }
    assert coverage_receipt([{"out": [0, 12], "role": "seller"}], origins, facts)["T2"][
        "lines"
    ] == [1]


def test_unobserved_slot_is_excluded_from_menu_and_execution():
    pool = {"talk": {"frames": 20}}
    parent = [{"source": "talk", "start": 0, "frames": 7}]
    lines = [{"out": [0, 7], "role": "seller"}]
    slot = {
        "source": "talk",
        "start": 8,
        "end": 11,
        "loopable": True,
        "actor": "seller",
        "primary": "?",
    }
    bad = {**slot, "observation_status": "failed"}
    assert edit_capacity(lines, {"bad": bad})[0]["missing_frames"] == 7
    with pytest.raises(ValueError, match="观察没有成功"):
        apply_lines(parent, lines, [{"line": 1, "slot": "bad"}], {"bad": bad}, pool, 7)
    both = {"bad": bad, "ok": {**slot, "observation_status": "observed"}}
    assert edit_capacity(lines, both)[0]["slots"] == ["ok"]
    assert edit_capacity(lines, both)[0]["missing_frames"] == 0
    cuts = apply_lines(parent, lines, [{"line": 1, "slot": "ok"}], both, pool, 7)
    assert [frame for _, frame in expand(cuts)] == [8, 9, 10, 8, 9, 10, 8]


def test_one_matching_frame_cannot_hide_a_wrong_speaker():
    lines = [{"out": [0, 1], "role": "buyer"}, {"out": [1, 12], "role": "seller"}]
    with pytest.raises(ValueError, match="T1"):
        coverage_receipt(lines, {"T1": {"out": [0, 12], "role": "buyer"}}, {})


def test_unknown_bystander_does_not_break_verified_costume_change():
    from reference_understanding import check_narrative_cast

    scene = {"id": "s", "a": 0, "b": 2, "people": ["a", "b", "?"],
             "appearance_spans": [{"id": "a", "a": 0, "b": 1, "visible": "换衣前"},
                                  {"id": "b", "a": 1, "b": 2, "visible": "换衣后"}]}
    obj = {"cast": [{"id": k, "narrative_role": "a", "casting_evidence": "同人换衣"} for k in ("a","b")],
           "scenes": [scene], "turns": []}
    check_narrative_cast(obj)
    scene["appearance_spans"] = ["?"]
    with pytest.raises(ValueError, match="appearance_spans"):
        check_narrative_cast(obj)


def test_old_failed_observation_and_real_uncertainty_remain_distinct():
    rows = {
        "failure": {"primary": "?", "why": "预算不足"},
        "view": {"primary": "?", "why": "嘴被挡住"},
    }
    observed = bind_observations(rows, {})
    assert observed["failure"]["observation_status"] == "failed"
    assert observed["view"]["observation_status"] == "observed"


def test_only_media_specific_provider_error_is_handled_as_local_observation():
    from model_request import MediaInputRejected, ProviderRejected, provider_rejection

    error = {
        "code": 400,
        "message": '{"error":{"code":"1210","message":"视频输入格式/解析错误"}}',
    }
    assert isinstance(provider_rejection(error, ["clip.mp4"]), MediaInputRejected)
    for other, media in [
        (error, []),
        ({**error, "code": 401}, ["clip.mp4"]),
        ({"code": 400, "message": "bad schema"}, ["clip.mp4"]),
    ]:
        assert type(provider_rejection(other, media)) is ProviderRejected
