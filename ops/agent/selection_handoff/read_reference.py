"""Start a handoff from an actual reference file and a fingerprinted ASR for that file."""

import argparse
import math
from pathlib import Path
from media_tools import ff, read, save, sha
from model_request import Gateway
from request_budget import BudgetExceeded
from action_io import run_lock
from reference_local_patch import merge_reread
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
    media = [proxy]
    if info["duration"] > 75:
        from dialogue_loop import board, indexed_frames
        from media_tools import inspect

        stream = next(v for v in inspect(proxy) if v["codec_type"] == "video")
        count = int(stream["nb_frames"])
        # Absolute-time samples across the entire reference; uncertain transitions get AV rereads.
        stride = max(12, math.ceil(count / 80))
        indices = sorted(set([*range(0, count, stride), count - 1]))
        media = []
        for offset in range(0, len(indices), 16):
            group = indices[offset : offset + 16]
            path = folder / f"overview-{offset}.jpg"
            board(
                [
                    (im, f"{n / 8:.2f}s")
                    for n, im in zip(group, indexed_frames(proxy, group))
                ],
                path,
                4,
            )
            media.append(path)
        save(
            folder / "overview-evidence.json",
            {
                "proxy_sha": sha(proxy),
                "fps": 8,
                "frames": indices,
                "pages": [sha(path) for path in media],
                "coverage_seconds": [0, info["duration"]],
            },
        )
    question = COMMON + STRUCT + CHECK
    if media != [proxy]:
        question += "附件为按绝对秒标注的全片抽帧，ASR 可能出错。按主场分组保住人物交接和问答；未直接听证的说者可标?。挑最需要声音/连续运动核实的区间交给局部带声复读。简写理由，优先完成记录。"
    result = query(
        gw,
        key,
        question + compact(info),
        media,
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
        receipts.append(
            {**c, "clip_zero_source_seconds": c["a"], "media_sha": sha(clip)}
        )
    if clips:
        question = (
            COMMON
            + STRUCT
            + CHECK
            + "按附片顺序核实上次的各项疑点，返回修订后的整条参考记录。"
            "继续存疑的在 checks 中保留，不确定的说者标 ?。场次边界与所有发言使用绝对原片秒：附件第0秒对应它自己的a，不是原片0秒。范围外从原记录保留。"
            + compact({"原记录": result["record"], "附件对应": checks, "转写": info})
        )
        try:
            reread = query(
                gw, key + "-local", question, clips, "structured", info["duration"]
            )
        except BudgetExceeded as e:
            reread = {"accepted": False, "error": str(e)}
        if reread["accepted"]:
            try:
                merged = merge_reread(
                    result["record"], reread["record"], checks, info["duration"]
                )
                result = {**reread, "record": merged}
            except ValueError as error:
                reread = {**reread, "accepted": False, "error": str(error)}
        save(folder / "local-read.json", reread)
        for row in receipts:
            row["review_status"] = "reviewed" if reread["accepted"] else "unresolved"
            if not reread["accepted"]:
                row["error"] = reread.get("error", "局部观察未采用")
        result["record"]["review_receipts"] = receipts
    edge = 0.0
    gaps = []
    for scene in sorted(result["record"].get("scenes", []), key=lambda s: s["a"]):
        if scene["a"] > edge + 1 / 30:
            gaps.append([edge, scene["a"]])
        edge = max(edge, scene["b"])
    if info["duration"] > edge + 1 / 30:
        gaps.append([edge, info["duration"]])
    result["record"]["unannotated_source_seconds"] = gaps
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
