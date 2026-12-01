"""Single GLM search, trial, timeline and review loop over a fixed audio clock."""

import argparse
import json
import os
import shutil
from pathlib import Path
from action_io import compact, fn, native_action, UnresolvedDraft, run_lock
from dialogue_loop import board, indexed_frames
from assets import load_assets, source_note, sample_pages
from handoff import retrieve, scene_fields
from selection_trial import (
    edit_from_endpoints,
    observe_trial,
    trial_cuts,
    local_segments,
    validate_bindings,
    reference_roles,
)
from start import r, gw, lib, prefix, ask
from task_context import (
    narrative,
    experience_packet,
    pinned,
    decision_experience,
    used_facts,
)
from cast_continuity import (
    main_groups,
    timeline_coverage,
    window_search,
    parallel_search,
    pool_duration,
    search_memory,
)
from media_tools import read, save, sha, ff, render, audio_hash, expand, subrows
from request_budget import BudgetExceeded
from omni_story.agent.review_evidence import identified
from omni_story.agent.tool_contract import call_receipts

S = {"type": "string", "minLength": 1}
I = {"type": "integer", "minimum": 0}
A = {"type": "array", "items": S}


def fixed_clock(audio):
    from audio_clock import check_clock

    return check_clock(audio, read(Path(os.environ["DIALOGUE_CLOCK"])))


def source_overlaps(cuts, sources):
    offsets = []
    issues = []
    pos = 0
    for i, c in enumerate(cuts, 1):
        info = sources[c["source"]]
        ident = info.get("source_sha", c["source"])
        start = round(info.get("origin_seconds", 0) * 30) + c["start"]
        end = start + c["frames"]
        for j, prior, lo, hi, out in offsets:
            a, b = max(start, lo), min(end, hi)
            if prior == ident and a < b:
                issues.append(
                    {
                        "cuts": [j, i],
                        "source_frames": [a, b],
                        "out_ranges": [
                            [out + a - lo, out + b - lo],
                            [pos + a - start, pos + b - start],
                        ],
                    }
                )
        offsets.append((i, ident, start, end, pos))
        pos += c["frames"]
    return issues


def cut_evidence(cuts, notes):
    result = []
    pos = 0
    for cut in cuts:
        source, start, length = cut["source"], cut["start"], cut["frames"]
        note = notes.get(source, {})
        events = note.get("observed", note).get("events", [])
        used = [
            {
                "source_frames": [
                    max(start, e["out"][0]),
                    min(start + length, e["out"][1]),
                ],
                "seen": e["seen"],
            }
            for e in events
            if start < e["out"][1] and e["out"][0] < start + length
        ]
        result.append(
            {
                "out": [pos, pos + length],
                "source": source,
                "in": [start, start + length],
                "observed_in_cut": used,
                "proposed_use": note.get("proposed", {}).get("use"),
            }
        )
        pos += length
    return result


def expected_speakers(cues, reference):
    modes = {s["id"]: s.get("mode", "unknown") for s in reference.get("scenes", [])}
    return {
        i: sorted(
            {
                t["speaker"]
                for t in reference.get("turns", [])
                if t.get("mode", modes.get(t["scene"]))
                not in ("narration", "visual", "unknown")
                and t.get("speaker") not in (None, "?")
                and round(t["a"] * 30) < b
                and a < round(t["b"] * 30)
            }
        )
        for i, (a, b) in enumerate(cues, 1)
    }


def pending_scenes(story, reviews, version):
    pending = []
    for scene in story.get("scenes", []):
        if scene.get("kind", "main") != "main":
            continue
        spans = []
        for rec in reviews:
            if rec["version"] != version:
                continue
            for finding in rec["observed"].get("scene_findings", []):
                if finding["id"] != scene["id"]:
                    continue
                a, b = finding.get("inspected_out", rec["out"])
                # A later view supersedes only its own interval.
                spans = [
                    (u, v)
                    for lo, hi in spans
                    for u, v in ((lo, min(a, hi)), (max(b, lo), hi))
                    if u < v
                ]
                if finding["status"] == "supported":
                    spans.append((a, b))
        end = round(scene.get("a", 0) * 30)
        for lo, hi in sorted(spans):
            if lo > end + 1:
                break
            end = max(end, hi)
        if not spans or end < round(scene.get("b", 0) * 30) - 1:
            pending.append(scene["id"])
    return pending


def scoped_findings(rows, ranges, left):
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise ValueError("scene_findings 需逐场列出")
    local = [r for r in rows if r.get("id") in ranges]
    if len(local) != len(ranges) or {r["id"] for r in local} != set(ranges):
        raise ValueError(f"逐场各报告一次，本次需 {list(ranges)}")
    findings = []
    for row in local:
        lo, hi = ranges[row["id"]]
        at, status = row.get("frame"), row.get("status")
        if (
            status not in ("supported", "gap", "unknown")
            or not isinstance(row.get("seen"), str)
            or not row["seen"].strip()
        ):
            raise ValueError("场次需有观察状态和具体所见")
        if isinstance(at, str):
            try:
                at = json.loads(at)
            except ValueError:
                pass
        if type(at) is int and lo <= at < hi:
            start, end = at, at + 1
        elif (
            isinstance(at, list)
            and len(at) == 2
            and all(type(n) is int for n in at)
            and lo <= at[0] < at[1] <= hi
        ):
            start, end = at
        elif at is None and status in ("gap", "unknown"):
            start = end = None
        else:
            raise ValueError(
                f"{row['id']} 需在局部 [{lo},{hi}) 给出整数帧或半开帧范围；明确缺失或未知可填 null"
            )
        findings.append(
            {
                **row,
                "frame": left + start if start is not None else None,
                "evidence_out": [left + start, left + end]
                if start is not None
                else None,
                "inspected_out": [left + lo, left + hi],
            }
        )
    return findings


