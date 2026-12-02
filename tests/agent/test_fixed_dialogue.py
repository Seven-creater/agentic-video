import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "ops/agent/montage_intent")
)
from action_io import native_action
from fixed_dialogue_loop import apply_action, initial, menu, model_input, read_action
from fixed_dialogue_timeline import edit_picture, mapping, subtract, timeline_tools

from omni_story.agent.tool_contract import Rejected

SOURCES = {"a": {"frames": 100, "description": "两人回应", "slots": []}}
LINES = [{"out": [0, 20], "asr_text": "问"}, {"out": [24, 45], "asr_text": "答"}]
I = {"sources": SOURCES, "lines": LINES, "total": 50}
SNAP = {"skills": [], "facts": []}


def state():
    s = initial(I, SNAP, {"skill": True})
    args = {
        "cuts": [
            {"source": "a", "start": 0, "end": 25},
            {"source": "a", "start": 20, "end": 50},
        ]
    }
    s["cuts"], s["pending"] = edit_picture(s, "assemble", args, SOURCES, 50, LINES)
    s["revision"] = 1
    return s


def test_immutable_audio_and_batch_rollback():
    s = state()
    saved = json.dumps(s)
    args = {
        "base": 1,
        "changes": [{"id": "v1-1", "delta": 1}, {"id": "missing", "delta": 1}],
    }
    with pytest.raises(Rejected):
        edit_picture(s, "slip_cuts", args, SOURCES, 50, LINES)
    assert json.dumps(s) == saved
    args["changes"].pop()
    cuts, pending = edit_picture(s, "slip_cuts", args, SOURCES, 50, LINES)
    assert [r["end"] for r in cuts] == [25, 50] and cuts[1] == s["cuts"][1]
    assert cuts[0]["start"] == 1 and pending == [[0, 50]]
    assert (
        apply_action(None, s, I, SNAP, "slip_cuts", {**args, "validate_only": True})[
            "committed"
        ]
        is False
    )
    assert json.dumps(s) == saved
    with pytest.raises(Rejected):
        edit_picture(s, "slip_cuts", {**args, "base": 0}, SOURCES, 50, LINES)


def test_many_to_many_and_no_fake_completion():
    s = state()
    plan = {
        "base": 1,
        "edits": [
            {
                "first": "v1-1",
                "last": "v1-2",
                "cuts": [
                    {"source": "a", "start": 10, "end": 10},
                    {"source": "a", "start": 20, "end": 50},
                ],
            }
        ],
    }
    cuts, _ = edit_picture(s, "patch_cuts", plan, SOURCES, 50, LINES)
    assert [len(l["pieces"]) for l in mapping(cuts, LINES)] == [2, 1]
    with pytest.raises(Rejected):
        read_action("stop", {"status": "completed"}, s, I)
    s["watch"] = {"kind": "cut", "range": [0, 50], "movie_sha": "hash"}
    args = {
        "quality": "needs_work",
        "heard_and_seen": "不清楚",
        "findings": [{"start_s": 25 / 30, "end_s": 1.0, "detail": "换人错"}],
    }
    apply_action(None, s, I, SNAP, "record_review", args)
    assert s["pending"] == [[25, 30]]
    assert subtract([[0, 50]], 12, 40) == [[0, 12], [40, 50]]
    with pytest.raises(Rejected):
        read_action("stop", {"status": "completed"}, s, I)


def test_role_changes_and_review_inputs():
    s = state()
    s.update(
        reference={"speakers": ["x", "y"]},
        observations=[{"windows": [{"actor": "a"}, {"actor": "b"}]}],
        events=[{"result": {}}],
    )
    bind = {
        "bindings": [
            {"role": "x", "actor": "a", "basis": "源片"},
            {"role": "y", "actor": "b", "basis": "源片"},
        ]
    }
    read_action("bind_cast", bind, s, I)
    s["cast"] = {"x": "a", "y": "b"}
    assert not any(
        t["function"]["name"] in ("write_and_voice", "bind_cast")
        for t in menu(s, I, {"skill": True})
    )
    s["review"] = [
        {"revision": 0, "heard_and_seen": "STALE"},
        {"revision": 1, "heard_and_seen": "CURRENT"},
    ]
    prompt, _ = model_input(None, s, I, SNAP)
    assert "STALE" not in prompt and "CURRENT" in prompt
    apply_action(None, s, I, SNAP, "correct_cast", bind)
    assert s["pending"] == [[0, 50]] and s["revision"] == 2
    bind["bindings"][0]["actor"] = "unknown"
    with pytest.raises(Rejected):
        read_action("correct_cast", bind, s, I)


