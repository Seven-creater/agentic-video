"""Single-GLM production entry for remaking a reference with its dialogue track locked."""

import argparse
import math
import os
import shutil
import subprocess
import sys
import time
from copy import deepcopy
from pathlib import Path

from action_io import (
    UnresolvedDraft,
    compact,
    fn,
    interrupted_action,
    native_action,
    review_scope,
    run_lock,
)
from fixed_dialogue_media import digest, excerpt, load_inputs, render
from fixed_dialogue_receipts import (
    accepted_attempt,
    errors_for_next_decision,
    read_outcomes,
)
from fixed_dialogue_timeline import (
    FRAME,
    POS,
    TEXT,
    anchors,
    array,
    audio_assembly,
    edit_picture,
    fail,
    from_audio_anchors,
    mapping,
    obj,
    scopes,
    subtract,
    timeline_tools,
)
from media_tools import read, save, sha
from model_request import Gateway
from request_budget import BudgetExceeded

from omni_story.agent import experience
from omni_story.agent.footage import terms
from omni_story.agent.tool_contract import call_receipts

METHOD = (
    "先确认谁开口谁接话，给关系变化保留衔接。说话近景可以复用；一次性动作和明显回到起始姿态尽量少重复。"
    "原声音轨连续。一句可拆给不同画面，无声段也要安排。若某个说者素材很短，可在同一说者的可循环近景之间切换，"
    "或让听者短暂反应。核查上次改动涉及的问答和邻镜。"
)
STOP = fn(
    "stop",
    "主动交片或如实报缺。completed需当前版本的带声复看，incomplete可保留尚未解决的缺口。",
    {"status": {"type": "string", "enum": ["completed", "incomplete"]}, "reason": TEXT},
)
CAPTURE = fn(
    "identify_reference",
    "按连续时空和对话关系归纳叙事场景。近景、反打或换景别仍可属于同一场。记录人物连续、对白顺序和转折。按给定分句逐个写实际发言者的角色名。",
    {
        "scenes": array(
            obj(place=TEXT, participants=array(TEXT), first_line=POS, last_line=POS)
        ),
        "story_change": obj(
            initial_meaning={
                **TEXT,
                "minLength": 4,
                "description": "用一句话说清开头人物表面上在谈什么",
            },
            final_meaning={
                **TEXT,
                "minLength": 4,
                "description": "说明最后一句让观众领会什么；情节平稳时写具体落点",
            },
            evidence_line=POS,
        ),
        "speakers": array(TEXT),
    },
)
OBSERVE = fn(
    "record_source",
    "按源片绝对帧记录画面中人物外观、动作、真正说话者/听者及证据。允许不确定。",
    {
        "scene": TEXT,
        "windows": array(obj(actor=TEXT, start=FRAME, end=POS, observation=TEXT)),
    },
)
CHECK = fn(
    "record_review",
    "记录实际看片和说者判读。start_s、end_s 都是相对于这段附件开头的秒数，工具负责换算。只给有具体质量问题的区间。",
    {
        "heard_and_seen": TEXT,
        "audio_evidence": {
            "type": "string",
            "enum": ["heard_media", "reference_clock_only", "uncertain"],
            "description": "当前附件中真正听见内容、只能引用已校验的原声时间线，或无法判定。",
        },
        "quality": {"type": "string", "enum": ["usable", "needs_work", "uncertain"]},
        "findings": {
            "type": "array",
            "items": obj(
                start_s={"type": "number", "minimum": 0},
                end_s={"type": "number", "exclusiveMinimum": 0},
                detail=TEXT,
            ),
            "maxItems": 16,
        },
    },
)
SKILL = fn("read_skill", "按需读取固定对白剪辑方法和匹配本任务的已验证经验。", {})
SEARCH = fn(
    "search_pool",
    "在本次允许使用的中文素材描述中查候选，命中是文字线索，返回可看连续原片的范围。",
    {"query": TEXT},
)


def initial(inputs, snapshot, options):
    return {
        "signature": digest([inputs, snapshot, options]),
        "revision": 0,
        "reference": None,
        "cast": {},
        "observations": [],
        "cuts": [],
        "pending": [],
        "review": [],
        "watch": None,
        "events": [],
        "skill": None,
        "search": None,
        "stage": "active",
        "movie": None,
        "opened": time.time(),
        "feedback": [],
    }


