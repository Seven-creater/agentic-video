"""Native editor tools. The model chooses sources, in-points and framing inside failed turns."""

import json
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction

from omni_story.agent.recorded_edit import Decisions, read
from omni_story.library.state import write_json
from .source_frames import trace
from .turn_media import assembled, sources_for
from .turn_watch import inspect_source


from .recorded_edit import request_tools as call_model


def function(name, description, parameters):
    return dict(
        type="function",
        function=dict(name=name, description=description, parameters=parameters),
    )


TOOLS = [
    function(
        "inspect_sources",
        "看一组原素材，返回说听方向、源帧、局部取景及可执行编号。",
        dict(
            type="object",
            properties={"shots": dict(type="array", items=dict(type="string"))},
            required=["shots"],
        ),
    ),
    function(
        "submit_repairs",
        "只提交想修的编号。用 close=true 收紧到说者脸，false 保留双人关系；无证据的句可跳过。",
        dict(
            type="object",
            properties={
                "edits": dict(
                    type="array",
                    items=dict(
                        type="object",
                        properties={
                            "option": dict(type="string"),
                            "close": dict(type="boolean"),
                        },
                        required=["option", "close"],
                    ),
                ),
                "reason": dict(type="string"),
            },
            required=["edits", "reason"],
        ),
    ),
]


def tighter(center):
    w, h = 576, 324
    x, y = center
    return [
        2 * round(max(0, min(960 - w, x * 960 - w / 2)) / 2),
        2 * round(max(0, min(540 - h, y * 540 - h * 0.46)) / 2),
        w,
        h,
    ]


