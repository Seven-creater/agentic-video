"""A frame-exact picture track over a read-only reference dialogue track."""

from copy import deepcopy

from action_io import fn

from omni_story.agent.tool_contract import Rejected

TEXT = {"type": "string", "minLength": 1}
FRAME = {"type": "integer", "minimum": 0}
POS = {"type": "integer", "minimum": 1}


def obj(**fields):
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def array(items, maximum=80):
    return {"type": "array", "items": items, "minItems": 1, "maxItems": maximum}


def fail(field, reason):
    raise Rejected([{"path": field, "message": reason}])


def segments(sources):
    return array(
        obj(
            source={"type": "string", "enum": list(sources)},
            source_start_frame={**FRAME, "description": "源片的绝对入帧"},
            output_end_frame={
                **POS,
                "description": "成片时间轴的绝对出帧，禁止填源片出帧",
            },
        )
    )


def anchors(lines, total):
    marks = {f"L{n}": line["out"][1] for n, line in enumerate(lines, 1)}
    for n, line in enumerate(lines, 1):
        if line["out"][0] and (n == 1 or line["out"][0] > lines[n - 2]["out"][1]):
            marks[f"before-L{n}"] = line["out"][0]
    marks["END"] = total
    return marks


def audio_assembly(sources, lines, total):
    marks = anchors(lines, total)
    take = obj(
        source={"type": "string", "enum": list(sources)}, source_start_frame=FRAME
    )
    take["properties"]["play_frames"] = POS
    take["properties"]["repeat_period_frames"] = POS
    return fn(
        "assemble_on_audio",
        "按原声锚点快速做完整首剪。每组 from 自动承接上一组，until 填一个更晚的锚点，末组到 END。"
        "可跨过中间锚点。每个 take 由你选素材和源起帧。组内非末刀必填 play_frames，给后续每刀至少留1帧；组末刀可省略刀长自动铺满。多组有误可一次重提完整剪表。"
        "要复用确实适合循环的说话近景可显式给 repeat_period_frames。原声不变。",
        {
            "groups": array(
                obj(until={"type": "string", "enum": list(marks)}, takes=array(take))
            )
        },
    )


def _audio_group_cuts(group, n, start, end, sources, cut_budget):
    cuts = []
    pos = start
    for j, take in enumerate(group["takes"]):
        field = ["groups", n, "takes", j]
        later = len(group["takes"]) - j - 1
        maximum = end - pos - later
        if maximum < 1:
            fail(
                field,
                f"第{n + 1}组剩余{end - pos}帧，容不下余下{later + 1}刀；缩短前刀或减少刀数",
            )
        length = take.get("play_frames", end - pos)
        if (later and "play_frames" not in take) or not 1 <= length <= maximum:
            fail(
                field + ["play_frames"],
                f"第{n + 1}组此刀可用1..{maximum}帧，需为后续{later}刀预留时长。仅末刀可省略刀长。",
            )
        period = take.get("repeat_period_frames", length)
        src = take["source_start_frame"]
        available = sources[take["source"]]["frames"] - src
        if min(period, length) > available:
            fail(
                field + ["source_start_frame"],
                f"源起帧 {src} 后只剩 {available} 帧，需 {min(period, length)} 帧，换源入点或拆刀",
            )
        while length:
            dur = min(period, length)
            pos += dur
            cuts.append({"source": take["source"], "start": src, "end": pos})
            length -= dur
            if len(cuts) > cut_budget:
                fail(field, "展开超过200刀，请使用较长可复用近景")
    if pos != end:
        fail(
            ["groups", n, "takes"],
            f"还差{end - pos}帧，末刀可省 play_frames 自动铺至锚点",
        )
    return cuts


def from_audio_anchors(args, sources, lines, total):
    marks = anchors(lines, total)
    pos = 0
    cuts = []
    issues = []
    for n, group in enumerate(args["groups"]):
        end = marks[group["until"]]
        if end <= pos:
            fail(["groups", n, "until"], f"锚点需晚于当前成片帧 {pos}")
        try:
            cuts.extend(_audio_group_cuts(group, n, pos, end, sources, 200 - len(cuts)))
        except Rejected as error:
            issues.extend(error.issues)
        pos = end
    if issues:
        raise Rejected(issues)
    if pos != total:
        fail(["groups", -1, "until"], f"最后一组应铺至END，仍缺{total - pos}帧")
    return {"cuts": cuts}


