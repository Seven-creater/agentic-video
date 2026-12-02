import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from omni_story.agent import server
from omni_story.agent.review_evidence import missing_ranges
from omni_story.agent.session import Session
from omni_story.agent.tools import Tools
from omni_story.agent.tool_contract import Rejected, parse_record

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "ops/agent/montage_intent")
)
from action_io import fn, native_action
from dialogue_loop import Dialogue
from handoff import check_list, reference_record, retrieve
from reference_local_patch import apply
from request_budget import RequestBudget, BudgetExceeded
from selection_trial import edit_from_endpoints


def test_all_endpoint_errors_and_independent_locations():
    pool = {"a": {"frames": 144}, "b": {"frames": 126}}
    rows = [
        {"source": "a", "start": 30, "end": 207},
        {"source": "b", "start": 0, "end": 306},
        {"source": "b", "start": 0, "end": 388},
        {"source": "a", "start": 0, "end": 433},
        {"source": "b", "start": 80, "end": 488},
    ]
    with pytest.raises(Rejected) as failed:
        edit_from_endpoints(rows, 488, pool)
    assert [(v["row"], v["deficit"]) for v in failed.value.issues] == [(1, 93), (5, 9)]
    for i in range(7):
        draft = [
            {"source": "a", "start": 144 if n == i else 0, "end": (n + 1) * 20}
            for n in range(7)
        ]
        with pytest.raises(Rejected) as failed:
            edit_from_endpoints(draft, 140, pool)
        assert [v["row"] for v in failed.value.issues] == [i + 1]


def test_native_retry_returns_failed_arguments_and_local_patch(tmp_path):
    spec = fn(
        "submit_timeline",
        "cut",
        {
            "cuts": {"type": "array"},
            "cast": {"type": "string"},
            "reason": {"type": "string"},
        },
    )
    prior = {
        "cuts": [
            {"source": "a", "start": 7, "end": 5},
            {"source": "a", "start": 0, "end": 6},
        ],
        "cast": "actor",
        "reason": "plan",
    }
    seen = []

    def send(key, *args, **kw):
        seen.append(kw)
        if len(seen) == 1:
            name, payload = "submit_timeline", prior
        else:
            name, payload = (
                "amend_draft",
                {
                    "revision": 1,
                    "changes": [
                        {
                            "row": 1,
                            "replace_with": [{"source": "a", "start": 0, "end": 5}],
                        }
                    ],
                },
            )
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
                                    "name": name,
                                    "arguments": json.dumps(payload),
                                },
                            }
                        ]
                    },
                }
            ]
        }

    obj = SimpleNamespace(root=tmp_path, call=send)
    name, args, _ = native_action(
        obj,
        "test",
        "task",
        [spec],
        lambda _, a: edit_from_endpoints(a["cuts"], 6, {"a": {"frames": 10}}),
    )
    assert name == "submit_timeline" and args["cuts"][1] == prior["cuts"][1]
    previous = seen[-1]["history"]
    assert previous[0]["tool_calls"][0]["function"]["arguments"] == json.dumps(prior)
    assert (
        previous[1]["tool_call_id"] == "1"
        and json.loads(previous[1]["content"])["issues"][0]["row"] == 1
    )


@pytest.mark.parametrize(
    "obj,msg",
    [
        ({"finish_reason": "length", "message": {"content": ""}}, "truncated"),
        ({"finish_reason": "stop", "message": {"content": ""}}, "empty_output"),
    ],
)
def test_incomplete_provider_output(obj, msg):
    with pytest.raises(ValueError, match=msg):
        parse_record(obj)


def test_search_handoff_and_scoped_conflicts():
    catalog = {"first": [[], "两人看报纸"], "second": [[], "顾客问价"]}
    result = retrieve(catalog, "AB -> BC", ["second"])
    assert result["matches"] == [] and result["previous"] == ["second"]
    assert retrieve(catalog, "问价")["matches"][0]["id"] == "second"
    parent = {
        "turns": [
            {
                "speaker": "a",
                "text": "一句",
                "evidence": "此处字幕",
                "a": 0,
                "b": 1,
                "listener": "b",
                "scene": "s",
            }
        ],
        "scenes": [{"id": "s"}],
        "cast": [{"id": "a"}, {"id": "b"}],
    }
    assert reference_record(parent)["turns"][0]["evidence"] == "此处字幕"
    proposal = {"picks": [{"id": "a", "use": "ok"}]}
    with pytest.raises(Rejected) as e:
        check_list(proposal, {"a"}, 4, ["use", "evidence"], require_gap=True)
    assert e.value.issues == [
        {"row": 1, "id": "a", "missing": ["evidence"]},
        {"missing": ["gap"]},
    ]
    turn = parent["turns"][0]
    with pytest.raises(ValueError, match="归属冲突"):
        apply(
            parent,
            [[0, 1]],
            [
                {
                    "block": 0,
                    "decision": "replace",
                    "why": "x",
                    "turns": [turn, dict(turn, speaker="b", listener="a")],
                }
            ],
            1,
        )


