"""Read presentation timestamps from source media and identify repeated source frames."""

from fractions import Fraction
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from .session import digest
from .recorded_edit import read
from omni_story.library.state import write_json


def ff(*args):
    return subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-threads",
            "1",
            *map(str, args),
        ]
    )


def stream_hash(path, kind):
    return (
        ff(
            "-i",
            path,
            "-map",
            "0:" + kind + ":0",
            "-c",
            "copy",
            "-f",
            "hash",
            "-hash",
            "sha256",
            "-",
        )
        .decode()
        .strip()
    )


def framecount(path):
    return int(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=nb_frames",
                "-of",
                "csv=p=0",
                path,
            ]
        )
    )


def native_asset(root, record):
    root.mkdir(parents=True, exist_ok=True)
    key = digest([record["source_sha"], record["start"], record["frames"]])
    film = root / (key + ".mp4")
    meta = root / (key + ".json")
    if film.exists() and meta.exists():
        return film, read(meta)
    n = record["frames"]
    with TemporaryDirectory(dir=root) as temp:
        tmp = Path(temp)
        ff(
            "-ss",
            record["start"],
            "-copyts",
            "-i",
            record["source"],
            "-map",
            "0:v:0",
            "-an",
            "-vf",
            f"trim=end_frame={n},settb=1/30,setpts=N,scale=960:540,setsar=1",
            "-frames:v",
            n,
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-preset",
            "veryfast",
            "-bf",
            "0",
            "-crf",
            "16",
            "-stats_enc_pre",
            tmp / "map",
            "-stats_enc_pre_fmt",
            "{n} {ptsi} {tbi}",
            tmp / "media.mp4",
        )
        rows = [s.split() for s in (tmp / "map").read_text().splitlines()]
        if len(rows) != n or framecount(tmp / "media.mp4") != n:
            raise ValueError(f"Unexpected source length in {film}")
        pts = [int(v[1]) for v in rows]
        timebase = rows[0][2]
        if (
            any(x >= y for x, y in zip(pts, pts[1:]))
            or abs(float(Fraction(timebase)) * pts[0] - record["start"]) > 0.06
        ):
            raise ValueError(
                "Source presentation timestamps do not match requested seek"
            )
        (tmp / "media.mp4").replace(film)
        write_json(meta, dict(pts=pts, time_base=timebase))
    return film, read(meta)


def map_projected(mapping, actual, cuts):
    for c in mapping:
        for part in c["voiced"] + c["recording"]:
            lo, hi = part["output"]
            part["source_pts"] = [actual[i][0] for i in range(lo, hi)]
            part["source_time_base"] = actual[lo][1]
    return mapping


def trace(cuts, pool, maps, reusable=()):
    """Count each repeated output frame once, including overlapping windows with different IDs."""
    history = {}
    output = 0
    rows = []
    for index, cut in enumerate(cuts):
        shot, offset, n = cut["shot"], cut["offset"], cut["frames"]
        if offset < 0 or n <= 0 or offset + n > len(maps[shot]["pts"]):
            raise ValueError(f"Invalid playable range for {shot}")
        sha = pool[shot]["source_sha"]
        tb = Fraction(maps[shot]["time_base"])
        seen, previous, allowed = 0, set(), 0
        for relative, pts in enumerate(maps[shot]["pts"][offset : offset + n], offset):
            key = (sha, pts * tb)
            if key in history:
                seen += 1
                previous.add(history[key])
                # A stable reply can recur after a cutaway. Adjacent repeated frames still need a new in-point.
                if history[key] != index - 1 and any(
                    s == shot and a <= relative < b for s, a, b in reusable
                ):
                    allowed += 1
            history[key] = index
        rows.append(
            {
                "cut": index + 1,
                "output": [output, output + n],
                "shot": shot,
                "offset": offset,
                "repeated": seen,
                "reusable": allowed,
                "unapproved": seen - allowed,
                "earlier_cuts": sorted(v + 1 for v in previous),
            }
        )
        output += n
    return rows