def review_frames(rows, a, b):
    findings = []
    for n, row in enumerate(rows):
        l, r = row["start_s"], row["end_s"]
        if not 0 <= l < r or r > (b - a) / 30 + 0.017:
            fail(
                ["findings", n],
                f"这段附件时长{(b - a) / 30:.3f}秒，请按附件从0秒起报。",
            )
        start = min(b - 1, a + math.floor(l * 30 + 1e-8))
        end = min(b, max(start + 1, a + math.ceil(r * 30 - 1e-8)))
        findings.append({**row, "start": start, "end": end})
    return findings


def pending_review(state):
    # Earlier versions could accept a usable verdict with open defects.
    legacy = []
    for review in state["review"]:
        if review["revision"] != state["revision"] or "range" not in review:
            continue
        legacy = subtract(legacy, *review["range"])
        if review["quality"] == "usable":
            legacy.extend([f["start"], f["end"]] for f in review["findings"])
    return scopes(state["pending"] + legacy)


def read_action(name, value, s, inputs):
    total = inputs["total"]
    if name == "identify_reference" and len(value["speakers"]) != len(inputs["lines"]):
        fail(["speakers"], f"时钟有{len(inputs['lines'])}句，请逐句提供发言者")
    if name == "identify_reference":
        if not 1 <= value["story_change"]["evidence_line"] <= len(inputs["lines"]):
            fail(["story_change", "evidence_line"], "请引用实际分句序号")
        next_line = 1
        for n, scene in enumerate(value["scenes"]):
            a, b = scene["first_line"], scene["last_line"]
            if a != next_line or b < a or b > len(value["speakers"]):
                fail(["scenes", n], "按叙事场次连续覆盖对白序号，每句归属一场")
            if not set(value["speakers"][a - 1 : b]).issubset(scene["participants"]):
                fail(
                    ["scenes", n, "participants"],
                    "该场应包含对应台词的发言人，沿用 speakers 中的角色名",
                )
            next_line = b + 1
        if next_line != len(value["speakers"]) + 1:
            fail(["scenes"], "场次应覆盖所有对白")
    if name == "record_source":
        a, b = s["watch"]["range"]
        for i, w in enumerate(value["windows"]):
            if not a <= w["start"] < w["end"] <= b:
                fail(["windows", i], f"附件对应源帧 [{a},{b})，使用该范围的绝对帧")
    if name in ("bind_cast", "correct_cast"):
        roles = set(s["reference"]["speakers"])
        actors = {w["actor"] for o in s["observations"] for w in o["windows"]}
        bindings = value["bindings"]
        if (
            name == "correct_cast"
            and {x["role"]: x["actor"] for x in bindings} == s["cast"]
        ):
            fail(["bindings"], "与当前绑定一致，无需重复改选角")
        if len(bindings) != len(roles) or {r["role"] for r in bindings} != roles:
            fail(["bindings"], f"每个参考发言角色绑定一次：{sorted(roles)}")
        if any(r["actor"] not in actors for r in bindings) or len(
            {r["actor"] for r in bindings}
        ) != len(roles):
            fail(["bindings"], f"为不同角色使用已观察到的不同外观名：{sorted(actors)}")
    if name in ("watch_source", "watch_cut"):
        bound = (
            total
            if name == "watch_cut"
            else inputs["sources"][value["source"]]["frames"]
        )
        if not 0 <= value["start"] < value["end"] <= bound:
            fail(["range"], f"合法范围 [0,{bound})")
    if name == "record_review":
        a, b = s["watch"]["range"]
        review_frames(value["findings"], a, b)
        if value["quality"] == "usable" and value["findings"]:
            fail(
                ["findings"],
                "需修区间与可交付结论冲突。若保留这些问题，请选 needs_work 或 uncertain；可接受的观察写在 heard_and_seen。",
            )
        if value["quality"] != "usable" and not value["findings"]:
            fail(["findings"], "请定位阻碍交付的成片区间")
    if (
        name == "stop"
        and value["status"] == "completed"
        and (
            not s["cuts"]
            or pending_review(s)
            or not any(r["revision"] == s["revision"] for r in s["review"])
        )
    ):
        fail(
            ["status"],
            f"当前版尚需带声复看 {pending_review(s)}；能改则改，达不到可提交incomplete",
        )


