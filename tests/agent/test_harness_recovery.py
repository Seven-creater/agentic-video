"""Regressions from the A-line round trip: ground assertions in what reaches the next turn."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

OPS = Path(__file__).resolve().parents[2] / "ops/agent"
for folder in ("montage_intent", "relation_edit", "selection_handoff"):
    sys.path.insert(0, str(OPS / folder))
from action_io import fn, interrupted_action, native_action
from case_metrics import executed_refs
from cast_continuity import candidate_access, window_search
from experience_release import record_feedback
from media_tools import read, save, sha
from omni_story.agent.experience import cue_score
from run_case import changed_story_scenes, verify_frozen_media, FrozenArtifactError


@pytest.fixture
def editor(tmp_path, monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "start",
        SimpleNamespace(r=tmp_path, gw=None, lib={}, prefix="t", ask=None),
    )
    monkeypatch.setitem(
        sys.modules,
        "assets",
        SimpleNamespace(load_assets=None, source_note=None, sample_pages=None),
    )
    spec = importlib.util.spec_from_file_location(
        "isolated_review", OPS / "relation_edit/edit.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_conflicts_and_two_voices_in_one_cue(editor, tmp_path, monkeypatch):
    cues = [[0, 30]]
    turns = [
        {"scene": "room", "mode": "dialogue", "a": 0, "b": 0.5, "speaker": "a"},
        {"scene": "room", "mode": "dialogue", "a": 0.5, "b": 1, "speaker": "b"},
    ]
    owners = editor.expected_speakers(cues, {"turns": turns})

    def line(role, a, b):
        return {
            "n": 1,
            "role": role,
            "who": "hat",
            "use": "speaker",
            "evidence": "mouth moves",
            "out": [a, b],
        }

    def review(rows):
        return {
            "version": 0,
            "out": [0, 30],
            "observed": {"lines": rows},
            "silent": False,
        }

    bad = review([line("a", 0, 30)])
    good = review([line("a", 0, 15), line("b", 15, 30)])
    assert editor.remaining(cues, [bad], 0, owners) == [1]
    assert editor.remaining(cues, [bad, good], 0, owners) == []
    assert editor.remaining(cues, [good, bad], 0, owners) == [1]
    (tmp_path / "v0.mp4").write_bytes(b"film")
    save(tmp_path / "v0.json", {"cuts": [{"source": "clip", "start": 0, "frames": 30}]})
    monkeypatch.setattr(
        editor, "ff", lambda *args: Path(args[-1]).write_bytes(b"proxy")
    )

    def observe(rows):
        def ask(tag, prompt, media, limit, validate):
            assert validate({"lines": rows})
            return {"lines": rows}

        return ask

    def look(rows, prior=None):
        return editor.read_window(
            tmp_path,
            0,
            {},
            cues,
            0,
            30,
            False,
            observe(rows),
            "x",
            cast=[{"role": "a", "actor": "hat"}, {"role": "b", "actor": "band"}],
            ownership=owners,
            prior=prior,
        )

    part = look([line("a", 0, 15)])
    assert part["observed"]["partial"]
    result = look([line("b", 15, 30)], part["observed"])
    assert not result["observed"]["partial"]
    assert editor.remaining(cues, [result], 0, owners) == []


def test_only_affected_scenes_and_boundary_neighbors():
    story = {"scenes": [{"id": "a", "a": 0, "b": 1}, {"id": "b", "a": 1, "b": 2}]}
    old = [{"source": "x", "start": 0, "frames": 60}]

    def cuts(at):
        return [
            {"source": "x", "start": 0, "frames": at},
            {"source": "y", "start": 0, "frames": 1},
            {"source": "x", "start": at + 1, "frames": 59 - at},
        ]

    assert changed_story_scenes(story, old, old) == []
    assert changed_story_scenes(story, old, cuts(26)) == ["a"]
    assert changed_story_scenes(story, old, cuts(29)) == ["a", "b"]


def test_search_receipt_separates_seen_from_text_and_pool():
    windows = {
        str(i): {"frames": 12, "action": action, "people": ["C001"], "speech": ""}
        for i, action in enumerate(["对话", "举包", "对话"])
    }
    hit = window_search(windows, ["C001"], "举包")
    assert (
        hit["actor_match_count"],
        hit["lexical_match_count"],
        hit["page_count"],
    ) == (3, 1, 3)
    result = candidate_access(
        window_search(windows, ["C001"], "龘龘"), {"1"}, "add_windows", {"0", "1"}
    )
    assert (
        result["status"],
        result["lexical_match_count"],
        result["observed_on_page"],
    ) == ("actor_only_alternatives", 0, 2)
    assert result["already_available"] == ["1"]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("没有动作重播，但说者不清", 0),
        ("动作重播已解决", 0),
        ("没解决动作重播", 1),
        ("动作重播。复看没有动作重复", 0),
        ("先没有动作重播，但后来动作重复", 1),
    ],
)
def test_recall_uses_current_observation(text, expected):
    assert cue_score(["动作重播"], text) == expected


def test_citation_follows_successful_child_call():
    event = {
        "tool": "look_ranges",
        "args": {
            "reads": [
                {"id": "bad", "args": {"experience_refs": ["a@1"]}},
                {"id": "good", "args": {"experience_refs": ["b@1"]}},
            ]
        },
        "result": {
            "cited_experience": ["a@1", "b@1"],
            "individual_results": {"bad": {"executed": False}, "good": {"out": [2, 3]}},
        },
    }
    assert executed_refs(event) == {"b@1"}
    event["result"]["individual_results"]["good"] = {"executed": False}
    assert not executed_refs(event)


def test_resume_delivers_exact_unsent_wire(tmp_path):
    ledger = tmp_path / "ledger"
    schema = fn("finish", "done", {})

    def choice(id):
        return {
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "tool_calls": [
                    {"id": id, "function": {"name": "finish", "arguments": "{}"}}
                ],
            },
        }

    saved = {"error": "row 6 lacks 56 frames", "draft_revision": 1, "executed": False}
    save(ledger / "step/rejected.json", saved)
    save(ledger / "step/response.json", {"response": {"choices": [choice("rejected")]}})
    save(ledger / "step/request.json", {"history": []})
    recovery = interrupted_action(tmp_path, "step")
    assert recovery["history"][-1]["tool_call_id"] == "rejected"
    save(
        ledger / "step-fix1/request.json",
        dict(
            prompt="old prompt",
            tools=[schema],
            media=[],
            max_tokens=739,
            history=recovery["history"],
        ),
    )

    def call(tag, engine, prompt, media, tools, limit, history):
        assert (tag, prompt, limit) == ("step-fix1", "old prompt", 739)
        assert json.loads(history[-1]["content"])["error"] == saved["error"]
        return {"choices": [choice("accepted")]}

    result = native_action(
        SimpleNamespace(root=tmp_path, call=call),
        "step",
        "new",
        [schema],
        pending=recovery["pending"],
        history=recovery["history"],
        start_attempt=recovery["attempt"],
    )
    assert result[0] == "finish"


def test_missing_artifact_and_scoped_feedback(tmp_path):
    story = {"sha256": "lost", "file": str(tmp_path / "missing.mp4")}
    with pytest.raises(FrozenArtifactError, match="缺失"):
        verify_frozen_media(story, tmp_path, "dub", 30)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"frozen")
    signature = sha(video)
    save(
        tmp_path / "outcome.json", {"final": {"sha256": signature, "file": str(video)}}
    )
    save(tmp_path / "preflight.json", {"frames": 30})
    with pytest.raises(ValueError):
        record_feedback(tmp_path, "stale", "looks good")
    assert record_feedback(tmp_path, signature, "总体合格")["scope"] == "whole_film"
    record_feedback(tmp_path, signature, "这一句看不清", [3, 8])
    record_feedback(tmp_path, signature, "这一句看不清", [3, 8])
    assert len(list((tmp_path / "human-feedback").glob("*.json"))) == 2


def test_provider_slot_released_on_worker_death(tmp_path):
    from model_request import provider_slot

    code = (
        "from pathlib import Path; from model_request import provider_slot; import sys,time\n"
        "with provider_slot(Path(sys.argv[1]),1):\n print('locked',flush=True); time.sleep(60)"
    )
    p = subprocess.Popen(
        [sys.executable, "-c", code, str(tmp_path)],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(OPS / "montage_intent")},
    )
    try:
        assert p.stdout.readline().strip() == "locked"
        import fcntl

        with (tmp_path / "0").open("a") as handle:
            with pytest.raises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        p.kill()
        p.wait(timeout=5)
    with provider_slot(tmp_path, 1):
        pass


def test_bridge_start_failure_refunds_only_proven_unsent(tmp_path, monkeypatch):
    import model_request

    for k in ("MONTAGE_SSH", "MONTAGE_SYNC", "MONTAGE_HOST", "MONTAGE_REMOTE_DIR"):
        monkeypatch.setenv(k, "fixture")
    for k in ("MONTAGE_BATCH_DB", "MONTAGE_CASE_DB", "MONTAGE_JUDGE_BATCH_DB"):
        monkeypatch.delenv(k, raising=False)
    gateway = model_request.Gateway(tmp_path)
    gateway.set_budget("edit-", 3, 30000)
    rc = SimpleNamespace(returncode=78, stderr="bridge_preflight_failed", stdout="")
    monkeypatch.setattr(model_request.subprocess, "run", lambda *a, **kw: rc)
    with pytest.raises(RuntimeError, match="before model dispatch"):
        gateway.call("edit-1", "glm", "question")
    record = tmp_path / "ledger/edit-1/not-sent.json"
    assert read(record)["sent"] is False
    assert gateway.budgets["edit-"].snapshot()["remaining_requests"] == 3
    # A crashed earlier sender could have reached the provider before leaving a receipt.
    record.unlink()
    with pytest.raises(RuntimeError, match="provider_unknown"):
        gateway.call("edit-1", "glm", "question")
    assert not record.exists()
    assert gateway.budgets["edit-"].snapshot()["remaining_requests"] == 2
    from request_budget import BudgetExceeded, RequestBudget

    gateway.case_budget = RequestBudget(tmp_path / "new-scope.sqlite", "case", 1, 1)
    with pytest.raises(BudgetExceeded):
        gateway.call("edit-1", "glm", "question")
    assert not record.exists()
    assert read(record.with_name("recovery-blocked.json"))["sent"] is None
    assert gateway.budgets["edit-"].snapshot()["remaining_requests"] == 2


def test_unreadable_transport_reuses_key_and_reservation(tmp_path, monkeypatch):
    import model_request

    for k in ("MONTAGE_SSH", "MONTAGE_SYNC", "MONTAGE_HOST", "MONTAGE_REMOTE_DIR"):
        monkeypatch.setenv(k, "fixture")
    for k in ("MONTAGE_BATCH_DB", "MONTAGE_CASE_DB", "MONTAGE_JUDGE_BATCH_DB"):
        monkeypatch.delenv(k, raising=False)
    sent = []

    def send(*args, **kwargs):
        sent.append(json.loads(kwargs["input"])["key"])
        return SimpleNamespace(
            returncode=0,
            stdout="{"
            if len(sent) == 1
            else json.dumps(
                {
                    "response": {
                        "model": "glm-5.3-flash",
                        "usage": {"total_tokens": 18},
                        "choices": [{"message": {"content": "ok"}}],
                    }
                }
            ),
        )

    monkeypatch.setattr(model_request.subprocess, "run", send)
    monkeypatch.setattr(model_request.time, "sleep", lambda _: None)
    g = model_request.Gateway(tmp_path)
    g.set_budget("edit-", 3, 30000)
    assert g.call("edit-1", "glm", "question")["usage"]["total_tokens"] == 18
    assert len(sent) == 2 and len(set(sent)) == 1
    assert g.budgets["edit-"].snapshot()["remaining_requests"] == 2


def test_paid_window_survives_restart_without_reobserving(
    editor, tmp_path, monkeypatch
):
    catalog = {
        k: {"people": [], "source_sha": k, "start": 0} for k in ("first", "second")
    }
    checkpoint = tmp_path / "inflight.json"
    empty = lambda: {"pool": {}, "notes": {}}
    calls = []
    monkeypatch.setattr(
        editor, "load_assets", lambda keys: {k: {"frames": 30} for k in keys}
    )

    def interrupted(key):
        calls.append(key)
        if key == "second":
            raise KeyboardInterrupt()
        return {"visible": key}

    with pytest.raises(KeyboardInterrupt):
        editor.acquire_windows(empty(), list(catalog), catalog, checkpoint, interrupted)
    assert set(read(checkpoint)) == {"first"}

    def second(key):
        calls.append(key)
        return {"visible": key}

    state = empty()
    receipt = editor.acquire_windows(state, list(catalog), catalog, checkpoint, second)
    assert receipt["added"] == list(catalog)
    assert calls == ["first", "second", "second"]
    repeated = editor.acquire_windows(state, list(catalog), catalog, checkpoint, second)
    assert repeated["added"] == [] and calls.count("first") == 1


def test_read_context_keeps_full_retrievable_evidence(editor):
    task = {
        "reference": {"turns": [1], "review_receipts": ["source"]},
        "narrative": {"scenes": ["a", "b"]},
        "cues": [1, 2],
        "selected_cast_evidence": ["hat"],
        "fps": 30,
    }
    basis = {
        "任务": task,
        "版": 3,
        "未完成带声辨认的句号": [2],
        "重用源帧供判断": list(range(5)),
    }
    compact, details = editor.fold_context(basis)
    assert compact["任务"]["narrative"] == task["narrative"] and compact["任务"][
        "cues"
    ] == [1, 2]
    assert compact["版"] == 3 and compact["未完成带声辨认的句号"] == [2]
    assert details["selected_cast_evidence"] == ["hat"] and details["参考复看"] == [
        "source"
    ]
    assert details["重用源帧供判断"] == list(range(5))
    assert "review_receipts" in task["reference"]
