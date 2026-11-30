"""Start a handoff from an actual reference file and a fingerprinted ASR for that file."""

import argparse
from pathlib import Path
from media_tools import ff, read, save, sha
from model_request import Gateway
from reference_understanding import COMMON, STRUCT, CHECK, query, compact


def prepare(root, film, source, asr_file):
    folder = root / film
    folder.mkdir(parents=True, exist_ok=True)
    source = source.resolve()
    asr = read(asr_file)
    if sha(source) != asr["source_sha256"]:
        raise ValueError("转写来自另一条参考视频")
    proxy = folder / "reference.mp4"
    ff(
        "-i",
        source,
        "-vf",
        "fps=8,scale=-2:540",
        "-c:v",
        "libx264",
        "-threads",
        2,
        "-c:a",
        "aac",
        proxy,
    )
    info = {
        "duration": asr["source_end_s"],
        "asr": [
            [s["source_start_s"], s["source_end_s"], s["text"]] for s in asr["segments"]
        ],
    }
    save(
        folder / "input.json",
        {
            "source": str(source),
            "source_sha": sha(source),
            "proxy_sha": sha(proxy),
            **info,
        },
    )
    gw = Gateway(root)
    key = "fresh-" + film + "-reference"
    gw.set_budget("fresh-", 4, 85000)
    result = query(
        gw,
        key,
        COMMON + STRUCT + CHECK + compact(info),
        [proxy],
        "structured",
        info["duration"],
    )
    if not result["accepted"]:
        raise ValueError(result["error"])
    save(folder / "scoped-local.json", result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("film")
    parser.add_argument("source", type=Path)
    parser.add_argument("asr", type=Path)
    args = parser.parse_args()
    prepare(args.root, args.film, args.source, args.asr)
