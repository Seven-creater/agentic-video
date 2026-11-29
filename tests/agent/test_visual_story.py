from pathlib import Path

import pytest

from omni_story.agent import visual_story as story


def clip(key, kind, roles, offset=0, frames=30, once=False):
    return {
        "shot": key,
        "kind": kind,
        "roles": roles,
        "shared": "图纸",
        "visible": "两位工匠围看桌上图纸",
        "purpose": "指出画错的位置",
        "offset": offset,
        "frames": frames,
        "once": once,
    }


def test_visible_relation_and_once_only_action_are_physical_source_constraints():
    evidence = {s: {"frames": 90} for s in ("a", "b", "other-id")}
    sources = {s: {"start": 8, "source_sha": "original-film"} for s in evidence}
    board = {
        "cast": {"师傅": "戴眼镜", "学徒": "紫衣"},
        "cuts": [
            clip("a", "relation", ["师傅", "学徒"]),
            clip("b", "action", ["学徒"], offset=40, once=True),
        ],
        "ending": "停下手，交换目光",
        "omit": ["新场地没有画面"],
    }
    assert story.checked_board(board, evidence, sources) == board
    with pytest.raises(ValueError, match="一次性"):
        story.checked_board(
            {
                **board,
                "cuts": [
                    *board["cuts"],
                    clip("other-id", "reaction", ["学徒"], offset=40),
                ],
            },
            evidence,
            sources,
        )
    with pytest.raises(ValueError, match="同框"):
        story.checked_board(
            {**board, "cuts": [clip("a", "speaker", ["师傅"])]}, evidence, sources
        )
    with pytest.raises(ValueError, match="实际看过"):
        story.checked_board(
            {**board, "cuts": [clip("a", "relation", ["师傅", "学徒"], offset=80)]},
            evidence,
            sources,
        )


def test_script_may_omit_cuts_and_end_after_one_exchange():
    board = {"cast": {"问": "甲", "答": "乙"}, "cuts": [{}] * 5}
    v = {
        "voices": {"问": "Kai", "答": "Moon"},
        "cues": [
            {"first": 2, "last": 3, "role": "问", "text": "谁画的？"},
            {"first": 4, "last": 4, "role": "答", "text": "我。"},
        ],
    }
    assert story.checked_script(v, board) == v
    with pytest.raises(ValueError, match="重叠"):
        story.checked_script(
            {**v, "cues": [v["cues"][0], {**v["cues"][1], "first": 3}]}, board
        )


def test_failed_silent_review_reopens_unseen_sources_before_writing(
    monkeypatch, tmp_path
):
    from types import SimpleNamespace

    footage = SimpleNamespace(
        scenes={"a": {"record": "作坊"}, "b": {"record": "廊下"}},
        neighbors=lambda _: [{"scene": "b"}],
    )
    t = SimpleNamespace(footage=footage)
    scout = {
        "shortlist": ["a"],
        "nominees": [{"id": "a"}],
        "brief": {"needs_joint": True},
    }
    src = {"a:1": {"action": "见面"}, "b:1": {"action": "对望"}}
    monkeypatch.setattr(
        story,
        "source_rows",
        lambda f, ids: {k: v for k, v in src.items() if k[0] in ids},
    )
    monkeypatch.setattr(story, "choose_ids", lambda *a: ["b"])

    def inspect(s, tools, model, brief, sites, sources, seen, feedback):
        if feedback:
            assert feedback["missing"] == "看不到反应" and "a:1" in seen
        return {sites[0] + ":1": {"observed": True}}

    monkeypatch.setattr(story, "inspect_options", inspect)
    monkeypatch.setattr(
        story,
        "draft_board",
        lambda model, brief, ev, src, notes: {
            "cast": {},
            "cuts": [{"shot": k} for k in ev],
        },
    )
    monkeypatch.setattr(
        story, "filmstrip", lambda root, cuts, sources: Path(str(len(cuts)))
    )
    monkeypatch.setattr(
        story,
        "review_picture",
        lambda s, t, m, path, brief, cast: {
            "relationship": True,
            "interaction": True,
            "turn": str(path) == "2",
            "evidence": "两方在场",
            "missing": "看不到反应",
        },
    )
    result = story.adapt_pictures(SimpleNamespace(root=tmp_path), t, None, scout)
    assert result["selected"] == 2
    assert result["trials"][1]["new_sources"] == ["b:1"]


