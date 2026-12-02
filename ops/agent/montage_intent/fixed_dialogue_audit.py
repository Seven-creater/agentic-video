"""Audit a frozen first-party render; optional blind model readout has a separate ledger."""

import argparse
import subprocess
from pathlib import Path

import cv2
import numpy as np
from fixed_dialogue_media import cached_film, digest, video
from fixed_dialogue_timeline import mapping
from media_tools import audio_hash, ff, inspect, read, save, sha
from model_request import Gateway, fits_inline

from omni_story.agent.tool_contract import parse_record


def check_pixels(sources, film, cuts):
    captures = {k: cv2.VideoCapture(v["picture"]) for k, v in sources.items()}
    output = cv2.VideoCapture(str(film))

    def pixel(cap, frame):
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame)
        ok, value = cap.read()
        if not ok:
            raise OSError(f"不能解码第 {frame} 帧")
        return cv2.resize(value, (240, 135), interpolation=cv2.INTER_AREA).astype(
            np.float32
        )

    errors = []
    pos = 0
    try:
        for row in cuts:
            end = row["end"]
            for t in sorted({pos, (pos + end) // 2, end - 1}):
                # In the verified production input every shot is 16:9.
                a = pixel(output, t)
                b = pixel(captures[row["source"]], row["start"] + t - pos)
                errors.append(
                    {
                        "id": row["id"],
                        "out": t,
                        "src": row["start"] + t - pos,
                        "mean_absolute_rgb_error": round(float(abs(a - b).mean()), 4),
                    }
                )
            pos = end
    finally:
        output.release()
        for cap in captures.values():
            cap.release()
    return errors


def blind_media(root, film):
    if fits_inline(film.stat().st_size):
        return film
    audio = audio_hash(film, timeout=120)
    frames = int(video(film)["nb_frames"])
    for width, crf in [(640, 25), (480, 30)]:
        key = digest(["blind-av", sha(film), width, crf])

        def produce(target, width=width, crf=crf):
            ff(
                "-i",
                film,
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-vf",
                f"scale={width}:-2",
                "-c:a",
                "copy",
                "-c:v",
                "libx264",
                "-threads",
                2,
                "-preset",
                "veryfast",
                "-crf",
                crf,
                "-movflags",
                "+faststart",
                target,
                timeout=max(120, frames / 30 * 10),
            )
            if (
                int(video(target)["nb_frames"]) != frames
                or audio_hash(target, timeout=120) != audio
            ):
                raise ValueError("评测附件的帧数或原声发生改变")

        proxy = cached_film(root, "review-" + key, key, produce)
        if fits_inline(proxy.stat().st_size):
            return proxy
    raise ValueError("评测附件仍超过供应商体积上限，模型请求未发出")


def audit(root, blind):
    state = read(root / "state.json")
    if (
        state["stage"]
        not in {"completed", "incomplete", "budget_exhausted", "retry_exhausted"}
        or not state.get("closed")
        or not state.get("movie")
    ):
        raise ValueError("须先冻结实际渲染版本")
    parsed = read(root / "运行报告.json")
    if (
        any(parsed.get(k) != state[k] for k in ("revision", "movie"))
        or parsed["status"] != state["stage"]
    ):
        raise ValueError("冻结记录与发布回执不一致")
    inputs = read(root / "inputs.json")
    film = root / state["movie"]["file"]
    if sha(film) != state["movie"]["sha"]:
        raise ValueError("发布文件与冻结记录不符")
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-i",
            str(film),
            "-f",
            "null",
            "-",
        ],
        check=True,
        timeout=max(180, inputs["total"] / 30 * 20),
    )
    count = int(video(film)["nb_frames"])
    spans = mapping(state["cuts"], inputs["lines"])
    audio = audio_hash(film, timeout=120)
    if (
        audio != inputs["audio_hash"]
        or count != inputs["total"]
        or any(
            sum(x["out"][1] - x["out"][0] for x in line["pieces"])
            != line["out"][1] - line["out"][0]
            for line in spans
        )
    ):
        raise ValueError("分句漏帧、视频总长或原声音轨不一致")
    # The frame map is valid for any canvas. Pixel comparisons use same-aspect sources only.
    can_compare = all(
        abs(cap["width"] / cap["height"] - 16 / 9) < 0.002
        for src in inputs["sources"].values()
        for cap in inspect(Path(src["picture"]), timeout=30)
        if cap["codec_type"] == "video"
    )
    samples = (
        check_pixels(inputs["sources"], film, state["cuts"]) if can_compare else []
    )
    if samples and max(x["mean_absolute_rgb_error"] for x in samples) > 3:
        raise ValueError("抽样成片画面与指定源帧差异过大")
    save(
        root / "独立技术核验.json",
        {
            "film_sha": sha(film),
            "compressed_audio_hash": audio,
            "same_as_reference": audio == audio_hash(Path(inputs["reference"])),
            "total_frames": count,
            "mapped_lines": len(spans),
            "decoded": True,
            "samples": samples,
            "stop": state["stage"],
            "pending": state["pending"],
            "production_tokens": parsed["tokens"],
        },
    )
    if blind:
        evaluation = root / "冻结后盲评"
        evaluation.mkdir(exist_ok=True)
        g = Gateway(evaluation)
        g.set_budget("blind-", 2, 40000)
        prompt = (
            "你第一次看这段未标注成片。先自由复述发生什么、对话最后在说什么。然后按出现顺序认人物：只描述动画外观、谁向谁说、能否依据画面辨认发言者，"
            "区分看到的、听到的和猜测，标出不清楚的秒数，尤其是对方接话和明显重复动作。不要因听清原声就判嘴部同步。"
            "返回 JSON，字段 story（自由复述）、speakers（按时间顺序的简短记录）、weak_spots（数组，可为空）。"
        )
        attachment = blind_media(evaluation, film)
        signature = sha(film) if attachment == film else sha(attachment)
        save(
            evaluation / "附件来源.json",
            {
                "frozen_sha": sha(film),
                "attachment_sha": signature,
                "bytes": attachment.stat().st_size,
                "frames": count,
                "copied_audio": audio,
                "file": str(attachment.resolve()),
            },
        )
        answer = g.call(
            "blind-" + signature[:16], "qwen", prompt, [attachment], limit=1600
        )
        value = parse_record(answer["choices"][0])
        save(
            evaluation / "观众读数.json",
            {
                "film_sha": sha(film),
                "model": answer.get("model"),
                "usage": answer.get("usage"),
                "readout": value,
            },
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--blind", action="store_true")
    args = parser.parse_args()
    audit(args.root, args.blind)
