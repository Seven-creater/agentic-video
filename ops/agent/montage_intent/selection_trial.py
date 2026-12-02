"""Render three proposed story beats and read each actual excerpt before a pool decision."""

from media_tools import FPS, checked, ff, inspect, save, sha


def reference_roles(reference):
    """Only bind to IDs introduced by the reference reader. Other inputs can remain open."""
    if not isinstance(reference, dict):
        return [], set()
    ids = [
        v["id"]
        for v in reference.get("cast", [])
        if isinstance(v, dict) and isinstance(v.get("id"), str)
    ]
    participants = {
        turn[field]
        for turn in reference.get("turns", [])
        if isinstance(turn, dict) and turn.get("mode") != "narration"
        and (not any(s.get("mode") for s in reference.get("scenes", [])) or
             any(s["id"] == turn.get("scene") and (s.get("mode") == "dialogue" or
                 turn.get("speaker") in s.get("people", [])) for s in reference["scenes"]))
        for field in ("speaker", "listener")
        if isinstance(turn.get(field), str)
    }
    return list(dict.fromkeys(ids)), participants.intersection(ids)


def validate_bindings(roles, sources, allowed=(), required=(), proof=()):
    if not isinstance(roles, list) or (required and not roles):
        raise ValueError("请列出本版采用的角色绑定")
    seen = set()
    identities = set()
    witnessed = {p["role"]: p["look"] for p in proof}
    for row in roles:
        role = row.get("role", "").strip()
        if allowed and role not in allowed:
            raise ValueError(
                f"每行只能对应一个参考角色 ID。收到 {role}，可用 {list(allowed)}"
            )
        if not role or role in seen:
            raise ValueError(f"同一角色需要一个当前绑定，重复 {role}")
        seen.add(role)
        source = sources.get(row.get("source"))
        if (
            not row.get("actor", "").strip()
            or not row.get("evidence", "").strip()
            or not source
        ):
            raise ValueError(f"{role} 缺演员外观或源证据")
        if "actor_id" in row or witnessed:
            actor_id = row.get("actor_id", "")
            candidates = source.get("people", [])
            if not actor_id or (actor_id != "?" and actor_id not in candidates):
                raise ValueError(
                    f"{role} 需单独填写该窗可见演员的目录编号 {candidates} 或 ?"
                )
            if actor_id != "?" and actor_id in identities:
                raise ValueError(f"两个角色绑定了同一演员 {actor_id}")
            identities.add(actor_id)
            expected = witnessed.get(role)
            role_proof = [p for p in proof if p["role"] == role]
            ids = {
                p["actor_id"]
                for p in role_proof
                if p.get("actor_id") not in (None, "?")
            }
            anchors = [
                p
                for p in proof
                if p.get("window") == row["source"] and p.get("frame") == row["frame"]
            ]
            same_witness = bool(anchors) and {p["role"] for p in anchors} == {role}
            if ids and actor_id not in ids and not row.get("recast_evidence"):
                raise ValueError(
                    f"{role} 的实帧依据绑定 {sorted(ids)}，如改选请附新演员实帧依据"
                )
            if (
                expected
                and not row.get("recast_evidence")
                and (actor_id in ids or same_witness)
            ):
                row["actor"] = expected
            if expected and expected != row["actor"] and not row.get("recast_evidence"):
                raise ValueError(
                    f"{role} 的已看外观为 {expected}。沿用该外观，或在 recast_evidence 单列重新选角的实帧依据"
                )
        if (
            type(row.get("frame")) is not int
            or not 0 <= row["frame"] < source["frames"]
        ):
            raise ValueError(f"{role} 依据帧超出源窗")
    missing = set(required) - seen
    if missing:
        raise ValueError(
            f"本版仍缺对话角色 {sorted(missing)}。可用演员“未知”并说明现有依据的缺口"
        )


def patch_bounds(args, total):
    left = args["left"]
    right = args.get("right")
    if right is None:
        lengths = [s.get("frames") for s in args["segments"]]
        if not lengths or any(type(n) is not int or n <= 0 for n in lengths):
            raise ValueError(
                "省略right时每段需明确刀长；若末段自动贴合，请指定成片right"
            )
        right = left + sum(lengths)
    if not 0 <= left < right <= total:
        raise ValueError(f"成片范围 [{left},{right}) 超出 [0,{total})")
    return left, right


def local_segments(segments, left, right, sources):
    from media_tools import checked

    if not segments:
        raise ValueError("局部替换需至少一个源段")
    rows = []
    remain = right - left
    for i, seg in enumerate(segments):
        duration = seg.get("frames", remain if i == len(segments) - 1 else None)
        if type(duration) is not int or duration <= 0:
            raise ValueError(
                f"局部第{i + 1}刀需要正刀长，只有最后一刀可省 frames；当前还剩 {remain}"
            )
        rows.append(dict(source=seg["source"], start=seg["start"], frames=duration))
        remain -= duration
    return checked(rows, right - left, sources)


def trial_cuts(proposal, sources):
    roles = proposal.get("cast")
    anchors = proposal.get("anchors")
    if isinstance(roles, list):
        validate_bindings(roles, sources)
    elif not isinstance(roles, str) or not roles.strip():
        raise ValueError("请说明拟用角色的外观和剧情身份")
    if not isinstance(anchors, list) or not 1 <= len(anchors) <= 3:
        raise ValueError("按本次试拼目的提交1到3段源画面和各自用途")
    cuts = []
    for row in anchors:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("beat"), str)
            or not row["beat"].strip()
        ):
            raise ValueError("每处需要一句叙事用途")
        length = row.get("frames")
        if type(length) is not int or not 1 <= length <= 2 * FPS:
            raise ValueError(f"每段应为1到{2 * FPS}帧")
        cuts.append(checked([row], length, sources)[0])
    return cuts