def test_declared_schema_and_partial_watch_cannot_promote(tmp_path, monkeypatch):
    from omni_story.agent import tools
    from omni_story.library.media import sha256_file

    file = tmp_path / "preview.mp4"
    file.write_bytes(b"test")
    h = sha256_file(file)
    seen = []

    def view(*args, **kwargs):
        seen.append(kwargs.get("silent", False))
        return {
            "observation": json.dumps(
                {
                    "judgment": "observed",
                    "answer": "两人相对",
                    "evidence": "灰衣人转向蓝衣人",
                }
            ),
            "observation_id": str(len(seen)),
            "media": {"has_audio": not seen[-1]},
        }

    monkeypatch.setattr(tools.media, "view", view)
    with Session(tmp_path / "session") as session:
        with session.db:
            session.put(
                "preview",
                {
                    "preview": str(file),
                    "path": str(file),
                    "sha256": h,
                    "preview_sha256": h,
                    "seconds": 488 / 30,
                    "full_decode": True,
                },
            )
        t = Tools(session)
        t.config = {}

        def call(name, args):
            return server.reply(
                {
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": args},
                },
                t,
                None,
            )["result"]

        look = {"target": "preview", "question": "谁说话", "start": 0, "end": 1 / 30}
        assert call("look", dict(look, silent="false"))["isError"] and not seen
        assert not call("look", dict(look, silent=False)).get("isError")
        assert call("finish", {"reason": "第一帧"})["isError"]
        assert not call(
            "look", dict(look, start=1 / 30, end=488 / 30, silent=True)
        ).get("isError")
        assert call("finish", {"reason": "仍缺带声"})["isError"]
        assert not call(
            "look", dict(look, start=1 / 30, end=488 / 30, silent=False)
        ).get("isError")
        assert not call("finish", {"reason": "完整带声覆盖"}).get("isError")


def test_unknown_review():
    obj = SimpleNamespace(lines=[{}, {}])
    assert not Dialogue.complete_review(
        obj,
        {
            "status": "ok",
            "observation": {"lines": [[1, "未知", "遮挡"], [2, "灰", "可见"]]},
        },
    )
    assert missing_ranges(
        [{"start": 0, "end": 10, "status": "unknown", "silent": False}], 10
    ) == [[0.0, 10]]
    assert Dialogue.complete_review(
        obj,
        {
            "status": "ok",
            "observation": {"lines": [[1, "灰甲", "遮挡"], [2, "蓝衣", "可见"]]},
        },
    )


def test_transaction_deduplicates_confirmed_and_uncertain(tmp_path):
    with Session(tmp_path) as s:
        effects = []

        def effect():
            effects.append(1)
            raise TimeoutError("after sending")

        with pytest.raises(TimeoutError):
            s.call("external", {}, effect, action_id="action1")
        with pytest.raises(RuntimeError, match="unknown"):
            s.call("external", {}, effect, action_id="action1")
        with pytest.raises(ValueError, match="conflict"):
            s.call("external", {"x": 1}, effect, action_id="action1")
        assert len(effects) == 1
        with pytest.raises(TimeoutError):
            s.call("unkeyed", {}, effect)
        with pytest.raises(RuntimeError, match="unknown"):
            s.call("unkeyed", {}, effect)
        assert len(effects) == 2
        assert s.call("local", {}, lambda: "done", action_id="action2") == "done"
        assert (
            s.call("local", {}, lambda: pytest.fail("duplicate"), action_id="action2")
            == "done"
        )


def test_budget_concurrent_admission_and_pending_cost(tmp_path):
    budget = RequestBudget(tmp_path / "db", "session", 24, 10000)
    for i in range(23):
        budget.reserve(str(i), 20)
        budget.settle(str(i), 10, "received")

    def take(key):
        try:
            budget.reserve(key, 200)
            return True
        except BudgetExceeded:
            return False

    with ThreadPoolExecutor(3) as pool:
        assert sum(pool.map(take, ["retry", "child", "other"])) == 1
    with budget.connect() as db:
        assert db.execute(
            "select count(*),sum(used is null) from attempts"
        ).fetchone() == (24, 1)


