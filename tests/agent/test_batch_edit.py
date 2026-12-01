import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ops = Path(__file__).resolve().parents[2] / "ops/agent"
sys.path[:0] = [
    str(ops / "selection_handoff"),
    str(ops / "relation_edit"),
    str(ops / "montage_intent"),
]
from action_io import fn, native_action
from cast_continuity import main_groups
from evaluate_case import scene_read
from experience_release import qualify
from media_tools import save, sha
from model_request import Gateway
from reference_understanding import validate
from request_budget import BudgetExceeded
from selection_trial import edit_from_endpoints
from task_context import decision_experience, narrative, used_facts


def test_reference_requests_before_selection(tmp_path, monkeypatch):
    import read_reference as module

    ref = tmp_path / "ref.mp4"
    ref.write_bytes(b"ref")
    asr = tmp_path / "asr.json"
    save(asr, {"source_sha256": sha(ref), "source_end_s": 3, "segments": []})
    monkeypatch.setattr(
        module, "ff", lambda *args: Path(args[-1]).write_bytes(b"media")
    )
    scopes = []
    monkeypatch.setattr(
        module,
        "Gateway",
        lambda r: SimpleNamespace(set_budget=lambda *a: scopes.append(a)),
    )

    def query(gw, key, prompt, media, mode, duration):
        if key.endswith("-local"):
            assert len(media) == 1 and media[0].is_file()
            return {"accepted": False, "error": "unreadable"}
        return {
            "accepted": True,
            "record": {"checks": [{"a": 1, "b": 2, "why": "speaker"}]},
        }

    monkeypatch.setattr(module, "query", query)
    for i in range(5):
        out = module.prepare(tmp_path, str(i), ref, asr)
        assert out["record"]["review_receipts"][0]["review_status"] == "unresolved"
        assert out["record"]["checks"][0]["b"] == 2
    assert len({s[0] for s in scopes}) == 5


def test_same_key_scoped_to_run_and_unknown_prevents_double_charge(
    tmp_path, monkeypatch
):
    import model_request

    for k in ["MONTAGE_SSH", "MONTAGE_SYNC", "MONTAGE_HOST", "MONTAGE_REMOTE_DIR"]:
        monkeypatch.setenv(k, "stub")
    monkeypatch.setenv("MONTAGE_BATCH_DB", str(tmp_path / "all.sqlite"))
    monkeypatch.setenv("MONTAGE_BATCH_CALLS", "2")
    monkeypatch.setenv("MONTAGE_BATCH_TOKENS", "30000")
    monkeypatch.delenv("MONTAGE_JUDGE_BATCH_DB", raising=False)
    sent = []

    def send(*a, **kw):
        sent.append(json.loads(kw["input"])["key"])
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "response": {
                        "model": "glm-5.3-flash",
                        "usage": {"total_tokens": 11},
                        "choices": [{"message": {"content": "ok"}}],
                    }
                }
            ),
        )

    monkeypatch.setattr(model_request.subprocess, "run", send)
    for film in ["a", "a", "b"]:
        g = Gateway(tmp_path / film)
        g.set_budget("mouth-", 4, 10000)
        g.call("mouth-reference", "glm", film)
    assert len(sent) == len(set(sent)) == 2
    g = Gateway(tmp_path / "c")
    g.set_budget("mouth-", 4, 10000)
    with pytest.raises(BudgetExceeded):
        g.call("mouth-reference", "glm", "c")
    assert len(sent) == 2 and g.budgets["mouth-"].snapshot()["remaining_requests"] == 4


def test_retry_uses_receipt_without_reupload(tmp_path):
    schema = fn("cut", "cut", {"frame": {"type": "integer"}})
    seen = []

    def call(tag, engine, prompt, media, **kw):
        seen.append((media, kw["history"][:]))
        args = {"frame": "bad" if len(seen) == 1 else 2}
        return {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "tool_calls": [
                            {
                                "id": str(len(seen)),
                                "type": "function",
                                "function": {
                                    "name": "cut",
                                    "arguments": json.dumps(args),
                                },
                            }
                        ]
                    },
                }
            ]
        }

    name, args, _ = native_action(
        SimpleNamespace(root=tmp_path, call=call),
        "cut",
        "choose",
        [schema],
        media=["film"],
        text_only_repairs=True,
    )
    assert name == "cut" and args == {"frame": 2}
    assert seen[0][0] == ["film"] and not seen[1][0]
    assert seen[1][1][-1]["tool_call_id"] == "1"


