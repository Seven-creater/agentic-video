"""Select source scenes from catalog text; keep the source audio check outside the decision."""

import re

from omni_story.app.application.prompts.selection import CHOICE, DETAIL, REFERENCE
from omni_story.app.application.tools.actions import checked_json, compact
from omni_story.app.domain.catalog import terms
from omni_story.app.infrastructure.media import save, sha
from omni_story.app.infrastructure.model_gateway import Gateway
from omni_story.app.infrastructure.source_video import extract


def valid_ref(ref):
    scenes = ref["scenes"]
    if not scenes or len({s["id"] for s in scenes}) != len(scenes):
        return False
    for s in scenes:
        if (
            not s["roles"]
            or not set(s["roles"]) <= ref["role_key"].keys()
            or not s["queries"]
        ):
            return False
        if s["mode"] not in {"dialogue", "monologue", "narration", "action"}:
            return False
        if s["mode"] == "dialogue":
            if len({t[0] for t in s["turns"] if len(t) == 2}) < 2:
                return False
            if any(
                len(t) != 2 or t[0] == t[1] or not set(t) <= set(s["roles"])
                for t in s["turns"]
            ):
                return False
    return all(
        ref["gag"].get(k) for k in ("setup", "turn", "payoff", "carried_by_dubbing")
    )


def read_reference(root, video, gateway=None, clock=None):
    gateway = gateway if gateway is not None else Gateway(root)
    gateway.set_budget("reference", 2, 74000)
    prompt = REFERENCE
    speaker_ids = set()
    if clock is not None:
        cues = [(line["role"], line["out"], line["text"]) for line in clock["lines"]]
        speaker_ids = {role for role, _, _ in cues}
        prompt += "\n原声时钟已核对。请沿用以下发言角色代号，保留跨场关系：" + compact(
            cues
        )

    def validate(record):
        return valid_ref(record) and speaker_ids <= {
            role for scene in record["scenes"] for role in scene["roles"]
        }

    ref = checked_json(
        gateway, "reference", prompt, validate, [video], limit=1350, attempts=2
    )
    save(root / "参考任务.json", ref)
    return ref


# Search captions and actions in the full scene descriptions. Suggestions for later
# dubbing occur in a different catalog field and are never credited as actual speech.
PHRASES = (
    "发问",
    "询问",
    "追问",
    "反问",
    "问道",
    "回答",
    "答道",
    "回应道",
    "答复",
    "回话",
    "解释",
    "说道",
    "反驳",
    "商量",
    "争辩",
    "叮嘱",
    "劝说",
    "对话",
    "交谈",
)


def cards(cat, scene):
    words = terms(" ".join(scene["queries"]))
    ranked = []
    for sid in cat.groups:
        _, _, description = cat.scenes[sid][1].partition("|内容")
        pieces = [x for x in re.split("[。；;\n]", description) if x.strip()]

        def score(txt):
            match = sum(cat.weight.get(t, 1) for t in words & terms(txt))
            spoken = sum(w in txt for w in PHRASES)
            quoted = bool(re.search(r"[“「\x22].{2,40}?[”」\x22]", txt))
            return (spoken + int(quoted)) if scene["mode"] == "dialogue" else 0, match

        snippets = [
            (" ".join(pieces[i : i + 2]), score(" ".join(pieces[i : i + 2])))
            for i in range(len(pieces))
        ]
        if not snippets:
            continue
        support = max(
            snippets,
            key=lambda pair: (
                min(3, pair[1][0]) * 2 + min(4, pair[1][1] / 6),
                pair[1][1],
            ),
        )
        literal = max(snippets, key=lambda pair: pair[1][1])
        ranked.append((sid, support, literal))
    # Two recall channels prevent projected mood from crowding out strong source speech evidence.
    by_voice = sorted(ranked, key=lambda x: (x[1][1][0], x[1][1][1]), reverse=True)
    by_query = sorted(ranked, key=lambda x: x[2][1][1], reverse=True)
    rows = {}
    for voice, query in zip(by_voice, by_query):
        for row, i in ((voice, 1), (query, 2)):
            if row[0] not in rows:
                rows[row[0]] = row[i][0][:185]
        if len(rows) >= 28:
            break
    return rows