def read_window(
    folder,
    version,
    sources,
    cues,
    left,
    right,
    silent,
    ask_json,
    tag,
    story=None,
    cast=(),
):
    film = folder / f"v{version}.mp4"
    clip = folder / (tag + ".mp4")
    proxy_fps = 30 if right - left < 3 else 10
    ff(
        "-ss",
        str(left / 30),
        "-i",
        film,
        "-t",
        str((right - left) / 30),
        "-vf",
        f"fps={proxy_fps},scale=640:360",
        *(["-an"] if silent else ["-map", "0:v:0", "-map", "0:a:0", "-c:a", "aac"]),
        "-threads",
        2,
        clip,
    )
    relevant = {i: [a, b] for i, (a, b) in enumerate(cues, 1) if a < right and left < b}
    local_cues = {
        i: [max(a, left) - left, min(b, right) - left] for i, (a, b) in relevant.items()
    }
    scene_ranges = {
        s["id"]: [
            max(left, round(s["a"] * 30)) - left,
            min(right, round(s["b"] * 30)) - left,
        ]
        for s in (story or {}).get("scenes", [])
        if "a" in s and round(s["a"] * 30) < right and left < round(s["b"] * 30)
    }
    msg = (
        "只看本段实际成片。按编号说明可辨识的说者或未知、同伴和画面依据。允许反应镜。"
        "报告显著动作是否从头重复，以及实际出现的事件或人物关系是否清楚。本段首帧为0，30帧每秒。依据请在下表对应句子的片段内帧范围中选，左右端分别含和不含。"
        '输出 {"lines":[{"n":句号,"who":"外观或未知","evidence":"具体所见","out":[起,止]}],"issues":"问题及位置或无"}。'
        + "每句另填 role=实际可归属的话音角色ID或?，use=speaker/reaction/voiceover/unknown；反应镜仅在上下文清楚时写可归属的发言人。"
        "另给 scene_findings，只为本段表中各场次填一项 {id,status:supported/gap/unknown,frame:局部整数帧或半开帧范围,seen:谁做了什么或具体缺口}。明确缺失或未知可填 null。"
        "看所采用的演员，原人物造型、场地和道具可以替换。只有足以看懂本场主要关系及行动才填supported，主要关系或行动看不懂、换演员或明显动作重播都要定位；允许不同道具、地点和动作表达同一段叙事。"
        + compact(
            {
                "采用的外观": {v["role"]: v["actor"] for v in cast},
                "本段可见场次帧": scene_ranges,
                "任务形态": [
                    s
                    for s in (story or {}).get("scenes", [])
                    if s["id"] in scene_ranges
                ],
                "口径": "画外音或纯画面区间，who 可填画外音或无画内发言者。按画面叙事举证。",
                "clip_frames": right - left,
                "fps": 30,
                "silent": silent,
                "clip_local_lines": local_cues,
            }
        )
    )

    def valid(obj):
        rows = obj.get("lines")
        if not isinstance(rows, list) or len(rows) != len(relevant):
            raise ValueError(f"需要逐项报告句号 {list(relevant)}")
        if any(type(v.get("n")) != int for v in rows) or {v["n"] for v in rows} != set(
            relevant
        ):
            raise ValueError("句号缺失或重复")
        scoped_findings(obj.get("scene_findings", []), scene_ranges, left)
        for row in rows:
            if cast and (
                row.get("role") not in {v["role"] for v in cast} | {"?"}
                or row.get("use") not in ("speaker", "reaction", "voiceover", "unknown")
            ):
                raise ValueError("role 填实际发言归属或 ?，use 填镜头用途")
            out = row.get("out", [])
            a, b = local_cues[row["n"]]
            if (
                len(out) != 2
                or any(type(v) != int for v in out)
                or not a <= out[0] < out[1] <= b
            ):
                raise ValueError(f"句{row['n']}的片段内依据范围应落在 {[a, b]}")
            if not all(
                isinstance(row.get(k), str) and row[k].strip()
                for k in ["who", "evidence"]
            ):
                raise ValueError("每句须交回观察或未知")
        return True

    observed = ask_json(tag, msg, [clip], limit=2500, validate=valid)
    observed = {
        **observed,
        "scene_findings": scoped_findings(
            observed.get("scene_findings", []), scene_ranges, left
        ),
        "outside_review_scene_ids": [
            s.get("id")
            for s in observed.get("scene_findings", [])
            if s.get("id") not in scene_ranges
        ],
        "lines": [
            {**row, "clip_out": row["out"], "out": [left + n for n in row["out"]]}
            for row in observed["lines"]
        ],
    }
    mapping = expand(read(folder / f"v{version}.json")["cuts"])
    source_runs = []
    for index in range(left, right):
        k, n = mapping[index]
        if (
            source_runs
            and source_runs[-1]["source"] == k
            and source_runs[-1]["source_end"] == n
        ):
            source_runs[-1]["end"] += 1
            source_runs[-1]["source_end"] += 1
        else:
            source_runs.append(
                dict(
                    start=index,
                    end=index + 1,
                    source=k,
                    source_start=n,
                    source_end=n + 1,
                )
            )
    return dict(
        version=version,
        film_sha=sha(film),
        proxy_sha=sha(clip),
        out=[left, right],
        silent=silent,
        proxy_fps=proxy_fps,
        provider_sampling="unknown",
        observed=observed,
        source_ranges=source_runs,
    )