def menu(s, inputs, options):
    sources = inputs["sources"]
    if not s["reference"]:
        return [CAPTURE]
    if s["watch"]:
        return [OBSERVE if s["watch"]["kind"] == "source" else CHECK]
    tools = [
        fn(
            "watch_source",
            "看或补看一段连续原片及原声。start/end为源片绝对帧，出点不含。",
            {
                "source": {"type": "string", "enum": list(sources)},
                "start": FRAME,
                "end": POS,
            },
        ),
        STOP,
    ]
    if len(sources) > 1:
        tools.append(SEARCH)
    if len(s["observations"]) > 2:
        tools.append(
            fn(
                "recall_evidence",
                "读取指定观察编号的完整源画面证据。",
                {
                    "index": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": len(s["observations"]),
                    }
                },
            )
        )
    if options["skill"] and s["skill"] is None:
        tools.append(SKILL)
    if s["observations"]:
        tools.append(
            fn(
                "correct_cast" if s["cast"] else "bind_cast",
                "确定参考发言人与源演员；仅在证据推翻旧选角时显式纠正。角色更正触发全片复查。",
                {"bindings": array(obj(role=TEXT, actor=TEXT, basis=TEXT))},
            )
        )
    if s["cast"]:
        if not s["cuts"]:
            tools.append(audio_assembly(sources, inputs["lines"], inputs["total"]))
        tools.extend(timeline_tools(s, sources))
    if s["cuts"]:
        tools.append(
            fn(
                "watch_cut",
                "连声音观看当前版本实际渲染的成片区间，start/end是成片绝对帧。",
                {"start": FRAME, "end": POS},
            )
        )
    return tools