def source_range(cat, choices, row):
    first, last = row["first"], row["last"]
    if (
        not {first, last} <= choices[row["id"]]
        or first.split(":")[0] != last.split(":")[0]
    ):
        raise ValueError("原窗不属于该场候选")
    x, y = cat.windows[first], cat.windows[last]
    if (
        (x["source"], x["source_sha"]) != (y["source"], y["source_sha"])
        or x["start"] > y["start"]
        or x["end"] > y["end"]
        or y["end"] <= x["start"]
    ):
        raise ValueError("窗口必须同源且按时间正序")
    return x["source"], x["source_sha"], x["start"], y["end"]


def validate_plan(plan, ref, cat, choices):
    if [s["id"] for s in plan["scenes"]] != [
        s["id"] for s in ref["scenes"]
    ] or not plan["gag_bridge"]:
        return False
    cast = {}
    inverse = {}
    for row, scene in zip(plan["scenes"], ref["scenes"], strict=True):
        if row.get("gap"):
            continue
        source_range(cat, choices, row)
        if set(row["cast"]) != set(scene["roles"]):
            return False
        for role, actor in row["cast"].items():
            if (
                not actor
                or cast.setdefault(role, actor) != actor
                or inverse.setdefault(actor, role) != role
            ):
                raise ValueError("人物绑定发生变化或多人共用同一身份")
    return True


def pick(root, cat, ref, gateway=None):
    g = gateway if gateway is not None else Gateway(root)
    g.set_budget("text-", 5, 62000)
    pages = {s["id"]: cards(cat, s) for s in ref["scenes"]}
    save(root / "目录召回.json", pages)

    def valid(z):
        return [s["id"] for s in z["scenes"]] == list(pages) and all(
            isinstance(s["ranked"], list)
            and len(set(s["ranked"])) == len(s["ranked"]) <= 2
            and set(s["ranked"]) <= pages[s["id"]].keys()
            for s in z["scenes"]
        )

    shortlist = checked_json(
        g,
        "text-scenes",
        CHOICE + compact({"reference": ref, "source_scenes": pages}),
        valid,
        limit=1250,
        attempts=2,
    )
    save(root / "粗选.json", shortlist)
    menus = {}
    choices = {}
    for item in shortlist["scenes"]:
        sid = item["id"]
        menus[sid] = {
            k: [
                [
                    w,
                    cat.windows[w]["start"],
                    cat.windows[w]["end"],
                    cat.windows[w]["action"],
                    cat.windows[w]["speech"],
                ]
                for w in cat.groups[k]
            ]
            for k in item["ranked"]
        }
        choices[sid] = {w for k in item["ranked"] for w in cat.groups[k]}
    frozen = checked_json(
        g,
        "text-window",
        DETAIL
        + " 每窗列出源时间起止秒和说明。保留完整来回所需的连续范围。"
        + compact({"reference": ref, "ranking": shortlist, "original_windows": menus}),
        lambda z: validate_plan(z, ref, cat, choices),
        limit=1400,
        attempts=2,
    )
    export_plan(root, cat, choices, frozen)


def export_plan(root, cat, choices, frozen):
    save(root / "文字选材冻结.json", frozen)
    exports = []
    for idx, row in enumerate(frozen["scenes"]):
        if row.get("gap"):
            continue
        source, signature, a, b = source_range(cat, choices, row)
        media = extract(root, source, a, b, f"第{idx + 1}场_连续原片", False)
        exports.append(
            {
                "scene": row["id"],
                "first": row["first"],
                "last": row["last"],
                "source": source,
                "source_sha": signature,
                "start": a,
                "end": b,
                "file": media.name,
                "sha256": sha(media),
            }
        )
    save(root / "交付原片.json", exports)
