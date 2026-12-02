"""Adapt a reference to performances found in the whole library, before writing dialogue."""

import argparse
import json
import math
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from omni_story.library.media import sha256_file
from omni_story.library.state import write_json

from . import media
from .orchestrator import bind
from .recorded_edit import Decisions, checked_ids, rank
from .session import Session, digest
from .tools import Tools


def choose_ids(model, stage, task, payload, allowed, limit, requested_shots=None):
    def check(value):
        ids = value["ids"]
        if requested_shots is None:
            return checked_ids(ids, allowed, 1, min(limit, len(allowed)))
        owners = {
            k: site for site, options in allowed.items() for k, _ in options["unseen"]
        }
        checked_ids(ids, set(allowed) | owners.keys(), 1, limit)
        sites = list(dict.fromkeys(owners.get(k, k) for k in ids))
        requested_shots[:] = [k for k in ids if k in owners]
        return sites

    return model.ask(stage, task + ' 返回 {"ids":["输入中的编号"]}。', payload, check)


def scouting(s, tools, model):
    path = Path(tools.manifest["reference"])
    seconds = media.duration(path)
    count = max(1, math.ceil(seconds / 40))
    spans = [(i * seconds / count, (i + 1) * seconds / count) for i in range(count)]

    def watch(span):
        return media.view(
            s.root,
            tools.config,
            path,
            *span,
            "描述人物、地点、双方在做什么，哪一步关系发生变化。请标出看得见的动作依据和只靠声音的信息。简短回答。",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        views = list(pool.map(watch, spans))
    reference = tools.call("reference", {})

    def check(value):
        if (
            not value.get("main")
            or not value.get("roles")
            or not isinstance(value.get("beats"), list)
            or not value["beats"]
        ):
            raise ValueError("缺少主线、角色和各段观众要看懂的变化")
        return value

    brief = model.ask(
        "visual-brief",
        "把原片理解写成可替换道具的改编委托。main写核心关系，roles写主要人物的功能，beats按顺序写观众要看懂的变化，optional写可以省的支线与结尾。核心关系尽量压成少数可拍的阶段。返回含这些字段的JSON。",
        {
            "observations": [v["observation"] for v in views],
            "transcript": reference["transcript"],
        },
        check,
    )

    def adaptation(v):
        if (
            type(v.get("needs_joint")) is not bool
            or not v.get("main")
            or not isinstance(v.get("roles"), list)
            or not v["roles"]
            or not isinstance(v.get("beats"), list)
            or not v["beats"]
            or not isinstance(v.get("optional"), list)
        ):
            raise ValueError("需要main、roles、beats、optional及布尔值needs_joint")
        return v

    brief = model.ask(
        "adaptation-intent",
        '根据原片观察和创作者要求明确这一版优先级。只留下能独立成戏的主要关系、变化和必要角色；有可替代表演就不要求原事件复现，后面的支线按需舍弃。needs_joint表示核心互动需要当事双方和共同焦点在一镜内可见（与只有独白的片子有区别）。返回 {"main":"一句主线","roles":["必要角色"],"beats":["一段观众要懂的变化"],"optional":["可以省"],"needs_joint":true}。',
        {"original": brief, "request": s.get("creative_intent")},
        adaptation,
    )
    nominees = rank(model, tools.footage, brief)
    summaries = {
        row["id"]: tools.footage.scenes[row["id"]]["record"][:520] for row in nominees
    }
    shortlist = choose_ids(
        model,
        "compare-sites",
        "从全库各页提名里，挑三处最值得比较原画的地点。优先原片主要人物与相关物件能在同一镜头建立明确的空间关系、中后段有动作反馈可改变观众理解。文字有歧义也可送实看。",
        {"brief": brief, "nominees": nominees, "scenes": summaries},
        summaries,
        3,
    )
    out = {
        "brief": brief,
        "creative_intent": s.get("creative_intent"),
        "reference_views": [v["observation_id"] for v in views],
        "reference_sha256": tools.manifest["reference_sha256"],
        "library_size": len(tools.footage.scenes),
        "nominees": nominees,
        "shortlist": shortlist,
    }
    write_json(s.root / "scout.json", out)
    return out


def arguments():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("reference", "library", "server", "run"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument(
        "--intent", default="保住主要内容和观众能看懂的关系变化。次要段落按素材取舍。"
    )
    return p.parse_args()


def context(s, args):
    bind(s, args.reference, args.library, args.server, memory=False)
    if s.get("creative_intent") not in (None, args.intent):
        raise ValueError("续跑须保持同一创作委托")
    with s.db:
        s.put("creative_intent", args.intent)
    model = Decisions(s.root, args.server)
    os.environ["Z_AI_API_KEY"] = model.key
    return Tools(s), model


def source_rows(footage, sites):
    rows = {}
    for sid in sites:
        for i, src in enumerate(footage.parts(sid).values(), 1):
            rows[f"{sid}:{i}"] = src
    return rows


def filmstrip(root, cuts, sources):
    """Render only real source frames, keeping the exact same geometry for review and dubbing."""
    from .redub import checked_framing

    parts = []
    for cut in cuts:
        src = sources[cut["shot"]]
        n = cut["frames"]
        if cut["offset"] < 0 or cut["offset"] + n > math.floor(
            src["seconds"] * 30 + 1e-6
        ):
            raise ValueError("选段越过实际源画面")
        identity = [src["source_sha"], src["start"], cut["offset"], n]
        crop = ""
        if cut.get("framing"):
            x, y, size = checked_framing(cut["framing"])
            crop = f"crop=iw*{size}/100:ih*{size}/100:iw*{x}/100:ih*{y}/100,"
            identity.append(cut["framing"])
        token = digest(identity)
        folder = root / "picture-parts"
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / (token + ".mp4")
        if not dest.is_file():
            # Different catalog shots can refer to the same physical source frames.
            with TemporaryDirectory(dir=folder) as work:
                tmp = Path(work) / "part.mp4"
                media.ff(
                    "-ss",
                    src["start"] + cut["offset"] / 30,
                    "-i",
                    src["source"],
                    "-an",
                    "-vf",
                    crop
                    + "setpts=PTS-STARTPTS,fps=30,scale=960:540,setsar=1,format=yuv420p",
                    "-frames:v",
                    n,
                    "-c:v",
                    "libx264",
                    "-threads",
                    2,
                    "-crf",
                    17,
                    "-preset",
                    "veryfast",
                    tmp,
                )
                count = int(
                    media.run(
                        [
                            "ffprobe",
                            "-v",
                            "error",
                            "-select_streams",
                            "v",
                            "-show_entries",
                            "stream=nb_frames",
                            "-of",
                            "csv=p=0",
                            tmp,
                        ]
                    )
                )
                if count != n:
                    raise ValueError(f"{cut['shot']} 源段不足 {n} 帧")
                tmp.replace(dest)
        parts.append(dest)
    folder = root / "pictures" / digest([p.name for p in parts])
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "silent.mp4"
    if not path.is_file():
        with TemporaryDirectory(dir=folder) as work:
            temp = Path(work)
            # Source names are SHA-256 digests generated here, relative to the list.
            (temp / "parts.txt").write_text(
                "".join(f"file '../../../picture-parts/{p.name}'\n" for p in parts)
            )
            media.ff(
                "-f",
                "concat",
                "-safe",
                0,
                "-i",
                "parts.txt",
                "-an",
                "-c:v",
                "copy",
                "silent.mp4",
                cwd=temp,
            )
            (temp / "silent.mp4").replace(path)
    return path


def inspect_options(s, tools, model, scout, sites, sources, seen, feedback=None):
    fresh = {
        k: v for k, v in sources.items() if k.split(":")[0] in sites and k not in seen
    }
    if not fresh:
        return {}
    indices = {
        k: [v["seconds"], v["people"], v["action"], v["speech"]]
        for k, v in fresh.items()
    }

    def select(v):
        ids = checked_ids(v["ids"], fresh, 1, min(20, len(fresh)))
        if set(sites) & {k.split(":")[0] for k in fresh} != {
            k.split(":")[0] for k in ids
        }:
            raise ValueError("每个待核对场至少选一镜实看")
        return ids

    selected = model.ask(
        "look-for-performances",
        '决定实看片单。每处挑能比较场所、同框双方与核心物件、说者听者反应、互动能否发生变化的镜头。保留不够近但能解释关系的镜头。需要补选时优先未看过的关系镜、动作转折和收束。每处约4至6镜，最多20镜，返回 {"ids":["镜号"]}。',
        {
            "story": scout["brief"],
            "sites": sites,
            "inventory": indices,
            "review": feedback,
        },
        select,
    )
    if feedback and feedback.get("requested_shots"):
        selected = list(dict.fromkeys(feedback["requested_shots"] + selected))[:20]
    # Neighbouring clips are grouped for viewing; shot/time boundaries travel with the pixels.
    groups = []
    for sid in sites:
        pool = [k for k in selected if k.split(":")[0] == sid]
        pool.sort(key=lambda k: fresh[k]["start"])
        groups.extend(pool[i : i + 4] for i in range(0, len(pool), 4))

    def watch(keys):
        cuts = []
        spans = []
        cursor = 0
        for k in keys:
            n = min(180, math.floor(fresh[k]["seconds"] * 30 + 1e-6))
            cuts.append({"shot": k, "offset": 0, "frames": n})
            spans.append([k, round(cursor / 30, 2), round((cursor + n) / 30, 2)])
            cursor += n
        path = filmstrip(s.root, cuts, fresh)
        question = (
            "观察这组没有声音的源画面。按给定时间表逐镜写看得见的参与者外观、谁在什么位置、谁看谁、两者与物件是否同时可见、谁的口部确实活动、有什么动作或态度变化。区分群像和有对向互动的同框镜；不确定写不明。不要根据文字推演。每镜简短，写明哪个段内秒数最清楚。时间表"
            + json.dumps(spans, ensure_ascii=False)
        )
        ob = media.view(
            s.root, tools.config, path, 0, cursor / 30, question, silent=True
        )
        return keys, ob, cuts

    evidence = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        for keys, ob, cuts in pool.map(watch, groups):
            for key, cut in zip(keys, cuts):
                evidence[key] = {
                    "receipt": ob["observation_id"],
                    "group": keys,
                    "observation": ob["observation"],
                    "frames": cut["frames"],
                    "action": fresh[key]["action"],
                }
    return evidence


def evidence_packet(evidence):
    return {
        "clips": {
            k: [v["frames"], v["receipt"][:12], v["action"]]
            for k, v in evidence.items()
        },
        "views": {v["receipt"][:12]: v["observation"] for v in evidence.values()},
    }


def checked_board(v, evidence, sources, require_joint=True):
    cast = v["cast"]
    cuts = v["cuts"]
    if (
        not isinstance(cast, dict)
        or not cast
        or any(not isinstance(a, str) or not a.strip() for a in cast.values())
    ):
        raise ValueError("cast 应给出角色及确定的外观")
    if (
        not isinstance(cuts, list)
        or not 1 <= len(cuts) <= 32
        or not v.get("ending")
        or not isinstance(v.get("omit"), list)
    ):
        raise ValueError("需要有序剪点、收尾依据和省去的内容")
    used_events = []
    joint = []
    for i, c in enumerate(cuts):
        k = c["shot"]
        if (
            k not in evidence
            or type(c["offset"]) is not int
            or type(c["frames"]) is not int
            or c["offset"] < 0
            or c["frames"] < 9
            or c["offset"] + c["frames"] > evidence[k]["frames"]
        ):
            raise ValueError(
                f"第{i + 1}刀需要使用实际看过的源区间，offset、frames均为30fps段内整数"
            )
        if (
            c["kind"]
            not in ("relation", "speaker", "listener", "action", "reaction", "setting")
            or type(c.get("once", False)) is not bool
            or not c.get("visible")
            or not c.get("purpose")
            or not isinstance(c["roles"], list)
            or any(r not in cast for r in c["roles"])
        ):
            raise ValueError(f"第{i + 1}刀缺少可见人物和画面用途")
        if c["kind"] == "relation":
            if (
                len(set(c["roles"])) < 2
                or not isinstance(c.get("shared"), str)
                or not c["shared"].strip()
            ):
                raise ValueError("关系镜要说明同框双方与共同面向的物、任务或动作")
            joint.append(i)
        src = sources[k]
        a = round(src["start"] * 30) + c["offset"]
        b = a + c["frames"]
        if c.get("once"):
            used_events.append((i, src["source_sha"], a, b))
        if (
            i
            and cuts[i - 1]["shot"] == k
            and c["offset"] < cuts[i - 1]["offset"] + cuts[i - 1]["frames"]
        ):
            raise ValueError("相邻两刀倒放了刚演过的源帧")
    if require_joint and not joint:
        raise ValueError(
            "此关系戏至少要有一次经过实看的双方及共同焦点同框；缺素材应补选"
        )
    for index, source, start, end in used_events:
        for j, c in enumerate(cuts):
            raw = sources[c["shot"]]
            a = round(raw["start"] * 30) + c["offset"]
            if (
                j != index
                and raw["source_sha"] == source
                and a < end
                and start < a + c["frames"]
            ):
                raise ValueError(
                    "已完成的一次性动作不能重复播放；请选稳定回应或其他机位"
                )
    return v


def fit_observed_cuts(cuts, evidence, sources):
    """Intersect the proposed cuts with observed frames; never invent a replacement shot."""
    kept = []
    trims = []
    played = []
    for index, cut in enumerate(cuts, 1):
        key = cut["shot"]
        offset, length = cut["offset"], cut["frames"]
        if type(offset) is not int or type(length) is not int or length < 1:
            raise ValueError(f"第{index}刀入帧和帧数需要用整数")
        source = sources[key]
        origin = round(source["start"] * 30)
        start = origin + max(offset, 0)
        stop = origin + min(offset + length, evidence[key]["frames"])
        # An adjacent repeat, or a replay of an already completed event, provides
        # no new performance. Keep only the remaining continuous tail of the cut.
        for j, (src, a, b, once) in enumerate(played):
            if (
                src == source["source_sha"]
                and start < b
                and a < stop
                and (once or cut.get("once") or j == len(played) - 1)
            ):
                start = max(start, b)
        if stop - start < 9:
            trims.append(
                {
                    "proposed_cut": index,
                    "shot": key,
                    "result": "omitted",
                    "reason": "已看范围内没有足够的新帧",
                }
            )
            continue
        if start - origin != offset or stop - start != length:
            trims.append(
                {
                    "proposed_cut": index,
                    "shot": key,
                    "result": "trimmed",
                    "requested": [offset, offset + length],
                    "used": [start - origin, stop - origin],
                }
            )
        kept.append({**cut, "offset": start - origin, "frames": stop - start})
        played.append((source["source_sha"], start, stop, cut.get("once", False)))
    return kept, trims


def draft_board(model, brief, evidence, sources, notes):
    # Keep the provider reply small. A row is expanded to named fields before time and
    # identity checks, and expanded boards are used by every downstream consumer.
    fields = (
        "shot",
        "offset",
        "frames",
        "kind",
        "roles",
        "shared",
        "visible",
        "purpose",
        "once",
    )

    def validate(value):
        rows = value["cuts"]
        if not isinstance(rows, list):
            raise TypeError("cuts应为行数组")
        cuts = []
        for i, raw in enumerate(rows, 1):
            if not isinstance(raw, list):
                raise TypeError("每刀按约定顺序填写九栏")
            row = raw[1:] if len(raw) == len(fields) + 1 and raw[0] == i else raw[:]
            if (
                row
                and isinstance(row[-1], str)
                and row[-1].lower() in ("true", "false")
            ):
                row[-1] = row[-1].lower() == "true"
            # Models sometimes combine the last two descriptions. Preserve their
            # exact words for both fields; the silent viewer still checks the claim.
            if (
                len(row) == len(fields) - 1
                and isinstance(row[-2], str)
                and type(row[-1]) is bool
            ):
                row.insert(-1, row[-2])
            if len(row) != len(fields):
                raise ValueError("每刀九栏，首栏是素材库镜号")
            if isinstance(row[0], str) and row[0].startswith(f"{i}/"):
                row[0] = row[0][len(str(i)) + 1 :]
            if not isinstance(row[0], str) or row[0] not in evidence:
                raise ValueError(f"第{i}刀首栏须填clips里的真实镜号，收到 {row[0]!r}")
            cuts.append(dict(zip(fields, row, strict=True)))
        cuts, trims = fit_observed_cuts(cuts, evidence, sources)
        board = {**value, "cuts": cuts, "source_adjustments": trims}
        return checked_board(board, evidence, sources, brief["needs_joint"])

    return model.ask(
        "cut-from-evidence",
        "用实看过的素材排一条连贯无声片，给随后配音留自然的说听节奏。先定演员，把同框双方及共同焦点交代清楚，交易戏要能看到双方与货品。"
        "让下一刀的行动回应上一刀，引出怀疑或本片所需的关系变化，最后收在有表演的一拍。不要把陪同者算成当事人。"
        "相邻场可用相同演员，注意空间。稳定的说话近景可复用，同一动作只完成一次。次要段落有缺口就舍去。修订时可用新素材换掉引起误读的镜头。"
        "只写紧凑JSON，不写台词。cast为角色到固定外观的字典，ending一句，omit为省掉的内容列表，cuts为行数组。每行依序九栏："
        "[镜号,段内入帧,帧数,类型,[同框的剧情角色],同框共同焦点,可见动作,剪辑用途,一次性动作布尔值]。"
        "类型选relation/speaker/listener/action/reaction/setting，共同焦点可空，末三处文字各用短语。"
        "每秒30帧，入帧+帧数不超过clips中给出的已核实帧数。避免把时间用在无变化的重复画面上。",
        {
            "brief": brief,
            "observed": evidence_packet(evidence),
            "previous_review": notes,
        },
        validate,
        budget=3400,
    )


def review_picture(s, tools, model, path, brief, expected_cast):
    question = (
        "你是第一次看片的观众，只看匿名无声画面。按开头、中段、结尾，谁跟谁围绕什么在做什么？"
        "哪些可见行动或反应让关系发生了变化？请写时间和画面证据。对角色身份、情绪、是否出现意见分歧没把握就直说，不要读字或补写剧情。"
    )
    sections = max(1, math.ceil(media.duration(path) / 35))
    span = media.duration(path) / sections
    obs = [
        media.view(
            s.root,
            tools.config,
            path,
            i * span,
            (i + 1) * span,
            question,
            silent=True,
            masks=[{"x": 0.12, "y": 0.81, "w": 0.76, "h": 0.175}],
        )
        for i in range(sections)
    ]

    def check(v):
        if any(
            type(v.get(k)) is not bool for k in ("relationship", "interaction", "turn")
        ):
            raise ValueError("三项均返回JSON布尔值")
        if not v.get("evidence") or not v.get("missing"):
            raise ValueError("说明依据和缺口；全部清楚时缺口填无")
        return v

    criteria = (
        "你只按盲看记录核对。relationship表示观众描述的当事人身份关系与预期相符；interaction表示观众看到了双方围绕同一物件或任务的互动；turn表示实际看出了对应主要关系的变化或冲突，单独一次惊讶、地点转换或普通开心不算。"
        if brief.get("needs_joint")
        else "按盲看记录核对。relationship看主要人物和处境能否辨认，interaction看人物与空间、物件或任务间的实际行动，turn看委托需要的变化或收束。"
    )
    assessed = model.ask(
        "compare-blind-account",
        criteria
        + '不要因记录没提到逐字台词或确切物件而扣分。不能从盲看记录确认则填false。返回 {"relationship":true,"interaction":true,"turn":true,"evidence":"逐项指出盲看中的具体证据","missing":"需要补什么可见画面"}。',
        {
            "brief": brief,
            "fixed_actors": expected_cast,
            "blind_accounts": [o["observation"] for o in obs],
        },
        check,
    )
    return {**assessed, "blind": obs, "sha256": sha256_file(path)}


def supported_story(model, request, brief, evidence, trials):
    def validate(value):
        if (
            not isinstance(value["beats"], list)
            or not value["beats"]
            or not value["ending"]
        ):
            raise ValueError("需要有可见依据的段落和最后一拍")
        for beat in value["beats"]:
            if not beat["seen"] or not beat["function"]:
                raise ValueError("每段写清看见什么，以及它能表达什么")
            checked_ids(beat["shots"], evidence, 1, len(evidence))
        if not isinstance(value["omit"], list):
            raise TypeError("列出素材撑不住的段落")
        return value

    return model.ask(
        "adapt-to-visible-performances",
        "前三条无声片仍有误读。回到创作者真正要求的主线，先判断素材能演哪几拍。根据实际观测选能衔接的动作与反应，"
        "让当事人、共同焦点、疑问或其他目标变化能用画面读出。允许同一对人的相邻场或复用稳定回应，核对外观与站位。"
        "有歧义的表情不能单独证明相互敌意；无合适表演时提前收在最后一个有依据的动作，不能杜撰事故或新人物。"
        "不必重复原参考的具体动作、道具、后场和句数。不要写台词。"
        '返回 {"beats":[{"shots":["实看镜号"],"seen":"谁对谁做什么","function":"这一拍能表达什么"}],"ending":"有表演的最后一拍","omit":["省去的内容"]}。',
        {
            "creator": request,
            "roles": brief["roles"],
            "evidence": evidence_packet(evidence),
            "misreadings": [t["review"]["missing"] for t in trials],
        },
        validate,
    )


def adapt_pictures(s, tools, model, scout):
    sources = source_rows(tools.footage, scout["shortlist"])
    evidence = {}
    trials = []
    feedback = None
    sites = scout["shortlist"]
    for turn in range(3):
        if trials:
            # Re-open physical source options (same scene, neighbours and other full-library nominees).
            previous_sites = {
                c["shot"].split(":")[0] for c in trials[-1]["board"]["cuts"]
            }
            scope = list(
                dict.fromkeys(
                    sorted(previous_sites)
                    + [
                        n["scene"]
                        for sid in sorted(previous_sites)
                        for n in tools.footage.neighbors(sid)
                    ]
                    + [r["id"] for r in scout["nominees"]]
                )
            )
            sources.update(source_rows(tools.footage, scope))
            available = {
                sid: {
                    "summary": tools.footage.scenes[sid]["record"][:320],
                    "unseen": [
                        [k, v["action"][:85]]
                        for k, v in sources.items()
                        if k.split(":")[0] == sid and k not in evidence
                    ][:18],
                }
                for sid in scope
            }
            available = {k: v for k, v in available.items() if v["unseen"]}
            if not available:
                break
            if len(trials) >= 2:
                checks = ("relationship", "interaction", "turn")
                earlier, latest = trials[-2:]
                earlier_sites = {
                    c["shot"].split(":")[0] for c in earlier["board"]["cuts"]
                }
                stalled = earlier_sites == previous_sites and any(
                    not earlier["review"][k] and not latest["review"][k] for k in checks
                )
                alternate = {
                    k: v for k, v in available.items() if k not in previous_sites
                }
                if stalled and alternate:
                    available = alternate
                    feedback = {
                        **feedback,
                        "search_reason": "同一场景补看后仍有同一处误读，比较其他场景的一整套表演；保留同一组当事人。只需要等价的可见变化，不用复现原片具体道具或动作。",
                    }
            requested = []
            sites = choose_ids(
                model,
                "reopen-search",
                "盲看没看懂，需要重新查原素材。选1至2处实际有未看镜头的地点去补证据。优先同组演员的互动、听者和清楚的转折；必要时选另一个全库入围地点。",
                {"need": feedback, "available": available},
                available,
                2,
                requested,
            )
            if requested:
                feedback = {**feedback, "requested_shots": requested}
        extra = inspect_options(
            s, tools, model, scout, sites, sources, evidence, feedback
        )
        evidence.update(extra)
        write_json(s.root / "observed-sources.json", evidence)
        board = draft_board(model, scout["brief"], evidence, sources, feedback)
        path = filmstrip(s.root, board["cuts"], sources)
        verdict = review_picture(s, tools, model, path, scout["brief"], board["cast"])
        trial = {
            "board": board,
            "picture": str(path),
            "review": verdict,
            "new_sources": list(extra),
            "search_sites": sites,
        }
        trials.append(trial)
        write_json(s.root / f"picture-pass-{turn + 1}.json", trial)
        if all(verdict[k] for k in ("relationship", "interaction", "turn")):
            break
        feedback = {
            "missing": verdict["missing"],
            "blind": verdict["evidence"],
            "actual_storyboard": board,
        }

    if len(trials) == 3 and not all(
        trials[-1]["review"][k] for k in ("relationship", "interaction", "turn")
    ):
        request = s.get("creative_intent")
        support = supported_story(model, request, scout["brief"], evidence, trials)
        feasible = {
            "main": request or scout["brief"]["main"],
            "roles": scout["brief"]["roles"],
            "beats": support["beats"],
            "optional": support["omit"],
            "needs_joint": scout["brief"]["needs_joint"],
        }
        board = draft_board(
            model, feasible, evidence, sources, {"ending": support["ending"]}
        )
        path = filmstrip(s.root, board["cuts"], sources)
        verdict = review_picture(s, tools, model, path, scout["brief"], board["cast"])
        trial = {
            "board": board,
            "picture": str(path),
            "review": verdict,
            "new_sources": [],
            "search_sites": [],
            "supported_story": support,
        }
        trials.append(trial)
        write_json(s.root / "picture-pass-4.json", trial)

    def score(t):
        v = t["review"]
        return (
            sum(v[k] for k in ("relationship", "interaction", "turn")),
            v["relationship"],
            v["turn"],
        )

    best = max(trials, key=score)
    finalists = {str(i): t for i, t in enumerate(trials, 1) if score(t) == score(best)}
    if len(finalists) > 1:
        pick = choose_ids(
            model,
            "compare-unresolved-cuts",
            "从同分的实际静音盲看记录里选更能表现创作意图的一版。交易和答话要看到当事人及共同焦点，关系变化可以比原片克制，以能指出具体动作的一版优先。只能按观众实际看见的判断。若均有缺口，仍须保留相应未通过项。",
            {
                "creative_request": s.get("creative_intent"),
                "blind_accounts": {
                    i: [o["observation"] for o in t["review"]["blind"]]
                    for i, t in finalists.items()
                },
            },
            finalists,
            1,
        )
        best = finalists[pick[0]]
    selection = {
        "selected": trials.index(best) + 1,
        "unresolved": [
            k for k in ("relationship", "interaction", "turn") if not best["review"][k]
        ],
        "trials": [
            {
                "search_sites": t["search_sites"],
                "new_sources": t["new_sources"],
                "review": t["review"],
            }
            for t in trials
        ],
        **best,
    }
    write_json(s.root / "selected-picture.json", selection)
    return selection


def run_picture(s, tools, model):
    scout = scouting(s, tools, model)
    return adapt_pictures(s, tools, model, scout)


def checked_script(value, board):
    cast = board["cast"]
    voices = value["voices"]
    cues = value["cues"]
    cuts = board["cuts"]
    if set(voices) != set(cast) or any(
        v not in {"Kai", "Moon", "Serena", "Cherry", "Ethan"} for v in voices.values()
    ):
        raise ValueError("为每位角色从给定预设选音色")
    if len(cast) <= 5 and len(set(voices.values())) != len(cast):
        raise ValueError("不同角色应可从声音区分")
    if not isinstance(cues, list) or not cues:
        raise ValueError("需要可说出口的台词")
    prev = 0
    for cue in cues:
        a, b = cue["first"], cue["last"]
        if type(a) is not int or type(b) is not int or not prev < a <= b <= len(cuts):
            raise ValueError("first、last为连续画面刀号，按时间排列，不得重叠")
        if (
            cue["role"] not in cast
            or not isinstance(cue["text"], str)
            or not cue["text"].strip()
        ):
            raise ValueError("台词须绑定已选演员")
        prev = b
    return value


def script_slots(value, board):
    ordered = value["by_cut"]
    if not isinstance(ordered, dict) or not ordered:
        raise ValueError("by_cut需要以真实刀号为键，可跳过留白的刀")
    cues = []
    for key, row in ordered.items():
        if not isinstance(key, str) or not key.isdecimal() or key != str(int(key)):
            raise ValueError("by_cut的键须为画面中的刀号")
        start = int(key)
        cues.append(
            {
                "first": start,
                "last": row.get("through", start),
                "role": row["role"],
                "text": row["text"],
            }
        )
    cues.sort(key=lambda c: c["first"])
    return checked_script({"voices": value["voices"], "cues": cues}, board)


def dub_picture(s, model, scout, selected, args):

    import numpy as np

    from omni_story.library.audio_render import SAMPLE_RATE, _wav

    board = selected["board"]
    cuts = board["cuts"]
    starts = [0]
    for c in cuts:
        starts.append(starts[-1] + c["frames"])
    rows = [
        {
            "cut": i,
            "visible": c["visible"],
            "purpose": c["purpose"],
            "roles": c["roles"],
            "kind": c["kind"],
            "seconds": round(c["frames"] / 30, 2),
            "suggested_characters": max(1, int(c["frames"] / 30 * 3.5)),
        }
        for i, c in enumerate(cuts, 1)
    ]
    if not os.environ.get("DASHSCOPE_API_KEY"):
        os.environ["DASHSCOPE_API_KEY"] = json.loads(
            args.server.with_name("credentials.json").read_text()
        )["DASHSCOPE_API_KEY"]
    retry = None
    for _ in range(5):
        script = model.ask(
            "write-to-visible-slots",
            "现在才写剧本。依据已经剪好且已静音检验的画面，创作自然、口语化的中文对白。按当前能看见的人物、物件和行动改写原片的节奏，保留委托的主要变化；有问答时让双方的短句能接得住；不声称画面刚发生未出现的动作。收在有表演的一拍。无须填满画面，不规定句数，允许停顿；同一句可以跨连续多刀。充分利用可用说话时间，别塞长句。按每秒约3.5至4个汉字预留表演时间，短镜优先合并；台词只写实际要读的话，不写角色名、括号及舞台指令。"
            "按无声观众确实看见的动作来写。导演的设想若与观众描述冲突，以可见动作和站位为准。可以把问答配成试探，不可凭台词宣布画面没有的行动或后果。说话尽量对着相应演员的开口或对方的聆听，群像中不要把陪同者算成说话人。"
            "每刀最多起一句，不需要每刀开口。只在适合开口的刀号写短句，同一个刀号不能写两次。如果turn未过，收在可以看得见的疑问、迟疑或沉默。一句质问不等于画面已经证明有假，避免宣布未演出的后果。实测超长时缩短相应句。"
            '返回 {"voices":{"角色":"Ethan/Moon/Kai/Cherry/Serena中一个"},"by_cut":{"起始刀号":{"role":"角色","text":"短句"}}}。若一句跨刀，可在该句增加整数through表示末刀；其中间不能起另一句。',
            {
                "story": scout.get("creative_intent") or scout["brief"],
                "actors": board["cast"],
                "creative_request": scout.get("creative_intent"),
                "silent_viewer": [
                    o["observation"] for o in selected["review"].get("blind", [])
                ],
                "turn": selected["review"].get("turn"),
                "uncertain": selected["review"].get("missing"),
                "locked_picture": rows,
                "ending": board["ending"],
                "omissions": board["omit"],
                "length_feedback": retry,
            },
            lambda v: script_slots(v, board),
        )
        edit = {
            "cast": {r: {"voice": v} for r, v in script["voices"].items()},
            "lines": script["cues"],
        }
        speech = media.dub_lines(s.root, edit, {})
        over = []
        for i, (cue, voice) in enumerate(zip(script["cues"], speech)):
            span = (starts[cue["last"]] - starts[cue["first"] - 1]) / 30
            if voice["seconds"] > span * 1.12:
                over.append(
                    [i + 1, cue["text"], round(voice["seconds"], 2), round(span, 2)]
                )
        if not over:
            break
        retry = {
            "previous": script,
            "overlong_measured_seconds_and_allowed_seconds": over,
        }
    else:
        raise ValueError("实测配音仍放不下已选画面；未截断台词")
    folder = (
        s.root
        / "dub"
        / digest([script, selected["review"]["sha256"], [v["sha256"] for v in speech]])
    )
    folder.mkdir(parents=True, exist_ok=True)
    mix = np.zeros(starts[-1] * (SAMPLE_RATE // 30), np.float32)
    captions = []
    for i, (cue, line) in enumerate(zip(script["cues"], speech)):
        a = starts[cue["first"] - 1]
        b = starts[cue["last"]]
        n = (b - a) * (SAMPLE_RATE // 30)
        tempo = max(1, line["seconds"] / (n / SAMPLE_RATE))
        pcm = media.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                line["path"],
                "-af",
                f"atempo={tempo:.8f}" if tempo > 1 else "anull",
                "-f",
                "f32le",
                "-ar",
                SAMPLE_RATE,
                "-ac",
                1,
                "-",
            ]
        )
        audio = np.frombuffer(pcm, dtype="<f4")
        if len(audio) > n:
            # atempo uses overlapping windows. Keep the actual full utterance within its cue.
            audio = np.interp(
                np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio
            ).astype(np.float32)
        start = a * (SAMPLE_RATE // 30) + min(
            int(0.09 * SAMPLE_RATE), (n - len(audio)) // 2
        )
        mix[start : start + len(audio)] = audio
        captions.append(
            (
                start // (SAMPLE_RATE // 30),
                math.ceil((start + len(audio)) / (SAMPLE_RATE // 30)),
                cue["text"],
            )
        )
        cue.update(
            start_frame=a,
            end_frame=b,
            speech_start_sample=start,
            speech_samples=len(audio),
            tempo=round(tempo, 4),
        )
    wav = folder / "dialogue.wav"
    _wav(wav, np.repeat(mix[:, None], 2, axis=1))
    if abs(media.duration(wav) - starts[-1] / 30) > 1 / SAMPLE_RATE:
        raise ValueError("新配音样本数与锁定画面不一致")
    (folder / "captions.ass").write_text(media.ass_text(captions))
    film = folder / "film.mp4"
    media.ff(
        "-i",
        selected["picture"],
        "-i",
        wav,
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-movflags",
        "+faststart",
        folder / "film.part.mp4",
    )
    (folder / "film.part.mp4").replace(film)
    media.ff("-xerror", "-i", film, "-f", "null", "-")
    result = {
        "path": str(film),
        "sha256": sha256_file(film),
        "frames": starts[-1],
        "seconds": starts[-1] / 30,
        "script": script,
        "captions": str(folder / "captions.ass"),
        "picture_sha256": selected["review"]["sha256"],
        "unresolved": [
            k
            for k in ("relationship", "interaction", "turn")
            if not selected["review"][k]
        ],
        "speech": speech,
    }
    write_json(s.root / "visual-story-result.json", result)
    return result


def main():
    args = arguments()
    with Session(args.run) as s, s.lock("visual-story"):
        tools, model = context(s, args)
        result_path = s.root / "visual-story-result.json"
        if result_path.exists():
            result = json.loads(result_path.read_text())
            if sha256_file(result["path"]) != result["sha256"]:
                raise ValueError("交付文件与回执指纹不同")
            return result
        selected_path = s.root / "selected-picture.json"
        if selected_path.exists():
            selected = json.loads(selected_path.read_text())
            if sha256_file(selected["picture"]) != selected["review"]["sha256"]:
                raise ValueError("本次配音须绑定静音复看过的画面")
        else:
            selected = run_picture(s, tools, model)
        scout = json.loads((s.root / "scout.json").read_text())
        return dub_picture(s, model, scout, selected, args)


if __name__ == "__main__":
    main()