def model_input(root, s, i, snap, action_limit=None):
    watch = s["watch"]
    if not s["reference"]:
        ref = excerpt(root, Path(i["reference"]), i["reference_sha"], 0, i["total"])
        return (
            "附件是待复刻参考。从画面和声音认出场景、人物、说话立场和梗，台词一律沿用参考的实际声音。"
            f"时长{i['total'] / 30:.2f}秒，共{len(i['lines'])}段。每段按序返回一个发言人；相邻段可以是同一个人。正反打仍算同场。"
            "以下时间单位为秒，自动听写可能有错别字。\n"
            + compact(
                [
                    {
                        "line": j,
                        "seconds": [round(t / 30, 3) for t in row["out"]],
                        "rough_asr": row["asr_text"],
                    }
                    for j, row in enumerate(i["lines"], 1)
                ]
            ),
            [ref],
        )
    if watch:
        a, b = watch["range"]
        if watch["kind"] == "source":
            src = i["sources"][watch["source"]]
            slots = [x for x in src["slots"] if x["a"] < b and a < x["b"]]
            prompt = (
                f"附件是连续源片及其原声，成片尚另行剪辑。片头对应源绝对帧{a}，片尾{b}，30fps。只记录素材事实，"
                "不分配剧本角色。用稳定可辨的外观名称。说话音区只是线索，结合真实口部、朝向与声音，"
                "注明适合复用的说话段和单次明显动作，尽量具体到源帧。声学线索："
                + compact(slots)
            )
            previous = sorted(
                {
                    w["actor"]
                    for o in s["observations"]
                    if o["source"] == watch["source"]
                    for w in o["windows"]
                }
            )
            if previous:
                prompt += (
                    " 已看过同源区间的外观称呼："
                    + compact(previous)
                    + "；同一人沿用名称，新人物另记。"
                )
            return prompt, [excerpt(root, Path(src["path"]), src["sha"], a, b)]
        guide = []
        for j, (line, role) in enumerate(
            zip(i["lines"], s["reference"]["speakers"], strict=True), 1
        ):
            l, r = line["out"]
            if a < r and l < b:
                guide.append(
                    {
                        "line": j,
                        "clip_seconds": [
                            round((max(a, l) - a) / 30, 3),
                            round((min(b, r) - a) / 30, 3),
                        ],
                        "reference_asr": line["asr_text"],
                        "reference_role": role,
                        "intended_actor": s["cast"][role],
                    }
                )
        return (
            f"附件是当前 v{s['revision']} 实际带原声的成片片段，局部0到{(b - a) / 30:.3f}秒。"
            "先看片描述实际在画面上发言或回应的人，再和以下由已锁定原声与本次选角算出的对白时间表核对。"
            "时间表给的是预期，不证明实际拍对；不能从附件辨认声音时记为reference_clock_only，仍可结合画面判断说者、接话和动作是否清楚。"
            "优先保留能看懂的对白。稳定对话近景和合理的反应镜能复用；看到明显动作从头重放、切错人或观众会误解才定位。"
            "如果素材本身遮嘴，分别报告说者是否可辨与口型能否核实。只把确实需要改画面的区间放进findings，start_s/end_s填局部秒数。"
            "原声分句表：" + compact(guide),
            [excerpt(root, root / s["movie"]["file"], s["movie"]["sha"], a, b)],
        )
    sources = {
        k: {
            "frames": v["frames"],
            "description": v["description"],
            "acoustic": v["slots"],
        }
        for k, v in i["sources"].items()
    }
    current = {
        "reference": s["reference"],
        "fixed_lines": i["lines"],
        "total": i["total"],
        "fps": 30,
        "audio_anchor_output_frames": anchors(i["lines"], i["total"]),
        "sources": sources,
        "cast": s["cast"],
        "source_observations": [
            dict(index=j + 1, **o)
            if j >= len(s["observations"]) - 2 or j + 1 == s.get("recalled")
            else {
                "index": j + 1,
                "source": o["source"],
                "range": o["range"],
                "scene": o["scene"],
                "actors": sorted({w["actor"] for w in o["windows"]}),
            }
            for j, o in enumerate(s["observations"])
        ],
        "revision": s["revision"],
        "cuts": s["cuts"],
        "actual_line_frames": mapping(s["cuts"], i["lines"]) if s["cuts"] else [],
        "pending_av_review": pending_review(s),
        "review": [r for r in s["review"] if r["revision"] == s["revision"]],
        "skill": s["skill"],
        "search": s["search"],
        "last_receipt": s["events"][-1]["result"],
        "read_errors_since_last_decision": errors_for_next_decision(s["events"]),
        "verified_source_memory": snap["facts"],
    }
    if action_limit is not None:
        budget = {
            "remaining_steps_including_now": action_limit - len(s["events"]),
            "action_costs": "选一次连续看片范围和登记观察各用1步，提交stop用1步。改剪另用1步，并重新打开改动及相邻对白的复看范围。",
        }
        if s["cuts"]:
            pending = current["pending_av_review"]
            needs_review = bool(pending or not current["review"])
            budget["min_steps_if_current_cut_is_usable"] = 3 if needs_review else 1
            if needs_review:
                budget["review_span_for_one_watch"] = (
                    [pending[0][0], pending[-1][1]] if pending else [0, i["total"]]
                )
                budget["estimate_basis"] = (
                    "一次连续带声复看覆盖待核区间，登记后无新问题，再提交完成。分段各自登记或继续返修会增加步数。"
                )
        current["action_budget"] = budget
    return (
        "你是唯一导演，用授权素材复刻原参考的完整对白。声音、台词、问答顺序和总长固定，剪画面以适配原音。"
        "自行决定演员和每一刀，优先让说者可辨。素材有限，可复用稳定讲话镜头、用听者作短反应；避免明显动作重播。"
        "每次决定一个工具，必要时分批改不同镜头。先确定素材，再锁定角色，首剪一次排好；可看源片与带声成片、只改问题镜头或报缺停止。"
        "首剪优先用assemble_on_audio，将画面铺到原声锚点，组末刀长可由工具算准；精确自由剪仍可用assemble。时间均为30fps、出点不含；ASR可能误听但音轨永远来自参考。工具返回的文字命中不可充当源片观察。"
        "没有语义问题时及时停止。不需为了调用工具而调用。\n" + compact(current),
        [],
    )


