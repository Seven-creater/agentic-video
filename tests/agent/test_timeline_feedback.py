from omni_story.agent.timeline_feedback import review_evidence, stopping_feedback


def test_overlap_projects_subwindows_and_ignores_adjacent_frames():
    origins = {
        "whole": [(0, 20, "a", 70), (20, 10, "b", 10)],
        "sub": [(0, 8, "a", 84)],
        "next": [(0, 3, "b", 13)],
    }
    cuts = [
        {"source": "whole", "start": 12, "frames": 11},
        {"source": "sub", "start": 1, "frames": 7},
        {"source": "next", "start": 0, "frames": 3},
    ]
    evidence = review_evidence(cuts, origins, 30)
    assert evidence["same_source_frames"] == [
        {"shots": [1, 2], "first": [3, 8], "second": [11, 16]}
    ]


def test_stop_summary_does_not_judge_footage_and_recognizes_unchanged_cuts():
    cuts = [{"source": "a", "start": 2, "frames": 10}]
    observations = [cuts, list(cuts)]
    history = [{"tool": "search", "added": ["b"]}]
    progress = stopping_feedback(list(cuts), observations, history, 2, 0)
    assert progress["observations_of_current_cut"] == 2
    assert progress["last_new_candidates"] == 1
    assert progress["last_changed_picture_plan"] is False
    assert progress["remaining_actions_including_this"] == 2
    assert "same_source_frames" not in progress
    assert "action" not in progress
