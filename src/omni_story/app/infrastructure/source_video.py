"""Read a continuous clip from the local library or the configured media host."""

import os
import shlex
import subprocess

from omni_story.app.infrastructure.media import ff, inspect


def extract(folder, source, a, b, basename, preview):
    """One continuous extract with original playback speed. Viewing proxies omit the source soundtrack."""
    path = folder / (basename + ".mp4")
    if path.exists():
        return path
    tmp = folder / (basename + ".part.mp4")
    argv = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-ss",
        f"{a:.3f}",
        "-i",
        source,
        "-t",
        f"{b - a:.3f}",
        "-map",
        "0:v:0",
    ]
    if preview:
        argv += ["-an", "-vf", "fps=8,scale=640:-2"]
    else:
        argv += ["-map", "0:a:0?", "-c:a", "aac", "-b:a", "160k"]
    argv += [
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "19",
        "-threads",
        "2",
        "-f",
        "mp4",
        "-movflags",
        "frag_keyframe+empty_moov",
        "pipe:1",
    ]
    with tmp.open("wb") as output:
        command = (
            [os.environ["MONTAGE_SSH"], shlex.join(argv)]
            if os.environ.get("MONTAGE_SSH")
            else argv
        )
        subprocess.run(command, stdout=output, check=True, timeout=180)
    # Remux so native players report duration and support seeking.
    fixed = folder / (basename + ".ready.mp4")
    ff("-i", tmp, "-map", "0", "-c", "copy", "-movflags", "+faststart", fixed)
    v = next(s for s in inspect(fixed) if s["codec_type"] == "video")
    if abs(float(v["duration"]) - (b - a)) > 0.18:
        raise ValueError(f"连续摘录时长不符 {v['duration']} vs {b - a}")
    fixed.replace(path)
    tmp.unlink()
    return path
