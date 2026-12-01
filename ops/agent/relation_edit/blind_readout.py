"""One independent readout per frozen anonymous cut and audio condition."""

import argparse
import json
import random
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from media_tools import audio_hash, proxy, read, save, sha
from model_request import Gateway


def run(folder, old, new):
    if audio_hash(old) != audio_hash(new):
        raise ValueError("对照两条音轨指纹不同")
    folder.mkdir(parents=True, exist_ok=True)
    samples = [("old", old), ("new", new)]
    random.Random(381 + sum(folder.name.encode())).shuffle(samples)
    freeze = {
        label: {"group": group, "source_sha": sha(path), "file": str(path)}
        for label, (group, path) in zip(("M", "R"), samples)
    }
    saved = folder / "freeze.json"
    if saved.exists() and read(saved) != freeze:
        raise ValueError("冻结版本已变化")
    save(saved, freeze)
    gate = Gateway(folder)

    def evaluate(job):
        label, silent = job
        src = Path(freeze[label]["file"])
        if sha(src) != freeze[label]["source_sha"]:
            raise ValueError("冻结文件不符")
        path = folder / (label + ("-silent" if silent else "-audio") + ".mp4")
        if not path.is_file():
            proxy(src, path, silent)
        instruction = (
            "仅凭这条匿名短片，先按时间顺序复述人物关系和互动变化，再说明哪个时段最清楚、哪个时段容易误认。"
            "指出画面中可见的外观和秒数。不能辨认写未知。"
            + (
                "静音观看，勿猜台词。"
                if silent
                else "带声观看，按实际的表达方式复述。画内对白才辨认问答者，旁白或纯音乐请注明。"
            )
            + "输出 JSON 含 story、evidence、unclear、clarity。clarity 按0无法判断、1部分可辨、2全程可辨。"
        )
        result = gate.call(
            "blind-v2-" + folder.name + "-" + path.stem,
            "qwen",
            instruction,
            [path],
            limit=1350,
        )
        choice = result["choices"][0]
        raw = choice["message"].get("content") or ""
        try:
            value = json.loads(
                raw.strip().removeprefix("```json").removesuffix("```").strip()
            )
        except ValueError:
            value = {"raw": raw}
        save(
            path.with_suffix(".json"),
            {
                "readout": value,
                "finish_reason": choice.get("finish_reason"),
                "media_sha": sha(path),
                "tokens": result["usage"],
            },
        )

    with ThreadPoolExecutor(2) as pool:
        list(
            pool.map(
                evaluate, [(k, silent) for k in freeze for silent in (True, False)]
            )
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("folder", "old", "new"):
        p.add_argument(k, type=Path)
    a = p.parse_args()
    run(a.folder, a.old, a.new)
