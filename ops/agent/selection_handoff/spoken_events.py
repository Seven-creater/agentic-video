"""Search adjacent catalog windows for source speech acts rather than possible dubbing uses."""

import os
import sys
from pathlib import Path

from action_io import checked_json, compact
from media_tools import read, save
from model_request import Gateway
from source_pool_search import Catalog
from visible_turn_search import TASK


def run(root, cat):
    words = (
        "提问",
        "发问",
        "追问",
        "询问",
        "问道",
        "反问",
        "回答",
        "应答",
        "答道",
        "反驳",
        "说完",
        "插话",
        "回话",
        "接话",
        "交谈",
        "对话",
        "开口",
        "说话",
        "发言",
        "道谢",
        "解释",
        "抱怨",
        "建议",
        "劝说",
        "拒绝",
        "轮流",
        "叫住",
    )
    rows = []
    for keys in cat.groups.values():

        def score(i, keys=keys):
            near = [cat.windows[k]["action"] for k in keys[max(0, i - 1) : i + 2]]
            hits = [{wd for wd in words if wd in txt} for txt in near]
            labels = set().union(*hits)
            return (
                len(labels) * 2
                + sum(bool(h) for h in hits)
                + 2 * sum(t in labels for t in words[:15])
            )

        i = max(range(len(keys)), key=score)
        s = score(i)
        if s >= 5:
            rows.append(
                (
                    s,
                    {
                        "id": keys[i],
                        "windows": [
                            [k, cat.windows[k]["action"][:165]]
                            for k in keys[max(0, i - 1) : i + 2]
                        ],
                    },
                )
            )
    rows.sort(key=lambda x: -x[0])
    rows = [v for _, v in rows[:75]]
    q = (
        TASK
        + '刚才有素材把一人开口、另一人听误标为交谈。现从所有窗口查“源角色实际做了什么”的相邻描述，重点看是否一人开口说出一个意思，另一人真的回答另一个意思，能否从镜头和动作分开。其它人在背景无妨，只要对话主体固定。选择最多6个不同场的原窗（可选相邻窗号），最有现场问答依据的排首位。不要以对白可后配为证，不需要追求原作情绪或特定身份。输出 JSON {"rank":["窗号"],"why":"简述第一选择的证据及需实看的疑点"}。'
        + compact(rows)
    )
    allowed = {k for row in rows for k, _ in row["windows"]}
    g = Gateway(root)
    g.set_budget("spoke-", 3, 80000)
    v = checked_json(
        g,
        "spoke-choose",
        q,
        lambda v: (
            1 <= len(v.get("rank", [])) <= 6 and all(k in allowed for k in v["rank"])
        ),
        limit=1500,
    )
    save(root / "speech-events.json", {"menu": rows, **v})


if __name__ == "__main__":
    run(Path(sys.argv[1]), Catalog(read(Path(os.environ["VIDEO_CATALOG"]))))