def apply_action(root, s, i, snap, name, args):
    recorded_reads = (s.get("watch") or {}).get("read_calls", [])
    if name in ("watch_source_batch", "watch_cut_batch", "independent_read_batch"):
        valid_jobs = [job for job in args["jobs"] if "error" not in job]
        result = {
            j["id"]: {**{k: v for k, v in j.items() if k != "id"}, "status": "rejected"}
            for j in args["jobs"]
            if "error" in j
        }
        views = {}
        for j in valid_jobs:
            a = j["args"]
            tool = j.get("tool", name.removesuffix("_batch"))
            if tool not in ("watch_source", "watch_cut"):
                result[j["id"]] = apply_action(root, s, i, snap, tool, a)
                continue
            view = {
                "kind": "source" if tool == "watch_source" else "cut",
                "range": [a["start"], a["end"]],
            }
            if view["kind"] == "source":
                view["source"] = a["source"]
            else:
                view["movie_sha"] = s["movie"]["sha"]
            result[j["id"]] = {"status": "queued", "view": view}
            identity = digest(view)
            scheduled = views.setdefault(identity, {**view, "read_calls": []})
            scheduled["read_calls"].append(
                {"step": len(s["events"]) + 1, "id": j["id"]}
            )
        if views:
            s["watch"], *s["queue"] = views.values()
        return {"individual_results": result}
    if name == "identify_reference":
        s["reference"] = args
    elif name == "record_source":
        s["observations"].append({**s["watch"], **args})
        s["watch"] = s["queue"].pop(0) if s.get("queue") else None
    elif name in ("bind_cast", "correct_cast"):
        s["cast"] = {x["role"]: x["actor"] for x in args["bindings"]}
        if s["cuts"]:
            s["revision"] += 1
            s["pending"] = [[0, i["total"]]]
    elif name == "recall_evidence":
        s["recalled"] = args["index"]
    elif name == "read_skill":
        s["skill"] = {"fixed_dialogue": METHOD, "learned": snap["skills"]}
        return {"recorded": name, "skill": s["skill"]}
    elif name == "search_pool":
        q = set(terms(args["query"]))
        hits = []
        for k, src in i["sources"].items():
            score = len(q.intersection(terms(src["description"])))
            if score:
                hits.append(
                    {
                        "source": k,
                        "sha": src["sha"],
                        "range": [0, src["frames"]],
                        "via": "description",
                        "terms_matched": score,
                    }
                )
        s["search"] = sorted(hits, key=lambda h: -h["terms_matched"])[:8]
        return {"hits": s["search"]}
    elif name in ("watch_source", "watch_cut"):
        s["watch"] = {
            "kind": "source" if name == "watch_source" else "cut",
            "range": [args["start"], args["end"]],
        }
        if name == "watch_source":
            s["watch"]["source"] = args["source"]
        else:
            s["watch"]["movie_sha"] = s["movie"]["sha"]
        return s["watch"]
    elif name in ("assemble", "assemble_on_audio", "patch_cuts", "slip_cuts"):
        if name == "assemble_on_audio":
            args = from_audio_anchors(args, i["sources"], i["lines"], i["total"])
            name = "assemble"
        cuts, pending = edit_picture(
            {**s, "pending": pending_review(s)},
            name,
            args,
            i["sources"],
            i["total"],
            i["lines"],
        )
        if args.get("validate_only"):
            return {
                "validated": True,
                "committed": False,
                "revision": s["revision"],
                "would_review": pending,
            }
        film = render(root, i, cuts)
        changed = [r for r in cuts if r not in s["cuts"]]
        s.update(
            cuts=cuts,
            pending=pending,
            revision=s["revision"] + 1,
            movie={"file": str(film.relative_to(root)), "sha": sha(film)},
        )
        return {
            "revision": s["revision"],
            "movie": s["movie"],
            "pending_av_review": pending,
            "changed": changed,
        }
    elif name == "record_review":
        read_action(name, args, s, i)
        a, b = s["watch"]["range"]
        args = {**args, "findings": review_frames(args["findings"], a, b)}
        s["review"].append(
            dict(
                revision=s["revision"],
                movie_sha=s["watch"]["movie_sha"],
                range=[a, b],
                **args,
            )
        )
        s["pending"] = subtract(s["pending"], a, b)
        if args["quality"] != "usable":
            s["pending"] = scopes(
                s["pending"] + [[x["start"], x["end"]] for x in args["findings"]]
            )
        s["watch"] = s["queue"].pop(0) if s.get("queue") else None
    elif name == "stop":
        s.update(stage=args["status"], reason=args["reason"], stop_by="glm")
    receipt = {"revision": s["revision"], "status": s["stage"], "recorded": name}
    if recorded_reads and name in ("record_source", "record_review"):
        receipt["recorded_reads"] = recorded_reads
    return receipt


