"""Inspect the source, and test attribution on the two nominated speaking intervals."""

import itertools
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
from action_io import checked_json, compact
from media_tools import ff, read, save
from model_request import Gateway
from PIL import Image, ImageDraw
from source_pool_search import Catalog, extract
from visible_turn_search import TASK


def inspect_candidate(root, cat, g, w):
    tag = w.replace(":", "_")
    d = root / tag
    d.mkdir(exist_ok=True)
    if (d / "observation.json").exists():
        return read(d / "observation.json")
    win = cat.windows[w]
    mid = (win["start"] + win["end"]) / 2
    end_of_source = max(
        x["end"] for x in cat.windows.values() if x["source"] == win["source"]
    )
    length = min(24, end_of_source)
    start = max(0, min(end_of_source - length, mid - length / 2))
    raw = extract(d, win["source"], start, start + length, "continuous", False)
    proxy = d / "watch.mp4"
    if not proxy.exists():
        ff(
            "-i",
            raw,
            "-vf",
            "scale=768:-2,fps=16",
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "19",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            proxy,
        )
    prompt = (
        TASK
        + f'附件是{length}秒完整原片。先逐人辨认脸、开口发声、闭口听对方。区分连续讲话、无词惊叫/张口吃喝/无声手势。字幕只作佐证。只需一处真正说完接话。若有，选一段原片相对秒 start~end，保留自然开场和回答，不跨片头与不同小故事（可以同场正反打）。在其内选两个先后、不重叠、不同人物各自真正讲话的短区间，适合放大回看。输出 JSON {{verdict:"yes/no/unsure", scene:"", A:"人物外观", B:"人物外观", start:秒,end:秒, turns:[{{who:"A或B",a:相对秒,b:相对秒,evidence:"嘴/身体/原声如何建立归属"}}], limits:"哪边容易与倾听混淆"}}。可以报告没有，不必凑齐。'
    )

    def valid(x):
        if x.get("verdict") not in ["yes", "no", "unsure"]:
            return False
        if x["verdict"] != "yes":
            return True
        t = x.get("turns", [])
        a = x.get("start")
        b = x.get("end")
        return (
            isinstance(a, (float, int))
            and isinstance(b, (float, int))
            and 0 <= a < b <= length + 0.05
            and x.get("A")
            and x.get("B")
            and len(t) >= 2
            and {i.get("who") for i in t} == {"A", "B"}
            and all(
                isinstance(i.get("a"), (int, float))
                and isinstance(i.get("b"), (int, float))
                and a <= i["a"] < i["b"] <= b
                and i.get("evidence")
                for i in t
            )
            and any(
                i["who"] != j["who"] and i["b"] <= j["a"]
                for i, j in itertools.pairwise(t)
            )
        )

    try:
        v = checked_json(
            g, "visit-" + tag, prompt, valid, [proxy], limit=2200, attempts=2
        )
    except ValueError:
        receipt = root / "ledger" / ("visit-" + tag + "-fix1") / "rejected.json"
        if not receipt.exists():
            raise
        v = {
            "verdict": "unsure",
            "limits": "未能形成可定位的两条发言，回执保留。",
            "receipt": str(receipt),
        }
    if v["verdict"] == "yes":
        turns = v["turns"]
        v["all_turns"] = turns
        v["turns"] = list(
            next(
                (i, j)
                for i, j in itertools.pairwise(turns)
                if i["who"] != j["who"] and i["b"] <= j["a"]
            )
        )
    row = {
        "id": w,
        "absolute_start": start,
        "duration": length,
        "raw": str(raw),
        "observation": v,
    }
    save(d / "observation.json", row)
    return row


