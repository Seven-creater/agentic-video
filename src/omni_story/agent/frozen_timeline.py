"""Map an existing dialogue clock onto an executed, constant-speed 30 fps cut."""
from itertools import groupby


def spans(frames):
    for _, group in groupby(enumerate(sorted(set(frames))), lambda item: item[1] - item[0]):
        values = [frame for _, frame in group]
        yield values[0], values[-1] + 1


def align(cues, cuts, sources, total_frames):
    """Return sample placement and voiced runs, including split utterances and trims."""
    timeline = []
    start = 0
    for cut in cuts:
        source = sources[cut["shot"]]
        length = cut["frames"]
        if length <= 0 or cut["offset"] < 0 or cut["offset"] + length > source["frames"]:
            raise ValueError(f"Cut outside source: {cut}")
        timeline.append((start, start + length, cut, source))
        start += length
    if start != total_frames:
        raise ValueError("The cut and sound clocks have different lengths")
    result = []
    for cue in cues:
        def project(ranges):
            out = []
            for a, b in ranges:
                if not 0 <= a < b <= total_frames:
                    raise ValueError(f"Invalid dialogue range {a}, {b}")
                for left, right, cut, src in timeline:
                    lo, hi = max(left, a), min(right, b)
                    if lo >= hi:
                        continue
                    local = cut["offset"] + lo - left
                    origin = round(src["start"] * 30)
                    out.append(dict(output=[lo, hi], shot=cut["shot"], shot_in=local,
                                    source_sha=src["source_sha"],
                                    source_30fps=[origin + local, origin + local + hi - lo],
                                    geometry=cut.get("crop", cut.get("framing"))))
            return out
        a, b = cue["speech"]
        if not 0 <= a < b <= total_frames * 1600:
            raise ValueError("Speech samples outside the 48 kHz audio track")
        voiced = project(spans(cue["voiced"]))
        if sum(s["output"][1] - s["output"][0] for s in voiced) != len(cue["voiced"]):
            raise ValueError("Incomplete or overlapping voiced-frame map")
        result.append(dict(id=cue["id"], role=cue["role"], text=cue["text"], samples=[a,b],
                           recording=project([(a // 1600, (b + 1599) // 1600)]), voiced=voiced))
    return result