def test_patch_rejected_first_draft_without_resending_video(tmp_path):
    s = state()
    s["cuts"] = []
    s["revision"] = 0
    proposals = [
        (
            "assemble",
            {
                "cuts": [
                    {"source": "a", "source_start_frame": 0, "output_end_frame": 49}
                ]
            },
        ),
        (
            "patch_submission",
            {"revision": 1, "changes": [{"row": 1, "output_end_frame": 50}]},
        ),
    ]
    media = []

    def call(tag, engine, prompt, files, **kwargs):
        media.append(files)
        name, args = proposals[len(media) - 1]
        return {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {
                                "id": tag,
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "arguments": json.dumps(args),
                                },
                            }
                        ]
                    }
                }
            ]
        }

    g = SimpleNamespace(root=tmp_path, call=call)
    n, a, _ = native_action(
        g,
        "test",
        "fixed",
        timeline_tools(s, SOURCES),
        lambda n, a: edit_picture(s, n, a, SOURCES, 50, LINES),
        media=["video"],
        text_only_repairs=True,
    )
    assert (
        n == "assemble"
        and a["cuts"][0]["output_end_frame"] == 50
        and media == [["video"], ()]
    )


def test_read_only_search_evidence():
    s = state()
    src = {**SOURCES["a"], "sha": "xyz"}
    result = apply_action(
        None, s, {**I, "sources": {"a": src}}, SNAP, "search_pool", {"query": "回应"}
    )
    assert result["hits"][0]["via"] == "description" and not s["observations"]


def test_crash_between_effect_and_commit_resumes_without_second_dispatch(
    tmp_path, monkeypatch
):
    import fixed_dialogue_loop as loop
    from media_tools import read, save

    cfg = tmp_path / "config.json"
    save(cfg, {"max_actions": 3})
    monkeypatch.setattr(loop, "load_inputs", lambda *args: I)
    monkeypatch.setattr(loop, "frozen_experience", lambda *args: SNAP)
    monkeypatch.setattr(loop, "model_input", lambda *args: ("input", []))
    monkeypatch.setattr(
        loop, "Gateway", lambda root: SimpleNamespace(set_budget=lambda *args: None)
    )
    actions = []

    def act(g, key, prompt, schemas, verify, *args, **kwargs):
        name = "identify_reference" if not actions else "stop"
        payload = (
            {
                "scenes": [
                    {
                        "place": "room",
                        "participants": ["x", "y"],
                        "first_line": 1,
                        "last_line": 2,
                    }
                ],
                "story_change": {
                    "initial_meaning": "旧的看法",
                    "final_meaning": "新的认识",
                    "evidence_line": 2,
                },
                "speakers": ["x", "y"],
            }
            if not actions
            else {"status": "incomplete", "reason": "missing partner"}
        )
        verify(name, payload)
        actions.append(name)
        return (
            name,
            payload,
            {
                "tool_calls": [
                    {
                        "id": key,
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(payload)},
                    }
                ]
            },
        )

    monkeypatch.setattr(loop, "native_action", act)

    def cut_power(path, data):
        if path.name == "state.json" and data.get("events"):
            raise OSError("interrupted before state commit")
        save(path, data)

    monkeypatch.setattr(loop, "save", cut_power)
    monkeypatch.setattr(loop, "publish_run", lambda *args: None)
    with pytest.raises(OSError):
        loop.run(cfg, tmp_path)
    assert read(tmp_path / "state.json")["events"] == []
    monkeypatch.setattr(loop, "save", save)
    loop.run(cfg, tmp_path)
    loop.run(cfg, tmp_path)
    state = read(tmp_path / "state.json")
    assert actions == ["identify_reference", "stop"] and len(state["events"]) == 2
    assert state["stop_by"] == "glm" and state["stage"] == "incomplete"


def test_batch_keeps_each_call_id_and_evidence_order():
    s = state()
    result = apply_action(
        None,
        s,
        I,
        SNAP,
        "watch_source_batch",
        {
            "jobs": [
                {"id": "c1", "args": {"source": "a", "start": 0, "end": 15}},
                {"id": "c2", "args": {"source": "a", "start": 50, "end": 80}},
                {"id": "c3", "error": "outside"},
            ]
        },
    )
    assert result["individual_results"]["c3"]["status"] == "rejected"
    assert s["watch"]["range"] == [0, 15]
    apply_action(
        None, s, I, SNAP, "record_source", {"scene": "角色外观", "windows": []}
    )
    assert s["watch"]["range"] == [50, 80]


def test_audio_anchor_free_split_and_explicit_loop():
    from fixed_dialogue_timeline import anchors, from_audio_anchors

    assert anchors(LINES, 50) == {"L1": 20, "before-L2": 24, "L2": 45, "END": 50}
    args = {
        "groups": [
            {
                "until": "L1",
                "takes": [
                    {"source": "a", "source_start_frame": 96, "play_frames": 4},
                    {"source": "a", "source_start_frame": 20},
                ],
            },
            {
                "until": "END",
                "takes": [
                    {
                        "source": "a",
                        "source_start_frame": 90,
                        "repeat_period_frames": 10,
                    }
                ],
            },
        ]
    }
    proposal = from_audio_anchors(args, SOURCES, LINES, 50)
    assert [r["end"] for r in proposal["cuts"]] == [4, 20, 30, 40, 50]
    assert [r["start"] for r in proposal["cuts"]] == [96, 20, 90, 90, 90]
    args["groups"][1]["takes"][0]["source_start_frame"] = 99
    with pytest.raises(Rejected):
        from_audio_anchors(args, SOURCES, LINES, 50)


