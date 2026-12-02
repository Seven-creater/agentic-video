"""Verify three distinct mouth poses in order on the actual rendered frames."""

from collections import defaultdict
import re
import subprocess

import cv2
import numpy as np


def patches(path, wanted):
    if not wanted:
        return {}
    # A single decoder per file. Keep only the small requested patches.
    frame_bytes = 640 * 360 * 3
    command = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-an",
        "-vf",
        "scale=640:360",
        "-frames:v",
        str(max(wanted) + 1),
        "-threads",
        "1",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    found = {}
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        for i in range(max(wanted) + 1):
            data = process.stdout.read(frame_bytes)
            if len(data) != frame_bytes:
                raise ValueError(f"missing evidence frame {i} in {path}")
            if i not in wanted:
                continue
            frame = np.frombuffer(data, np.uint8).reshape(360, 640, 3)
            for key, x, y, w in wanted[i]:
                patch = frame[max(0, y - w) : y + w + 1, max(0, x - w) : x + w + 1]
                found[key] = cv2.resize(
                    patch, (48, 48), interpolation=cv2.INTER_AREA
                ).astype(np.float32)
        if process.wait():
            raise ValueError("mouth witness decoder failed")
    return found


def compare(film, cuts, missing, pool, slots):
    output, sources, groups = (
        defaultdict(list),
        defaultdict(lambda: defaultdict(list)),
        [],
    )
    pos = 0
    for cut in cuts:
        src, first, length = cut["source"], cut["start"], cut["frames"]
        for row in missing:
            a, b = row["out"]
            if pos >= b or pos + length <= a:
                continue
            for key, s in slots.items():
                if s["source"] != src or s["actor"] != row["role"]:
                    continue
                marks = [
                    (n, pos + n - first)
                    for n in s["witness"]
                    if first <= n < first + length and a <= pos + n - first < b
                ]
                if len(marks) < 3:
                    continue
                groups.append((row["line"], src, key, marks))
                for n, t in marks:
                    j = n - s["start"]
                    x, y = s["center"][j]
                    rect = (
                        round(x * 640),
                        round(y * 360),
                        max(14, round(s["widths"][j] * 640 * 0.88)),
                    )
                    sources[src][n].append(((key, n), *rect))
                    output[t].append(((key, t), *rect))
        pos += length
    actual = patches(film, output)
    original = {s: patches(pool[s]["path"], marks) for s, marks in sources.items()}
    results = defaultdict(list)
    for line, src, key, marks in groups:
        for i in range(len(marks) - 2):
            trio = marks[i : i + 3]
            source = [original[src][key, n] for n, _ in trio]
            distance = min(np.abs(a - b).mean() for a, b in zip(source, source[1:]))
            error = max(
                np.abs(actual[key, t] - a).mean() for a, (_, t) in zip(source, trio)
            )
            if distance >= 4 and error < min(8, 0.55 * distance):
                results[line].append(
                    {
                        "slot": key,
                        "source_frames": [n for n, _ in trio],
                        "output_frames": [t for _, t in trio],
                    }
                )
    return results


def stop_observations(scores, focus, reason, total):
    """Keep a model's explanation separate from measured render evidence."""
    primary = {r["line"]: r["clear"] for r in focus}
    timestamps = re.findall(
        r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:秒|sec(?:onds?)?\b|s(?![A-Za-z]))",
        reason or "",
        re.I,
    )
    return {
        "duration_frames": total,
        "fps": 30,
        "time_mentions_beyond_film_s": [
            float(x) for x in timestamps if float(x) > total / 30
        ],
        "lines": [
            {
                "line": s["line"],
                "total_frames": s["frames"],
                "target_motion_frames": s["expected_frames"],
                "clear_primary_frames": primary.get(s["line"]),
            }
            for s in scores
        ],
    }
