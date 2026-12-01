"""Give the GLM readable source pictures and utterances on the same clock, then export its pick uncut."""

import math
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
from action_io import checked_json, compact
from media_tools import ff, inspect, read, save, sha
from model_request import Gateway
from PIL import Image, ImageDraw
from source_pool_search import Catalog, extract
from visible_turn_search import TASK


def proof(raw, d):
    cap = cv2.VideoCapture(str(raw))
    fps = cap.get(cv2.CAP_PROP_FPS)
    count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    duration = count / fps
    cards = []
    for block in range(math.ceil(duration / 12)):
        rows = math.ceil(min(12, duration - block * 12) / 3)
        can = Image.new("RGB", (420 * 3, rows * 274), "#262626")
        draw = ImageDraw.Draw(can)
        for j in range(12):
            t = block * 12 + j + 0.4
            if t >= duration:
                break
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(t * fps))
            ok, bgr = cap.read()
            if not ok:
                break
            h, w = bgr.shape[:2]
            im = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            full = Image.fromarray(cv2.resize(im, (416, 207)))
            sub = Image.fromarray(
                cv2.resize(
                    im[int(h * 0.86) : int(h * 0.992), int(w * 0.20) : int(w * 0.80)],
                    (416, 43),
                )
            )
            x = j % 3 * 420
            y = j // 3 * 274
            can.paste(full, (x, y))
            can.paste(sub, (x, y + 207))
            draw.text((x + 4, y + 251), f"{t:.1f} s", fill="white")
        p = d / f"evidence-{block}.jpg"
        can.save(p, quality=91)
        cards.append(p)
    cap.release()
    return cards


def audit(root, cat, g, d):
    original = read(d / "observation.json")
    w = original["id"]
    k = w.replace(":", "_")
    v = cat.windows[w]
    t = max(0, original["absolute_start"] - 2)
    b = min(
        original["absolute_start"] + original["duration"] + 5,
        max(x["end"] for x in cat.windows.values() if x["source"] == v["source"]),
    )
    raw = extract(d, v["source"], t, b, "extended-original", False)
    cards = proof(raw, d)
    proxy = d / "extended-view.mp4"
    ff(
        "-i",
        raw,
        "-vf",
        "scale=720:-2,fps=15",
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        proxy,
    )
    q = (
        TASK
        + f'这是同一段{b - t:.1f}秒原片及原片逐秒索引（小格下为同帧字幕放大；有字幕不等于角色开口）。独立找出最强的一次真对话，不用先前切点。请用原声/原字幕的实际含义检验话轮：两句话能否是同一个人接着说？若是，不能仅因镜头切到别人脸上就换说话人。另一人只笑、跳、想象气泡或点头时，不算说出回应。人物面罩挡嘴时不可声称看见嘴动，可从原话相互承接、反应动作和对向构图确认发言归属。允许背景角色。若确有双向，各找两句连续不同人发言的核心意思与相对秒，并选一段自然起落、让观众能直接分辨、无片头的连续完整原片。若长段有来有回可留足上下文。输出 JSON {{confidence:"clear/weak/none",a:秒,b:秒,setting:"",turns:[{{who:"具体外观",a:秒,b:秒,utterance:"可以确认的原话或意思",visible:"画面证据"}}],limits:"",same_voice_alternative:"是否可能是同一个声音连续讲、为什么"}}。不确定就是不确定，不强凑。'
    )

    def check(v):
        if v.get("confidence") not in ("clear", "weak", "none"):
            return False
        if v["confidence"] != "clear":
            return True
        a, b0 = v.get("a"), v.get("b")
        ts = v.get("turns")
        return (
            isinstance(a, (int, float))
            and isinstance(b0, (int, float))
            and 0 <= a < b0 <= b - t + 0.04
            and isinstance(ts, list)
            and len({z.get("who") for z in ts}) >= 2
            and all(
                a <= z["a"] < z["b"] <= b0 + 0.04
                and z.get("utterance")
                and z.get("visible")
                for z in ts
            )
        )

    rep = checked_json(
        g, "end-assess-" + k, q, check, [proxy, *cards], limit=2300, attempts=2
    )
    row = {"id": w, "absolute_start": t, "raw": str(raw), "read": rep}
    save(d / "full-exchange.json", row)
    return row


def run(root, cat):
    g = Gateway(root)
    g.set_budget("end-", 20, 340000)
    parents = [
        p.parent for p in sorted(root.glob("s*/confirmation.json")) if read(p)["agreed"]
    ]
    with ThreadPoolExecutor(3) as ex:
        fs = [ex.submit(audit, root, cat, g, d) for d in parents]
        rows = [f.result() for f in fs]
    eligible = {row["id"]: row for row in rows if row["read"]["confidence"] == "clear"}
    q = (
        TASK
        + '以下是实际连续原片及原字幕逐秒核验后的记录。请在 clear 中选观众最容易分出“哪一位先说，另一位如何接话”的一场。优先本片确有具体、语义不同又相互承接的话、同一对完整交谈。原片表达的话题可以不同。不要因两个读片判断一致就放行。被动笑或无声问号不可充当独立台词；面罩挡口可注明，主动发言若有别的可靠证据也能选。选择最适合演双人对白的一段。只输出 JSON {id:"编号或gap",why:"给观众一两句理由"}。'
        + compact({w: row["read"] for w, row in eligible.items()})
    )
    pick = checked_json(
        g, "end-pick", q, lambda x: x.get("id") in set(eligible) | {"gap"}, limit=1000
    )
    if pick["id"] != "gap":
        row = eligible[pick["id"]]
        v = row["read"]
        out = root / "GLM入选_连续原片.mp4"
        ff(
            "-ss",
            v["a"],
            "-i",
            row["raw"],
            "-t",
            v["b"] - v["a"],
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "17",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-movflags",
            "+faststart",
            out,
        )
        streams = inspect(out)
        assert (
            streams[0]["width"] == 1920
            and streams[1]["codec_type"] == "audio"
            and abs(float(streams[0]["duration"]) - (v["b"] - v["a"])) < 0.10
        )
        pick.update(
            raw=row["raw"],
            interval=[v["a"], v["b"]],
            source_absolute=[
                row["absolute_start"] + v["a"],
                row["absolute_start"] + v["b"],
            ],
            output=out.name,
            sha256=sha(out),
            scene=v,
        )
    save(root / "最终选材.json", pick)


if __name__ == "__main__":
    run(Path(sys.argv[1]), Catalog(read(Path(os.environ["VIDEO_CATALOG"]))))