def frozen_experience(root, i, cfg):
    library = cfg.get("library_sha") or digest(
        sorted(v["sha"] for v in i["sources"].values())
    )
    path = root / "experience-snapshot.json"
    if path.exists():
        return read(path)
    store = (
        Path(cfg["experience_store"])
        if cfg.get("experience_store")
        else root / "experience.sqlite"
    )
    snap = experience.snapshot(store, library, cfg.get("memory", True), "stable")
    shas = {s["sha"] for s in i["sources"].values()}
    facts = [
        {k: r[k] for k in ("source_sha", "start", "end", "actor", "text", "ref")}
        for r in snap["records"]
        if r["kind"] == "fact" and r["source_sha"] in shas
    ]
    # Fixed-script sessions must not load skills authorizing dialogue/voice rewrites.
    skills = [
        r
        for r in snap["records"]
        if r["kind"] == "skill" and "fixed_dialogue" in r.get("cues", [])
    ]
    snapshot = {"library": library, "facts": facts, "skills": skills}
    save(path, snapshot)
    return snapshot


def publish_run(root, s, i):
    film = None
    if s["movie"]:
        film = root / s["movie"]["file"]
        if sha(film) != s["movie"]["sha"]:
            raise RuntimeError("已提交成片与回执摘要不符")
        target = root / ("成片.mp4" if s["stage"] == "completed" else "未完成试剪.mp4")
        if not target.exists() or sha(target) != s["movie"]["sha"]:
            shutil.copyfile(film, target.with_suffix(".tmp"))
            target.with_suffix(".tmp").replace(target)
        save(root / "逐句源帧.json", mapping(s["cuts"], i["lines"]))
    write_report(root, s, i)
    export_source_memory(root, s, i)


def write_report(root, s, i):
    receipts = []
    for p in sorted((root / "ledger").glob("*/response*.json")):
        d = read(p)
        resp = d["response"]
        usage = resp.get("usage", {})
        receipts.append(
            {
                "request": p.parent.name,
                "wire": p.stem,
                "model": resp.get("model"),
                "input": usage.get("prompt_tokens"),
                "output": usage.get("completion_tokens"),
                "tokens": usage.get("total_tokens"),
                "seconds": d.get("seconds"),
                "proposed": [
                    c["function"]["name"]
                    for z in resp.get("choices", [])
                    for c in z["message"].get("tool_calls", []) or []
                ],
                "finish_reason": next(
                    (c.get("finish_reason") for c in resp.get("choices") or []), None
                ),
                "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get(
                    "reasoning_tokens"
                ),
                "rejected": bool(resp.get("choices"))
                and (p.parent / "rejected.json").exists(),
            }
        )
    reads = read_outcomes(s)
    save(
        root / "运行报告.json",
        {
            "status": s["stage"],
            "reason": s.get("reason"),
            "stop_by": s.get("stop_by"),
            "seconds": s.get("closed", time.time()) - s["opened"],
            "failure": s.get("failure"),
            "read_outcomes": reads,
            "rejected_read_calls": sum(r["status"] == "rejected" for r in reads),
            "all_rejected_batches": sum(
                e["tool"].endswith("_batch") and e["accepted_count"] == 0
                for e in s["events"]
            ),
            "model_requests": len(receipts),
            "tokens": sum(r["tokens"] or 0 for r in receipts),
            "unknown_usage": sum(r["tokens"] is None for r in receipts),
            "rejected_responses": sum(r["rejected"] for r in receipts),
            "committed_tools": sum(e["accepted_count"] for e in s["events"]),
            "creator_interventions": sum(e["origin"] != "glm" for e in s["events"]),
            "receipts": receipts,
            "actions": s["events"],
            "revision": s["revision"],
            "audio": i.get("audio_hash"),
            "movie": s["movie"],
        },
    )


def export_source_memory(root, s, i):
    # Stable source facts may be reused by a future task; role casting is never exported.
    rows = []
    for obs in s["observations"]:
        src = i["sources"][obs["source"]]
        for w in obs["windows"]:
            fields = {
                "source_sha": src["sha"],
                "actor": w["actor"][:100],
                "start": w["start"] / 30,
                "end": w["end"] / 30,
                "text": w["observation"][:480],
            }
            rows.append(
                dict(
                    id="obs-" + digest(fields)[:18],
                    kind="fact",
                    stage="dialogue",
                    **fields,
                )
            )
    by_id = {r["id"]: r for r in rows}
    save(
        root / "素材记忆候选.json",
        {
            "track": "candidate",
            "origin": "glm_source_observation",
            "library_sha256": read(root / "experience-snapshot.json")["library"],
            "training_reference": i["reference_sha"],
            "observation_evidence_sha256": digest(s["observations"]),
            "rows": list(by_id.values()),
        },
    )