def make_menu(issues, viewed, state, cfg, cache, previous):
    pool = cfg["pool"]
    keys = set(viewed) | {c["shot"] for c in state["cuts"]}
    assets = sources_for([dict(shot=k) for k in keys], pool, cache)
    maps = {k: v[1] for k, v in assets.items()}
    used = {}
    out = 0
    for c in state["cuts"]:
        k = c["shot"]
        stamp = maps[k]
        tick = Fraction(stamp["time_base"])
        for j, t in enumerate(stamp["pts"][c["offset"] : c["offset"] + c["frames"]]):
            used.setdefault((pool[k]["source_sha"], t * tick), []).append(out + j)
        out += c["frames"]
    options = {}
    display = {}
    for issue in issues:
        ix = issue["line"]
        lo, hi = issue["out"]
        length = hi - lo
        available = []
        for k, spans in sorted(viewed.items()):
            for span in spans:
                if span["speaker"] != issue["actor"]:
                    continue
                stamp = maps[k]
                tick = Fraction(stamp["time_base"])
                runs = []
                begin = None
                for i in range(span["a"], span["b"] + 1):
                    free = i < span["b"] and (
                        all(
                            lo <= v < hi
                            for v in used.get(
                                (pool[k]["source_sha"], stamp["pts"][i] * tick), []
                            )
                        )
                        or any(s == k and a <= i < b for s, a, b in cfg["stable"])
                        and span["kind"] == "stable"
                    )
                    if free and begin is None:
                        begin = i
                    if not free and begin is not None:
                        runs.append((begin, i))
                        begin = None
                for start, end in runs:
                    n = min(end - start, length)
                    if n < min(length, max(8, (length + 1) // 2)):
                        continue
                    # Keep the original cut on the uncovered side of a short insert.
                    for at in sorted({lo, hi - n}):
                        for off in sorted(
                            {start, start + (end - start - n) // 2, end - n}
                        ):
                            c = dict(shot=k, offset=off, frames=n)
                            if any(
                                p["out"] == [at, at + n]
                                and p["cut"]["shot"] == k
                                and p["cut"]["offset"] == off
                                for p in previous
                            ):
                                continue
                            available.append((n == length, n, span, k, off, at, c))
        # Expose different compositions before additional offsets from the same shot.
        taken = {}
        ordered = []
        for item in sorted(available, key=lambda v: (-v[0], -v[1], v[3], v[4])):
            k = item[3]
            rank = taken.get(k, 0)
            taken[k] = rank + 1
            ordered.append((rank, item))
        cards = []
        for _, (_, n, span, k, off, at, c) in sorted(ordered, key=lambda v: v[0])[:20]:
            key = f"{ix}.{len(cards) + 1}"
            options[key] = dict(out=[at, at + n], cut=c, center=span["center"], line=ix)
            cards.append(
                [key, k, off, n, at, span["listener"], span["kind"], span["visible"]]
            )
        display[str(ix)] = cards
    return options, display, maps


def decide(
    folder, state, issues, cfg, cache, server, actors, legend, previous, source_bank
):
    model = Decisions(folder, server)
    pool = cfg["pool"]
    catalog = {
        k: [r["frames"], r.get("action", "")[:115], r.get("speech", "")[:65]]
        for k, r in pool.items()
    }
    snapshot = folder / "auditions-at-entry.json"
    if not snapshot.exists():
        write_json(
            snapshot,
            [
                k
                for k in pool
                if (source_bank / (k.replace(":", "_") + ".json")).is_file()
            ],
        )
    viewed = {
        k: read(source_bank / (k.replace(":", "_") + ".json")) for k in read(snapshot)
    }
    options, menu, maps = make_menu(issues, viewed, state, cfg, cache, previous)
    task = (
        "你是负责实际画面的剪辑 Agent。先看无台本带声复看的误认、同位置原始帧和已锁配音。只动列出的句段。"
        "让听者和说者的朝向可辨。一个人连说两小句时，直接让他的正面表演撑过句尾，避免反应镜让人以为换人。"
        "双方都露嘴或前景抢脸时可调近说者，需交代搭档时保留双人构图。勿重启动作。"
        "使用 inspect_sources 查看合适的原片，工具只为实际看过的片段给可执行选项。尽量覆盖整句话，留住听者的相邻镜头。"
        "随后调用 submit_repairs，每句最多一个编号。每轮最多五步，避免重复查看同一素材。"
    )
    context = dict(
        cast=legend,
        issues=issues,
        catalog=catalog,
        previous_repair=previous,
        auditioned=list(viewed),
        not_yet_viewed=sorted(set(pool) - set(viewed)),
        available=menu,
        card_fields=[
            "option",
            "shot",
            "source_frame",
            "frames",
            "output_frame",
            "listener",
            "kind",
            "visible",
        ],
    )
    packed = lambda x: json.dumps(x, ensure_ascii=False, separators=(",", ":"))
    messages = [dict(role="user", content=task + "\n" + packed(context))]
    write_json(folder / "editor-input.json", context)
    log = []
    for step in range(6):
        reply = call_model(model, folder, f"function-{step:02}", messages, TOOLS)
        if not reply.get("choices"):
            if str(reply.get("error", {}).get("code")) in ("429", "1302", "1305"):
                import time

                time.sleep(min(20, 3 * (step + 1)))
                continue
            raise RuntimeError(f"Editor provider error: {reply.get('error')}")
        msg = reply["choices"][0]["message"]
        messages.append(
            {k: v for k, v in msg.items() if k in ("role", "content", "tool_calls")}
        )
        if not msg.get("tool_calls"):
            messages.append(dict(role="user", content="请调用工具提交或查看素材。"))
            continue
        accepted = None
        for call in msg["tool_calls"]:
            name = call["function"]["name"]
            status = "ok"
            args = {}
            try:
                args = json.loads(call["function"]["arguments"])
                if name == "inspect_sources":
                    shots = list(dict.fromkeys(args["shots"]))
                    if (
                        not shots
                        or len(shots) > 12
                        or any(k not in pool for k in shots)
                    ):
                        raise ValueError("从目录选择1至12个窗口")

                    def examine(k):
                        was = k in viewed
                        spans = inspect_source(source_bank, k, pool[k], legend, cache)
                        return k, spans, was

                    with ThreadPoolExecutor(3) as workers:
                        inspected = list(workers.map(examine, shots))
                    for k, spans, was in inspected:
                        viewed[k] = spans
                    options, menu, maps = make_menu(
                        issues, viewed, state, cfg, cache, previous
                    )
                    result = dict(
                        available=menu,
                        not_yet_viewed=sorted(set(pool) - set(viewed)),
                        seen={k: spans for k, spans, _ in inspected},
                        fresh=[k for k, _, was in inspected if not was],
                    )
                elif name == "submit_repairs":
                    missing = [k for k, rows in menu.items() if not rows]
                    unseen = sorted(set(pool) - set(viewed))
                    # An empty menu after looking at just the old shots is a retrieval gap.
                    if (
                        missing
                        and unseen
                        and len(set(viewed) - set(read(snapshot)))
                        < min(8, len(set(pool) - set(read(snapshot))))
                    ):
                        raise ValueError(
                            f"句段 {missing} 还没有可行镜。请调用 inspect_sources 从这些未看候选补看一批，尤其反打或相邻窗：{unseen}"
                        )
                    selected = []
                    lines = set()
                    for row in args["edits"]:
                        o = options[row["option"]]
                        if o["line"] in lines or not isinstance(row.get("close"), bool):
                            raise ValueError("每个句段只提交一刀，close必须是布尔值")
                        lines.add(o["line"])
                        cut = o["cut"].copy()
                        if row["close"]:
                            cut["crop"] = tighter(o["center"])
                        selected.append(dict(line=o["line"], out=o["out"], cut=cut))
                    cuts = assembled(
                        state["cuts"], selected, sum(c["frames"] for c in state["cuts"])
                    )
                    audit = trace(cuts, pool, maps, cfg["stable"])
                    if sum(r["unapproved"] for r in audit) > sum(
                        r["unapproved"] for r in state["trace"]
                    ):
                        raise ValueError(
                            "所选编号之间出现动作重播，请改冲突句段的源窗或入点："
                            + str([r for r in audit if r["unapproved"]])
                        )
                    result = dict(patches=selected, reason=args["reason"])
                    accepted = result
                else:
                    raise ValueError("Unknown editor tool")
            except (KeyError, TypeError, ValueError) as exc:
                status = "rejected"
                result = dict(
                    error=str(exc),
                    hint="仅使用最近一次返回的编号；可以只提交有把握的部分。",
                )
            log.append(
                dict(step=step, name=name, args=args, status=status, result=result)
            )
            write_json(folder / "function-tools.json", log)
            messages.append(
                dict(role="tool", tool_call_id=call["id"], content=packed(result))
            )
        if accepted is not None:
            return accepted
    return dict(
        patches=[],
        reason="Native editor exhausted the step budget without an accepted patch.",
    )