def observe_trial(folder, proposal, sources, observe, previous=None):
    cuts = trial_cuts(proposal, sources)
    folder.mkdir(parents=True, exist_ok=True)
    rows = []
    for n, cut in enumerate(cuts):
        path = folder / f"part{n}.mp4"
        a = cut["start"]
        ff(
            "-i",
            sources[cut["source"]]["path"],
            "-vf",
            f"trim=start_frame={a}:end_frame={a + cut['frames']},setpts=PTS-STARTPTS,scale=640:360",
            "-an",
            "-c:v",
            "libx264",
            "-crf",
            18,
            "-threads",
            2,
            path,
        )
        if int(inspect(path)[0]["nb_frames"]) != cut["frames"]:
            raise ValueError("试剪片段与源帧范围不一致")
        prompt = (
            "只观察这一个短片。按外观说实际可见几个人、各在哪一侧、谁面向谁，"
            "哪些人只露背影；看不清写未知。不要猜故事或身份。100字内输出 JSON 含 visible。"
        )
        signature = sha(path)
        old = next(
            (
                v
                for v in (previous or {}).get("observations", [])
                if v["media_sha256"] == signature
            ),
            None,
        )
        observation = old["evidence"] if old else observe(n, prompt, path)
        rows.append(
            dict(
                cut=cut,
                evidence=observation,
                media_sha256=signature,
                observation_reused=old is not None,
            )
        )
    listing = folder / "parts.txt"
    listing.write_text("".join(f"file 'part{n}.mp4'\n" for n in range(len(rows))))
    ff(
        "-f",
        "concat",
        "-safe",
        0,
        "-i",
        listing,
        "-c:v",
        "copy",
        "-an",
        folder / "trial.mp4",
    )
    if int(inspect(folder / "trial.mp4")[0]["nb_frames"]) != sum(
        c["frames"] for c in cuts
    ):
        raise ValueError("试剪组合长度不一致")
    record = {
        "proposal": proposal,
        "observations": rows,
        "trial_sha256": sha(folder / "trial.mp4"),
    }
    before = (previous or {}).get("observations", [])
    record["change"] = {
        "changed_parts": [
            n + 1
            for n, row in enumerate(rows)
            if n >= len(before) or before[n]["media_sha256"] != row["media_sha256"]
        ],
        "previous_cast": (previous or {}).get("proposal", {}).get("cast"),
        "applied_cast": proposal["cast"],
        "same_file": previous is not None
        and previous["trial_sha256"] == record["trial_sha256"],
    }
    save(folder / "receipt.json", record)
    return record


def edit_from_endpoints(rows, total, sources):
    if not isinstance(rows, list) or not rows:
        raise ValueError("时间线为空")
    from omni_story.agent.tool_contract import Rejected

    pos = 0
    result, errors = [], []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            errors.append({"row": index, "error": "expected_object"})
            pos = None
            continue
        end, start, source = row.get("end"), row.get("start"), row.get("source")
        if "source_end" in row:
            if (
                "frames" in row
                or "end" in row
                or type(start) is not int
                or type(row["source_end"]) is not int
                or row["source_end"] <= start
            ):
                errors.append(
                    {"row": index, "error": "source_end 必须是独立的源止帧，大于源起帧"}
                )
            elif pos is not None:
                end = pos + row["source_end"] - start
        if "frames" in row:
            if "end" in row or type(row["frames"]) is not int or row["frames"] <= 0:
                errors.append({"row":index, "error":"use positive frames or absolute end, never both"})
            elif pos is not None:
                end = pos + row["frames"]
        if (
            type(end) is not int
            or not 0 < end <= total
            or (pos is not None and end <= pos)
        ):
            errors.append(
                {"row": index, "field": "end", "value": end, "after": pos, "max": total}
            )
        length = end - pos if type(end) is int and pos is not None else None
        if not isinstance(source, str) or source not in sources:
            errors.append(
                {
                    "row": index,
                    "field": "source",
                    "value": source,
                    "error": "unknown_window",
                }
            )
        elif type(start) is not int or start < 0:
            errors.append(
                {
                    "row": index,
                    "field": "start",
                    "value": start,
                    "error": "invalid_source_offset",
                }
            )
        elif length is not None and length > sources[source]["frames"] - start:
            available = max(0, sources[source]["frames"] - start)
            errors.append(
                {
                    "row": index,
                    "source": source,
                    "source_start": start,
                    "out": [pos, end],
                    "required": length,
                    "available": available,
                    "source_total": sources[source]["frames"],
                    "deficit": length - available,
                    "allowed_source_start_to_keep_out": [
                        0,
                        sources[source]["frames"] - length,
                    ]
                    if length <= sources[source]["frames"]
                    else [],
                    "latest_absolute_end_at_current_start": pos + available,
                }
            )
        result.append({"source": source, "start": start, "frames": length})
        pos = end if type(end) is int else None
    if pos != total:
        errors.append({"field": "timeline_end", "required": total, "actual": pos})
    if errors:
        raise Rejected(errors)
    return checked(result, total, sources)
