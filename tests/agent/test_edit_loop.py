import wave

import pytest

from omni_story.agent import edit_loop as loop
from omni_story.agent.edit_loop_eval import heard_both


def cut(shot, offset, frames):
    return {"shot": shot, "offset": offset, "frames": frames}


def cue(i, role, start, end):
    return {
        "id": i,
        "role": role,
        "text": "原话",
        "a": start,
        "b": end,
        "speech_start_sample": start * 1600,
        "speech_samples": 100,
    }


def test_recut_is_relative_to_parent_and_preserves_unchanged_source_frames():
    state = {"cuts": [cut("desk", 0, 5), cut("reader", 10, 5)], "cues": []}
    plan = {
        "why": "保留说者，替换听者反应",
        "splices": [
            {"from": 2, "to": 7, "use": [cut("other", 2, 3), cut("reader", 10, 2)]}
        ],
    }
    result = loop.compile_patch(
        plan, state, {"desk": 8, "reader": 16, "other": 5}, "picture", {}
    )
    assert result["cuts"] == [
        cut("desk", 0, 2),
        cut("other", 2, 3),
        cut("reader", 10, 5),
    ]
    assert loop.changed_intervals(state, result) == [[2, 5]]
    assert state["cuts"] == [cut("desk", 0, 5), cut("reader", 10, 5)]


def test_frozen_audio_and_source_scope_cannot_be_bypassed():
    state = {
        "cuts": [cut("desk", 0, 8)],
        "cues": [cue(1, "老师", 0, 4), cue(2, "学生", 4, 8)],
    }
    roles = {"老师", "学生"}
    with pytest.raises(ValueError, match="固定配音"):
        loop.compile_patch(
            {"splices": [], "lines": [{"id": 2, "role": "老师", "text": "我来"}]},
            state,
            {},
            "picture",
            roles,
        )
    for replacement in (cut("alien", 0, 4), cut("desk", 7, 4), cut("desk", 0, 2)):
        with pytest.raises(ValueError):
            loop.compile_patch(
                {"splices": [{"from": 2, "to": 6, "use": [replacement]}]},
                state,
                {"desk": 8},
                "picture",
                roles,
            )
    with pytest.raises(ValueError, match="重叠"):
        loop.compile_patch(
            {
                "splices": [],
                "lines": [{"id": 2, "role": "学生", "text": "好", "from": 3}],
            },
            state,
            {},
            "dialogue",
            roles,
        )
    with pytest.raises(ValueError, match="没有实际修改"):
        loop.compile_patch(
            {"splices": [{"from": 2, "to": 6, "use": [cut("desk", 2, 4)]}]},
            state,
            {"desk": 8},
            "picture",
            roles,
        )


def test_remove_utterance_preserves_unaffected_pcm_bit_for_bit(tmp_path, monkeypatch):
    import numpy as np

    first, second = cue(1, "甲", 0, 1), cue(2, "乙", 1, 2)
    raw = np.full((3200, 2), -31852, dtype="<i2")
    original = tmp_path / "original.wav"
    with wave.open(str(original), "wb") as f:
        f.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
        f.writeframes(raw.tobytes())
    monkeypatch.setattr(loop, "Decisions", lambda *args: None)
    cues = [first.copy(), {**second, "text": ""}]
    path = loop.speech_mix(
        tmp_path,
        tmp_path,
        None,
        {"film": "source.mp4", "wav": original, "cues": [first, second]},
        cues,
        {},
    )
    with wave.open(path, "rb") as f:
        samples = np.frombuffer(f.readframes(f.getnframes()), dtype="<i2").reshape(
            -1, 2
        )
    raw[1600:1700] = 0
    assert np.array_equal(samples, raw)
    assert cues[1]["speech_samples"] == 0


def test_anonymous_selection_must_cite_changed_channel_and_frame(tmp_path, monkeypatch):
    initial = {"sha": "a", "audio_hash": "locked", "cuts": [cut("a", 0, 6)], "cues": []}
    candidate = {**initial, "sha": "b", "cuts": [cut("a", 0, 4), cut("b", 0, 2)]}

    class Selector:
        def __init__(self, *args):
            pass

        def ask(self, stage, task, inputs, check):
            assert inputs["changed_intervals_frames"] == {
                "picture": [[4, 6]],
                "sound": [],
            }
            vote = {"choice": "B", "reason": "听者在回应", "lost_context_in": ["A"]}
            for channel, frame in (("sound", 4), ("picture", 0), ("picture", 6)):
                with pytest.raises(ValueError):
                    check(
                        {**vote, "evidence_channel": channel, "evidence_frame": frame}
                    )
            return check({**vote, "evidence_channel": "picture", "evidence_frame": 4})

    monkeypatch.setattr(loop, "Decisions", Selector)
    assert loop.compare(tmp_path, None, "picture", initial, candidate, {}, {})["adopt"]


def test_listening_claim_requires_evidence_from_both_presentations():
    assert not heard_both({"heard": {"first": ["", " "], "second": ["问"]}})
    assert not heard_both({"heard": ["问"]})
    assert heard_both({"heard": {"first": ["怎么走？"], "second": ["在这里。"]}})


def test_action_cannot_replay_through_alias_but_reaction_can_repeat():
    rules = {
        "origins": {"a": ["source", 10], "alias": ["source", 11]},
        "protected": [["source", 13, 15]],
    }
    with pytest.raises(ValueError, match="一次性动作"):
        loop.check_action_replay([cut("a", 3, 2), cut("alias", 2, 3)], rules)
    loop.check_action_replay([cut("a", 0, 2), cut("alias", 0, 2)], rules)
