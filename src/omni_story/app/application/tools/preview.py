"""Bounded source and rendered evidence, with the actual output frame coordinates."""

from pathlib import Path

from PIL import Image, ImageDraw

from omni_story.app.infrastructure.footage import indexed_frames
from omni_story.app.infrastructure.media import FPS, ff, inspect, sha


def source_overview(folder, sources):
    target = folder / "source-overview.jpg"
    if target.exists():
        return target
    panel = Image.new("RGB", (180 * 6, 125 * len(sources)), "white")
    pen = ImageDraw.Draw(panel)
    for row, (name, source) in enumerate(sources.items()):
        indices = [(source["frames"] - 1) * i // 5 for i in range(6)]
        for col, (n, pic) in enumerate(
            zip(indices, indexed_frames(Path(source["path"]), indices))
        ):
            panel.paste(
                Image.fromarray(pic[:, :, ::-1]).resize((180, 100)),
                (180 * col, 125 * row),
            )
            pen.text((180 * col + 3, 125 * row + 101), f"{name}  f{n}", fill="black")
    panel.save(target, quality=85)
    return target


def extract(path, start, end, output):
    ff(
        "-ss",
        f"{start / FPS:.8f}",
        "-i",
        path,
        "-t",
        f"{(end - start) / FPS:.8f}",
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-vf",
        "fps=8,scale=512:288",
        "-c:v",
        "libx264",
        "-threads",
        2,
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        output,
    )


def review_media(movie, lines, cues, folder):
    folder.mkdir(parents=True, exist_ok=True)
    parts = []
    ranges = []
    for num in cues:
        first, last = lines[num - 1]["out"]
        # Include the previous shot and the onset to see which person takes the turn.
        left = max(0, first - 6)
        right = min(last, left + 66)
        part = folder / f"cue-{num}.mp4"
        extract(movie, left, right, part)
        parts.append(part)
        ranges.append({"cue": num, "out": [left, right]})
    listing = folder / "clips.txt"
    listing.write_text("".join(f"file '{p.name}'\n" for p in parts))
    media = folder / "audition.mp4"
    ff(
        "-f",
        "concat",
        "-safe",
        0,
        "-i",
        listing,
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        media,
    )
    return media, {
        "movie_sha": sha(movie),
        "windows": ranges,
        "preview_sha": sha(media),
        "contains_audio": any(s["codec_type"] == "audio" for s in inspect(media)),
    }


def cue_board(movie, lines, path):
    """One actual composed frame per numbered utterance; this proves picture sampling only."""
    import math

    from omni_story.app.infrastructure.footage import board

    indices = [(line["out"][0] + line["out"][1] - 1) // 2 for line in lines]
    columns = min(10, max(1, math.ceil(math.sqrt(len(indices)))))
    pictures = indexed_frames(movie, indices)
    board(
        [
            (picture, f"L{i} OUT {frame}")
            for i, (picture, frame) in enumerate(zip(pictures, indices), 1)
        ],
        path,
        columns,
    )
    return indices
