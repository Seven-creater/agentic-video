"""Recall whole conversations by summaries and let GLM identify which adjoining raw window to watch."""

import os
import sys
from pathlib import Path

from action_io import checked_json, compact
from media_tools import read, save
from model_request import Gateway
from source_pool_search import Catalog, terms
from visible_turn_search import TASK


def run(root, cat):
    g = Gateway(root)
    g.set_budget("story-", 5, 100000)
    q = (
        TASK
        + '当前库是吉伊卡哇动画，单看可配音标签，常误收一路听的角色。现在想从场摘要中找原作里两个会真正说出台词的角色的往来。你自己提出多种高概率的演员组合和互动场合的检索词，考虑资料把名字写成外观（颜色、服装、持物、种族等）。不要使用旧答案。每组两人的关键词要分别给，不能都只写“白”或“角色”。另给高度可能发生完整交谈的情境关键词。JSON {pairs:[["一方外观或名字","另一方外观或名字"],...],situations:["词",...]}。建议8～16组。'
    )
    qs = checked_json(
        g,
        "story-cues",
        q,
        lambda x: (
            isinstance(x.get("pairs"), list)
            and all(
                isinstance(p, list)
                and len(p) == 2
                and all(isinstance(a, str) for a in p)
                for p in x["pairs"]
            )
            and x.get("situations")
        ),
        limit=1400,
    )
    scores = []
    for scene in cat.groups:
        text = cat.scenes[scene][1].split("|内容")[-1]
        frags = text.replace("。 ", "。").split("。")
        best = []
        for j in range(len(frags)):
            val = "。".join(frags[j : j + 2])
            toks = terms(val)

            def hit(w, toks=toks):
                return min(2, len(toks & terms(w)))

            pair = max((min(hit(a), hit(b)) for a, b in qs["pairs"]), default=0)
            plot = sum(bool(hit(w)) for w in qs["situations"])
            word = sum(
                w in val
                for w in (
                    "交流",
                    "商量",
                    "对话",
                    "交谈",
                    "问",
                    "招呼",
                    "介绍",
                    "指点",
                    "说明",
                    "说话",
                    "邀请",
                )
            )
            best.append((pair * 3 + min(5, plot) + min(4, word), val[:185]))
        if best:
            scores.append((max(best)[0], scene, max(best)[1]))
    scores.sort(key=lambda r: (-r[0], r[1]))
    rows = scores[:100]
    q = (
        TASK
        + '这次优先寻找演出原本就有两个角色交换成句台词的长一点的小场景，避免一位只用气泡/笑/点头/惊叫回复的组合。可以是脸没法看清但原声和对方应答很明确的工作交谈、商量、求助、面谈等。谁站谁坐不限。这是全库情节摘要召回，选3个最值得看连续原片的场，别用你看过的答案。JSON {scenes:["场号"],why:"一句"}。'
        + compact(rows)
    )
    allowed = {r[1] for r in rows}
    v = checked_json(
        g,
        "story-scenes",
        q,
        lambda x: (
            1 <= len(x.get("scenes", [])) <= 4
            and all(s in allowed for s in x["scenes"])
        ),
        limit=1400,
    )

    def group(s):
        keys = cat.groups[s]
        return [[k, cat.windows[k]["action"][:125]] for k in keys]

    prompt = (
        TASK
        + '从这些场的原窗和相邻窗描述挑出最值得核验的源位置，每场最多两个窗口。注意同场目录可能跨小故事，要以实际原片为准。两边都能独立说话比情绪与服装更重要。输出 JSON {rank:["原窗号"],why:"一句"}。'
        + compact({s: group(s) for s in v["scenes"]})
    )
    allowed = {k for s in v["scenes"] for k in cat.groups[s]}
    vv = checked_json(
        g,
        "story-windows",
        prompt,
        lambda z: (
            1 <= len(z.get("rank", [])) <= 6 and all(k in allowed for k in z["rank"])
        ),
        limit=1400,
    )
    save(root / "story-search.json", {"search": qs, "scenes": v, **vv})


if __name__ == "__main__":
    run(Path(sys.argv[1]), Catalog(read(Path(os.environ["VIDEO_CATALOG"]))))
