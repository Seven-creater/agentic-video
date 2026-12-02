from omni_story.agent.turn_review import attribute, blocks, combine


def test_turn_falsely_split_at_follow_up():
    cues = [dict(id=12, role="friend", text="怎么回事？你听懂了吗？")]
    actors = {"friend": "S"}
    receipt = attribute(
        cues,
        [dict(heard="怎么回事", who="S"), dict(heard="你听懂了吗", who="T")],
        actors,
    )
    assert [row["status"] for row in receipt] == ["pass", "wrong"]
    good = attribute(cues, [dict(heard="怎么回事你听懂了吗", who="S")], actors)
    assert [row["status"] for row in combine([good, receipt])] == ["pass", "wrong"]


def test_unheard_is_unknown_and_not_correct():
    cue = dict(id=3, role="guest", text="请给我三分钟。")
    for turns in (
        [],
        [dict(heard="三天", who="S")],
        [dict(heard="请给我三分钟", who="?")],
    ):
        assert attribute([cue], turns, {"guest": "S"})[0]["status"] == "unclear"


def test_coverage_keeps_neighbors_across_block_boundary():
    assert blocks(list(range(7))) == [[0, 1, 2, 3], [3, 4, 5, 6]]
    assert blocks([8]) == [[8]]


def test_repeated_phrase_keeps_both_positions():
    scores = attribute(
        [dict(id=2, role="r", text="等等！等等！")],
        [dict(heard="等等", who="A"), dict(heard="等等", who="B")],
        {"r": "A"},
    )
    assert [s["status"] for s in combine([scores])] == ["pass", "wrong"]


def test_a_better_score_elsewhere_cannot_accept_a_failed_patch():
    import pytest

    pytest.importorskip("numpy")
    from omni_story.agent.dialogue_turn_loop import improved

    def review(first, second):
        return {
            "clauses": [{"line": 7, "status": first}, {"line": 8, "status": second}]
        }

    assert not improved(
        review("wrong", "wrong"), review("wrong", "pass"), [{"line": 7}]
    )
    assert improved(review("wrong", "pass"), review("pass", "pass"), [{"line": 7}])


def test_two_partial_replacements_keep_source_offsets_in_between():
    import pytest

    pytest.importorskip("numpy")
    from omni_story.agent.turn_media import assembled

    base = [dict(shot="x", offset=15, frames=12)]
    edits = [
        dict(out=[2, 4], cut=dict(shot="y", offset=2, frames=2)),
        dict(out=[8, 9], cut=dict(shot="z", offset=5, frames=1)),
    ]
    got = assembled(base, edits, 12)
    assert [(c["shot"], c["offset"], c["frames"]) for c in got] == [
        ("x", 15, 2),
        ("y", 2, 2),
        ("x", 19, 4),
        ("z", 5, 1),
        ("x", 24, 3),
    ]
    with pytest.raises(ValueError):
        assembled(base, [edits[0], edits[0]], 12)