def test_visual_and_voiceover_do_not_create_a_dialogue_pair():
    scene = {
        "id": "s",
        "kind": "main",
        "people": [],
        "mode": "visual",
        "a": 0,
        "b": 1,
        "goal": "a door opens",
        "flex": "location",
        "evidence": "moving hinge",
    }
    ref = {"cast": [], "scenes": [scene], "turns": [], "checks": []}
    validate(ref, "structured", 1)
    assert not narrative(ref)["has_dialogue"] and not main_groups(ref)
    scene.update(mode="mixed", people=["walker"])
    ref["turns"] = [
        {"speaker": "voice", "listener": "?", "scene": "s", "mode": "narration"}
    ]
    assert not narrative(ref)["has_dialogue"]
    ref["turns"][0].update(speaker="walker", mode="dialogue")
    assert narrative(ref)["has_dialogue"]


def test_source_fact_usage_and_available_skill_tools():
    bundle = {
        "cases": [],
        "skill": {
            "ref": "s@1",
            "steps": [
                {"tool": "search", "action": "search"},
                {"tool": "decide", "action": "choose"},
            ],
        },
        "source_facts": {"w": [{"ref": "fact@3", "from_s": 1, "to_s": 2}]},
    }
    tools = [fn("edit_dialogue_lines", "edit", {})]
    info = decision_experience(bundle, tools)
    assert info["skill"]["steps"] == [
        {"available_tools": ["edit_dialogue_lines"], "action": "choose"}
    ]
    prop = tools[0]["function"]["parameters"]
    assert "experience_refs" not in prop["required"]
    assert used_facts(bundle, [{"source": "w", "start": 20, "frames": 20}]) == {
        "fact@3": 10
    }
    assert used_facts(bundle, [{"source": "w", "start": 0, "frames": 15}]) == {}


def test_relative_or_absolute_cut_is_explicit():
    pool = {"x": {"frames": 60}}
    a = {"source": "x", "start": 1}
    assert [
        r["frames"]
        for r in edit_from_endpoints([dict(a, frames=10), dict(a, end=25)], 25, pool)
    ] == [10, 15]
    with pytest.raises(ValueError):
        edit_from_endpoints([dict(a, frames=25, end=25)], 25, pool)


def test_blind_continuity_comes_from_the_timed_observations():
    raw = {
        "retelling": "visits",
        "scenes": [
            {"start_s": 0, "people": ["A", "B"], "evidence": "talk"},
            {"start_s": 1, "people": ["B", "C"], "evidence": "reply"},
        ],
        "actor": "C",
    }
    assert scene_read({"choices": [{"message": {"content": json.dumps(raw)}}]})[
        "visible_continuity"
    ] == [["B"]]


def test_release_uses_heldout_pairs_and_preserves_negative(tmp_path, monkeypatch):
    import experience_release as release

    row = {"kind": "skill", "id": "skill", "ref": "skill@4", "track": "candidate"}
    a = {
        "snapshot": {"memory": False, "records": []},
        "library_sha256": "lib",
        "catalog_sha256": "cat",
        "training_references": ["donor"],
    }
    b = {**a, "snapshot": {"memory": False, "records": [row]}}
    base, trial = tmp_path / "base", tmp_path / "trial"
    save(base, a)
    save(trial, b)

    def case(root, packet, required_ref=None):
        assert required_ref == ("skill@4" if packet == trial else None)
        ref, arm = root.split("-")
        return (
            {"reference": ref, "experience": sha(packet), "policy": "fixed"},
            {"story": "fail" if arm == "regress" else "pass"},
            (10 if arm == "base" else 8),
            "complete",
        )

    monkeypatch.setattr(release, "compare_case", case)
    assert qualify(a, b, base, trial, [("a-base", "a-up"), ("b-base", "b-up")])[1][
        "qualified"
    ]
    assert not qualify(
        a, b, base, trial, [("a-base", "a-up"), ("b-base", "b-regress")]
    )[1]["qualified"]
    with pytest.raises(ValueError):
        qualify(a, b, base, trial, [("donor-base", "donor-up")])

    def failed(root, packet, required_ref=None):
        manifest, _, _, _ = case(root, packet, required_ref)
        return manifest, {"story": "fail"}, 100 if packet == base else 99, "incomplete"

    monkeypatch.setattr(release, "compare_case", failed)
    assert not qualify(a, b, base, trial, [("a-base", "a-up"), ("b-base", "b-up")])[1]["qualified"]


