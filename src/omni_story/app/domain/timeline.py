"""Frame boundaries, cast continuity and compilation against a locked dialogue clock."""

from copy import deepcopy


def checked(rows, length, sources):
    if not isinstance(rows, list) or not rows:
        raise ValueError("剪辑表需要至少一刀")
    from omni_story.agent.tool_contract import Rejected

    pos = 0
    issues = []
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            issues.append({"row": i, "error": "expected_object"})
            continue
        source, start, duration = row.get("source"), row.get("start"), row.get("frames")
        if type(duration) is not int or duration <= 0:
            issues.append({"row": i, "field": "frames", "actual": duration})
            continue
        pos += duration
        if not isinstance(source, str) or source not in sources:
            issues.append({"row": i, "field": "source", "actual": source})
            continue
        frames = sources[source]["frames"]
        if type(start) is not int or not 0 <= start <= frames - duration:
            issues.append(
                {
                    "row": i,
                    "source": source,
                    "source_start": start,
                    "required": duration,
                    "source_total": frames,
                    "available": max(0, frames - start)
                    if type(start) is int and start >= 0
                    else None,
                    "allowed_source_start_to_keep_out": [0, frames - duration]
                    if frames >= duration
                    else [],
                }
            )
    if pos != length:
        issues.append({"field": "total_frames", "actual": pos, "required": length})
    if issues:
        raise Rejected(issues)
    return [{k: r[k] for k in ("source", "start", "frames")} for r in rows]


def casting(lines, scenes):
    names = list(
        dict.fromkeys(
            [line["role"] for line in lines]
            + [p for s in scenes for p in s.get("participants", [])]
        )
    )
    roles = {name: f"R{i}" for i, name in enumerate(names, 1)}
    return roles, [roles[l["role"]] for l in lines]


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
