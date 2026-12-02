"""Compile editor-selected source windows against a frozen dialogue clock."""

from copy import deepcopy

from action_io import fn
from media_tools import checked

NUM = {"type": "integer", "minimum": 0}
TEXT = {"type": "string", "minLength": 1}


def object_fields(**fields):
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def array(items):
    return {"type": "array", "items": items}


def casting(lines, scenes):
    names = list(
        dict.fromkeys(
            [line["role"] for line in lines]
            + [p for s in scenes for p in s.get("participants", [])]
        )
    )
    roles = {name: f"R{i}" for i, name in enumerate(names, 1)}
    return roles, [roles[l["role"]] for l in lines]


def menu(sources, roles, current, source_slots, review_slots):
    source = {"type": "string", "enum": list(sources)}
    window = object_fields(source=source, start=NUM, end=NUM)
    shots = array(window)
    binding = object_fields(
        role={"type": "string", "enum": list(roles.values())},
        appearance=TEXT,
        shots=shots,
    )
    cue = object_fields(cue={"type": "integer", "minimum": 1}, shots=shots)
    tools = [
        fn(
            "edit_dialogue",
            "建立或局改剪辑。bindings为各发言角色选实际画面，支持多个证据窗口；cues只填需独立设计的句号。仅替换给出的角色或句号。start包含、end不含，均为源帧。",
            {"bindings": array(binding), "cues": array(cue)},
            optional=("bindings", "cues"),
        )
    ]
    if source_slots:
        tools.append(
            fn(
                "inspect_source",
                "查看一段源视频；可在同一响应提出多笔独立查看。",
                {**window["properties"], "question": {"type": "string"}},
                optional=("question",),
            )
        )
    if current and review_slots:
        tools.append(
            fn(
                "watch_cues",
                "带声补看成片句号。一次返回前4个有效编号，逐项列出待补看和越界项。",
                {"cues": array({"type": "integer", "minimum": 1})},
            )
        )
    if current:
        tools.append(
            fn(
                "finish",
                "冻结当前剪辑并说明判断。列出仍有疑问的句号，没有则填空数组。",
                {
                    "verdict": {
                        "type": "string",
                        "enum": ["ready", "with_limitations"],
                    },
                    "issues": array({"type": "integer", "minimum": 1}),
                    "reason": TEXT,
                },
            )
        )
    return tools


def source_window(args, sources):
    source, start, end = args["source"], args["start"], args["end"]
    if not 0 <= start < end <= sources[source]["frames"]:
        raise ValueError(
            f"{source} 需要 0 <= start < end <= {sources[source]['frames']}，收到 {start}..{end}"
        )
    return source, start, end


def stage(plan, changes, roles, cue_roles, sources):
    pending = deepcopy(plan)
    errors = []
    if not any(changes.get(k) for k in ("bindings", "cues")):
        errors.append("请提供要调整的角色或句号及其源窗口")
    for field, key in [("bindings", "role"), ("cues", "cue")]:
        seen = set()
        for row in changes.get(field, []):
            target = row[key]
            prefix = f"{field}[{target}]"
            valid = (
                target in roles.values()
                if field == "bindings"
                else 1 <= target <= len(cue_roles)
            )
            if not valid or target in seen:
                errors.append(
                    f"{prefix} 编号无效或重复；同一角色的多个窗口放入同一个 shots"
                )
                continue
            seen.add(target)
            issues = []
            if not row["shots"]:
                issues.append("shots 为空")
            for j, shot in enumerate(row["shots"]):
                length = sources.get(shot["source"], {}).get("frames", 0)
                if not 0 <= shot["start"] < shot["end"] <= length:
                    issues.append(
                        f"shots[{j}] {shot['source']} 须 0 <= start < end <= {length}，收到 {shot['start']}..{shot['end']}"
                    )
            if issues:
                errors.extend(prefix + " " + s for s in issues)
            else:
                pending[field][str(target)] = row
    missing = sorted(set(cue_roles) - pending["bindings"].keys())
    if missing:
        errors.append("缺少发言角色的画面绑定 " + ",".join(missing))
    return pending, errors


def compile_plan(plan, lines, cue_roles, total, sources):
    """The actor and windows come from GLM. Short close-ups may loop on the locked audio."""
    cuts = []
    mapping = []
    role_occurrences = {}
    for idx, (line, role) in enumerate(zip(lines, cue_roles), 1):
        left = line["out"][0] if idx > 1 else 0
        right = lines[idx]["out"][0] if idx < len(lines) else total
        override = plan["cues"].get(str(idx))
        options = (override or plan["bindings"][role])["shots"]
        step = 0 if override else role_occurrences.get(role, 0)
        role_occurrences[role] = role_occurrences.get(role, 0) + 1
        pos = left
        first = len(cuts)
        while pos < right:
            shot = options[step % len(options)]
            size = min(shot["end"] - shot["start"], right - pos)
            cuts.append(
                {"source": shot["source"], "start": shot["start"], "frames": size}
            )
            pos += size
            step += 1
        mapping.append(
            {
                "cue": idx,
                "role": role,
                "speech": line["out"],
                "out": [left, right],
                "cut_indices": [first, len(cuts)],
            }
        )
    return checked(cuts, total, sources), mapping