def test_numeric_ids_preserve_ownership_without_accepting_missing_cast():
    from reference_understanding import normalize_record

    record = {
        "cast": [{"id": "a", "look": "blue"}],
        "scenes": [
            {
                "id": 1,
                "kind": "main",
                "a": 0,
                "b": 1,
                "mode": "dialogue",
                "people": ["a"],
                "goal": "reply",
                "evidence": "visible",
                "flex": "setting",
            }
        ],
        "turns": [
            {
                "scene": 1,
                "speaker": "a",
                "listener": "?",
                "a": 0,
                "b": 1,
                "text": "why",
                "evidence": "mouth",
            }
        ],
        "checks": [],
    }
    normalize_record(record, "structured", 1)
    validate(record, "structured", 1)
    assert record["turns"][0]["scene"] == record["scenes"][0]["id"] == "1"
    record["turns"][0]["speaker"] = "b"
    with pytest.raises(ValueError, match="speaker='b'"):
        validate(record, "structured", 1)


def test_ref_queries_can_cite_experience_and_offer_catalog_labels():
    from cast_continuity import parallel_search, search_memory

    windows = {
        "w": {"people": ["C1"], "action": "摆摊答话", "speech": "回应", "frames": 60}
    }
    q = {
        "actors": ["shopkeeper"],
        "query": "摆摊",
        "offset": 0,
        "experience_refs": ["f@1"],
    }
    q2 = {**q, "actors": ["C1"]}
    rows = [{"id": "a", "args": q}, {"id": "b", "args": q2}]
    hits = parallel_search(windows, rows)["individual_results"]
    assert hits["a"]["total"] is None and hits["a"]["available_labels_in_suggestions"] == [
        "C1"
    ]
    assert hits["b"]["total"] == 1
    receipts = search_memory(
        [{"tool": "parallel_search", "args": {"queries": rows}}],
        windows,
        {"w": {}},
        [{"source": "w"}],
    )
    assert receipts[-1]["actually_cut"] == ["w"]


def test_retry_media_before_provider_dispatch(tmp_path, monkeypatch):
    import model_request
    import subprocess

    for key in ["MONTAGE_SSH", "MONTAGE_SYNC", "MONTAGE_HOST", "MONTAGE_REMOTE_DIR"]:
        monkeypatch.setenv(key, "test")
    gate = Gateway(tmp_path)
    file = tmp_path / "frame.jpg"
    file.write_bytes(b"pic")
    attempts = []

    def send(*args, **kw):
        attempts.append(args)
        if len(attempts) == 1:
            raise subprocess.CalledProcessError(255, ["sync"])

    monkeypatch.setattr(model_request.subprocess, "run", send)
    monkeypatch.setattr(model_request.time, "sleep", lambda _: None)
    gate.upload_media(file, "pic.jpg", tmp_path)
    receipt = json.loads((tmp_path / "upload-pic.jpg.json").read_text())
    assert (
        receipt["attempts"] == 2
        and receipt["status"] == "upload_recovered"
        and not receipt["model_request_sent"]
    )
    assert not list(tmp_path.glob("**/request.json"))


def test_blind_sample_keeps_roles_out_and_disagreement_unknown():
    from evaluate_case import blind_cues, compare_cues

    clock = {
        "fps": 30,
        "lines": [
            {"out": [x * 30, (x + 1) * 30], "speaker": "secret"} for x in range(5)
        ],
    }
    anchors = blind_cues(clock)
    assert [r["id"] for r in anchors] == [1, 3, 5] and all(
        "speaker" not in r for r in anchors
    )
    row = {"id": 3, "kind": "dialogue", "appearance": "cap", "evidence": "speaks"}
    reads = {
        k: {"observation": {"cue_observations": [row]}} for k in ("source", "sound")
    }
    scores = [{"id": 3, "status": "pass", "why": "two independent observations"}]
    assert [r["status"] for r in compare_cues(scores, reads, [1, 3], False)] == [
        "unknown",
        "pass",
    ]
    assert compare_cues(scores, reads, [3], True)[0]["status"] == "unknown"


def test_unknown_voice_never_becomes_a_mouth_target():
    reference = {
        "scenes": [{"kind": "main", "id": "one", "people": ["a"], "mode": "mixed"}],
        "turns": [{"scene": "one", "a": 0, "b": 1, "speaker": "a", "mode": "unknown"}],
    }
    assert not narrative(reference)["has_dialogue"] and not main_groups(reference)
    assert narrative(reference)["unattributed_turns"][0]["scene"] == "one"


