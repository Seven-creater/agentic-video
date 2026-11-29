"""Replay blinded A/B pairs in both presentation orders; measure evaluation separately."""

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from omni_story.api import QwenAPI
from omni_story.library.contracts import parse_model_json
from omni_story.library.media import sha256_file
from omni_story.library.state import write_json

from . import media
from .edit_loop import changed_intervals, event, measure, read
from .edit_review import MASK
from .session import Session, digest


def join_pair(folder, items, silent):
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / "pair.mp4"
    if out.exists():
        return out
    for i, item in enumerate(items):
        media.proxy(
            Path(item["film"]),
            0,
            sum(c["frames"] for c in item["cuts"]) / 30,
            folder / f"item{i}.mp4",
            masks=MASK,
            silent=silent,
            fps=8,
        )
    # Re-encode the join. Both halves begin from decoded timestamps and have one common time base.
    label = (
        "[0:v][1:v]concat=n=2:v=1:a=0[v]"
        if silent
        else "[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1[v][a]"
    )
    tmp = folder / "pair.part.mp4"
    media.ff(
        "-i",
        folder / "item0.mp4",
        "-i",
        folder / "item1.mp4",
        "-filter_complex",
        label,
        "-map",
        "[v]",
        *(["-an"] if silent else ["-map", "[a]", "-c:a", "aac"]),
        "-c:v",
        "libx264",
        "-threads",
        2,
        "-crf",
        24,
        tmp,
    )
    tmp.replace(out)
    return out


def heard_both(v):
    heard = v.get("heard")
    if isinstance(heard, dict):
        groups = [heard.get("first"), heard.get("second")]
    elif isinstance(heard, list) and len(heard) == 2:
        groups = heard
    else:
        return False
    return all(
        bool(group.strip())
        if isinstance(group, str)
        else isinstance(group, list)
        and any(isinstance(x, str) and x.strip() for x in group)
        for group in groups
    )


def vote(root, items, silent, *, listening_check=False):
    split = sum(c["frames"] for c in items[0]["cuts"]) / 30
    ranges = changed_intervals(*items)
    prompt = (
        f"独立匿名A/B看片，中间在{split:.2f}秒切换到第二个版本，两段是同一场戏。忽略画面文字。"
        "两段分别说明人物、物件，以及提问之后谁用什么可见反应或言语接住，尤其哪一刻能辨出下一句由谁接话。"
        + (
            "视频已静音，只评价画面能否看清交接和关系变化。"
            if silent
            else "实际听原声，各引述两个听到的短语，说明双方问答与画面是否吻合。"
        )
        + "可以判平；若差异很弱不要强分。只把两段之间可核实的变化计为改进，时间用各版本自己的秒数。"
        + "返回JSON含 choice（first/second/tie），reason（具体时间与依据），heard（每版听到的短语，无声填空）。"
    )
    if listening_check:
        prompt += " 逐段听清声音后分别在heard.first与heard.second写下能确认的原话。没有听清时如实留空。"
    key = digest([i["sha"] for i in items] + [prompt])
    d = root / "views" / key
    d.mkdir(parents=True, exist_ok=True)
    out = d / "accepted.json"
    if out.exists():
        return read(out)
    clip = event(
        root,
        "join_blind_pair",
        [i["sha"] for i in items] + [silent],
        lambda: str(join_pair(d, items, silent)),
    )
    api = QwenAPI()
    for attempt in range(2):
        request = d / f"request-{attempt}.json"
        receipt = d / f"response-{attempt}.json"
        if not receipt.exists():
            if request.exists():
                raise RuntimeError("终评请求已提交且结果未知")
            write_json(
                request,
                {
                    "prompt": prompt,
                    "sha256": sha256_file(clip),
                    "model": api.cfg["model"],
                },
            )
            ans = api.request(prompt, media=Path(clip), fps=5, tokens=1200)
            write_json(
                receipt,
                {"status": ans["http_status"], "body": json.loads(ans["body_text"])},
            )
        r = read(receipt)
        if r["status"] != 200:
            raise RuntimeError(f"终评HTTP {r['status']}")
        try:
            v = parse_model_json(r["body"]["choices"][0]["message"]["content"])
            if v["choice"] not in ("first", "second", "tie") or not v["reason"]:
                raise ValueError("invalid pair vote")
        except (ValueError, KeyError, TypeError):
            if attempt == 0:
                continue
            raise
        v.update(
            order=[i["sha"] for i in items],
            chosen=None
            if v["choice"] == "tie"
            else items[("first", "second").index(v["choice"])]["sha"],
            changed_picture_frames=ranges,
        )
        write_json(out, v)
        return v


def evaluate(root, left, right, silent):
    if left["sha"] == right["sha"]:
        return {"votes": [], "outcome": "identical", "metrics": measure(root)}
    orders = [sorted([left, right], key=lambda v: v["sha"])]
    orders.append(list(reversed(orders[0])))

    def call(order):
        args = [[x["sha"] for x in order], silent]
        v = event(root, "watch_blind_pair", args, lambda: vote(root, order, silent))
        if not silent and not heard_both(v):
            return event(
                root,
                "repeat_listening_check",
                args,
                lambda: vote(root, order, silent, listening_check=True),
            )
        return v

    with ThreadPoolExecutor(2) as pool:
        votes = list(pool.map(call, orders))

    def outcome(v):
        if not silent and not heard_both(v):
            return "unheard"
        if v["chosen"] is None:
            return "tie"
        return "after" if v["chosen"] == right["sha"] else "before"

    outcomes = [outcome(v) for v in votes]
    return {
        "votes": votes,
        "outcomes": outcomes,
        "outcome": outcomes[0] if outcomes[0] == outcomes[1] else "inconsistent",
        "metrics": measure(root),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--per-round",
        action="store_true",
        help="另存逐轮双顺序匿名对照，同一看片回执复用",
    )
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--server", type=Path, required=True)
    args = p.parse_args()
    root = args.run.resolve()
    os.environ.setdefault(
        "DASHSCOPE_API_KEY",
        read(args.server.with_name("credentials.json"))["DASHSCOPE_API_KEY"],
    )
    with Session(root) as session, session.lock("delivery-blind"):
        run = read(root / "result.json")
        old = run["baseline"]
        a = run["winners"]["picture"]
        b = run["winners"]["dialogue"]
        pairs = [
            ("picture-mute", old, a, True),
            ("picture-sound", old, a, False),
            ("dialogue-sound", a, b, False),
            ("overall-sound", old, b, False),
        ]
        report = {}
        for name, left, right, silent in pairs:
            d = root / "audit" / name
            d.mkdir(parents=True, exist_ok=True)
            report[name] = evaluate(d, left, right, silent)
            write_json(root / "audit" / "result.json", report)
            print(name, report[name]["outcome"], flush=True)
        if args.per_round:
            versions = {old["sha"]: old}
            per_round = {}
            for row in run["rounds"]:
                name = row["stage"]
                silent = name.startswith("picture-")
                parent = versions[row["parent"]]
                child = row["candidate"]
                versions[child["sha"]] = child
                # Share matching presentations, including early dialogue candidates, with the delivery audit.
                group = (
                    ("picture-mute" if silent else "dialogue-sound")
                    if parent["sha"] in (old["sha"], a["sha"])
                    else name
                )
                d = root / "audit" / group
                d.mkdir(parents=True, exist_ok=True)
                per_round[name] = evaluate(d, parent, child, silent)
                write_json(root / "audit" / "per-round.json", per_round)
                print(name, per_round[name]["outcome"], flush=True)


if __name__ == "__main__":
    main()