def run(config, root):
    cursor = {"phase": "input", "step": None}
    reserve = root / ".failure-reserve"
    try:
        _run(config, root, cursor, reserve)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as error:
        # A failed render can fill this filesystem. Release actual allocated bytes before journaling.
        reserve.unlink(missing_ok=True)
        if "state" not in cursor:
            # Record launch failures separately so a wrong input cannot replace a frozen run.
            save(
                root / "launch-error.json",
                {
                    "phase": cursor["phase"],
                    "type": type(error).__name__,
                    "error": str(error),
                },
            )
            raise
        saved = read(root / "state.json")
        previous = saved.get("failure") or {}
        stage = previous.get("resume_stage", saved["stage"])
        unknown = "provider_unknown" in str(error)
        detail = getattr(error, "stderr", None) or ""
        if isinstance(detail, bytes):
            detail = detail.decode(errors="replace")
        failure = {
            "phase": cursor["phase"],
            "step": cursor["step"],
            "tool": cursor.get("tool"),
            "call_ids": cursor.get("call_ids", []),
            "error": str(error)[:600],
            "stderr_tail": detail[-800:],
            "type": type(error).__name__,
            "errno": getattr(error, "errno", None),
            "revision": saved["revision"],
            "resume_stage": stage,
            "time": time.time(),
            "resume": "reconcile_same_request"
            if unknown
            else "restart_from_saved_checkpoint",
        }
        status = "needs_reconcile" if unknown else "blocked"
        folder = root / "failures"
        try:
            save(folder / f"{time.time_ns()}.json", failure)
            saved.update(stage=status, failure=failure)
            save(root / "state.json", saved)
            write_report(root, saved, cursor["inputs"])
        except (OSError, ValueError, KeyError) as diagnostic_error:
            print(
                f"Unable to persist run failure: {diagnostic_error}; original: {failure}",
                file=sys.stderr,
            )
        raise
    else:
        reserve.unlink(missing_ok=True)


