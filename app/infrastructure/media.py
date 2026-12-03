"""Frame-addressed video rendering and original soundtrack verification."""
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path

import cv2

FPS = 30




def read(path):
    return json.loads(path.read_text())


def save(path, value):
    from app.infrastructure.storage import write_json

    write_json(path, value)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ff(*arguments, timeout=None):
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, arguments)],
        check=True,
        timeout=timeout,
        stderr=subprocess.PIPE if timeout else None,
    )


def inspect(path, *, timeout=None):
    return json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
            timeout=timeout,
        )
    )["streams"]


def audio_hash(path, *, timeout=None):
    return (
        subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(path),
                "-map",
                "0:a:0",
                "-c",
                "copy",
                "-f",
                "hash",
                "-hash",
                "sha256",
                "-",
            ],
            timeout=timeout,
        )
        .decode()
        .strip()
    )


from app.domain.timeline import checked


def expand(rows):
    return [
        (r["source"], i)
        for r in rows
        for i in range(r["start"], r["start"] + r["frames"])
    ]


def subrows(rows, left, right):
    out = []
    pos = 0
    for row in rows:
        a, b = max(left, pos), min(right, pos + row["frames"])
        if a < b:
            out.append(
                {
                    "source": row["source"],
                    "start": row["start"] + a - pos,
                    "frames": b - a,
                }
            )
        pos += row["frames"]
    return out


def render(root, rows, out, *, total):
    inputs = root / "input"
    sources = read(inputs / "sources.json")
    checked(rows, total, sources)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        movie = Path(tmp) / "film.mp4"
        proc = subprocess.Popen(
            [
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "bgr24",
                "-s",
                "1280x720",
                "-r",
                "30",
                "-i",
                "-",
                "-i",
                str(inputs / "line.m4a"),
                "-map",
                "0:v",
                "-map",
                "1:a",
                "-c:v",
                "libx264",
                "-threads",
                "2",
                "-preset",
                "veryfast",
                "-crf",
                "17",
                "-c:a",
                "copy",
                "-pix_fmt",
                "yuv420p",
                "-movie_timescale",
                "24000",
                "-movflags",
                "+faststart",
                str(movie),
            ],
            stdin=subprocess.PIPE,
        )
        try:
            for r in rows:
                cap = cv2.VideoCapture(sources[r["source"]]["path"])
                cap.set(cv2.CAP_PROP_POS_FRAMES, r["start"])
                for _ in range(r["frames"]):
                    ok, frame = cap.read()
                    if not ok:
                        raise IOError("源视频读帧失败")
                    proc.stdin.write(frame.tobytes())
                cap.release()
        finally:
            proc.stdin.close()
            code = proc.wait()
        assert (
            code == 0
            and int(inspect(movie)[0]["nb_frames"]) == total
            and audio_hash(movie) == audio_hash(inputs / "line.m4a")
        )
        movie.replace(out)
