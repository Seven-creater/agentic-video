"""Single-GLM dialogue edit sessions. Persist accepted drafts, evidence and decision receipts."""

from pathlib import Path

from omni_story.agent.tool_contract import call_receipts, parse_call
from omni_story.app.application.tools.actions import compact, run_lock
from omni_story.app.application.tools.dialogue import menu
from omni_story.app.application.tools.preview import (
    cue_board,
    extract,
    review_media,
    source_overview,
)
from omni_story.app.domain.timeline import casting, compile_plan, source_window, stage
from omni_story.app.infrastructure.media import (
    inspect,
    read,
    render,
    save,
    sha,
    subrows,
)
from omni_story.app.infrastructure.request_budget import BudgetExceeded

DECISIONS = 6
VISUAL_READS = 4
TOKEN_CAP = 60000


def representative(lines):
    picks = [1, 1 + len(lines) // 2, len(lines)]
    return list(dict.fromkeys(picks))


def start_state():
    return {
        "plan": {"bindings": {}, "cues": {}},
        "draft": None,
        "revision": -1,
        "events": [],
        "attachments": [],
        "observed": [],
        "status": "running",
        "source_reads": 0,
        "review_reads": 0,
    }


def execute_dialogue(root, gateway, group, target, dialogue):
    from omni_story.app.infrastructure.audio_clock import check_clock

    folder = root / "runs" / (group + "-" + target)
    with run_lock(folder):
        final = folder / "final.json"
        if final.exists():
            return read(final)
        if (root / "frozen.json").exists():
            raise ValueError("frozen run missing its final receipt")
        clock = read(root / "input/clock.json")
        check_clock(root / "input/line.m4a", clock)
        sources = read(root / "input/sources.json")
        lines = dialogue.lines
        if [l["out"] for l in lines] != [l["out"] for l in clock["lines"]]:
            raise ValueError("speaker review changed fixed audio intervals")
        scenes = getattr(dialogue, "scenes", [])
        roles, cue_roles = casting(lines, scenes)
        gateway.set_budget("cue-", DECISIONS + VISUAL_READS + 2, TOKEN_CAP)
        budget = gateway.budgets["cue-"]
        snapshot = folder / "session.json"
        state = read(snapshot) if snapshot.exists() else start_state()
        if not state["events"]:
            state["attachments"] = [str(source_overview(folder, sources))]
        total = clock["total_frames"]
        brief = {
            "创作约定": dialogue.brief
            + "素材里的动画人物扮演参考人物。优先用说话近景接问答，避免反复播放显眼动作。",
            "角色ID": roles,
            "分场": scenes,
            "源总帧": {k: v["frames"] for k, v in sources.items()},
            "原声帧率": 30,
            "成片帧数": total,
            "对白": [
                [i, role, line["out"], line["text"]]
                for i, (role, line) in enumerate(zip(cue_roles, lines), 1)
            ],
        }
        for n in range(len(state["events"]), DECISIONS):
            if state["status"] != "running":
                break
            current = state["revision"] >= 0
            previous = state["events"][-1] if state["events"] else {}
            remaining = budget.snapshot()["remaining_unreserved_tokens"]
            # A lookup has value only if its evidence can reach a later edit decision.
            free = max(
                0,
                VISUAL_READS
                - state["source_reads"]
                - state["review_reads"]
                - len(state.get("pending_evidence", [])),
            )
            source_slots = (
                min(2, max(0, free - 1))
                if n + 2 < DECISIONS and remaining > 14000
                else 0
            )
            review_slots = free if n + 1 < DECISIONS and remaining > 14000 else 0
            tools = menu(sources, roles, current, source_slots, review_slots)
            current_evidence = [
                o for o in state["observed"] if o.get("version") == state["revision"]
            ]
            info = {
                "版本": state["revision"],
                "现有剪法": state["plan"],
                "暂存的可用字段": state["draft"],
                "本次随附证据": state.get("pending_evidence", []),
                "本版已送达的核验区间": current_evidence,
                "看过的素材": [
                    {k: o[k] for k in ("source", "returned", "has_audio")}
                    for o in state["observed"]
                    if o["kind"] == "source"
                ],
                "上轮错误": previous.get("error"),
                "现在可补读素材数": source_slots,
                "剩余决策含本轮": DECISIONS - n,
                "token余额": remaining,
            }
            prompt = (
                "你是这部片唯一的剪辑师。依照参考分场和原声，用候选画面完成整片。第一个可用版本就可以修改或交付。"
                "每个有对白的角色选一组可重复使用的说话近景，以真实源帧[start,end)表达。程序按你的选择在角色每次开口时切换，"
                "多个窗口轮换，到下个发言人自动填满，不用自己加总帧数。想给某句安排不同镜头或拆刀，可用cues覆盖。"
                "图中和原声角色不用同名。素材不需要有相同台词或情绪，现有证据够就立刻首剪。若某角色只有听戏可以不用绑定。复看收到的是真实带声片段，编号和原片区间在证据表内。"
                "只凭已看到的证据判断，不足就说明局限。请通过工具行动。"
                + compact(brief)
                + "\n"
                + compact(info)
            )
            media = [Path(x) for x in state["attachments"]]
            if not current:
                overview = source_overview(folder, sources)
                media = list(dict.fromkeys([overview, *media]))
            key = f"cue-decision{n}"
            history = previous.get("exchange", [])
            try:
                response = gateway.call(
                    key, "glm", prompt, media, tools, limit=3000, history=history
                )
            except BudgetExceeded:
                # Only shrink an unsent request; a sent request with unknown billing must be reconciled first.
                if (
                    not (root / "ledger" / key / "not-sent.json").is_file()
                    or not current
                ):
                    state["status"] = "token_budget"
                    break
                media = []
                prompt = (
                    "原声剪辑已落盘。当前媒体包未发出；勿声称看过。依据已送达证据决定保留并注明不足，或局改。"
                    + compact(
                        {
                            "角色": roles,
                            "源长": brief["源总帧"],
                            "已送达证据": current_evidence,
                            "版本": state["revision"],
                            "当前剪法": state["plan"],
                        }
                    )
                )
                try:
                    response = gateway.call(
                        key + "-compact", "glm", prompt, media, tools, limit=1200
                    )
                except BudgetExceeded:
                    state["status"] = "token_budget"
                    break
            if media:
                for ev in state.get("pending_evidence", []):
                    state["observed"].append(ev)
                    if ev["kind"] == "source":
                        state["source_reads"] += 1
                    else:
                        state["review_reads"] += 1
            state["attachments"] = []
            state["pending_evidence"] = []
            choice = response["choices"][0]
            msg = choice["message"]
            calls = msg.get("tool_calls") or []
            event = {
                "turn": n + 1,
                "proposals": len(calls),
                "usage": response.get("usage", {}),
                "actions": [],
            }
            items = {}
            message_error = None
            if not calls:
                message_error = (
                    "未收到可执行工具。结束原因 "
                    + str(choice.get("finish_reason"))
                    + "，请用简短工具参数继续。"
                )
            names = [c["function"]["name"] for c in calls]
            edit_then_stop = names == ["edit_dialogue", "finish"]
            if (
                len(calls) > 1
                and not edit_then_stop
                and any(name not in {"inspect_source", "watch_cues"} for name in names)
            ):
                message_error = (
                    "同一轮只可批量读取。修改或结束时请单独提交，以免写入顺序歧义。"
                )
            for index, c in enumerate(calls):
                name = c["function"]["name"]
                try:
                    if message_error:
                        raise ValueError(message_error)
                    if edit_then_stop and index:
                        raise ValueError(
                            "这次修改产生的是新草稿，请读取上一笔回执和新版复看后再决定交付。"
                        )
                    single = {**choice, "message": {**msg, "tool_calls": [c]}}
                    name, args = parse_call(single, tools)
                    if name == "inspect_source":
                        k, lo, hi = source_window(args, sources)
                    pending = state["pending_evidence"]
                    if name in {"inspect_source", "watch_cues"} and len(pending) >= min(
                        free, 2
                    ):
                        result = {
                            "status": "deferred",
                            "reason": "本次可发送的媒体区间已满；已返回同轮其他有效结果",
                        }
                        items[c["id"]] = result
                        event["actions"].append(
                            {"name": name, "args": args, "result": result}
                        )
                        continue
                    if name == "inspect_source":
                        if (
                            sum(ev["kind"] == "source" for ev in pending)
                            >= source_slots
                        ):
                            result = {
                                "status": "deferred",
                                "reason": "本轮最多两个媒体区间，保留一次成片复看额度",
                            }
                        else:
                            stop = min(hi, lo + 90)
                            view = folder / f"source-{n}-{index}.mp4"
                            extract(sources[k]["path"], lo, stop, view)
                            result = {
                                "kind": "source",
                                "source": k,
                                "requested": [lo, hi],
                                "returned": [lo, stop],
                                "has_audio": any(
                                    s["codec_type"] == "audio" for s in inspect(view)
                                ),
                                "sha": sha(view),
                            }
                            if args.get("question"):
                                result["question"] = args["question"]
                            state["attachments"].append(str(view))
                            state["pending_evidence"].append(result)
                    elif name == "edit_dialogue":
                        staged, errors = stage(
                            state["draft"] or state["plan"],
                            args,
                            roles,
                            cue_roles,
                            sources,
                        )
                        if errors:
                            state["draft"] = staged
                            raise ValueError(
                                compact({"fields": errors, "kept_draft": True})
                            )
                        cuts, mapping = compile_plan(
                            staged, lines, cue_roles, total, sources
                        )
                        if (
                            current
                            and read(folder / f"v{state['revision']}" / "edit.json")[
                                "cuts"
                            ]
                            == cuts
                        ):
                            state["plan"] = staged
                            state["draft"] = None
                            result = {
                                "version": state["revision"],
                                "changed_frames": False,
                                "note": "画面未变，继续使用已有复看",
                            }
                        else:
                            version = state["revision"] + 1
                            dst = folder / f"v{version}"
                            movie = dst / "film.mp4"
                            render(root, cuts, movie, total=total)
                            save(
                                dst / "edit.json",
                                {
                                    "cuts": cuts,
                                    "clock": mapping,
                                    "casting": staged,
                                    "sha256": sha(movie),
                                },
                            )
                            state.update(revision=version, plan=staged, draft=None)
                            ids = representative(lines)
                            if current and args.get("cues"):
                                ids = list(
                                    dict.fromkeys(x["cue"] for x in args["cues"])
                                )[:3]
                            result = {
                                "version": version,
                                "cuts": len(cuts),
                                "frames": total,
                                "sha256": sha(movie),
                            }
                            if n + 1 < DECISIONS and free > 0:
                                view, receipt = review_media(
                                    movie, lines, ids, dst / "review"
                                )
                                for w in receipt["windows"]:
                                    w["sources"] = subrows(cuts, *w["out"])
                                sheet = dst / "per-cue.jpg"
                                sample_frames = cue_board(movie, lines, sheet)
                                receipt.update(
                                    kind="review",
                                    version=version,
                                    visual_midpoints=sample_frames,
                                )
                                result["review"] = receipt
                                state["attachments"] = [str(view), str(sheet)]
                                state["pending_evidence"] = [receipt]
                    elif name == "watch_cues":
                        requested = list(dict.fromkeys(args["cues"]))
                        valid = [i for i in requested if 1 <= i <= len(lines)]
                        ids = valid[:4]
                        if not ids:
                            raise ValueError(
                                f"没有可看的有效句号，范围1..{len(lines)}，收到{requested}"
                            )
                        movie = folder / f"v{state['revision']}" / "film.mp4"
                        view, result = review_media(
                            movie, lines, ids, folder / f"watch-{n}-{index}"
                        )
                        active_cuts = read(movie.parent / "edit.json")["cuts"]
                        for w in result["windows"]:
                            w["sources"] = subrows(active_cuts, *w["out"])
                        result.update(
                            kind="review",
                            version=state["revision"],
                            requested_cues=requested,
                            deferred_cues=valid[4:],
                            invalid_cues=[
                                i for i in requested if not 1 <= i <= len(lines)
                            ],
                        )
                        state["attachments"].append(str(view))
                        state["pending_evidence"].append(result)
                    elif name == "finish":
                        if any(not 1 <= i <= len(lines) for i in args["issues"]):
                            raise ValueError("疑问句号超出对白范围")
                        reviewed = any(
                            o.get("version") == state["revision"]
                            for o in state["observed"]
                        )
                        if args["verdict"] == "ready" and (
                            not reviewed or args["issues"]
                        ):
                            raise ValueError(
                                "ready需要已收到本版实际预览且无待处理句号。可补看、局改，或with_limitations说明。"
                            )
                        state["status"] = (
                            "complete"
                            if args["verdict"] == "ready"
                            else "delivered_with_limitations"
                        )
                        state["verdict"] = args
                        result = {
                            "kept_version": state["revision"],
                            "status": state["status"],
                        }
                    items[c["id"]] = result
                    event["actions"].append(
                        {"name": name, "args": args, "result": result}
                    )
                except (ValueError, KeyError, TypeError) as err:
                    items[c["id"]] = {"error": str(err), "executed": False}
                    event["actions"].append({"name": name, "error": str(err)})
            event["exchange"] = call_receipts(msg, {"individual_results": items})
            if message_error:
                event["error"] = message_error
            if not calls:
                event["exchange"] = []
            state["events"].append(event)
            save(snapshot, state)
        if state["status"] == "running":
            state["status"] = "budget_exhausted"
        save(snapshot, state)
        balance = budget.snapshot()
        result = {
            "run": group + "-" + target,
            "status": state["status"],
            "versions": state["revision"] + 1,
            "final_version": state["revision"],
            "watches": state["source_reads"] + state["review_reads"],
            "tokens": balance["known_tokens"],
            "remaining_budget": balance,
            "verdict": state.get("verdict"),
            "reviewed_cues": sorted(
                {
                    w["cue"]
                    for ev in state["observed"]
                    if ev.get("version") == state["revision"]
                    for w in ev.get("windows", [])
                }
            ),
        }
        save(folder / "trace.json", state["events"])
        save(final, result)
        return result