def timeline_tools(state, sources):
    rows = segments(sources)
    if not state["cuts"]:
        return [
            fn(
                "assemble",
                "一次排整场。每刀 source_start_frame 是源起帧，output_end_frame 是该刀成片绝对出帧。成片从0起无空洞，出帧不含。允许一句多刀、一刀多句。",
                {"cuts": rows},
            )
        ]
    base = {"type": "integer", "const": state["revision"]}
    edits = array(obj(first=TEXT, last=TEXT, cuts=rows))
    return [
        fn(
            "patch_cuts",
            "原子替换指定镜头ID区间，可拆刀、合刀、移动中间切点。每组最后的output_end_frame沿用被替换范围的成片出帧；改共享切点请把相邻两刀作为一组。只提交变动。",
            {"base": base, "edits": edits, "validate_only": {"type": "boolean"}},
            optional=("validate_only",),
        ),
        fn(
            "slip_cuts",
            "指定镜头保持成片位置和长度，只平移源入点，可一次改多刀。",
            {
                "base": base,
                "changes": array(obj(id=TEXT, delta={"type": "integer"})),
                "validate_only": {"type": "boolean"},
            },
            optional=("validate_only",),
        ),
    ]


def validate_rows(rows, start, end, sources):
    pos = start
    for i, row in enumerate(rows):
        duration = row["end"] - pos
        if duration <= 0:
            fail(["cuts", i, "output_end_frame"], f"成片出帧必须超过 {pos}")
        maximum = sources[row["source"]]["frames"] - duration
        if not 0 <= row["start"] <= maximum:
            fail(
                ["cuts", i, "source_start_frame"],
                f"源起帧合法 0..{maximum}，刀长 {duration}；不足可拆刀",
            )
        pos = row["end"]
    if pos != end:
        fail(
            ["cuts", -1, "output_end_frame"],
            f"该范围的最后成片出帧必须为 {end}，收到 {pos}",
        )


def scopes(ranges):
    merged = []
    for a, b in sorted(ranges):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(b, merged[-1][1])
        else:
            merged.append([a, b])
    return merged


def subtract(ranges, start, end):
    return [
        [a, b]
        for l, r in ranges
        for a, b in ((l, min(r, start)), (max(l, end), r))
        if a < b
    ]


def picture_rows(rows):
    return [
        {
            "source": row["source"],
            "start": row["source_start_frame"],
            "end": row["output_end_frame"],
        }
        if "source_start_frame" in row
        else row
        for row in rows
    ]


def edit_picture(state, name, args, sources, total, lines):
    cuts = state["cuts"]
    ver = state["revision"] + 1
    if name != "assemble" and args["base"] != state["revision"]:
        fail(["base"], f"当前剪表版本为 {state['revision']}")
    if name == "assemble":
        if cuts:
            fail(["cuts"], "已有剪表，请按镜头ID局改")
        rows = picture_rows(args["cuts"])
        validate_rows(rows, 0, total, sources)
        return [dict(row, id=f"v{ver}-{n}") for n, row in enumerate(rows, 1)], [
            [0, total]
        ]
    ids = [row["id"] for row in cuts]
    ranges = []
    proposed = []

    def index(identity):
        if identity not in ids:
            fail(["id"], f"{identity} 不在当前剪表；可用 {ids}")
        return ids.index(identity)

    if name == "slip_cuts":
        for row in args["changes"]:
            i = index(row["id"])
            proposed.append(
                (i, i, [{**cuts[i], "start": cuts[i]["start"] + row["delta"]}])
            )
    else:
        for group in args["edits"]:
            a, b = index(group["first"]), index(group["last"])
            proposed.append((a, b, picture_rows(group["cuts"])))
    result = deepcopy(cuts)
    previous = len(cuts)
    for a, b, rows in sorted(proposed, key=lambda v: v[0], reverse=True):
        if b < a or b >= previous:
            fail(["edits"], "镜头区间方向错误或重复")
        previous = a
        left, right = cuts[a - 1]["end"] if a else 0, cuts[b]["end"]
        validate_rows(rows, left, right, sources)
        result[a : b + 1] = [
            dict(
                row,
                id=cuts[a]["id"]
                if len(rows) == 1 and a == b
                else f"v{ver}-{a + 1}-{j}",
            )
            for j, row in enumerate(rows, 1)
        ]
        # Include adjacent dialogue turns so changing a reply also reopens the handoff.
        near = [
            i
            for i, line in enumerate(lines)
            if line["out"][0] < right and line["out"][1] > left
        ]
        if near:
            left = min(left, lines[max(0, near[0] - 1)]["out"][0])
            right = max(right, lines[min(len(lines) - 1, near[-1] + 1)]["out"][1])
        ranges.append([max(0, left - 6), min(total, right + 6)])
    if [(r["source"], r["start"], r["end"]) for r in result] == [
        (r["source"], r["start"], r["end"]) for r in cuts
    ]:
        fail(["edits"], "未改变任何源帧，已有版本可以复看或停止")
    return result, scopes(ranges + state["pending"])


def mapping(cuts, lines):
    out = []
    for i, line in enumerate(lines, 1):
        pieces = []
        pos = 0
        a, b = line["out"]
        for row in cuts:
            l, r = max(a, pos), min(b, row["end"])
            if l < r:
                start = row["start"] + l - pos
                pieces.append(
                    {
                        "id": row["id"],
                        "source": row["source"],
                        "out": [l, r],
                        "src": [start, start + r - l],
                    }
                )
            pos = row["end"]
        out.append({"line": i, "out": line["out"], "pieces": pieces})
    return out
