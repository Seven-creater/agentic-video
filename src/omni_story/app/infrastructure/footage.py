"""Prepare the frozen audio clock and frame-addressed source sheets."""

import math
import shutil

import cv2
from PIL import Image, ImageDraw

from omni_story.app.infrastructure.media import (
    FPS,
    audio_hash,
    inspect,
    read,
    save,
    sha,
)


def board(frames, path, columns):
    width, height = 228, 128
    canvas = Image.new(
        "RGB",
        (columns * width, math.ceil(len(frames) / columns) * (height + 20)),
        "white",
    )
    pen = ImageDraw.Draw(canvas)
    for index, (frame, label) in enumerate(frames):
        x, y = index % columns * width, index // columns * (height + 20)
        small = cv2.cvtColor(
            cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA),
            cv2.COLOR_BGR2RGB,
        )
        canvas.paste(Image.fromarray(small), (x, y))
        pen.text((x + 4, y + height + 1), label, fill="black")
    canvas.save(path, quality=87)


def indexed_frames(path, indices):
    cap = cv2.VideoCapture(str(path))
    try:
        for frame in indices:
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame)
            ok, picture = cap.read()
            if not ok:
                raise ValueError(f"Cannot decode {path} frame {frame}")
            yield picture
    finally:
        cap.release()


def prepare(root, pool, script, voice, videos):
    folder = root / "input"
    folder.mkdir(parents=True, exist_ok=True)
    sources = {}
    for video in videos:
        path = (pool / video).resolve()
        stream = next(s for s in inspect(path) if s["codec_type"] == "video")
        if stream["avg_frame_rate"] != f"{FPS}/1":
            raise ValueError("Normalize source footage to project FPS first")
        name, count = path.stem, int(stream["nb_frames"])
        sources[name] = {"path": str(path), "frames": count, "sha256": sha(path)}
    lines = read(script)
    audio = next(s for s in inspect(voice) if s["codec_type"] == "audio")
    total = round(float(audio["duration"]) * FPS)
    for prev, line in enumerate(lines):
        first, last = line["out"]
        if not (0 <= first < last <= total) or (
            prev and lines[prev - 1]["out"][1] > first
        ):
            raise ValueError("Invalid dialogue interval")
    clock = {
        "total_frames": total,
        "fps": FPS,
        "audio_sha256": audio_hash(voice),
        "lines": lines,
    }
    if (folder / "clock.json").is_file():
        if (
            read(folder / "clock.json") != clock
            or read(folder / "sources.json") != sources
            or audio_hash(folder / "line.m4a") != clock["audio_sha256"]
        ):
            raise ValueError(
                "Existing experiment has different inputs. Choose a fresh run directory."
            )
        if any(not (folder / (name + ".jpg")).is_file() for name in sources):
            raise ValueError("Existing experiment is missing a shared source sheet")
        return
    for name, source in sources.items():
        indices = range(0, source["frames"], FPS)
        board(
            [
                (img, f"{name} {i}")
                for i, img in zip(indices, indexed_frames(source["path"], indices))
            ],
            folder / (name + ".jpg"),
            5,
        )
    shutil.copyfile(voice, folder / "line.m4a")
    save(folder / "sources.json", sources)
    save(folder / "clock.json", clock)