def test_batch_contains_case_failure_and_rejects_changed_plan(tmp_path, monkeypatch):
    import run_batch

    manifest, catalog, batch = (
        tmp_path / "m.json",
        tmp_path / "catalog.json",
        tmp_path / "batch",
    )
    save(manifest, {"a": {}, "b": {}})
    save(catalog, {})
    monkeypatch.setenv("VIDEO_CATALOG", str(catalog))
    monkeypatch.setattr(run_batch, "check", lambda f, i, r: {"id": i})
    order = []

    def child(cmd, **kw):
        film = cmd[3]
        order.append(film)
        save(
            batch / film / "outcome.json",
            {"status": "stage_failed" if film == "a" else "complete"},
        )
        return SimpleNamespace(returncode=1 if film == "a" else 0)

    monkeypatch.setattr(run_batch.subprocess, "run", child)
    result = run_batch.run(manifest, batch, [], [2, 3000, 2, 3000], True, None)
    assert order == ["a", "b"] and [r["exit_code"] for r in result] == [1, 0]
    with pytest.raises(ValueError, match="批次"):
        run_batch.run(manifest, batch, ["b"], [2, 3000, 2, 3000], True, None)


def test_short_trials_and_incremental_output_budget(tmp_path):
    from selection_trial import trial_cuts

    row = {"beat": "answer", "source": "w", "start": 0, "frames": 24}
    pool = {"w": {"frames": 32}}
    for count in (1, 2, 3):
        assert (
            len(trial_cuts({"cast": "actor", "anchors": [row] * count}, pool)) == count
        )
    with pytest.raises(ValueError):
        trial_cuts({"cast": "actor", "anchors": [row] * 4}, pool)
    limits = []

    def invoke(tag, engine, prompt, media, *, tools, limit, history):
        limits.append(limit)
        if len(limits) == 1:
            return {
                "usage": {"completion_tokens": limit},
                "choices": [{"finish_reason": "length", "message": {"content": ""}}],
            }
        valid = len(limits) == 3
        call = {
            "id": str(len(limits)),
            "type": "function",
            "function": {"name": "edit", "arguments": '{"x":1}' if valid else '{"x":'},
        }
        return {
            "usage": {"completion_tokens": 10 if valid else limit},
            "choices": [
                {"finish_reason": "tool_calls", "message": {"tool_calls": [call]}}
            ],
        }

    gateway = SimpleNamespace(root=tmp_path, call=invoke)
    name, args, _ = native_action(
        gateway,
        "p",
        "edit",
        [fn("edit", "edit", {"x": {"type": "integer"}})],
        grow_truncated_output=True,
        text_only_repairs=True,
    )
    assert (name, args, limits) == ("edit", {"x": 1}, [2600, 5200, 8192])


def test_transport_retry_checks_identical_remote_receipt(tmp_path, monkeypatch):
    import model_request

    for k in ("MONTAGE_SSH", "MONTAGE_SYNC", "MONTAGE_HOST", "MONTAGE_REMOTE_DIR"):
        monkeypatch.setenv(k, "mock")
    for k in ("MONTAGE_BATCH_DB", "MONTAGE_JUDGE_BATCH_DB"):
        monkeypatch.delenv(k, raising=False)
    keys = []

    def wire(*args, **kw):
        keys.append(kw["input"])
        if len(keys) == 1:
            return SimpleNamespace(returncode=255, stderr="connection closed")
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "response": {
                        "model": "glm-5.3-flash",
                        "usage": {"total_tokens": 30},
                        "choices": [{"message": {"content": "ack"}}],
                    }
                }
            ),
        )

    monkeypatch.setattr(model_request.subprocess, "run", wire)
    monkeypatch.setattr(model_request.time, "sleep", lambda s: None)
    gw = Gateway(tmp_path)
    gw.set_budget("tag", 1, 12000)
    assert gw.call("tag", "glm", "test") == gw.call("tag", "glm", "test")
    assert len(keys) == 2 and keys[0] == keys[1]
    assert gw.budgets["tag"].snapshot()["known_tokens"] == 30
    assert (
        json.loads((tmp_path / "ledger/tag/transport.json").read_text())["status"]
        == "same_key_recovered"
    )


def test_stop_claims_bound_to_film_and_measured_frames_kept_separate():
    from render_witness import stop_observations

    result = stop_observations(
        [{"line": 1, "frames": 144, "expected_frames": 142}],
        [{"line": 1, "clear": 144}],
        "6.04秒；超过 46s 后",
        646,
    )
    assert result["time_mentions_beyond_film_s"] == [46.0]
    assert result["lines"][0] == {
        "line": 1,
        "total_frames": 144,
        "target_motion_frames": 142,
        "clear_primary_frames": 144,
    }