def test_clock_rejects_wrong_track_and_outside_cues(monkeypatch, tmp_path):
    import audio_clock

    monkeypatch.setattr(
        audio_clock,
        "inspect",
        lambda _: [{"codec_type": "audio", "duration": 488 / 30}],
    )
    monkeypatch.setattr(audio_clock, "audio_hash", lambda _: "bound")
    clock = {
        "total_frames": 488,
        "fps": 30,
        "audio_sha256": "bound",
        "lines": [{"out": [241, 319]}],
    }
    assert audio_clock.check_clock(tmp_path, clock) == (488, [[241, 319]])
    for key, value in [("audio_sha256", "other"), ("total_frames", 545)]:
        with pytest.raises(ValueError, match="clock_audio_mismatch"):
            audio_clock.check_clock(tmp_path, dict(clock, **{key: value}))
    with pytest.raises(ValueError, match="cue 1"):
        audio_clock.check_clock(tmp_path, dict(clock, lines=[{"out": [400, 545]}]))


def test_old_endpoint_repair_can_preserve_all_other_rows(tmp_path):
    from selection_trial import local_segments
    from action_io import revise_cuts

    draft = {
        "cuts": [
            {"source": "a", "start": 0, "end": 200},
            {"source": "b", "start": 0, "end": 207},
        ]
    }
    with pytest.raises(ValueError, match="stale"):
        revise_cuts(draft, {"revision": 0, "changes": []}, 1)
    saved = revise_cuts(
        draft,
        {
            "revision": 1,
            "changes": [
                {"row": 1, "replace_with": [{"source": "c", "start": 0, "end": 200}]}
            ],
        },
        1,
    )
    assert draft["cuts"][0]["source"] == "a" and saved["cuts"][1] == draft["cuts"][1]
    assert [
        r["frames"]
        for r in local_segments(
            [{"source": "a", "start": 0, "frames": 5}, {"source": "b", "start": 1}],
            241,
            254,
            {"a": {"frames": 6}, "b": {"frames": 9}},
        )
    ] == [5, 8]


def test_independent_inspections_bind_both_original_ids(tmp_path):
    menu = [fn("inspect_source", "inspect", {"id": {"type": "string"}})]
    calls = [
        {
            "id": k,
            "type": "function",
            "function": {"name": "inspect_source", "arguments": json.dumps({"id": k})},
        }
        for k in ["first", "second"]
    ]
    gate = SimpleNamespace(
        root=tmp_path,
        call=lambda *a, **kw: {
            "choices": [
                {"finish_reason": "tool_calls", "message": {"tool_calls": calls}}
            ]
        },
    )
    observed = []
    name, args, msg = native_action(
        gate,
        "read",
        "task",
        menu,
        lambda name, a: observed.append(a["id"]),
        batch_inspections=True,
    )
    assert (
        name == "inspect_sources"
        and observed == ["first", "second"]
        and [v["id"] for v in args["inspections"]] == observed
    )
    assert msg["tool_calls"] == calls


def test_native_draft_invalid_role_binding_is_atomic():
    from selection_trial import validate_bindings

    pool = {"w": {"frames": 2}}
    one = {"role": "buyer", "actor": "a", "source": "w", "frame": 0, "evidence": "开口"}
    validate_bindings([one], pool)
    with pytest.raises(ValueError, match="重复"):
        validate_bindings([one, dict(one, actor="b")], pool)
    with pytest.raises(ValueError, match="超出"):
        validate_bindings([dict(one, frame=2)], pool)


def test_reference_role_identifiers_and_unknown_speakers():
    from selection_trial import reference_roles, validate_bindings

    ref = {
        "cast": [{"id": "buyer"}, {"id": "seller"}, {"id": "crowd"}],
        "turns": [
            {"speaker": "buyer", "listener": "seller"},
            {"speaker": "?", "listener": "seller"},
        ],
    }
    ids, required = reference_roles(ref)
    assert required == {"seller", "buyer"}
    one = {
        "role": "buyer",
        "actor": "short hair",
        "source": "w",
        "frame": 0,
        "evidence": "at counter",
    }
    sources = {"w": {"frames": 2}}
    with pytest.raises(ValueError, match="一个参考角色"):
        validate_bindings([dict(one, role="buyer/seller")], sources, ids, required)
    with pytest.raises(ValueError, match="seller"):
        validate_bindings([one], sources, ids, required)
    validate_bindings(
        [one, dict(one, role="seller", actor="未知", evidence="听不到也看不清")],
        sources,
        ids,
        required,
    )
    assert reference_roles("historic unstructured reference") == ([], set())