def test_two_catalog_ids_can_render_the_same_frames_then_dub_at_native_duration(
    tmp_path, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    src_path = tmp_path / "source.mp4"
    story.media.ff("-f", "lavfi", "-i", "color=s=96x54:r=30:d=1", src_path)
    source = {
        "source": src_path,
        "source_sha": story.sha256_file(src_path),
        "start": 0,
        "seconds": 1,
    }
    sources = {"a": source, "alias": source}
    cuts = [clip(k, "speaker", ["演员"]) for k in sources]
    with ThreadPoolExecutor(max_workers=2) as pool:
        paths = list(pool.map(lambda c: story.filmstrip(tmp_path, [c], sources), cuts))
    assert paths[0] == paths[1]
    picture = paths[0]
    seconds = cuts[0]["frames"] / 30
    wav = tmp_path / "speech.wav"
    story.media.ff("-f", "lavfi", "-i", "sine=frequency=220:d=0.4", "-ar", 48000, wav)
    cue = {"first": 1, "last": 1, "role": "演员", "text": "看这里"}
    script = {
        "voices": {"演员": "Kai"},
        "by_cut": {"1": {"role": cue["role"], "text": cue["text"]}},
    }
    fake = SimpleNamespace(ask=lambda *a: a[-1](script))
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test")
    monkeypatch.setattr(
        story.media,
        "dub_lines",
        lambda *a: [
            {
                "seconds": 0.4,
                "path": str(wav),
                "sha256": story.sha256_file(wav),
            }
        ],
    )
    selected = {
        "board": {
            "cast": {"演员": "蓝衣"},
            "cuts": cuts[:1],
            "ending": "回头",
            "omit": [],
        },
        "review": {
            "sha256": story.sha256_file(picture),
            "relationship": True,
            "interaction": True,
            "turn": False,
        },
        "picture": picture,
    }
    result = story.dub_picture(
        SimpleNamespace(root=tmp_path),
        fake,
        {"brief": {}},
        selected,
        None,
    )
    assert result["unresolved"] == ["turn"]
    assert result["seconds"] == seconds
    assert (
        abs(
            story.media.duration(Path(result["path"]).with_name("dialogue.wav"))
            - seconds
        )
        < 1 / 48000
    )
    assert result["script"]["cues"][0]["speech_samples"] == 19200


def test_unseen_and_completed_action_frames_are_omitted_with_an_audit_trail():
    sources = {key: {"start": 10, "source_sha": "movie"} for key in ("a", "alias")}
    evidence = {key: {"frames": 90} for key in sources}
    cuts = [
        clip("a", "relation", ["甲", "乙"], frames=40),
        clip("a", "action", ["甲"], offset=40, frames=140, once=True),
        clip("alias", "reaction", ["甲"], offset=60, frames=30),
        clip("a", "action", ["乙"], offset=100, frames=60),
    ]
    used, changes = story.fit_observed_cuts(cuts, evidence, sources)
    assert [(c["offset"], c["frames"]) for c in used] == [(0, 40), (40, 50)]
    assert [(m["proposed_cut"], m["result"]) for m in changes] == [
        (2, "trimmed"),
        (3, "omitted"),
        (4, "omitted"),
    ]


def test_reopening_accepts_a_real_unseen_shot_and_retains_the_model_choice():
    from types import SimpleNamespace

    available = {
        "wide": {"unseen": [["wide:2", "抬头"]]},
        "near": {"unseen": [["near:5", "侧脸"]]},
    }
    pins = []
    model = SimpleNamespace(ask=lambda *args: args[-1]({"ids": ["near:5", "wide"]}))
    assert story.choose_ids(model, "reopen", "", {}, available, 2, pins) == [
        "near",
        "wide",
    ]
    assert pins == ["near:5"]
    unknown = SimpleNamespace(ask=lambda *args: args[-1]({"ids": ["near:7"]}))
    with pytest.raises(ValueError):
        story.choose_ids(unknown, "reopen", "", {}, available, 2, pins)


def test_stalled_scene_gets_a_different_site_and_ties_use_blind_evidence(
    monkeypatch, tmp_path
):
    from types import SimpleNamespace

    s = SimpleNamespace(root=tmp_path, get=lambda _: "通过动作看懂变化")
    t = SimpleNamespace(
        footage=SimpleNamespace(
            scenes={"a": {"record": "店内"}, "b": {"record": "柜台"}},
            neighbors=lambda _: [{"scene": "b"}],
        )
    )
    src = {k: {"action": "回应"} for k in ["a:1", "a:2", "a:3", "b:1"]}
    monkeypatch.setattr(
        story,
        "source_rows",
        lambda f, sites: {k: v for k, v in src.items() if k[0] in sites},
    )
    requests = []

    def choose(model, stage, task, payload, available, limit, *rest):
        if stage == "compare-unresolved-cuts":
            assert len(payload["blind_accounts"]) == 4
            return ["3"]
        requests.append(set(available))
        return ["a" if len(requests) == 1 else "b"]

    monkeypatch.setattr(story, "choose_ids", choose)

    def inspect(s, t, m, scout, sites, sources, seen, feedback):
        return {next(k for k in sources if k[0] in sites and k not in seen): {}}

    monkeypatch.setattr(story, "inspect_options", inspect)
    monkeypatch.setattr(
        story,
        "draft_board",
        lambda m, brief, ev, src, notes: {"cast": {}, "cuts": [{"shot": list(ev)[-1]}]},
    )
    monkeypatch.setattr(
        story, "filmstrip", lambda root, cuts, sources: Path(cuts[0]["shot"])
    )
    monkeypatch.setattr(
        story,
        "review_picture",
        lambda *args: {
            "relationship": True,
            "interaction": True,
            "turn": False,
            "missing": "分歧",
            "evidence": "双方在场",
            "blind": [{"observation": "两人对望"}],
        },
    )
    scout = {
        "shortlist": ["a"],
        "nominees": [{"id": "a"}, {"id": "b"}],
        "brief": {"needs_joint": True},
    }
    monkeypatch.setattr(
        story,
        "supported_story",
        lambda *a: {"beats": ["对望"], "omit": [], "ending": "停住"},
    )
    scout["brief"].update(roles=["甲", "乙"], main="对望")
    selected = story.adapt_pictures(s, t, None, scout)
    assert requests == [{"a", "b"}, {"b"}]
    assert selected["selected"] == 3
    assert selected["unresolved"] == ["turn"]


def test_compact_source_decision_accepts_combined_description_and_keeps_real_id():
    from types import SimpleNamespace

    observed = {
        "studio:2": {
            "frames": 60,
            "receipt": "abcdef0123456789",
            "action": "两人翻图纸",
            "observation": "同框翻图纸",
        }
    }
    sources = {"studio:2": {"source_sha": "a", "start": 0}}
    row = ["1/studio:2", 0, 60, "relation", ["甲", "乙"], "图纸", "两人翻图纸", "false"]
    raw = {
        "cast": {"甲": "红衣", "乙": "短发"},
        "cuts": [row],
        "ending": "合上图纸",
        "omit": [],
    }
    model = SimpleNamespace(ask=lambda *args, **kw: args[-1](raw))
    board = story.draft_board(model, {"needs_joint": True}, observed, sources, None)
    assert board["cuts"][0]["shot"] == "studio:2"
    assert board["cuts"][0]["visible"] == board["cuts"][0]["purpose"] == "两人翻图纸"
    assert board["cuts"][0]["once"] is False
    assert row[0] == "1/studio:2"


def test_dialogue_slots_can_span_cuts_and_leave_silence():
    board = {"cast": {"甲": "绿", "乙": "红"}, "cuts": [{}] * 5}
    spoken = {
        "voices": {"甲": "Moon", "乙": "Kai"},
        "by_cut": {
            "4": {"role": "乙", "text": "我看看"},
            "1": {"role": "甲", "text": "在哪里", "through": 2},
        },
    }
    assert [
        (c["first"], c["last"]) for c in story.script_slots(spoken, board)["cues"]
    ] == [(1, 2), (4, 4)]
    spoken["by_cut"]["1"]["through"] = 4
    with pytest.raises(ValueError, match="重叠"):
        story.script_slots(spoken, board)
