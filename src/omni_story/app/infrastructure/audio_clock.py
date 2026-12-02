"""Bind a cue sheet to the actual audio stream. A remix may reuse verified reference timing."""

import argparse
import subprocess
from pathlib import Path

import numpy as np
from scipy.signal import correlate

from omni_story.app.infrastructure.media import audio_hash, inspect, read, save, sha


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


def pcm(path):
    raw = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            "8000",
            "-f",
            "f32le",
            "-",
        ]
    )
    return np.frombuffer(raw, dtype="<f4")


def transfer(source, asr, dub, out):
    spec = read(asr)
    if spec["source_sha256"] != sha(source):
        raise ValueError("ASR 参考文件指纹不符")
    a, b = pcm(source), pcm(dub)
    if abs(len(a) - len(b)) > 8000 / 30 + 1024:
        raise ValueError("duration_mismatch")
    checks = []
    for i in range(0, min(len(a), len(b)) - 8000 + 1, 8000):
        x = a[i : i + 8000]
        y = b[i : i + 8000]
        if min(np.linalg.norm(x), np.linalg.norm(y)) < 0.02:
            continue
        x = x - x.mean()
        y = y - y.mean()
        corr = correlate(y, x, method="fft", mode="full")
        mid = len(x) - 1
        span = 2000
        offset = int(np.argmax(corr[mid - span : mid + span + 1])) - span
        score = float(
            corr[mid + offset] / max(float(np.linalg.norm(x) * np.linalg.norm(y)), 1e-9)
        )
        checks.append(
            {
                "source_second": i // 8000,
                "lag_samples_8khz": offset,
                "correlation": round(score, 4),
            }
        )
    if not checks or any(
        abs(c["lag_samples_8khz"]) > 8000 / 60 or c["correlation"] < 0.4 for c in checks
    ):
        raise ValueError("remix_not_time_aligned " + str(checks))
    track = next(s for s in inspect(dub) if s["codec_type"] == "audio")
    total = round(float(track["duration"]) * 30)
    result = {
        "audio_sha256": audio_hash(dub),
        "total_frames": total,
        "fps": 30,
        "source_sha256": sha(source),
        "asr_sha256": sha(asr),
        "origin": "参考ASR段，经对应固定音轨逐秒波形对齐。仅辅助定位，可能漏词和误听。",
        "alignment_checks": checks,
        "no_transcribed_speech": not spec["segments"],
        "lines": [
            {
                "out": [round(v["source_start_s"] * 30), round(v["source_end_s"] * 30)],
                "asr_text": v["text"],
            }
            for v in spec["segments"]
        ],
    }
    check_clock(dub, result)
    save(out, result)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for k in ["reference", "asr", "dub", "out"]:
        p.add_argument(k, type=Path)
    a = p.parse_args()
    transfer(a.reference, a.asr, a.dub, a.out)
