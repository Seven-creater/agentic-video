"""Recover missing or mixed coarse ASR intervals on a verified reference-aligned dub."""

from action_io import compact, checked_json
from dialogue_loop import board, indexed_frames
from media_tools import ff, read, save
from request_budget import BudgetExceeded


def dialogue_origins(reference, total):
    return {
        f"T{i}": {
            "out": [max(0, round(t["a"] * 30)), min(total, round(t["b"] * 30))],
            "role": t.get("speaker", "?"),
            "text": t.get("text", ""),
        }
        for i, t in enumerate(reference.get("turns", []), 1)
        if t.get("mode") == "dialogue"
        and min(total, round(t["b"] * 30)) > max(0, round(t["a"] * 30))
    }


def coverage_receipt(lines, origins, decisions):
    if not isinstance(decisions, dict) or set(decisions) - set(origins):
        raise ValueError("核对白的 decisions 必须按已给原段 ID 登记")
    result = {}
    for key, old in origins.items():
        a, b = old["out"]
        used = [
            i
            for i, line in enumerate(lines)
            if min(b, line["out"][1]) > max(a, line["out"][0])
        ]
        shared = sum(
            min(b, lines[i]["out"][1]) - max(a, lines[i]["out"][0]) for i in used
        )
        # A one-frame intersection cannot silently stand for an entire discarded utterance.
        matching = sum(
            min(b, lines[i]["out"][1]) - max(a, lines[i]["out"][0])
            for i in used if lines[i]["role"] == old["role"]
        )
        changed = old["role"] != "?" and 2 * matching < b - a
        decision = decisions.get(key)
        if not decision and (2 * shared < b - a or changed):
            raise ValueError(
                f"{key} {old} 缺覆盖或说者冲突。保留原段、修订 lines，或在 decisions 引用该段内实帧说明处置。"
            )
        if decision:
            if (
                not isinstance(decision, dict)
                or decision.get("kind")
                not in ("offscreen", "silence", "retimed", "reattributed", "unresolved")
                or type(decision.get("frame")) is not int
                or not a <= decision["frame"] < b
                or not str(decision.get("why") or "").strip()
            ):
                raise ValueError(
                    f"{key} 处置须含 kind、范围 [{a},{b}) 内的实际帧号 frame、具体观察 why"
                )
            if decision["kind"] in ("retimed", "reattributed") and not used:
                dest = decision.get("line")
                if type(dest) is not int or not 1 <= dest <= len(lines):
                    raise ValueError(f"{key} 移动后的发言需引用有效 line")
                used = [dest - 1]
        result[key] = {
            "out": [a, b],
            "lines": [i + 1 for i in used],
            "covered_frames": shared,
            "disposition": decision or {"kind": "retained"},
        }
    return result


def reconcile(
    gateway, folder, reference, audio, total, draft, clock, actors, narrative=None, reference_record=None
):
    origins = dialogue_origins(reference_record or {}, total)
    ref_dub = folder / "reference-with-locked-dub.mp4"
    ff(
        "-i",
        reference,
        "-i",
        audio,
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c",
        "copy",
        ref_dub,
    )
    marks = list(range(0, total, 12))
    pages = []
    for start in range(0, len(marks), 15):
        ns = marks[start : start + 15]
        p = folder / f"reference-clock-{start}.jpg"
        board(
            [(im, f"OUT F{n}") for n, im in zip(ns, indexed_frames(reference, ns))],
            p,
            3,
        )
        pages.append(p)
    prompt = (
        "你在制作前核对剧本。看原片画面、原字幕、固定配音。把真正说出的中文发言按同一人的一口气整理成台词及成片30fps区间。"
        "旧ASR时钟可能把停顿算进发言、漏了后半句话或跨说者，上一轮的推测可能错。检查最后一句到全片末尾。"
        "只登记剧情人物实际要出镜讲话的句子，画外叙述、歌词和纯动作跳过；没有适用对白可返回空数组。保留一句有意义的发言（允许停顿），明显的沉默/纯插镜不要计入时长。有争议用?。"
        "字幕只能辅助，谁在说不能仅凭切到哪张脸。统计口型时会用你给的帧段；说完的静默请剔除，尽可能给准确的起止。"
        '按顺序 JSON {"lines":[{"out":[开始帧,结束帧不含],"role":"角色ID或?","heard":"实际中文台词","why":"具体依据或存疑"}],"uncertain":"还有哪些没把握"}。'
        ' 原对白是覆盖账本。保留段自动按交集关联。若删除、移时或改说者，给 decisions:{原段ID:{kind:offscreen/silence/retimed/reattributed/unresolved,frame:该原段内帧号,why:证据,line:如移时指向新句号}}。'
        + compact(
            {
                "全片帧数": total,
                "叙事结构": narrative,
                "原对白段": origins,
                "角色": actors,
                "ASR": clock,
                "上轮按ASR区间观察": draft,
            }
        )
    )

    def valid(v):
        end = 0
        if not isinstance(v.get("lines"), list):
            raise ValueError("需要已核对白")
        for item in v["lines"]:
            a, b = item["out"]
            if (
                type(a) != int
                or type(b) != int
                or not end <= a < b <= total
                or item["role"] not in {*actors, "?"}
                or not item["heard"].strip()
                or not item["why"].strip()
            ):
                raise ValueError(
                    f"需顺序、互不覆盖的整数帧，上条结束 {end}，全片 {total}。可用 ? 记存疑"
                )
            end = b
        coverage_receipt(v["lines"],origins,v.get("decisions",{}))
        return True

    path = folder / "dialogue-clock.json"
    cached = read(path) if path.exists() else None
    try:
        if cached:
            valid(cached)
    except (KeyError, ValueError, TypeError):
        cached = None
    try:
        result = cached or checked_json(
            gateway,
            "mouth-dialogue-clock-coverage",
            prompt,
            valid,
            [ref_dub, *pages],
            limit=3200,
        )
    except (BudgetExceeded, ValueError) as err:
        if not origins or (
            not isinstance(err, BudgetExceeded)
            and not str(err).startswith("mouth-dialogue-clock-coverage")
        ):
            raise
        # Preserve the prior observation as provisional. Dropped/overlapping intervals
        # still count against final delivery until a grounded reread resolves them.
        lines = []
        for item in sorted(origins.values(), key=lambda t: t["out"]):
            if item["role"] in actors and (
                not lines or lines[-1]["out"][1] <= item["out"][0]
            ):
                lines.append(
                    {
                        "out": item["out"],
                        "role": item["role"],
                        "heard": item["text"],
                        "why": "保留上游参考，重新核对未完成",
                    }
                )
        result = {
            "lines": lines,
            "uncertain": "逐句核对未完成",
            "error": str(err)[-650:],
            "decisions": {
                k: {
                    "kind": "unresolved",
                    "frame": v["out"][0],
                    "why": "沿用上游时间范围待核",
                }
                for k, v in origins.items()
            },
        }
    result["coverage"] = coverage_receipt(result["lines"],origins,result.get("decisions",{}))
    save(folder / "dialogue-clock.json", result)
    return result