def remaining(cues, reviews, version, expected=None):
    pending = []
    for i, (a, b) in enumerate(cues, 1):
        if expected is not None and not expected.get(i):
            continue
        spans = []
        for rec in reviews:
            if rec["version"] != version or rec["silent"]:
                continue
            for line in rec["observed"]["lines"]:
                if (
                    line["n"] != i
                    or (
                        expected is not None
                        and (
                            line.get("role") not in expected[i]
                            or line.get("use") not in ("speaker", "reaction")
                            or (
                                line.get("use") == "speaker"
                                and line["who"] in ("画外音", "无画内发言者", "旁白")
                            )
                        )
                    )
                    or not identified(line["who"])
                    or not identified(line["evidence"])
                ):
                    continue
                evidence = line.get("out")
                if isinstance(evidence, list) and len(evidence) == 2:
                    spans.append(
                        (
                            max(a, rec["out"][0], evidence[0]),
                            min(b, rec["out"][1], evidence[1]),
                        )
                    )
        end = a
        for lo, hi in sorted(spans):
            if lo > end:
                break
            end = max(end, hi)
        if end < b:
            pending.append(i)
    return pending


def preserved_reviews(reviews, version, film_sha, changed, cues, total):
    """Carry observable evidence only where the shot and its two boundary frames survive."""

    def intact(a, b):
        return not any(
            lo < min(total, b + 1) and max(0, a - 1) < hi for lo, hi in changed
        )

    carried = []
    for rec in reviews:
        if rec["version"] != version:
            continue
        a, b = rec["out"]
        origin = rec.get("original_media") or {
            "film_sha": rec["film_sha"],
            "out": [a, b],
            "version": version,
        }
        copy = {
            **rec,
            "version": version + 1,
            "from_version": version,
            "film_sha": film_sha,
            "original_media": origin,
        }
        if intact(a, b):
            carried.append(copy)
            continue
        for s in rec["observed"].get("scene_findings", []):
            lo, hi = s.get("inspected_out", [a, b])
            if intact(lo, hi):
                carried.append(
                    {
                        **copy,
                        "out": [lo, hi],
                        "observed": {"lines": [], "scene_findings": [s]},
                        "inherited_scope": "unchanged_scene_only",
                    }
                )
        for line in rec["observed"]["lines"]:
            first, last = cues[line["n"] - 1]
            left, right = max(a, first), min(b, last)
            if left >= right or not intact(left, right):
                continue
            mapping = []
            for item in rec["source_ranges"]:
                lo, hi = max(left, item["start"]), min(right, item["end"])
                if lo < hi:
                    mapping.append(
                        {
                            **item,
                            "start": lo,
                            "end": hi,
                            "source_start": item["source_start"] + lo - item["start"],
                            "source_end": item["source_end"] - (item["end"] - hi),
                        }
                    )
            carried.append(
                {
                    **copy,
                    "out": [left, right],
                    "source_ranges": mapping,
                    "observed": {"lines": [line]},
                    "inherited_scope": "unchanged_cue_only",
                }
            )
    return carried


def freeze_state(folder, state, cues):
    file = folder / f"v{state['version']}.mp4"
    save(
        folder / "frozen.json",
        {
            "status": state["status"],
            "reason": state.get("reason", state.get("gap")),
            "version": state["version"],
            "file": str(file) if file.exists() else None,
            "sha256": sha(file) if file.exists() else None,
            "pending": remaining(
                cues, state["reviews"], state["version"], state.get("expected_speakers")
            ),
            "pending_scenes": pending_scenes(
                state.get("story", {}), state["reviews"], state["version"]
            ),
            "cuts": state["cuts"],
        },
    )


def work(label, resume_rejected=False, recheck_cast=False, resume_budget=False):
    with run_lock(r / label):
        return run_edit(label, resume_rejected, recheck_cast, resume_budget)


