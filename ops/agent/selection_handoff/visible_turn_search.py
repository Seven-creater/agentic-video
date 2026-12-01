"""Fresh full-catalog nomination for a scene with two visible speakers."""

import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from action_io import checked_json, compact
from media_tools import read, save
from model_request import Gateway
from source_pool_search import Catalog

TASK = "找一场适合剪双人对白的连续动画原片：空间自然，前后是同一对人，能看出来一个人说完、另一个人接着说。两人谈什么、什么关系、谁嫌弃谁留给改词配音。不限是谁、不限地位或造型、不要求一坐一站。场景以适合两个人谈话为准。"


def priority(w):
    a, s = w["action"], w["speech"]
    strong = (
        "交替",
        "接话",
        "回话",
        "答话",
        "轮流",
        "问答",
        "轮番",
        "轮换",
        "各自",
        "先后",
        "回应",
        "分别张",
        "反打",
    )
    negatives = (
        "只见",
        "均未",
        "旁白",
        "无明显",
        "吃东西",
        "咀嚼",
        "仅一",
        "遮嘴",
        "闭合",
        "疑似",
        "难辨",
    )
    return (
        3 * sum(q in a for q in strong)
        + 2 * sum(q in s for q in strong)
        + sum(
            q in a + s for q in ("交谈", "口型", "张合", "对话", "说话", "张嘴", "对视")
        )
        - sum(q in s for q in negatives)
    )


def brief(cat, scene):
    keys = sorted(
        cat.groups[scene], key=lambda k: priority(cat.windows[k]), reverse=True
    )
    chosen = []
    for k in keys:
        if all(
            abs(cat.windows[k]["start"] - cat.windows[j]["start"]) > 4 for j in chosen
        ):
            chosen.append(k)
        if len(chosen) == 2:
            break
    return [
        scene,
        cat.scenes[scene][1].split("|内容")[0].split("地点：")[-1][:35],
        [
            [k, cat.windows[k]["action"][:105], cat.windows[k]["speech"][:52]]
            for k in chosen
        ],
    ]


def nominate(root, cat):
    root.mkdir(parents=True, exist_ok=True)
    g = Gateway(root)
    g.set_budget("pick-", 18, 210000)
    ids = sorted(cat.groups)
    parts = [ids[i : i + 56] for i in range(0, len(ids), 56)]

    def page(i, scenes):
        rows = [brief(cat, s) for s in scenes]
        allowed = {w[0] for row in rows for w in row[2]}
        prompt = (
            TASK
            + '下面是全库中的一页。请选源描述最可能是两个不同的人先后各有独立言语表演的连续原窗。优先双方面向彼此嘴部可辨、镜头能承接回话。区别“适合后配音”的推测和原片明确一人讲话后另一人讲话的迹象。只有一人有口型的、另一人只是看他、吃饭、在气泡里提问的降低优先级。返回 JSON {"ids":["窗号","窗号"],"why":"一句说明"}，最多3窗，允许空。'
            + compact(rows)
        )
        v = checked_json(
            g,
            "pick-page-" + str(i),
            prompt,
            lambda x: (
                isinstance(x.get("ids"), list)
                and len(x["ids"]) <= 3
                and all(k in allowed for k in x["ids"])
            ),
            limit=1500,
        )
        return {"scenes": scenes, "picks": v["ids"], "why": v.get("why", "")}

    with ThreadPoolExecutor(3) as ex:
        jobs = [ex.submit(page, i, b) for i, b in enumerate(parts)]
        records = [f.result() for f in jobs]
    save(root / "pages.json", records)
    picks = list(dict.fromkeys(k for p in records for k in p["picks"]))
    details = {}
    for k in picks:
        keys = cat.groups[k.split(":")[0]]
        i = keys.index(k)
        details[k] = {
            "area": cat.scenes[k.split(":")[0]][1].split("|内容")[0][:95],
            "neighbor": cat.rows(keys[max(0, i - 1) : i + 2]),
        }
    q = (
        TASK
        + '在全页提名中决定哪些先看原片。rank按两个不同发言者可见的可能性从高到低，至少6个（提名不足6个则全选），至多12。优先用原窗和相邻窗的动作证据，少依赖“可对话”标签；优先能辨认两张嘴或有不同人物明确分开的说话表演。尽量多样，别都选同一对造型。不要根据台词、皇室、一坐一站、身份训导筛。JSON {"rank":["窗号"],"why":"一句"}。'
        + compact(details)
    )

    def valid(v):
        ids = v.get("rank", [])
        return (
            min(6, len(picks)) <= len(ids) <= 12
            and len(set(ids)) == len(ids)
            and all(k in details for k in ids)
        )

    v = checked_json(g, "pick-order", q, valid, limit=1400)
    save(root / "rank.json", v)


if __name__ == "__main__":
    nominate(Path(sys.argv[1]), Catalog(read(Path(os.environ["VIDEO_CATALOG"]))))