def test_prepared_media_restored_without_rerender(tmp_path, monkeypatch):
    from fixed_dialogue_media import cached_film

    replace = Path.replace
    calls = []

    def interrupt(self, target):
        if self.name.endswith(".prepared.mp4"):
            raise OSError("power loss")
        return replace(self, target)

    def produce(path):
        calls.append(1)
        path.write_bytes(b"sample")

    monkeypatch.setattr(Path, "replace", interrupt)
    with pytest.raises(OSError):
        cached_film(tmp_path, "test", "test", produce)
    monkeypatch.setattr(Path, "replace", replace)
    assert cached_film(tmp_path, "test", "test", produce).read_bytes() == b"sample"
    assert calls == [1]


def test_independent_read_pair_from_glm_dispatch(tmp_path):
    s = initial(I, SNAP, {"skill": True})
    s["reference"] = {"speakers": ["a", "b"]}
    actions = [
        ("watch_source", {"source": "a", "start": 0, "end": 100}),
        ("read_skill", {}),
    ]
    calls = [
        {
            "id": str(n),
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        for n, (name, args) in enumerate(actions)
    ]
    gateway = SimpleNamespace(
        root=tmp_path,
        call=lambda *a, **kw: {"choices": [{"message": {"tool_calls": calls}}]},
    )
    name, args, _ = native_action(
        gateway,
        "trial",
        "",
        menu(s, I, {"skill": True}),
        lambda n, a: read_action(n, a, s, I),
        batch_reads=("watch_source",),
        independent_reads=("watch_source", "read_skill"),
    )
    result = apply_action(None, s, I, SNAP, name, args)["individual_results"]
    assert s["watch"]["range"] == [0, 100] and result["0"]["status"] == "queued"
    assert s["skill"] == result["1"]["skill"]


def test_reference_requires_a_story_claim_and_timed_evidence():
    from fixed_dialogue_loop import CAPTURE

    from omni_story.agent.tool_contract import parse_call

    def parse(args):
        msg = {
            "tool_calls": [
                {
                    "id": "x",
                    "type": "function",
                    "function": {
                        "name": "identify_reference",
                        "arguments": json.dumps(args),
                    },
                }
            ]
        }
        return parse_call({"message": msg}, [CAPTURE])

    args = {
        "scenes": [
            {
                "place": "室内",
                "participants": ["a", "b"],
                "first_line": 1,
                "last_line": 2,
            }
        ],
        "speakers": ["a", "b"],
        "turn": "1",
    }
    with pytest.raises(ValueError):
        parse(args)
    del args["turn"]
    args["story_change"] = {
        "initial_meaning": "两人商量见面",
        "final_meaning": "对方其实已经走了",
        "evidence_line": 2,
    }
    name, value = parse(args)
    read_action(name, value, {}, I)
    value["story_change"]["evidence_line"] = 3
    with pytest.raises(Rejected):
        read_action(name, value, {}, I)


def test_repair_one_incomplete_audio_group(tmp_path):
    from fixed_dialogue_timeline import audio_assembly, from_audio_anchors

    take = {"source": "a", "source_start_frame": 2}
    groups = [
        {"until": "L1", "takes": [{**take, "play_frames": 19}]},
        {"until": "END", "takes": [take]},
    ]
    bad = ("assemble_on_audio", {"groups": groups})
    fixed = (
        "replace_draft_group",
        {"revision": 1, "group_number": 1, "group": {"until": "L1", "takes": [take]}},
    )
    actions = iter([bad, fixed])

    def call(tag, engine, prompt, files, **kwargs):
        name, args = next(actions)
        return {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {
                                "id": tag,
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "arguments": json.dumps(args),
                                },
                            }
                        ]
                    }
                }
            ]
        }

    g = SimpleNamespace(root=tmp_path, call=call)
    name, value, _ = native_action(
        g,
        "trial",
        "",
        [audio_assembly(SOURCES, LINES, 50)],
        lambda n, a: from_audio_anchors(a, SOURCES, LINES, 50),
    )
    assert name == "assemble_on_audio" and value["groups"][1] == groups[1]


def test_review_seconds_become_frames_with_local_offset():
    from fixed_dialogue_loop import review_frames

    row = {"start_s": 20, "end_s": 21, "detail": "重复"}
    assert review_frames([row], 0, 915)[0]["start"] == 600
    assert review_frames([row], 30, 945)[0]["end"] == 660
    with pytest.raises(Rejected):
        review_frames([row], 300, 315)