def mosaic(raw, interval, out):
    cap = cv2.VideoCapture(str(raw))
    fps = cap.get(cv2.CAP_PROP_FPS)
    a, b = interval
    canvas = Image.new("RGB", (340 * 3, 186 * 3), "black")
    draw = ImageDraw.Draw(canvas)
    for i in range(9):
        t = a + (b - a) * (i + 0.5) / 9
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(t * fps))
        ok, img = cap.read()
        if not ok:
            raise ValueError("no source frame")
        h, _w = img.shape[:2]
        target = cv2.resize(img[: int(h * 0.83)], (340, 158))
        canvas.paste(
            Image.fromarray(cv2.cvtColor(target, cv2.COLOR_BGR2RGB)),
            (i % 3 * 340, i // 3 * 186),
        )
        draw.text((i % 3 * 340 + 5, i // 3 * 186 + 160), f"{t:.2f}s", fill="white")
    cap.release()
    canvas.save(out, quality=90)


def confirm(root, g, row):
    w = row["id"]
    tag = w.replace(":", "_")
    d = root / tag
    v = row["observation"]
    t = v["turns"]
    raw = Path(row["raw"])
    if (d / "confirmation.json").exists():
        return read(d / "confirmation.json")
    video = d / "visual.mp4"
    ff(
        "-ss",
        v["start"],
        "-i",
        raw,
        "-t",
        v["end"] - v["start"],
        "-vf",
        "scale=800:-2,fps=20,drawbox=x=0:y=ih*0.83:w=iw:h=ih*0.17:c=black:t=fill",
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "18",
        video,
    )
    sheets = [d / "interval-1.jpg", d / "interval-2.jpg"]
    for i, f in enumerate(sheets):
        mosaic(raw, (t[i]["a"], t[i]["b"]), f)
    # Remap appearance IDs for the second, independent reading, so it cannot copy A→B ordering.
    artists = {"K": v["B"], "M": v["A"]}
    prompt = (
        "附件一为遮底部字幕的无声连续视频。图二和图三分别展示两个短区间的连续源帧（时间戳按原始源窗）。给你的只有两人的外观代号 "
        + compact(artists)
        + '。请先核实每个区间是哪个人持续在讲、另一个在做什么。两个区间可以是同一人一直讲，也可以没人讲话。不要根据新字幕、镜头主角或看着别人就推断在发言；笑、喊、挥手、帽子/面罩挡嘴时写明证据和不确定性。如果嘴部被挡，可依据全场明确发言归属，否则写unclear。两段是同场同一对人相互接话吗？只输出 JSON {first:"K/M/both/neither/unclear",second:"K/M/both/neither/unclear",first_evidence:"短句",second_evidence:"短句",same_pair_and_place:true或false,reply:"yes/no/unsure",limits:"短句"}。不要复述台词。'
    )
    v2 = checked_json(
        g,
        "test-" + tag,
        prompt,
        lambda x: (
            all(
                x.get(k) in ["K", "M", "both", "neither", "unclear"]
                for k in ("first", "second")
            )
            and x.get("reply") in ("yes", "no", "unsure")
            and type(x.get("same_pair_and_place")) is bool
        ),
        [video, *sheets],
        limit=1600,
        attempts=2,
    )
    expected = [{"A": "M", "B": "K"}[z["who"]] for z in t]
    concordant = (
        expected == [v2["first"], v2["second"]]
        and v2["reply"] == "yes"
        and v2["same_pair_and_place"]
    )
    r = {"id": w, "expected": expected, "received": v2, "agreed": concordant}
    save(d / "confirmation.json", r)
    return r


def run(root, cat, first, last):
    g = Gateway(root)
    g.set_budget("visit-", 40, 420000)
    g.set_budget("test-", 28, 275000)
    rank = read(root / "rank.json")["rank"]
    rest = list(
        dict.fromkeys(
            w for pg in read(root / "pages.json") for w in pg["picks"] if w not in rank
        )
    )
    ids = (rank + rest)[first:last]
    if first < 0:
        ids = read(
            root
            / (
                {
                    -3: "story-search.json",
                    -2: "speech-events.json",
                    -1: "expansion.json",
                }[first]
            )
        )["rank"][:last]
    with ThreadPoolExecutor(3) as ex:
        fs = [ex.submit(inspect_candidate, root, cat, g, w) for w in ids]
        rows = [f.result() for f in fs]
    for row in rows:
        if row["observation"]["verdict"] == "yes":
            confirm(root, g, row)


if __name__ == "__main__":
    run(
        Path(sys.argv[1]),
        Catalog(read(Path(os.environ["VIDEO_CATALOG"]))),
        int(sys.argv[2]),
        int(sys.argv[3]),
    )
