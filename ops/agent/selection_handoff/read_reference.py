"""Start a handoff from an actual reference file and a fingerprinted ASR for that file."""

import argparse
from pathlib import Path
from media_tools import ff, read, save, sha
from model_request import Gateway
from request_budget import BudgetExceeded
from action_io import run_lock
from reference_understanding import COMMON, STRUCT, CHECK, query, compact


def prepare(root, film, source, asr_file):
    with run_lock(root / film):
        return _prepare(root, film, source, asr_file)


def _prepare(root, film, source, asr_file):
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
    gw.set_budget(key, 4, max(85000, int(info["duration"] * 1024) + 45000))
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
    save(folder / "first-read.json", result)
    checks = result["record"]["checks"]
    clips, receipts = [], []
    for i, c in enumerate(checks):
        clip = folder / f"reference-check-{i}.mp4"
        ff(
            "-i",
            source,
            "-ss",
            str(c["a"]),
            "-t",
            str(c["b"] - c["a"]),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-vf",
            "fps=15,scale=-2:540",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-threads",
            2,
            clip,
        )
        clips.append(clip)
        receipts.append({**c, "media_sha": sha(clip)})
    if clips:
        question = (
            COMMON
            + STRUCT
            + CHECK
            + "按附片顺序核实上次的各项疑点，返回修订后的整条参考记录。"
            "继续存疑的在 checks 中保留，不确定的说者标 ?。区间使用原片时码。"
            + compact({"原记录": result["record"], "附件对应": checks, "转写": info})
        )
        try:
            reread = query(
                gw, key + "-local", question, clips, "structured", info["duration"]
            )
        except BudgetExceeded as e:
            reread = {"accepted": False, "error": str(e)}
        save(folder / "local-read.json", reread)
        if reread["accepted"]:
            result = reread
        for row in receipts:
            row["review_status"] = "reviewed" if reread["accepted"] else "unresolved"
        result["record"]["review_receipts"] = receipts
    save(folder / "scoped-local.json", result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("film")
    parser.add_argument("source", type=Path)
    parser.add_argument("asr", type=Path)
    args = parser.parse_args()
    prepare(args.root, args.film, args.source, args.asr)
