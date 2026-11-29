import pytest

from omni_story.agent.frozen_timeline import align


def test_line_crosses_two_sources_and_contains_internal_silence():
    pool = {k: {"source_sha": k, "frames": 20, "start": start}
            for k, start in [("A", 1), ("B", 3)]}
    cuts = [{"shot": "A", "frames": 3, "offset": 5}, {"shot": "B", "frames": 4, "offset": 2}]
    cue = {"role": "customer", "id": 1, "text": "hello", "speech": [1700, 8001],
           "voiced": [1, 3, 4, 5]}
    line, = align([cue], cuts, pool, 7)
    assert [x["source_30fps"] for x in line["recording"]] == [[36, 38], [92, 95]]
    assert [x["output"] for x in line["voiced"]] == [[1, 2], [3, 6]]
    assert [x["source_30fps"] for x in line["voiced"]] == [[36, 37], [92, 95]]
    with pytest.raises(ValueError, match="different lengths"):
        align([cue], cuts, pool, 8)
    with pytest.raises(ValueError, match="outside source"):
        align([cue], [dict(cuts[0], offset=19)], pool, 3)