def run_edit(label, resume_rejected=False, recheck_cast=False, resume_budget=False):
    folder = r / label
    folder.mkdir(parents=True, exist_ok=True)
    inputs = folder / "input"
    inputs.mkdir(exist_ok=True)
    audio = Path(os.environ["EDIT_AUDIO"])
    total, cues = fixed_clock(audio)
    timing = read(Path(os.environ["DIALOGUE_CLOCK"]))
    common = read(r / "common.json")
    initial = read(r / "initial-pool.json")
    role_ids, speakers = reference_roles(common["reference"])
    groups = main_groups(common["reference"])
    check_ensemble = any(len(g) >= 2 for g in groups.values())
    handoff = common["windows"] if isinstance(common.get("windows"), dict) else {}
    proof = handoff.get("proof", [])
    story = narrative(common["reference"])
    nominations = {
        n["id"]: n
        for page in common.get("nominations", [])
        for n in page.get("evidence", [])
    }
    context = {
        "narrative": story,
        "可回看的提名及叙事用途": {k: v["use"] for k, v in nominations.items()},
        "reference": common["reference"],
        "selected_cast_evidence": proof,
        "gap_scope": handoff.get("gap_scope", {}),
        "source_windows_already_inspected": handoff.get("viewed_windows", {}),
        "handoff_gap": (common.get("windows") or {}).get("gap")
        if isinstance(common.get("windows"), dict)
        else None,
        "cues": timing["lines"],
        "cue_origin": timing.get("origin", "绑定原配音"),
        "total_frames": total,
        "fps": 30,
    }
    contract = {
        "audio": audio_hash(audio),
        "common": sha(r / "common.json"),
        "notes": sha(r / "initial-notes.json"),
        "catalog": sha(Path(os.environ["VIDEO_CATALOG"])),
        "pool": {k: sha(Path(v["path"])) for k, v in initial.items()},
        "clock": cues,
        "clock_sha": sha(Path(os.environ["DIALOGUE_CLOCK"])),
    }
    snap = pinned()
    if snap is not None:
        contract["experience_sha"] = snap["sha256"]
    stored = folder / "state.json"
    if stored.exists():
        state = read(stored)
        previous = state["contract"]
        if previous == {k: v for k, v in contract.items() if k != "clock_sha"}:
            # Legacy snapshots recorded cue ranges and the encoded audio fingerprint.
            state["contract"] = contract
        if state["contract"] != contract:
            raise ValueError("输入已变，请另开运行目录")
    else:
        state = {
            "contract": contract,
            "pool": initial,
            "notes": read(r / "initial-notes.json"),
            "events": [],
            "reviews": [],
            "version": -1,
            "cuts": [],
            "trial": None,
            "history": [],
            "status": "running",
        }
        save(stored, state)
    state["expected_speakers"] = expected_speakers(cues, common["reference"])
    state["story"] = story
    if state["status"] != "running" and not (folder / "frozen.json").exists():
        freeze_state(folder, state, cues)
    if state["status"] == "rejected" and resume_rejected:
        idx = len(state["events"])
        action = f"{prefix}-{label}-step{idx}"
        receipts = sorted((r / "ledger").glob(action + "-fix*/rejected.json"))
        if not receipts:
            raise ValueError("找不到该轮的被拒草稿")
        saved = receipts[-1]
        failure = read(saved)
        reply = read(saved.parent / "response.json")["response"]["choices"][0][
            "message"
        ]
        if failure.get("draft"):
            try:
                edit_from_endpoints(failure["draft"]["cuts"], total, state["pool"])
            except ValueError as error:
                failure.update(error=str(error), issues=getattr(error, "issues", []))
        save(folder / f"rejected-state-{idx}.json", state)
        save(folder / f"rejected-freeze-{idx}.json", read(folder / "frozen.json"))
        state.update(
            status="running",
            pending_draft=failure,
            history=call_receipts(reply, failure),
        )
        state.pop("gap", None)
        state["events"].append(
            {"tool": "rejected", "result": failure, "recovered": True}
        )
        save(stored, state)
    if (
        recheck_cast
        and check_ensemble
        and state["version"] >= 0
        and not (state.get("ensemble") or {}).get("verified_against_declared_cast")
    ):
        from ensemble_review import review_cast

        idx = len(state["events"])
        save(folder / f"pre-cast-audit-{idx}.json", state)
        if (folder / "frozen.json").is_file():
            save(folder / f"pre-cast-freeze-{idx}.json", read(folder / "frozen.json"))

        def audit_request(tag, prompt, media, limit, validate):
            return ask(label + "-" + tag, prompt, media, limit, validate)

        audit = review_cast(
            folder,
            state["version"],
            common["reference"],
            total,
            audit_request,
            cast=state["cast"],
        )
        if (folder / "frozen.json").is_file():
            (folder / "frozen.json").replace(folder / f"pre-cast-freeze-{idx}.json")
        state["ensemble"] = audit
        state["events"].append({"tool": "recheck_declared_cast", "result": audit})
        state.update(status="running", history=[])
        state.pop("reason", None)
        state.pop("gap", None)
        save(stored, state)
    if resume_budget and state["status"] in ("budget", "step_budget"):
        budget = gw.budgets[prefix + "-" + label + "-"].snapshot()
        if (
            budget["remaining_requests"] <= 0
            or budget["remaining_unreserved_tokens"] <= 0
        ):
            raise ValueError("续跑前需留有额外预算")
        index = len(state["events"])
        (folder / "frozen.json").replace(folder / f"budget-freeze-{index}.json")
        state["events"].append({"tool": "resume_budget", "result": budget})
        state.update(status="running", history=[])
        state.pop("gap", None)
        save(stored, state)
    if state["status"] != "running":
        return state
    shutil.copyfile(audio, inputs / "line.m4a")
    pool = state["pool"]
    for k, v in pool.items():
        item = lib["windows"][k]
        v.update(
            source_sha=item["source_sha"],
            origin_seconds=item["start"],
            people=item["people"],
        )

    def request(tag, question, media=(), limit=1600, validate=None):
        return ask(label + "-" + tag, question, media, limit, validate)

    for step in range(len(state["events"]), int(os.environ.get("EDIT_STEP_LIMIT", 24))):
        version = state["version"]
        oldcuts = state["cuts"]
        version_key = {"version": {"type": "integer", "enum": [version]}}
        source = {"type": "string", "enum": list(pool)}
        row = {
            "type": "object",
            "properties": {
                "source": source,
                "start": I,
                "end": I,
                "frames": {"type": "integer", "minimum": 1},
            },
            "required": ["source", "start"],
            "oneOf": [{"required": ["end"]}, {"required": ["frames"]}],
            "additionalProperties": False,
        }
        cuts = {"type": "array", "items": row}
        binding = {
            "type": "object",
            "properties": {
                "role": {"type": "string", "enum": role_ids} if role_ids else S,
                "actor": {
                    **S,
                    "description": "一个稳定外观名，沿用已看的选角 proof.look",
                },
                "actor_id": {
                    **S,
                    "description": "该演员的单一目录 ID；未知或目录错写 ?",
                },
                "recast_evidence": {"type": "string"},
                "source": source,
                "frame": I,
                "evidence": S,
            },
            "required": ["role", "actor", "actor_id", "source", "frame", "evidence"],
            "additionalProperties": False,
        }
        cast = {
            "type": "array",
            "items": binding,
            "minItems": int(bool(speakers)),
            "description": "对话中每个参考角色一行，一人一个贯穿全片的外观及源帧证据；未找到可写未知并说明。配角按需列出。",
        }
        segments = {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "source": source,
                    "start": I,
                    "frames": {"type": "integer", "minimum": 1},
                },
                "required": ["source", "start"],
                "additionalProperties": False,
            },
        }
        edit = fn(
            "submit_timeline",
            "创建或重排完整时间线。每刀填 frames（刀长）或 end（成片绝对结束帧，不含），二选一。start 是素材内起帧。",
            {"cast": cast, "cuts": cuts, "reason": S},
        )
        anchor = {
            "type": "object",
            "properties": {
                "source": source,
                "start": I,
                "frames": {"type": "integer", "minimum": 1, "maximum": 60},
                "beat": S,
            },
            "required": ["source", "start", "frames", "beat"],
            "additionalProperties": False,
        }
        trial = fn(
            "recast_or_recut_trial",
            "提交本次试拼的演员分配和1到3个源段，可只看一个说者或一组问答。试拼长度独立于成片。",
            {
                "cast": cast,
                "anchors": {
                    "type": "array",
                    "items": anchor,
                    "minItems": 1,
                    "maxItems": 3,
                },
            },
        )
        look = fn(
            "inspect_source",
            "实看单个源片的指定连续区间。",
            {"source": source, "start": I, "end": I, "question": S},
        )
        finish = fn(
            "finish",
            "已有作品可确认完成，证据不足或素材无解时可带具体缺口结束。",
            {
                "status": {"type": "string", "enum": ["complete", "incomplete"]},
                "reason": S,
            },
        )
        schemas = [edit, trial, look, finish]
        if check_ensemble and version >= 0:
            schemas.append(
                fn(
                    "review_ensemble",
                    "静音核对当前版跨场互动，在源帧对照外同时看整段运动，给出共享外观与新搭档依据。",
                    version_key,
                )
            )
        if label != "A":
            schemas.append(
                fn(
                    "search_windows",
                    "按需要沿用的演员标签或外观与互动词检索全库，直接得到可补入的源窗和交谈者。",
                    {"actors": A, "query": {"type": "string"}, "offset": I},
                )
            )
        if state["events"]:
            schemas.append(
                fn(
                    "recall_action",
                    "按历史轮号取回完整工具回执及源帧证据，不额外调用看片模型。",
                    {"step": I},
                )
            )
        if label != "A":
            schemas.append(
                fn(
                    "reopen_library",
                    "按当前画面的缺口从全库查场景，scenes可为空。",
                    {"gap": S, "scenes": A},
                )
            )
            schemas.append(
                fn(
                    "add_windows",
                    "实看并加入1至4个不同源窗。",
                    {"ids": {**A, "uniqueItems": True, "minItems": 1, "maxItems": 4}},
                )
            )
            schemas.append(
                fn("browse_scene", "查看全库已知场次的所有源窗。", {"scene": S})
            )
        if version >= 0:
            schemas.extend(
                [
                    fn(
                        "look_current",
                        "带声或静音看当前成片的连续区间，开始含结束不含。",
                        {
                            **version_key,
                            "left": I,
                            "right": I,
                            "silent": {"type": "boolean"},
                        },
                    ),
                    fn(
                        "patch_timeline",
                        "只替换指定成片区间，段内传源起帧和刀长。最后一刀可省frames自动用余长。",
                        {
                            **version_key,
                            "left": I,
                            "right": I,
                            "segments": segments,
                            "reason": S,
                        },
                    ),
                ]
            )
        pending = remaining(cues, state["reviews"], version, state["expected_speakers"])
        story_gaps = pending_scenes(story, state["reviews"], version)
        pool_view = {
            k: {
                "frames": v["frames"],
                "catalog_people": lib["windows"][k]["people"],
                "seen": state["notes"].get(k),
            }
            for k, v in pool.items()
        }
        supplement_pages, supplement_frames = [], {}
        if version >= 0 and label != "A":
            from assets import recently_added_frames

            supplement_pages, supplement_frames = recently_added_frames(
                folder / "candidate-sheets", state["events"], pool
            )
        experience = experience_packet(
            "dialogue", common["reference"], {k: lib["windows"][k] for k in pool}
        )
        basis = {
            **(
                {
                    "补入源窗的实帧图": supplement_frames,
                    "看片依据": "附图为库中实际源帧（非成片）。若目录或前次口述跟图不符，请用图复核同一演员和交谈对象。",
                }
                if supplement_pages
                else {}
            ),
            "任务": context,
            "缺少叙事证据的场次": story_gaps,
            "本版逐场所见": [
                v
                for e in state["reviews"]
                if e["version"] == version
                for v in e["observed"].get("scene_findings", [])
            ][-12:],
            "素材": pool_view,
            "版": version,
            "已剪": oldcuts,
            "各刀实际覆盖的动作": cut_evidence(oldcuts, state["notes"]),
            "上次试剪": state["trial"],
            "未完成带声辨认的句号": pending,
            "近期行动": [
                (i, e["tool"]) for i, e in list(enumerate(state["events"]))[-6:]
            ],
            "已看源区间": [
                (v["source"], v["source_frames"]) for v in state.get("source_views", [])
            ][-16:],
            "当前版角色分配": state.get("cast"),
            "跨场关系实帧复看": state.get("ensemble"),
            "各组已检索素材拍到了谁及是否真正用到": search_memory(
                state["events"], lib["windows"], pool, oldcuts
            )
            if label != "A"
            else [],
            "每场已举证源窗的无重复时长上限": pool_duration(
                common["reference"], proof, pool
            )
            if check_ensemble
            else [],
            "各场实际用了哪些选材依据": timeline_coverage(
                common["reference"], proof, oldcuts
            )
            if proof and oldcuts
            else [],
            "素材足够性决策": "按当前叙事段判断。若池内镜头已够可直接用；回库请针对现有画面无法表达的具体缺口。人物是否延续或更换以参考为准。",
            "经验": decision_experience(experience, schemas),
            "逐句复看": [
                {v["n"]: v["who"] for v in review["observed"]["lines"]}
                for review in state["reviews"]
                if review["version"] == version
            ][-5:],
            "尚缺逐帧证据的句": pending,
            "缺口搜索口径": "同款物件搜不到时，核对先前提名里有没有同一演员的替代动作。命中文字目录不等于看过或穷尽可剪方案。",
            "停止依据": "区间检出和跨场判断可能漏检；结合已看成片、实际缺口和成本，自主决定是否提交。",
            "本轮预算": gw.budgets[prefix + "-" + label + "-"].snapshot(),
            "片内当前可用": gw.case_budget.snapshot() if gw.case_budget else None,
            "成本说明": "每次决策至少1次模型请求，看片通常再用1次；试剪最多3次新看片。已有素材可以直接首剪，保留带声复看与停止的额度。",
            "重用源帧供判断": source_overlaps(oldcuts, pool),
        }
        msg = (
            "你是唯一剪辑师，固定原音。对白优先让观众认出说者和回应，画外叙述或纯画面用镜头表达事件，保留参考的表达方式。按当前状态自行选择搜、试、剪、看或停，台词情绪可以由配音完成。"
            + compact(basis)
        )
        packet = folder / f"input-step-{step}.json"
        if packet.exists():
            msg = read(packet)["prompt"]
        else:
            save(packet, {"version": version, "prompt": msg})
        if version < 0:
            pages = sample_pages(folder / "sheets", pool)
        else:
            pages = supplement_pages

        def validate(name, args):
            if name == "recall_action" and not 0 <= args["step"] < len(state["events"]):
                raise ValueError("无此轮回执")
            if name == "submit_timeline":
                validate_bindings(args["cast"], pool, role_ids, speakers, proof)
                edit_from_endpoints(args["cuts"], total, pool)
            elif name == "recast_or_recut_trial":
                validate_bindings(args["cast"], pool, role_ids, proof=proof)
                trial_cuts(args, pool)
            elif (
                name == "finish"
                and args["status"] == "complete"
                and (
                    version < 0
                    or pending
                    or story_gaps
                    or (state.get("ensemble") or {}).get("feasible_from_visible_pairs")
                    is False
                    or not any(r["version"] == version for r in state["reviews"])
                )
            ):
                raise ValueError(
                    f"版本 {version} 未核清。对白{pending}，场次{story_gaps}，角色关系{(state.get('ensemble') or {}).get('missing_declared_roles')}。可重看/调整，或选 incomplete 带缺口停止"
                )
            elif name in ("look_current", "patch_timeline"):
                if not 0 <= args["left"] < args["right"] <= total:
                    raise ValueError("成片范围越界")
                if name == "patch_timeline":
                    local_segments(args["segments"], args["left"], args["right"], pool)
            elif (
                name == "inspect_source"
                and not 0
                <= args["start"]
                < args["end"]
                <= pool[args["source"]]["frames"]
            ):
                raise ValueError("源范围越界")
            elif name == "add_windows" and (
                not 1 <= len(set(args["ids"])) == len(args["ids"]) <= 4
                or any(k not in lib["windows"] for k in args["ids"])
            ):
                raise ValueError("需1到4个已知不同窗口")
            elif name == "browse_scene" and args["scene"] not in lib["scenes"]:
                raise ValueError("场号无效")
            elif name == "reopen_library" and set(args["scenes"]) - set(lib["scenes"]):
                raise ValueError("含无效场号")

        tag = f"{prefix}-{label}-step{step}"
        try:
            name, args, message = native_action(
                gw,
                tag,
                msg,
                schemas,
                validate,
                pages,
                history=state["history"],
                pending=state.get("pending_draft"),
                batch_inspections=True,
                batch_searches=True,
                batch_reviews=True,
                text_only_repairs=True,
                grow_truncated_output=True,
            )
        except BudgetExceeded as err:
            state.update(status="budget", gap=str(err))
            break
        except UnresolvedDraft as err:
            state["pending_draft"] = err.receipt
            state["history"] = err.history
            state["events"].append({"tool": "rejected", "result": err.receipt})
            save(stored, state)
            continue
        receipt = {}
        try:
            if name == "recall_action":
                receipt = state["events"][args["step"]]["result"]
            elif name == "review_ensemble":
                from ensemble_review import review_cast

                state["ensemble"] = review_cast(
                    folder,
                    version,
                    common["reference"],
                    total,
                    request,
                    motion=True,
                    cast=state.get("cast"),
                )
                receipt = state["ensemble"]
            elif name == "parallel_search":
                receipt = parallel_search(
                    lib["windows"], args["queries"], state.get("cast", [])
                )
            elif name == "search_windows":
                receipt = window_search(
                    lib["windows"],
                    args["actors"],
                    args["query"],
                    args["offset"],
                    bindings=state.get("cast", []),
                )
            elif name == "reopen_library":
                hits = retrieve(
                    lib["scenes"],
                    args["gap"],
                    [n for p in common.get("nominations", []) for n in p["picks"]],
                    args["scenes"],
                )
                ids = list(
                    dict.fromkeys(
                        args["scenes"]
                        + [v["id"] for v in hits["matches"]]
                        + hits["previous"]
                    )
                )
                receipt = {
                    **hits,
                    "scenes": {k: scene_fields(lib["scenes"][k]) for k in ids},
                    "nominated_uses": {
                        k: nominations[k]["use"] for k in ids if k in nominations
                    },
                }
            elif name == "browse_scene":
                receipt = {
                    k: [v["frames"], v["people"], v["action"], v["speech"]]
                    for k, v in lib["windows"].items()
                    if k.split(":")[0] == args["scene"]
                }
            elif name == "add_windows":
                added = load_assets(args["ids"])
                for k, v in added.items():
                    v.update(
                        people=lib["windows"][k]["people"],
                        source_sha=lib["windows"][k]["source_sha"],
                        origin_seconds=lib["windows"][k]["start"],
                    )
                    state["notes"][k] = source_note(
                        k, lambda key, *a, **kw: request(f"{step}-{key}", *a, **kw)
                    )
                    pool[k] = v
                receipt = {
                    "available": list(added),
                    "notes": {k: state["notes"][k] for k in added},
                }
            elif name == "recast_or_recut_trial":

                def see(i, q, p):
                    return request(
                        f"{step}-part{i}",
                        q,
                        [p],
                        validate=lambda o: bool(o.get("visible")),
                    )

                state["trial"] = observe_trial(
                    folder / f"trial{step}", args, pool, see, state["trial"]
                )
                receipt = state["trial"]
            elif name in ("inspect_source", "inspect_sources"):
                jobs = args.get(
                    "inspections",
                    [{"id": message["tool_calls"][0]["id"], "args": args}],
                )
                results = {}
                for j, job in enumerate(jobs):
                    q = job["args"]
                    clip = folder / f"source{step}-{j}.mp4"
                    cached = next(
                        (
                            v
                            for v in state.get("source_views", [])
                            if v["source"] == q["source"]
                            and v["source_frames"] == [q["start"], q["end"]]
                            and v.get("question") == q["question"]
                        ),
                        None,
                    )
                    if cached:
                        results[job["id"]] = {**cached, "cached": True}
                        continue
                    try:
                        source_file = Path(pool[q["source"]]["path"])
                        first, last = q["start"], q["end"]
                        frames = sorted({first, (first + last - 1) // 2, last - 1})
                        sheet = clip.with_suffix(".jpg")
                        board(
                            [
                                (frame, f"source frame {idx}")
                                for frame, idx in zip(
                                    indexed_frames(source_file, frames), frames
                                )
                            ],
                            sheet,
                            len(frames),
                        )
                        media = [sheet]
                        if last - first >= 4:
                            ff(
                                "-i",
                                source_file,
                                "-vf",
                                f"trim=start_frame={first}:end_frame={last},setpts=PTS-STARTPTS,fps=10,scale=640:360",
                                "-an",
                                "-threads",
                                2,
                                clip,
                            )
                            media.insert(0, clip)

                        def visible(obj):
                            if (
                                not isinstance(obj, dict)
                                or not isinstance(obj.get("visible"), str)
                                or not obj["visible"].strip()
                            ):
                                raise ValueError(
                                    '需要 {"visible":"一句简短可见事实或未知"}'
                                )
                            return True

                        obs = request(
                            f"{step}-observe{j}",
                            q["question"]
                            + ' 仅以实帧回答，格式 {"visible":"一句可见事实或未知"}。',
                            media,
                            validate=visible,
                        )
                        observed = {
                            "source": q["source"],
                            "source_frames": [q["start"], q["end"]],
                            "silent": True,
                            "media_shas": [sha(p) for p in media],
                            "exact_source_frames": frames,
                            "seen": obs,
                        }
                        observed["question"] = q["question"]
                        state.setdefault("source_views", []).append(observed)
                    except (BudgetExceeded, ValueError) as err:
                        observed = {"executed": False, "error": str(err)}
                    results[job["id"]] = observed
                receipt = {"individual_results": results}
            elif name in ("submit_timeline", "patch_timeline"):
                if name == "submit_timeline":
                    rows = edit_from_endpoints(args["cuts"], total, pool)
                else:
                    a, b = args["left"], args["right"]
                    part = local_segments(args["segments"], a, b, pool)
                    rows = subrows(oldcuts, 0, a) + part + subrows(oldcuts, b, total)
                new = expand(rows)
                prior = expand(oldcuts)
                changed = [
                    i for i, p in enumerate(new) if i >= len(prior) or p != prior[i]
                ]
                spans = []
                for i in changed:
                    if spans and spans[-1][1] == i:
                        spans[-1][1] += 1
                    else:
                        spans.append([i, i + 1])
                receipt = {
                    "changed_ranges": spans,
                    "changed_frames": len(changed),
                    "version": version,
                    "applied_cast": args.get("cast", state.get("cast")),
                }
                if changed:
                    save(inputs / "sources.json", pool)
                    movie = folder / f"v{version + 1}.mp4"
                    render(folder, rows, movie, total=total)
                    state.update(version=version + 1, cuts=rows)
                    save(
                        folder / f"v{version + 1}.json",
                        {"cuts": rows, "sha256": sha(movie)},
                    )
                    receipt.update(version=version + 1, sha256=sha(movie))
                    state["reviews"].extend(
                        preserved_reviews(
                            state["reviews"],
                            version,
                            receipt["sha256"],
                            spans,
                            cues,
                            total,
                        )
                    )
                recast = state.get("cast") != receipt["applied_cast"]
                if state.get("cast") and recast:
                    state["reviews"] = [
                        v for v in state["reviews"] if v["version"] != state["version"]
                    ]
                state["cast"] = receipt["applied_cast"]
                if check_ensemble and (changed or recast or not state.get("ensemble")):
                    from ensemble_review import review_cast

                    state["ensemble"] = None
                    try:
                        state["ensemble"] = review_cast(
                            folder,
                            state["version"],
                            common["reference"],
                            total,
                            request,
                            cast=state["cast"],
                        )
                        receipt["ensemble"] = state["ensemble"]
                    except (ValueError, BudgetExceeded) as error:
                        receipt["ensemble_unverified"] = str(error)
                if proof:
                    receipt["selected_source_evidence"] = timeline_coverage(
                        common["reference"], proof, rows
                    )
            elif name in ("look_current", "look_ranges"):
                reads = (
                    args["reads"]
                    if name == "look_ranges"
                    else [{"id": message["tool_calls"][0]["id"], "args": args}]
                )
                replies = {}
                for j, job in enumerate(reads):
                    q = job["args"]
                    cached = next(
                        (
                            v
                            for v in state["reviews"]
                            if v["version"] == version
                            and v["out"] == [q["left"], q["right"]]
                            and v["silent"] == q["silent"]
                        ),
                        None,
                    )
                    if cached:
                        replies[job["id"]] = {**cached, "cached": True}
                        continue
                    tag = f"{step}-review" if len(reads) == 1 else f"{step}-review-{j}"
                    try:
                        result = read_window(
                            folder,
                            version,
                            pool,
                            cues,
                            q["left"],
                            q["right"],
                            q["silent"],
                            request,
                            tag,
                            story,
                            state.get("cast", []),
                        )
                        state["reviews"].append(result)
                        replies[job["id"]] = result
                    except (ValueError, BudgetExceeded) as error:
                        replies[job["id"]] = {"executed": False, "error": str(error)}
                        if isinstance(error, BudgetExceeded):
                            state.update(status="budget", gap=str(error))
                receipt = (
                    {"individual_results": replies}
                    if name == "look_ranges"
                    else replies[reads[0]["id"]]
                )
            elif name == "finish":
                state.update(status=args["status"], reason=args["reason"])
                receipt = {
                    "status": state["status"],
                    "version": version,
                    "pending": pending,
                    "pending_scenes": story_gaps,
                }
        except BudgetExceeded as err:
            state.update(status="budget", gap=str(err))
            receipt = {"executed": False, "error": str(err)}
        except (ValueError, KeyError) as err:
            receipt = {"executed": False, "error": str(err)}
        if experience:
            cited = list(args.get("experience_refs", []))
            for collection in ("inspections", "queries", "reads"):
                for subcall in args.get(collection, []):
                    cited.extend(subcall["args"].get("experience_refs", []))
            receipt["cited_experience"] = list(dict.fromkeys(cited))
            receipt["source_fact_frames"] = used_facts(experience, state["cuts"])
            if name == "recast_or_recut_trial":
                receipt["trial_fact_frames"] = used_facts(experience, args["anchors"])
        state["events"].append(
            {
                "tool": name,
                "provider_tool": message["tool_calls"][0]["function"]["name"],
                "args": args,
                "call_id": message["tool_calls"][0]["id"],
                "result": receipt,
            }
        )
        if name in ("submit_timeline", "patch_timeline") and "error" not in receipt:
            state.pop("pending_draft", None)
        summary = receipt
        if name == "reopen_library" and "scenes" in receipt:
            summary = {k: v for k, v in receipt.items() if k != "scenes"}
            summary["detail"] = {
                "recall_action": step,
                "browse_scene": list(receipt["scenes"]),
            }
        state["history"] = call_receipts(message, summary)
        save(stored, state)
        if state["status"] != "running":
            break
    if state["status"] == "running":
        state["status"] = "step_budget"
    save(stored, state)
    freeze_state(folder, state, cues)
    return state


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("group", choices=["A", "B"])
    cli.add_argument("--resume-rejected", action="store_true")
    cli.add_argument(
        "--recheck-cast",
        action="store_true",
        help="升级旧的未核对选角的复看，保留原片和调用账本",
    )
    cli.add_argument(
        "--resume-budget",
        action="store_true",
        help="在同一账本的新累计额度内继续未完成的时间线",
    )
    cli.add_argument(
        "--dialogue-pass",
        type=Path,
        metavar="PARENT_GROUP",
        help="锁定父版选材和原声，按实际发言及源嘴部实帧重剪",
    )
    cli.add_argument(
        "--recheck-dialogue",
        action="store_true",
        help="从已冻结的未解决对白继续，保留父版与原账本",
    )
    cli.add_argument(
        "--reference-video", type=Path, help="与固定配音时钟对应的原参考视频"
    )
    a = cli.parse_args()
    if a.dialogue_pass:
        if not a.reference_video:
            cli.error("--dialogue-pass 需要 --reference-video")
        from dialogue_pass import run

        run(
            a.dialogue_pass,
            r,
            a.reference_video,
            Path(os.environ["EDIT_AUDIO"]),
            read(Path(os.environ["DIALOGUE_CLOCK"])),
            a.recheck_dialogue,
        )
    else:
        work(a.group, a.resume_rejected, a.recheck_cast, a.resume_budget)