def test_review_window_uses_local_evidence_and_records_absolute_coordinates(
    tmp_path, monkeypatch
):
    import importlib.util
    import types

    file = Path(__file__).resolve().parents[2] / "ops/agent/relation_edit/edit.py"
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
    spec = importlib.util.spec_from_file_location("relation_review_test", file)
    module = types.ModuleType(spec.name)
    spec.loader.exec_module(module)
    (tmp_path / "v2.mp4").write_bytes(b"fixture")
    module.save(
        tmp_path / "v2.json", {"cuts": [{"source": "clip", "start": 40, "frames": 100}]}
    )
    monkeypatch.setattr(
        module, "ff", lambda *args: Path(args[-1]).write_bytes(b"proxy")
    )

    def ask(tag, msg, media, limit, validate):
        assert '"clip_local_lines":{"1":[0,2]}' in msg
        data = {
            "lines": [{"n": 1, "who": "hat", "evidence": "mouth opens", "out": [0, 2]}]
        }
        assert validate(data)
        with pytest.raises(ValueError):
            validate({"lines": [{**data["lines"][0], "out": [75, 77]}]})
        return data

    result = module.read_window(tmp_path, 2, {}, [[75, 80]], 75, 77, False, ask, "r")
    line = result["observed"]["lines"][0]
    assert (line["clip_out"], line["out"], result["proxy_fps"]) == (
        [0, 2],
        [75, 77],
        30,
    )
    assert result["source_ranges"] == [
        {
            "start": 75,
            "end": 77,
            "source": "clip",
            "source_start": 115,
            "source_end": 117,
        }
    ]
    assert module.remaining([[75, 80]], [result], 2) == [1]
    assert module.remaining([[75, 80]], [{**result, "out": [75, 80]}], 2) == [1]
    cues2 = [[74, 76], [76, 78]]

    def respond(payload):
        def ask_part(tag, msg, media, limit, validate):
            assert validate(payload)
            return payload

        return ask_part

    row = {"who": "hat", "evidence": "mouth opens", "out": [0, 2], "n": 1}
    first = module.read_window(
        tmp_path,
        2,
        {},
        cues2,
        74,
        78,
        False,
        respond({"lines": [row, dict(row, n=2, out=[74, 78])]}),
        "partial",
    )
    assert first["observed"]["partial"] and [
        x["n"] for x in first["observed"]["lines"]
    ] == [1]
    assert module.remaining(cues2, [first], 2) == [2]
    supplement = module.read_window(
        tmp_path,
        2,
        {},
        cues2,
        74,
        78,
        False,
        respond({"lines": [dict(row, n=2, out=[2, 4])]}),
        "supplement",
        prior=first["observed"],
    )
    assert (
        not supplement["observed"]["partial"]
        and module.remaining(cues2, [supplement], 2) == []
    )

    state = {
        "version": 2,
        "reviews": [result],
        "status": "budget",
        "gap": "cap",
        "cuts": [],
    }
    module.freeze_state(tmp_path, state, [[75, 80]])
    assert module.read(tmp_path / "frozen.json")["pending"] == [1]

    cues = [[0, 15], [15, 40], [41, 60]]
    observed = {
        **result,
        "out": [0, 100],
        "source_ranges": [
            {
                "start": 0,
                "end": 100,
                "source": "clip",
                "source_start": 40,
                "source_end": 140,
            }
        ],
        "observed": {
            "lines": [dict(line, n=i + 1, out=q) for i, q in enumerate(cues)],
            "issues": "old global diagnosis",
        },
    }
    inherited = module.preserved_reviews([observed], 2, "new", [[40, 41]], cues, 100)
    assert module.remaining(cues, inherited, 3) == [2, 3]
    assert inherited[0]["original_media"]["out"] == [0, 100]
    assert inherited[0]["source_ranges"][0]["source_end"] == 55
    assert "issues" not in inherited[0]["observed"]


def test_timeline_distinguishes_source_out_and_inferred_patch_extent():
    from selection_trial import edit_from_endpoints, patch_bounds, local_segments

    pool = {"clip": {"frames": 258}}
    explicit = [
        {"source": "clip", "start": 32, "source_end": 96},
        {"source": "clip", "start": 100, "frames": 36},
    ]
    rows = edit_from_endpoints(explicit, 100, pool)
    assert [r["frames"] for r in rows] == [64, 36]
    with pytest.raises(ValueError):
        edit_from_endpoints([{**explicit[0], "end": 64}], 64, pool)
    patch = {"left": 460, "segments": [{"source": "clip", "start": 96, "frames": 162}]}
    bounds = patch_bounds(patch, 646)
    assert (
        bounds == (460, 622)
        and local_segments(patch["segments"], *bounds, pool) == patch["segments"]
    )
    with pytest.raises(ValueError):
        patch_bounds({"left": 460, "segments": [{"source": "clip", "start": 96}]}, 646)
    with pytest.raises(ValueError):
        patch_bounds({**patch, "left": 600}, 646)