def _run(config, root, cursor, reserve):
    cfg = read(config)
    i = load_inputs(config, root)
    opts = {
        k: cfg.get(k, v)
        for k, v in (
            ("skill", True),
            ("memory", True),
            ("max_actions", 22),
            ("max_requests", 28),
            ("max_tokens", 155000),
        )
    }
    show_action_budget = cfg.get("show_action_budget", False)
    if not isinstance(show_action_budget, bool):
        raise ValueError("show_action_budget 必须为布尔值")  # noqa: TRY004 - invalid config value recorded by run()
    if show_action_budget:
        # Preserve the signed options for existing runs when the hint is off.
        opts["show_action_budget"] = True
    if min(opts["max_actions"], opts["max_requests"], opts["max_tokens"]) < 1:
        raise ValueError("运行预算必须为正数")
    snap = frozen_experience(root, i, cfg)
    state_path = root / "state.json"
    fresh = initial(i, snap, opts)
    if state_path.exists():
        s = read(state_path)
        if s["signature"] != fresh["signature"]:
            raise ValueError("输入、预算或经验快照已改变；请另建实验")
    else:
        s = fresh
        save(state_path, s)
    recovering = bool(s.get("failure")) and s["stage"] in ("blocked", "needs_reconcile")
    if recovering:
        s["stage"] = s.pop("failure")["resume_stage"]
    cursor.update(state=True, inputs=i)
    if s["stage"] == "active" and not reserve.exists():
        with reserve.open("wb") as f:
            f.write(bytes(256 * 1024))
            f.flush()
            os.fsync(f.fileno())
    g = Gateway(root)
    g.set_budget("act-", opts["max_requests"], opts["max_tokens"])
    while s["stage"] == "active" and len(s["events"]) < opts["max_actions"]:
        step = len(s["events"]) + 1
        key = f"act-{step:02}"
        folder = root / "operations" / key
        cursor.update(step=step, phase="decision", tool=None, call_ids=[])
        schemas = menu(s, i, opts)

        def verify(name, args, current=s):
            if name == "assemble_on_audio":
                args = from_audio_anchors(args, i["sources"], i["lines"], i["total"])
                name = "assemble"
            if name in ("assemble", "patch_cuts", "slip_cuts"):
                edit_picture(current, name, args, i["sources"], i["total"], i["lines"])
            else:
                read_action(name, args, current, i)

        intent_path = folder / "intent.json"
        if intent_path.exists():
            intent = read(intent_path)
            if intent["state_sha"] != digest(s):
                raise RuntimeError("操作意图的父状态已变更")
            name, args = intent["tool"], intent["args"]
            if name not in (
                "watch_source_batch",
                "watch_cut_batch",
                "independent_read_batch",
            ):
                verify(name, args)
        else:
            cursor["phase"] = "prepare_observation"
            prompt, media = model_input(
                root, s, i, snap, opts["max_actions"] if show_action_budget else None
            )
            cursor["phase"] = "model_request"
            try:
                resume = interrupted_action(root, key) or {}
                name, args, msg = native_action(
                    g,
                    key,
                    prompt,
                    schemas,
                    verify,
                    media,
                    limit=3200,
                    attempts=3,
                    pending=resume.get("pending"),
                    review_target=review_scope(s),
                    history=resume.get(
                        "history", () if s["watch"] else s.get("feedback", ())
                    ),
                    start_attempt=resume.get("attempt", 0),
                    batch_reads=("watch_source", "watch_cut"),
                    independent_reads=(
                        "watch_source",
                        "watch_cut",
                        "read_skill",
                        "search_pool",
                        "recall_evidence",
                    ),
                    text_only_repairs=True,
                    grow_truncated_output=True,
                    rejected_hint=lambda m: (
                        "每轮只提交一个动作。如同时想剪和看片，先提交剪表，下一轮拿实际版本看片。"
                    ),
                )
            except (BudgetExceeded, UnresolvedDraft) as err:
                s.update(
                    stage="budget_exhausted"
                    if isinstance(err, BudgetExceeded)
                    else "retry_exhausted",
                    reason=str(err)[:800],
                    stop_by="harness",
                )
                break
            attempt = accepted_attempt(root, key, msg["tool_calls"][0]["id"])
            intent = {
                "tool": name,
                "args": args,
                "state_sha": digest(s),
                "origin": "glm",
                "call_id": msg["tool_calls"][0]["id"],
                "media_sha": attempt["media_sha"],
                "provider_attempt": attempt,
                "parent_revision": s["revision"],
                "calls": [
                    {k: c[k] for k in ("id", "type", "function") if k in c}
                    for c in msg["tool_calls"]
                ],
            }
            if msg.get("review_update"):
                intent["review_update"] = msg["review_update"]
            save(intent_path, intent)
        cursor.update(
            phase="tool_execution",
            tool=name,
            call_ids=[c["id"] for c in intent["calls"]],
        )
        nxt = deepcopy(s)
        result = apply_action(root, nxt, i, snap, name, args)
        if "review_update" in intent:
            result["review_update"] = intent["review_update"]
        if name in ("watch_source", "watch_cut"):
            nxt["watch"]["read_calls"] = [{"step": step, "id": intent["call_id"]}]
        event = {
            "step": step,
            "origin": intent["origin"],
            "tool": name,
            "call_id": intent["call_id"],
            "args_sha": digest(args),
            "base": s["revision"],
            "revision": nxt["revision"],
            "result": result,
        }
        event["call_ids"] = [c["id"] for c in intent["calls"]]
        event["accepted_count"] = (
            sum("error" not in j for j in args["jobs"])
            if name.endswith("_batch")
            else 1
        )
        # Only the immediately preceding acknowledged operation is added as native history.
        # Blind review/observation intentionally receives only the media, range and question.
        nxt["feedback"] = call_receipts(
            {"tool_calls": intent["calls"], "content": None}, result
        )
        nxt["events"].append(event)
        cursor["phase"] = "state_commit"
        save(state_path, nxt)
        s = nxt
    if s["stage"] == "active":
        s.update(stage="budget_exhausted", reason="达到动作预算", stop_by="harness")
    if "closed" not in s:
        s["closed"] = time.time()
        save(state_path, s)
    elif recovering:
        save(state_path, s)
    cursor.update(phase="publish", tool=None, call_ids=[])
    publish_run(root, s, i)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("config", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    with run_lock(args.output):
        run(args.config.resolve(), args.output.resolve())
