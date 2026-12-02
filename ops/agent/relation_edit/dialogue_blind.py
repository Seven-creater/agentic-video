"""Evaluate a frozen edit with no role or script hints; append real target-interval evidence to undersized media."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import hashlib
import argparse
import json
import random

from media_tools import read, save, sha, audio_hash, proxy, ff
from model_request import Gateway
from dialogue_loop import board, indexed_frames


def extract_line(film, bounds, path):
    a, b = bounds
    # The evaluator accepts one video. Keep the target at real speed, then show
    # time-ordered target frames during silence so sparse sampling cannot see only padding.
    ns = sorted({a + round(i * (b - a - 1) / 8) for i in range(9)})
    sheet = path.with_suffix(".jpg")
    board(
        [(im, f"cue F{n - a}") for n, im in zip(ns, indexed_frames(film, ns))], sheet, 3
    )
    hold = max(2.4, 3 - (b - a) / 30)
    ff(
        "-i",
        film,
        "-loop",
        1,
        "-framerate",
        30,
        "-i",
        sheet,
        "-filter_complex",
        f"[0:v]trim=start_frame={a}:end_frame={b},setpts=PTS-STARTPTS,scale=640:360,setsar=1,fps=30[v0];"
        f"[1:v]trim=duration={hold},setpts=PTS-STARTPTS,scale=640:360,setsar=1,fps=30[v1];[v0][v1]concat=n=2:v=1:a=0[v];"
        f"[0:a]atrim=start={a / 30}:end={b / 30},asetpts=PTS-STARTPTS,apad=pad_dur={hold}[a]",
        "-map",
        "[v]",
        "-map",
        "[a]",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        "-threads",
        2,
        path,
    )


def run(parent):
    folder = parent / "final-judge"
    folder.mkdir(exist_ok=True)
    frozen = read(parent / "dialogue-frozen.json")
    old = parent / "v0.mp4"
    new = Path(frozen["file"])
    if sha(new) != frozen["sha256"] or audio_hash(old) != audio_hash(new):
        raise ValueError("冻结指纹不匹配")
    clock = read(parent / "evidence/dialogue-clock.json")["lines"]
    pairs = [(f, n) for f in (old, new) for n in range(len(clock) + 1)]
    random.Random(2701).shuffle(pairs)
    mapping = {
        str(i): {"sha": sha(f), "version": f.stem, "line": n}
        for i, (f, n) in enumerate(pairs)
    }
    fingerprint = hashlib.sha256(
        json.dumps(
            [sha(old), sha(new), clock, "observation-v2"], sort_keys=True
        ).encode()
    ).hexdigest()[:20]
    dest = folder / (fingerprint + "-observations-v2")
    dest.mkdir(exist_ok=True)
    save(dest / "freeze.json", mapping)
    gateway = Gateway(dest)
    prefix = "mouth-judge-observations-v2-" + fingerprint + "-"
    gateway.set_budget(prefix, len(pairs) + 4, 150000)

    def check(job):
        i, (film, n) = job
        dest_json = dest / f"answer-{i}.json"
        if dest_json.exists():
            return
        path = dest / f"anonymous-{i}.mp4"
        if n:
            extract_line(film, clock[n - 1]["out"], path)
            msg = (
                "开头是原速带声短句，片尾是同一句画面按从左到右、从上到下排列的九帧截图，结尾静音。谁的嘴有可辨的张开/闭合？按可见外观描述。"
                "没有独立证据写未知，不要猜。九帧图只用于认人和嘴部观察。"
                '中文 JSON {"actor":"主要动嘴者外观或未知","motion":"可见开闭/未见/不清","other":"其他动嘴者或无","why":"证据"}。'
            )
        else:
            proxy(film, path, True)
            msg = (
                "只凭这条无声成片自由复述发生了什么。按时间列出每段可见人物。只在原速正片中报告重复动作的位置。"
                '中文 JSON {"plot":"经过","people_by_scene":"各段可见者或未知","seam":"重放情况","why":"所见依据"}。'
            )
        raw = gateway.call(prefix + str(i), "qwen", msg, [path], limit=1000)
        msg = (
            raw["choices"][0]["message"]["content"]
            .strip()
            .removeprefix("```json")
            .removesuffix("```")
            .strip()
        )
        try:
            observation = json.loads(msg)
        except ValueError:
            observation = {"raw": msg}
        save(
            dest_json,
            {
                "observation": observation,
                "media_sha": sha(path),
                "tokens": raw["usage"]["total_tokens"],
            },
        )

    with ThreadPoolExecutor(3) as ex:
        list(ex.map(check, enumerate(pairs)))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folder", type=Path)
    run(p.parse_args().folder)
