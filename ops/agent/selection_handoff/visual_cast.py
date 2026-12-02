"""One GLM can reopen the entire library while verifying the proposed ensemble."""

import sys
from pathlib import Path
from task_context import experience_packet, decision_experience, shown_refs
from action_io import UnresolvedDraft, fn, search_gap_fields, native_action, compact
from cast_continuity import (
    casting_groups,
    shared_roles,
    catalog_pairs,
    window_search,
    parallel_search,
    candidate_access,
    validate_cast_proof,
)
from dialogue_loop import board, indexed_frames
from media_tools import read, save
from omni_story.agent.tool_contract import call_receipts
from handoff import gap_scope, check_list

S = {"type": "string", "minLength": 1}
I = {"type": "integer", "minimum": 0}
A = {"type": "array", "items": S}


def objects(fields):
    return {
        "type": "array",
        "items": {
            "type": "object",
            "properties": fields,
            "required": list(fields),
            "additionalProperties": False,
        },
    }


def choose(gateway, root, film, group, reference, catalog):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "relation_edit"))
    from assets import load_assets

    folder = root / film / group
    saved = folder / "native-windows.json"
    if saved.exists() and read(saved).get("confirmed"):
        return read(saved)
    windows = catalog["windows"]
    groups = casting_groups(reference)
    allowed = {s["id"]: list(s["people"]) for s in reference["scenes"]}
    for turn in reference.get("turns", []):
        for role in (turn["speaker"], turn["listener"]):
            if role != "?" and role not in allowed[turn["scene"]]:
                allowed[turn["scene"]].append(role)
    prior = read(folder / "windows.json")
    nominations = [
        p
        for page in sorted(folder.parent.glob("page*.json"))
        for p in read(page)["picks"]
    ]
    sampled = {}
    sheets = {}

    def look(ids):
        sources = load_assets(ids)
        for k, src in sources.items():
            count = src["frames"]
            indices = sorted(set(round(i * (count - 1) / 8) for i in range(9)))
            sheet = folder / (k.replace(":", "_") + "-frames.jpg")
            board(
                [
                    (pic, f"{k} frame {n}")
                    for n, pic in zip(
                        indices, indexed_frames(Path(src["path"]), indices)
                    )
                ],
                sheet,
                3,
            )
            sampled[k] = indices
            sheets[k] = sheet
        return {k: sampled[k] for k in ids}

    active = [v["id"] for v in prior["picks"]]
    if active:
        look(active)
    search = fn(
        "search_windows",
        "可按人物目录标签和交谈等线索搜全库具体源窗。actors可为空，offset可翻页。",
        {"actors": A, "query": {"type": "string"}, "offset": I, **search_gap_fields()},
    )
    inspect = fn(
        "inspect_windows",
        "把若干源窗并排看实帧。可换掉任何先前提名。",
        {
            "ids": {
                "type": "array",
                "minItems": 1,
                "maxItems": 4,
                "uniqueItems": True,
                "items": S,
            }
        },
    )
    submit = fn(
        "confirm_cast",
        "确认自己已经看过的组合，逐主场用实帧记录每个角色由谁演；线索不足可 partial 交接。",
        {
            "picks": objects({"id": S, "use": S, "evidence": S}),
            "proof": objects(
                {
                    "scene": S,
                    "role": S,
                    "look": S,
                    "actor_id": {
                        **S,
                        "description": "与该可见外观对应的目录ID；目录不可辨或不准确可填 ?",
                    },
                    "window": S,
                    "frame": I,
                    "visible": S,
                }
            ),
            "status": {"type": "string", "enum": ["supported", "partial"]},
            "gap": S,
        },
    )
    stop = fn("finish_without_pool", "当前候选无法表达主要关系，可说明无法成立的具体原因并结束选材。", {"reason": S})
    history = []
    path = folder / "ensemble-events.json"
    events = read(path) if path.exists() else []
    if events and events[-1]["tool"] in ("confirm_cast", "finish_without_pool"):
        save(saved, events[-1]["receipt"])
        return events[-1]["receipt"]
    results = {}
    for e in events:
        if e["tool"] == "inspect_windows":
            active = e["args"]["ids"]
            look(active)
        children = e["receipt"].get("individual_results", {"one": e["receipt"]})
        for result in children.values():
            results.update(result.get("windows", {}))
        if e["tool"] in ("parallel_search", "search_windows"):
            # Older receipts contain per-child frames. Recover live preview order from
            # each child's top two hits, even when both children contained the same window.
            restored = e.get(
                "active_preview",
                list(
                    dict.fromkeys(
                        k
                        for child in children.values()
                        for k in list(child.get("windows", {}))[:2]
                        if k in child.get("shown_frames", {})
                    )
                )[:4],
            )
            if restored:
                active = restored
                look(active)
    if events:
        if events[-1].get("repair_history"):
            history = events[-1]["repair_history"]
        if events[-1].get("message"):
            history = call_receipts(events[-1]["message"], events[-1]["receipt"])
        rejected = sorted(
            (root / "ledger").glob(
                f"ensemble-{film}-{group}-visual-{len(events)}-fix*/rejected.json"
            ),
            key=lambda p: p.stat().st_mtime,
        )
        if rejected:
            p = rejected[-1]
            original = read(p.parent / "response.json")["response"]["choices"][0][
                "message"
            ]
            history = call_receipts(
                original,
                {
                    "previous_rejection": read(p)["error"],
                    "published": False,
                    "current_contract": "插镜可以额外举证，以当前菜单和真实帧号为准。",
                },
            )

    def preview_hits(receipt):
        # Search returns pictures as well as IDs, so a subsequent call need not ask for the same search again.
        found = receipt.get("individual_results", {"one": receipt})
        sample = list(
            dict.fromkeys(
                k for result in found.values() for k in list(result.get("windows",{}))[:2]
            )
        )
        if sample:
            sample = sample[:4]
            viewed = look(sample)
            for result in found.values():
                result["shown_frames"] = {
                    k: v for k, v in viewed.items() if k in result.get("windows",{})
                }
        return sample

    for i in range(len(events), 14):
        menu = [search, inspect, submit, stop] if sampled else [search, inspect, stop]
        experience = decision_experience(
            experience_packet(
                "scene",
                reference,
                {k: windows[k] for k in sampled},
                [
                    e["args"]["pool_gap"]
                    for e in events[-3:]
                    if e.get("args", {}).get("pool_gap")
                ],
            ),
            menu,
        )
        prompt = (
            "你是唯一的剪辑师。从全库选择能重新配原对白的演员组合。当前提名只是起点。比较实帧，各主场共用人物须有同一可见外观，换搭档也要有肉眼可见的区别。"
            "截图下方的编号是源帧。look是你给演员起的稳定外观名；同一人沿用同一名，visible说清该帧究竟看见什么。"
            "目录标签可能错，实帧优先。过场、单人特写、反应镜可以组合。若眼前素材拼不出关系，可按已选人物搜其他搭档；"
            "对白看谁与谁交谈；纯画面看同一人是否真的做了能承接前文的事。地点和道具可替换，原场地不必再搜。场景和人对得上就考虑把现有画面交给剪辑。不要为原动作或情绪相同而重搜；补搜说明哪个主要关系用现有素材加原音仍讲不明白。搜索会显示命中窗的实帧，若够用可以马上交接。无解可带缺口。"
            + compact(
                {
                    "main_scenes": reference["scenes"],
                    "experience": experience,
                    "shared": shared_roles(groups),
                    "全库已提名的替代表现": [
                        {"id": n["id"], "use": n["use"]} for n in nominations
                    ],
                    "所需可见角色": groups,
                    "catalog_size": len(windows),
                    "common_pairs": catalog_pairs(windows),
                    "unverified_draft": prior if i == 0 else None,
                    "currently_shown": {
                        k: {
                            "frames": sampled[k],
                            "catalog_people": windows[k]["people"],
                        }
                        for k in active
                    },
                    "all_viewed_windows": sampled,
                    "recent_hits": {k: {"people": v["people"], "action": v["action"][:75]} for k, v in list(results.items())[-8:]},
                    "seen_window_lengths": {k: windows[k]["frames"] for k in sampled},
                    "recent_actions": [
                        {"tool": e["tool"], "ids": e["args"].get("ids", [])}
                        for e in events[-4:]
                    ],
                    "实际可用": gateway.case_budget.snapshot()
                    if gateway.case_budget
                    else None,
                    "交接说明": "可直接引用前轮已看片的源帧确认。重看片前说明新增要核实的疑点。未验证处可部分交接；保留正式剪辑和复看额度。",
                    "remaining_decisions": 14 - i,
                }
            )
        )

        fields = submit["function"]["parameters"]["properties"]
        fields["picks"]["items"]["properties"]["id"] = {
            "type": "string",
            "enum": list(sampled),
            "description": "已看过的素材窗口编号",
        }
        evidence_fields = fields["proof"]["items"]["properties"]
        evidence_fields["window"] = {"type": "string", "enum": list(sampled)}
        evidence_fields["scene"] = {"type": "string", "enum": list(allowed)}
        evidence_fields["role"] = {
            "type": "string",
            "enum": sorted({r for roles in allowed.values() for r in roles}),
        }

        def validate(name, args):
            if name == "inspect_windows" and set(args["ids"]) - windows.keys():
                raise ValueError("请用实际窗口编号")
            if name == "confirm_cast":
                # The handoff is a pool. Distinct narrative uses of the same source share one entry.
                merged = {}
                for row in args["picks"]:
                    previous = merged.setdefault(row["id"], dict(row))
                    for field in ("use", "evidence"):
                        if row[field] != previous[field]:
                            previous[field] += " / " + row[field]
                args["picks"] = list(merged.values())
                check_list(args, sampled, 4, ["use", "evidence"], require_gap=True)
                selected = {v["id"] for v in args["picks"]}
                for p in args["proof"]:
                    if (
                        p["window"] in windows
                        and p["actor_id"] != "?"
                        and p["actor_id"] not in windows[p["window"]]["people"]
                    ):
                        raise ValueError(
                            f"源窗 {p['window']} 包含 {windows[p['window']]['people']}，不确定可填 ?"
                        )
                validate_cast_proof(
                    args["proof"],
                    groups,
                    sampled,
                    selected,
                    args["status"] == "partial",
                    allowed,
                )

        try:
            name, args, msg = native_action(
                gateway,
                f"ensemble-{film}-{group}-visual-{i}",
                prompt,
                menu,
                validate,
                [sheets[k] for k in active],
                history=history,
                batch_searches=True,
                text_only_repairs=True,
                grow_truncated_output=True,
            )
        except UnresolvedDraft as exc:
            history = exc.history
            events.append(
                {
                    "tool": "rejected",
                    "args": {},
                    "receipt": exc.receipt,
                    "repair_history": history,
                }
            )
            save(path, events)
            continue
        if name == "parallel_search":
            receipt = parallel_search(windows, args["queries"])
        elif name == "search_windows":
            receipt = window_search(
                windows, args["actors"], args["query"], args["offset"]
            )
        elif name == "finish_without_pool":
            receipt = {
                "confirmed": False,
                "status": "incomplete_selection",
                "picks": [],
                "gap": args["reason"],
                "stop": "model",
            }
        elif name == "inspect_windows":
            active = args["ids"]
            receipt = {"sampled_source_frames": look(active)}
        else:
            result = {
                **args,
                "confirmed": True,
                "gap_scope": gap_scope(args, reference["scenes"]),
                "viewed_windows": {
                    k: {
                        "sampled": v,
                        "people": windows[k]["people"],
                        "frames": windows[k]["frames"],
                    }
                    for k, v in sampled.items()
                },
                "cast_evidence": validate_cast_proof(
                    args["proof"],
                    groups,
                    sampled,
                    {v["id"] for v in args["picks"]},
                    args["status"] == "partial",
                    allowed,
                ),
            }
            receipt = result
        if name in ("parallel_search", "search_windows"):
            preview = preview_hits(receipt)
            if preview:
                active = preview
            for hit in receipt.get("individual_results", {"one": receipt}).values():
                if "windows" in hit:
                    candidate_access(hit, sampled, "inspect_windows", sampled)
        if experience:
            receipt["shown_experience"] = shown_refs(experience)
            receipt["cited_experience"] = sorted(
                set(args.get("experience_refs", []))
                | {
                    ref
                    for job in args.get("queries", [])
                    for ref in job.get("args", {}).get("experience_refs", [])
                }
            )
        events.append(
            {
                "tool": name,
                "args": args,
                "receipt": receipt,
                "message": {"tool_calls": msg["tool_calls"]},
                "active_preview": list(active),
            }
        )
        save(folder / "ensemble-events.json", events)
        if name in ("confirm_cast", "finish_without_pool"):
            save(saved, receipt)
            return receipt
        history = call_receipts(msg, receipt)
        for outcome in receipt.get("individual_results", {"one": receipt}).values():
            results.update(outcome.get("windows", {}))
    result = {
        "confirmed": False,
        "status": "decision_budget",
        "stop": "step_budget",
        "picks": [],
        "gap": "选材轮次已用尽，尚无模型确认的素材组合",
        "viewed_windows": list(sampled),
    }
    save(saved, result)
    return result
