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


def test_changed_source_offset_replaces_film_and_map_on_resume(tmp_path):
    import json
    import shutil
    from ops.agent.render_frozen_dialogue import render
    from omni_story.agent.source_frames import ff, stream_hash
    from omni_story.library.media import sha256_file
    from omni_story.library.state import write_json

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("requires FFmpeg")
    source, audio = tmp_path / "colors.mp4", tmp_path / "tone.m4a"
    ff("-f", "lavfi", "-i", "color=red:s=160x90:r=30:d=1",
       "-f", "lavfi", "-i", "color=blue:s=160x90:r=30:d=1",
       "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0", "-c:v", "libx264", "-bf", 0, source)
    ff("-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "aac", audio)
    pool = {"X": dict(start=0, frames=60, source=str(source), source_sha=sha256_file(source))}
    cues = [dict(id=1, role="x", text="x", speech=[0, 48000], voiced=list(range(30)))]
    case = dict(frames=30, audio=str(audio), cues=cues, pool=pool)

    def output(directory, offset):
        cuts = [dict(shot="X", offset=offset, frames=30)]
        write_json(directory / "edit.json", dict(cuts=cuts, mapping=align(cues, cuts, pool, 30)))
        render(case, directory, tmp_path / "cache")
        mapping = json.loads((directory / "frames.json").read_text())
        return stream_hash(directory / "film.mp4", "v"), mapping[0]["recording"][0]["source_pts"]

    red = output(tmp_path / "same", 0)
    blue = output(tmp_path / "same", 30)
    assert red[0] != blue[0] and red[1] != blue[1]
    assert blue == output(tmp_path / "fresh", 30)
