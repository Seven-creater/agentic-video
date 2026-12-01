"""Offer previously unviewed windows across actor pairs when early nominees are one-sided."""

import os
import sys
from collections import defaultdict
from pathlib import Path

from action_io import checked_json, compact
from media_tools import read, save
from model_request import Gateway
from source_pool_search import Catalog
from visible_turn_search import TASK, priority


def run(root, cat):
    prior = set(read(root / "rank.json")["rank"])
    prior.update(k for page in read(root / "pages.json") for k in page["picks"])
    taken = list(prior)
    seen = defaultdict(int)
    rows = []
    scenes = defaultdict(int)

    # A scene and a recurring pair can each contribute several candidates. Never exclude
    # their other windows from the underlying catalog.
    def key(k):
        x = cat.windows[k]
        t = x["speech"] + " " + x["action"]
        literal = sum(
            v in t
            for v in (
                "“",
                "「",
                "说道",
                "询问",
                "答道",
                "解释",
                "抢话",
                "对方说",
                "发言后",
                "交替",
                "一问一答",
            )
        )
        return (priority(x) + min(literal * 2, 5), len(x["action"]) > 55)

    for k in sorted(cat.windows, key=key, reverse=True):
        x = cat.windows[k]
        scene = k.split(":")[0]
        pair = tuple(sorted(x["people"]))
        if (
            k in prior
            or len(pair) < 2
            or len(pair) > 3
            or seen[pair] >= 3
            or scenes[scene] >= 2
        ):
            continue
        if any(abs(cat.windows[w]["start"] - x["start"]) < 17 for w in taken):
            continue
        rows.append(
            [
                k,
                x["action"][:175],
                x["speech"][:85],
                cat.scenes[scene][1].split("|内容")[0][:50],
            ]
        )
        seen[pair] += 1
        scenes[scene] += 1
        taken.append(k)
        if len(rows) >= 125:
            break
    g = Gateway(root)
    g.set_budget("expand-", 4, 98000)
    why = [
        {"scene": read(p)["id"], "limits": read(p)["received"]["limits"]}
        for p in sorted(root.glob("s*/confirmation.json"))
        if not read(p)["agreed"]
    ]
    q = (
        TASK
        + '前面的候选大多是一人讲话、另一方无声。为了扩展不同的演员组合，这里从全库未看原窗中按不同人物搭配分散列出。挑6个最像两人真说话的，愿意看片确认；两边有明确脸或能辨认出不同发言者，避免餐食/笑声/唱歌/大喊/对第三者发表一段话。可从面向彼此的轮流独立台词或正反打证明。不要指定角色。输出 JSON {"rank":["窗号"],"why":"一句"}。失败的限制：'
        + compact(why)
        + "\n目录："
        + compact(rows)
    )
    offered = {v[0] for v in rows}
    v = checked_json(
        g,
        "expand-1",
        q,
        lambda v: (
            isinstance(v.get("rank"), list)
            and len(set(v["rank"])) == len(v["rank"])
            and 1 <= len(v["rank"]) <= 8
            and all(k in offered for k in v["rank"])
        ),
        limit=1500,
    )
    save(root / "expansion.json", {"offered": rows, **v})


if __name__ == "__main__":
    run(Path(sys.argv[1]), Catalog(read(Path(os.environ["VIDEO_CATALOG"]))))
