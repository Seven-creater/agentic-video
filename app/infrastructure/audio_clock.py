"""Bind a cue sheet to the actual audio stream. A remix may reuse verified reference timing."""



from app.infrastructure.media import audio_hash, inspect


def check_clock(audio, clock):
    track = next(s for s in inspect(audio) if s["codec_type"] == "audio")
    total = round(float(track["duration"]) * 30)
    if (
        clock.get("fps") != 30
        or clock.get("audio_sha256") != audio_hash(audio)
        or clock.get("total_frames") != total
    ):
        raise ValueError(
            "clock_audio_mismatch: 配音流指纹、时基或总帧数不符，不能用于逐句复看"
        )
    intervals = []
    previous = 0
    for i, line in enumerate(clock.get("lines", []), 1):
        bounds = line.get("out")
        if (
            not isinstance(bounds, list)
            or len(bounds) != 2
            or any(type(v) is not int for v in bounds)
        ):
            raise ValueError(f"cue {i}: 需要整数帧区间")
        a, b = bounds
        if not 0 <= a < b <= total or a < previous:
            raise ValueError(f"cue {i}: 重叠或超出原声")
        previous = b
        intervals.append([a, b])
    if not intervals and not clock.get("no_transcribed_speech"):
        raise ValueError("clock_without_cues")
    return total, intervals
