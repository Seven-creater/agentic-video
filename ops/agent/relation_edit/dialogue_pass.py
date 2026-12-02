"""A fixed-picture-pool dialogue pass on the normal edit timeline, with source and render evidence."""

import hashlib
import os
import shutil
from pathlib import Path

from request_budget import BudgetExceeded
from model_request import MediaInputRejected
from action_io import (
    UnresolvedDraft,
    compact,
    fn,
    native_action,
    interrupted_action,
    run_lock,
    checked_json,
)
from audio_clock import check_clock
from dialogue_clock_review import reconcile
from media_tools import (
    audio_hash,
    checked,
    expand,
    ff,
    proxy,
    read,
    render,
    save,
    sha,
    subrows,
    repeated_source_ranges,
)
from model_request import Gateway
from omni_story.agent.tool_contract import call_receipts
from omni_story.library.dialogue_mouth_tracks import rendered_mouths_by_actor
from speech_evidence import prepare
from speaker_focus import focus_read, attribution, observed_role, actor_labels
from render_witness import compare, stop_observations
from task_context import (
    narrative,
    experience_packet,
    pinned,
    decision_experience,
    used_facts,
    shown_refs,
)


def use_full_frame_observations(slots, looks):
    for key, slot in slots.items():
        obs = looks.get(key, {})
        slot["primary"] = obs.get("primary", "?")
        slot["observation_status"] = obs.get("observation_status","observed")
        slot["loopable"] = bool(
            slot["stable"] and obs.get("replay_motion") == "stationary_speech"
        )


def dialogue_gaps(scores, focus, witnesses, line_reviews=()):
    reviews = {e["line"]: e for e in line_reviews if "line" in e}
    pending = []
    for row, view in zip(scores, focus):
        n = row["line"]
        review = reviews.get(n, {})
        reaction = review.get("use") == "reaction" and review.get(
            "attributed_role"
        ) == row.get("role")
        credited_review = (
            review.get("use") in ("speaker", "reaction")
            and review.get("attributed_role") == row.get("role")
            and row.get("role") not in (None, "?")
        )
        if (
            (view.get("uncovered", 0) and not credited_review)
            or review.get("restart") == "visible"
            or view["conflict"]
            or (
                not reaction
                and (
                    not view["clear"]
                    or (not row["expected_frames"] and not witnesses.get(str(n)))
                )
            )
        ):
            pending.append(n)
    return pending


def dialogue_stop(requested, gaps, replay_checks):
    # A stop is an action. Its evidence grade remains independent of the author's assessment.
    return {
        "stop": "model",
        "status": "incomplete" if gaps or replay_checks else requested,
        "model_requested_status": requested,
        "pending": gaps,
        "pending_replay": replay_checks,
    }


def slot_conflict(slot, role):
    if slot.get("observation_status") == "failed":
        return "全景观察没有成功，可重新看片或保留原镜"
    if slot["actor"] != role:
        return f"口型片段属于 {slot['actor']}，需要 {role}"
    if slot.get("primary") not in (None, "?", role):
        return f"全画面主要动嘴者为 {slot['primary']}，与 {role} 冲突，可改用其他证据或保留原镜"
    return None


def edit_capacity(lines, slots):
    rows = []
    for n, line in enumerate(lines, 1):
        need = line["out"][1] - line["out"][0]
        usable = {
            k: s
            for k, s in slots.items()
            if not slot_conflict(s, line["role"]) and s["end"] > s["start"]
        }
        capacity = sum(s["end"] - s["start"] for s in usable.values())
        available = (
            need if any(s["loopable"] for s in usable.values()) else min(need, capacity)
        )
        rows.append(
            {
                "line": n,
                "role": line["role"],
                "slots": list(usable),
                "usable_frames": available,
                "missing_frames": need - available,
            }
        )
    return rows


def apply_lines(parent, lines, actions, slots, pool, total):
    """Only requested dialogue intervals change. Each returned frame maps back to a real source frame."""
    grouped = {}
    nested = set()
    for action in actions:
        n = action["line"]
        if "uses" in action:
            if n in grouped or "slot" in action or "frames" in action:
                raise ValueError("同一句不能混用整组和单段，或提交两组")
            nested.add(n)
            grouped[n] = action["uses"]
        else:
            if "slot" not in action or n in nested:
                raise ValueError("每行须有 slot 或 uses，同一句沿用相同写法")
            grouped.setdefault(n, []).append(
                {k: v for k, v in action.items() if k != "line"}
            )
    pos = 0
    new = []
    for n, uses in sorted(grouped.items()):
        act = {"line": n, "uses": uses}
        idx = act["line"] - 1
        if not 0 <= idx < len(lines):
            raise ValueError("句号越界")
        line = lines[idx]
        a, b = line["out"]
        new += subrows(parent, pos, a)
        need = b - a
        for idx2, use in enumerate(act["uses"]):
            key = use["slot"]
            if key not in slots:
                raise ValueError(f"未知口型片段 {key}")
            slot = slots[key]
            conflict = slot_conflict(slot, line["role"])
            if conflict:
                raise ValueError(f"edits 句{idx + 1} 段 {key}: {conflict}")
            size = slot["end"] - slot["start"]
            default = need if idx2 == len(act["uses"]) - 1 else min(need, size)
            length = use.get("frames", default)
            if type(length) != int or not 1 <= length <= need:
                raise ValueError(
                    f"句{idx + 1}剩余 {need} 帧，显式刀长须在 1～{need}。一段循环到句末只需提交一个 slot。"
                )
            if not slot["loopable"] and sum(u["slot"] == key for u in act["uses"]) > 1:
                raise ValueError(f"段 {key} 有明显动作，不可用重复项目绕过循环检查")
            if size <= 0 or (length > size and not slot["loopable"]):
                raise ValueError(
                    f"段 {key} 有 {size} 帧，不能循环这个动作；可缩短并组合其他段"
                )
            need -= length
            while length:
                count = min(length, size)
                new.append(
                    {"source": slot["source"], "start": slot["start"], "frames": count}
                )
                length -= count
        if need:
            raise ValueError(f"句{idx + 1}尚缺{need}帧")
        pos = b
    new += subrows(parent, pos, total)
    return checked(new, total, pool)


def apply_ranges(parent, lines, edits, slots, pool, total):
    """Replace half-open picture ranges. The locked dialogue clock and untouched frames survive."""
    cursor = 0
    cuts = []
    for edit in sorted(edits, key=lambda item: item["start"]):
        n, start, end = edit["line"], edit["start"], edit["end"]
        if type(n) is not int or not 1 <= n <= len(lines):
            raise ValueError("句号越界")
        a, b = lines[n - 1]["out"]
        left = lines[n - 2]["out"][1] if n > 1 else 0
        right = lines[n]["out"][0] if n < len(lines) else total
        if (type(start) is not int or type(end) is not int or
                not max(left, cursor) <= start < end <= right or not (start < b and end > a)):
            raise ValueError(f"第{n}句替换区间须与 [{a},{b}) 相交，在 [{left},{right}) 内且与其他修改不重叠")
        key = edit["slot"]
        if key not in slots:
            raise ValueError(f"未知片段 {key}")
        slot = slots[key]
        conflict = slot_conflict(slot, lines[n - 1]["role"])
        if conflict:
            raise ValueError(conflict)
        source_start = edit.get("source_start", slot["start"])
        if type(source_start) is not int or not slot["start"] <= source_start < slot["end"]:
            raise ValueError(f"{key} 的源入点必须在 [{slot['start']},{slot['end']})")
        if end - start > slot["end"] - source_start and not slot["loopable"]:
            raise ValueError(f"{key} 从此入点只余 {slot['end'] - source_start} 帧，可缩短成片区间")
        cuts += subrows(parent, cursor, start)
        remaining = end - start
        while remaining:
            count = min(remaining, slot["end"] - source_start)
            cuts.append({"source": slot["source"], "start": source_start, "frames": count})
            remaining -= count
            source_start = slot["start"]
        cursor = end
    cuts += subrows(parent, cursor, total)
    return checked(cuts, total, pool)


def range_tool(version, capacity):
    available = [r for r in capacity if r["slots"]]
    if not available:
        return []
    fields = {
        "line": {"type": "integer", "enum": [r["line"] for r in available]},
        "start": {"type": "integer", "minimum": 0},
        "end": {"type": "integer", "minimum": 1},
        "slot": {"type": "string", "enum": sorted({k for r in available for k in r["slots"]})},
        "source_start": {"type": "integer", "minimum": 0},
    }
    item = {"type": "object", "properties": fields, "required": ["line", "start", "end", "slot"],
            "additionalProperties": False}
    return [fn("patch_dialogue_ranges",
               "局部换画面，未选区间保留当前镜头。start、end 是整片绝对帧，左含右不含。区间须与该句相交，可延至相邻空白但不能盖住别句。source_start 可省略或选段内源帧，各区间不得重叠，同句的可用 slot 见逐句可执行性。",
               {"version": {"type": "integer", "enum": [version]},
                "edits": {"type": "array", "minItems": 1, "items": item}})]


def measure(film, cuts, lines, pool, observed, total):
    case = {
        "clips": pool,
        "lines": [
            {"id": i, "actor": l["role"], "at": l["out"][0], "end": l["out"][1]}
            for i, l in enumerate(lines, 1)
        ],
        "total": total,
        "fps": 30,
    }
    edits = []
    pos = 0
    for c in cuts:
        edits.append({"at": pos, "in": c["start"], "clip": c["source"]})
        pos += c["frames"]
    actual = rendered_mouths_by_actor(case, Path("/"), film, edits, observed)
    rows = []
    for i, l in enumerate(lines, 1):
        expected = set(actual[i].get(l["role"], []))
        others = set().union(*(v for k, v in actual[i].items() if k != l["role"]))
        rows.append(
            {
                "line": i,
                **l,
                "frames": l["out"][1] - l["out"][0],
                "expected_frames": len(expected),
                "other_only": len(others - expected),
                "both": len(expected & others),
                "first_expected": min(expected) if expected else None,
                "confirmed_frame_numbers": sorted(expected),
            }
        )
    return rows


def review_changed_story(folder, parent, now, story, clock, gw):
    from edit import read_window, pending_scenes
    from run_case import changed_story_scenes

    version = now["version"]
    film_sha = sha(folder / f"v{version}.mp4")
    affected = changed_story_scenes(story, parent["cuts"], now["cuts"])
    findings = {}

    def ask(tag, prompt, media, limit, validate):
        return checked_json(gw, tag, prompt, validate, media, limit)

    for i, scene in enumerate(story.get("scenes", [])):
        key = scene["id"]
        if key not in affected:
            continue
        a, b = round(scene["a"] * 30), round(scene["b"] * 30)
        if not 0 <= a < b <= sum(c["frames"] for c in now["cuts"]):
            findings[key] = {
                "supported": False,
                "out": [a, b],
                "error": "场次超出当前音轨",
            }
            continue
        try:
            review = read_window(
                folder,
                version,
                {},
                [],
                a,
                b,
                False,
                ask,
                f"mouth-story-v{version}-{i}",
                {"scenes": [scene]},
                now["contract"]["cast"],
            )
            findings[key] = {
                "supported": not pending_scenes({"scenes": [scene]}, [review], version),
                "review": review,
            }
        except (ValueError, BudgetExceeded, MediaInputRejected) as error:
            findings[key] = {"supported": False, "out": [a, b], "error": str(error)}
    return {
        "film_sha": film_sha,
        "parent_sha": parent["sha256"],
        "clock_sha": clock,
        "scenes": findings,
    }


def run(parent, folder, reference, audio, timing, recheck=False, *, local_ranges=False, fixed_evidence=()):
    with run_lock(folder):
        state = read(parent / "state.json")
        frozen = read(parent / "frozen.json")
        before = Path(frozen["file"])
        if sha(before) != frozen["sha256"] or state["cuts"] != frozen["cuts"]:
            raise ValueError("父版指纹/时间线不符")
        total, bounds = check_clock(audio, timing)
        if timing.get("source_sha256") != sha(reference) or audio_hash(
            before
        ) != audio_hash(audio):
            raise ValueError("原参考、时钟或父版配音不匹配")
        pool = state["pool"]
        actors = {x["role"]: x["actor"] for x in state["cast"]}
        common = read(parent.parent / "common.json")
        contract = {
            "parent": sha(before),
            "clock": timing,
            "source": sha(reference),
            "dub": audio_hash(audio),
            "cast": state["cast"],
            "pool": {k: sha(Path(v["path"])) for k, v in pool.items()},
        }
        story = narrative(common["reference"])
        menu_feedback = os.environ.get("EDIT_FEASIBILITY_FEEDBACK", "1") == "1"
        observation_feedback = os.environ.get("EDIT_OBSERVATION_FEEDBACK", "1") == "1"
        contract["decision_policy"] = [menu_feedback, observation_feedback]
        snap = pinned()
        if snap is not None:
            contract["experience_sha"] = snap["sha256"]
        open_library = os.environ.get("EDIT_OPEN_LIBRARY") == "1"
        if local_ranges:
            contract["local_ranges"] = True
        if fixed_evidence:
            if open_library:
                raise ValueError("固定候选池实验不可同时搜索全库")
            contract["fixed_window_evidence"] = [sha(path) for path in fixed_evidence]
        if open_library:
            contract["open_catalog"] = sha(Path(os.environ["VIDEO_CATALOG"]))
        statefile = folder / "dialogue-state.json"
        if statefile.exists():
            now = read(statefile)
            # Older frozen runs predate the feedback switches. Reading a verified
            # deliverable is safe when every original input fingerprint matches.
            old_contract = now["contract"]
            passive_legacy_read = (
                now["frozen"]
                and not recheck
                and (folder / "dialogue-frozen.json").is_file()
                and "decision_policy" not in old_contract
                and old_contract
                == {k: v for k, v in contract.items() if k != "decision_policy"}
            )
            if old_contract != contract and not passive_legacy_read:
                raise ValueError("运行输入已变")
            freeze = folder / "dialogue-frozen.json"
            if now["frozen"] and freeze.exists():
                prior = read(freeze)
                from run_case import verify_frozen_media

                verify_frozen_media(prior, folder, contract["dub"], total, frozen)
                if not recheck or (
                    not prior["pending"]
                    and "attribution" in prior
                    and all(v["clear"] for v in prior["attribution"])
                ):
                    return now
                save(folder / f"checkpoint-v{now['version']}.json", prior)
                now["step_limit"] = max(
                    now.get("step_limit", 8), len(now["events"]) + 4
                )
                now["frozen"] = False
                now.pop("stop", None)
                (now.setdefault("resumes", []) if now.get("pending_wire_key") else now["events"]).append(
                    {
                        "tool": "recheck_dialogue",
                        "result": {
                            "version": now["version"],
                            "missing": prior["pending"],
                        },
                    }
                )
                save(statefile, now)
                freeze.unlink()
        else:
            now = {
                "contract": contract,
                "version": 0,
                "cuts": frozen["cuts"],
                "events": [],
                "history": [],
                "frozen": False,
            }
            save(statefile, now)
        if not story["has_dialogue"] and "scenes" in common["reference"]:
            shutil.copyfile(before, folder / "v0.mp4")
            now.update(frozen=True, stop="not_applicable")
            save(statefile, now)
            save(
                folder / "dialogue-frozen.json",
                {
                    "file": str(folder / "v0.mp4"),
                    "sha256": sha(before),
                    "version": 0,
                    "stop": "not_applicable",
                    "status": frozen.get("status"),
                    "pending": [],
                    "attribution": [],
                    "reason": "参考没有可归属的画内对白",
                },
            )
            return now
        gw = Gateway(folder)
        gw.set_budget(
            "mouth-",
            int(os.environ.get("SPEECH_REQUEST_LIMIT", 56)),
            int(os.environ.get("SPEECH_TOKEN_LIMIT", 350000)),
        )
        ref = folder / "reference30.mp4"
        if not ref.exists():
            ff(
                "-i",
                reference,
                "-vf",
                "fps=30,scale=640:-2",
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                "-threads",
                2,
                ref,
            )
        evidence = folder / "evidence"
        draft, observed = prepare(
            gw, evidence, pool, state["cast"], common["reference"], ref, bounds
        )
        clock = reconcile(gw, evidence, ref, audio, total, draft, timing["lines"], actors, story, common["reference"])
        lines = clock["lines"]
        if not lines:
            shutil.copyfile(before, folder / "v0.mp4")
            unresolved = [
                k
                for k, v in clock.get("coverage", {}).items()
                if v["disposition"]["kind"] == "unresolved"
            ]
            now.update(frozen=True, stop="incomplete" if unresolved else "not_applicable")
            save(statefile, now)
            save(
                folder / "dialogue-frozen.json",
                {
                    "file": str(folder / "v0.mp4"),
                    "sha256": sha(before),
                    "version": 0,
                    "status": "incomplete" if unresolved else frozen.get("status"),
                    "stop": now["stop"],
                    "unresolved_reference_turns": unresolved,
                    "pending": [],
                    "attribution": [],
                },
            )
            return now
        slots = {s["id"]: s for v in observed.values() for s in v["slots"]}
        # Seam difference is a cost shown to the editor. A plain camera change is not proof
        # that an observed, stationary speaking performance cannot be reused.
        slot_map = {
            f"M{i}": {**s, "loopable": s["stable"]}
            for i, s in enumerate(slots.values(), 1)
        }
        save(folder / "speech-slots.json", slot_map)
        looks = focus_read(gw, evidence, slot_map, pool, actors)
        save(evidence / "whole-shot-attribution.json", looks)
        inputs = folder / "input"
        inputs.mkdir(exist_ok=True)
        save(inputs / "sources.json", pool)
        shutil.copyfile(audio, inputs / "line.m4a")
        if not (folder / "v0.mp4").exists():
            shutil.copyfile(before, folder / "v0.mp4")
        catalog = (
            read(Path(os.environ["VIDEO_CATALOG"]))
            if open_library or snap is not None
            else {}
        )
        if fixed_evidence:
            from dialogue_library import incorporate
            from speaker_focus import bind_observations

            for path in fixed_evidence:
                info = read(path)
                if info["id"] in pool or sha(Path(info["asset"]["path"])) != info["asset_sha"]:
                    raise ValueError("固定素材重复或文件摘要不匹配")
                bind_observations(info["looks"], actors)
                incorporate(info, pool, observed, slot_map, looks)
            save(inputs / "sources.json", pool)
        if open_library:
            from dialogue_library import incorporate, inspect_hit, tools_for_search
            from cast_continuity import window_search, candidate_access

            for key in now.get("supplements", []):
                incorporate(
                    inspect_hit(gw, evidence, key, actors),
                    pool,
                    observed,
                    slot_map,
                    looks,
                )
            save(inputs / "sources.json", pool)
        while not now["frozen"] and len(now["events"]) < now.get("step_limit", 8):
            looks.update(now.get("retried_observations",{}))
            use_full_frame_observations(slot_map, looks)
            save(folder / "speech-slots.json", slot_map)
            version = now["version"]
            film = folder / f"v{version}.mp4"
            stats_file = folder / f"v{version}-mouths.json"
            if not stats_file.exists():
                save(
                    stats_file, measure(film, now["cuts"], lines, pool, observed, total)
                )
            scores = read(stats_file)
            witness_file = folder / f"v{version}-pose-evidence.json"
            if not witness_file.exists():
                save(
                    witness_file,
                    compare(
                        film,
                        now["cuts"],
                        [s for s in scores if not s["expected_frames"]],
                        pool,
                        slot_map,
                    ),
                )
            witnesses = read(witness_file)
            for item in scores:
                poses = witnesses.get(str(item["line"]), [])
                item["rendered_pose_groups"] = len(poses)
                item["rendered_pose_example"] = poses[:1]
            focus = attribution(lines, now["cuts"], slot_map, looks)
            save(folder / f"v{version}-focus.json", focus)
            use = {
                "type": "object",
                "properties": {
                    "slot": {"type": "string", "enum": list(slot_map)},
                    "frames": {"type": "integer", "minimum": 1},
                },
                "required": ["slot"],
                "additionalProperties": False,
            }
            change = {
                "type": "object",
                "properties": {
                    "line": {"type": "integer", "minimum": 1, "maximum": len(lines)},
                    **use["properties"],
                    "uses": {"type": "array", "items": use, "minItems": 1},
                },
                "required": ["line"],
                "additionalProperties": False,
            }
            apply = fn(
                "edit_dialogue_lines",
                "修改指定句，可组合几段，可只传slot。中间段默认用一遍，最后一段补齐余长。loopable 可原速循环至配音所需帧数。",
                {
                    "version": {"type": "integer", "enum": [version]},
                    "edits": {"type": "array", "items": change, "minItems": 1},
                },
            )
            finish = fn(
                "finish_dialogue",
                "交付当前版本，写出仍未证实的部分。",
                {
                    "status": {"type": "string", "enum": ["complete", "incomplete"]},
                    "reason": {"type": "string", "minLength": 1},
                },
            )
            review = fn(
                "review_dialogue_line",
                "重看当前版指定句的带声原速区间，保留真实帧范围。",
                {"line": {"type": "integer", "minimum": 1, "maximum": len(lines)}},
            )
            capacity = edit_capacity(lines, slot_map)
            feasible = [row["line"] for row in capacity if row["missing_frames"] == 0]
            if menu_feedback:
                change["properties"]["line"]["enum"] = feasible
                change["oneOf"] = [
                    {"required": ["slot"], "not": {"required": ["uses"]}},
                    {
                        "required": ["uses"],
                        "not": {
                            "anyOf": [{"required": ["slot"]}, {"required": ["frames"]}]
                        },
                    },
                ]
            tools = ([apply] if (feasible if menu_feedback else slot_map) else []) + [review, finish]

            if local_ranges:
                tools += range_tool(version, capacity)
            if open_library:
                failed_sources = {
                    s["source"]
                    for s in slot_map.values()
                    if s.get("observation_status") == "failed"
                }
                tools += tools_for_search(set(now.get("search_hits", [])) | failed_sources)
            transfer = (
                experience_packet(
                    "dialogue",
                    common["reference"],
                    {k: catalog["windows"][k] for k in pool},
                    (
                        ["说者归属"]
                        if any(not s["clear"] or s["conflict"] for s in focus)
                        else []
                    )
                    + (["动作重播"] if repeated_source_ranges(now["cuts"]) else []),
                )
                if snap is not None
                else {}
            )
            available_experience = decision_experience(transfer, tools)

            current_line_reviews = [
                e["result"]
                for e in now["events"]
                if e["tool"] == "review_dialogue_line"
                and e["result"].get("version") == version
                and e["result"].get("media_sha")
            ]
            repetitions = repeated_source_ranges(now["cuts"])
            reviewed_replay = {
                v.get("line")
                for v in current_line_reviews
                if v.get("restart") == "natural"
            }
            replay_checks = [
                n
                for n, line in enumerate(lines, 1)
                if n not in reviewed_replay
                and any(
                    c["out"][0] < line["out"][1] and c["out"][1] > line["out"][0]
                    for c in repetitions
                )
            ]

            def validate(name, args):
                if name == "patch_dialogue_ranges":
                    apply_ranges(now["cuts"], lines, args["edits"], slot_map, pool, total)
                if name == "edit_dialogue_lines":
                    apply_lines(
                        now["cuts"], lines, args["edits"], slot_map, pool, total
                    )

            proxy_path = folder / f"v{version}-view.mp4"
            if not proxy_path.exists():
                proxy(film, proxy_path)
            brief = {
                k: {
                    f: s[f]
                    for f in (
                        "actor",
                        "source",
                        "start",
                        "end",
                        "loopable",
                        "seam_pixel_mae",
                        "why",
                    )
                }
                for k, s in slot_map.items()
            }
            comparisons = []
            # Transfer evidence between utterances of the same actor but retain the version and range.
            for previous in range(version + 1):
                prior_scores = read(folder / f"v{previous}-mouths.json")
                prior_cuts = (
                    read(folder / f"v{previous}.json")["cuts"]
                    if previous
                    else frozen["cuts"]
                )
                mapped = expand(prior_cuts)
                for item in prior_scores:
                    if not item["confirmed_frame_numbers"]:
                        continue
                    witnessed = [mapped[n] for n in item["confirmed_frame_numbers"]]
                    for k, slot in slot_map.items():
                        if slot["actor"] != item["role"]:
                            continue
                        n = sum(
                            src == slot["source"]
                            and slot["start"] <= frame < slot["end"]
                            for src, frame in witnessed
                        )
                        if not n:
                            continue
                        best = brief[k].get("render_witness")
                        if not best or n > best["verified_frames"]:
                            brief[k]["render_witness"] = {
                                "version": previous,
                                "line": item["line"],
                                "verified_frames": n,
                            }
            for item in scores:
                if item["expected_frames"] == 0:
                    choices = [
                        k
                        for k, slot in brief.items()
                        if slot["actor"] == item["role"] and slot.get("render_witness")
                    ]
                    comparisons.append(
                        {
                            "line": item["line"],
                            "same_actor_seen_speaking_in_render": choices,
                        }
                    )
            for k, s in slot_map.items():
                brief[k]["length"] = s["end"] - s["start"]
                brief[k]["full_frame_primary"] = {
                    key: value
                    for key, value in looks[k].items()
                    if observation_feedback
                    or key not in ("observation_status", "failure_kind")
                }
            restart_counts = []
            for line in lines:
                replay = subrows(now["cuts"], *line["out"])
                count = len(replay) - len(
                    {(row["source"], row["start"]) for row in replay}
                )
                restart_counts.append(count)
            prompt = (
                "你在锁定原音和选角的成片上修对白。按参考中实际的发言关系剪；旁白、无对白和插镜不要求嘴动。"
                "每句优先让该说者确实动嘴。允许局部原地说话动作循环；可同一段用于不同句，也可用多个短段组合。"
                "若上一版对同一发言人测到动嘴而本版变成0，要对照其源段和当前片再决定。已剪好的句可保留。seam_pixel_mae越大接缝越明显，优先平顺的循环，最后一段省略frames会贴合整句。没有嘴部证据的句可留原画，未改的句保留不动。减少错人、跳动作、短周期反复和多余切换，保留有用的同框。"
                "同框时目标嘴虽动，但另一个演员若更抢眼观众仍会认错；看每段full_frame_primary。对白可用合适的原地循环。全画面无法归属时诚实交付缺口。附片当前版；实测是指定演员嘴部轨迹在渲染后再次检出的帧数，有漏检。轮廓未检出时比较实帧三姿势、主说者、重播及看片观感。可按整体证据主动交付并说明局限，证据矛盾可选择局部重看。"
                + compact(
                    {
                        "当前版本": version,
                        **(
                            {
                                "逐句可执行性": capacity,
                                "可改句数": len(feasible),
                                "上一步可改句数": now.get("previous_feasible"),
                                "保留原镜可直接停止": True,
                            }
                            if menu_feedback
                            else {}
                        ),
                        **(
                            {
                                "观察失败需重看": [
                                    s
                                    for s in brief
                                    if slot_map[s].get("observation_status") == "failed"
                                ]
                            }
                            if observation_feedback
                            else {}
                        ),
                        "实际连续重播的区间": repetitions,
                        "待原速核对重播的句": replay_checks,
                        "参考意图": story,
                        "角色与库标签": {
                            c["role"]: {
                                "选定外观": c["actor"],
                                "该角色的目录ID": c.get("actor_id", "?"),
                                "证据窗口": c["source"],
                                "该窗所有实际标签": catalog["windows"][c["source"]][
                                    "people"
                                ],
                            }
                            for c in state["cast"]
                        }
                        if open_library
                        else {},
                        "素材范围": "先用已选画面。允许原声重塑友好或中性的表情，可换入点、反打、重排或复用自然说话。场景、角色或说话关系仍无法成立时才值得补搜，写清池内缺口。"
                        if open_library
                        else "本次实验固定素材池",
                        "剩余额度": {
                            **gw.budgets["mouth-"].snapshot(),
                            "片内当前可用": gw.case_budget.snapshot()
                            if gw.case_budget
                            else None,
                            "含本轮的决策步数": now.get("step_limit", 8)
                            - len(now["events"]),
                        },
                        "本片检索记录": [
                            {
                                "args": e["args"],
                                "搜索状态": e["result"].get("status"),
                                "可翻页目录数": e["result"].get("total"),
                                "演员过滤数": e["result"].get("actor_match_count"),
                                "含查询词的目录数": e["result"].get(
                                    "lexical_match_count"
                                ),
                                "当页已看数": e["result"].get("observed_on_page"),
                                "已入池": sorted(
                                    set(e["result"].get("windows", {})) & set(pool)
                                ),
                                "仍可取回": sorted(
                                    set(e["result"].get("windows", {})) - set(pool)
                                )[:4],
                            }
                            for e in now["events"]
                            if e["tool"] == "search_windows"
                        ][-5:],
                        "停止提示": "已有画面能清楚表达可直接交付。相同结果反复出现、素材遮住嘴或预算不足时可带缺口停止。",
                        "经验": available_experience,
                        "演员": actors,
                        "候选": brief,
                        "相同演员已在其他句或版本成功的口型段": comparisons,
                        "逐句说者归属（clear 是可辨说者的帧数）": focus,
                        "各句内从同一入点重新开始次数": restart_counts,
                        "逐句嘴部运动（expected_frames 是实际检出的目标嘴部帧数）": [
                            {
                                k: v
                                for k, v in l.items()
                                if k not in ("why", "confirmed_frame_numbers")
                            }
                            for l in scores
                        ],
                        "时钟不确定": clock.get("uncertain"),
                        "近期行动": [e["tool"] for e in now["events"][-4:]],
                    }
                )
            )
            i = len(now["events"])
            packet = folder / f"dialogue-input-{i}.json"
            if packet.exists():
                cached = read(packet)
                if cached["version"] != version or cached["tools"] != tools:
                    raise ValueError("已发工具契约与当前版本不符")
                prompt = cached["prompt"]
            else:
                save(packet, {"version": version, "tools": tools, "prompt": prompt})
            digest = hashlib.sha256(
                compact([prompt, tools, now["history"]]).encode()
            ).hexdigest()[:12]
            key = now.get("pending_wire_key", f"mouth-edit-{i}-{digest}")
            interrupted = interrupted_action(folder, key)
            try:
                name, args, msg = native_action(
                    gw,
                    key,
                    prompt,
                    tools,
                    validate,
                    [] if now.get("seen_version") == version else [proxy_path],
                    text_only_repairs=True,
                    limit=3000,
                    history=interrupted["history"] if interrupted else now["history"],
                    pending=interrupted["pending"] if interrupted else None,
                    start_attempt=interrupted["attempt"] if interrupted else 0,
                    batch_reads=("inspect_dialogue_window",),
                )
            except BudgetExceeded as exc:
                now.update(frozen=True, stop="budget", reason=str(exc), pending_wire_key=key)
                break
            except UnresolvedDraft as error:
                now.pop("pending_wire_key", None)
                now["seen_version"] = version
                now["events"].append({"tool": "rejected", "result": error.receipt})
                now["history"] = error.history
                save(statefile, now)
                continue
            now.pop("pending_wire_key", None)
            now["previous_feasible"] = len(feasible)
            now["seen_version"] = version
            if name == "search_windows":
                receipt = window_search(
                    catalog["windows"],
                    args["actors"],
                    args["query"],
                    args["offset"],
                    bindings=state["cast"],
                )
                candidate_access(receipt, pool, "inspect_dialogue_window", {s["source"] for s in slot_map.values()})
                found = set(receipt["windows"]) | set(
                    receipt.get("suggested_windows", {})
                )
                previous = set(now.get("search_hits", []))
                receipt.update(
                    new_windows=sorted(found - previous),
                    already_in_pool=sorted(found & set(pool)),
                    previously_offered=sorted(found & previous),
                    remaining_steps=now.get("step_limit", 8) - i - 1,
                )
                now["search_hits"] = sorted(previous | found)
            elif name in ("inspect_dialogue_window", "inspect_dialogue_window_batch"):

                def inspect_one(key):
                    if key in pool:
                        retry_slots = {
                            k: s
                            for k, s in slot_map.items()
                            if s["source"] == key
                            and s.get("observation_status") == "failed"
                        }
                        if retry_slots:
                            retry_dir = (
                                evidence / f"reobserve-{i}-{key.replace(':', '_')}"
                            )
                            retry_dir.mkdir(exist_ok=True)
                            looks.update(
                                focus_read(gw, retry_dir, retry_slots, pool, actors)
                            )
                            use_full_frame_observations(slot_map, looks)
                            now.setdefault("retried_observations",{}).update({k:looks[k] for k in retry_slots})
                        receipt = {
                            "source": key,
                            "cached": True,
                            "slots": [
                                k for k, s in slot_map.items() if s["source"] == key
                            ],
                        }
                    else:
                        try:
                            info = inspect_hit(gw, evidence, key, actors)
                            incorporate(info, pool, observed, slot_map, looks)
                            now.setdefault("supplements", []).append(key)
                            save(inputs / "sources.json", pool)
                            save(folder / "speech-slots.json", slot_map)
                            save(evidence / "whole-shot-attribution.json", looks)
                            receipt = {
                                "source": key,
                                "slots": list(info["slots"]),
                                "observed": {
                                    k: {
                                        f: v
                                        for f, v in ob.items()
                                        if observation_feedback
                                        or f
                                        not in ("observation_status", "failure_kind")
                                    }
                                    for k, ob in info["looks"].items()
                                },
                                "source_sha": info["asset_sha"],
                            }
                        except (BudgetExceeded, ValueError, MediaInputRejected) as e:
                            receipt = {
                                "executed": False,
                                "error": str(e),
                                "source": key,
                            }
                    if observation_feedback and key in pool:
                        failures = [
                            k
                            for k, s in slot_map.items()
                            if s["source"] == key
                            and looks.get(k, {}).get("observation_status") == "failed"
                        ]
                        receipt.update(observation_status="partial_failure" if failures else "observed",failed_slots=failures)
                    return receipt

                if name.endswith("_batch"):
                    receipt = {
                        "individual_results": {
                            job["id"]: {"executed": False, "error": job["error"]}
                            if "error" in job
                            else inspect_one(job["args"]["id"])
                            for job in args["jobs"]
                        }
                    }
                else:
                    receipt = inspect_one(args["id"])
            elif name == "review_dialogue_line":
                n = args["line"]
                a, b = lines[n - 1]["out"]
                clip = folder / f"v{version}-line{n}.mp4"
                if not clip.exists():
                    ff(
                        "-i",
                        film,
                        "-ss",
                        a / 30,
                        "-t",
                        (b - a) / 30,
                        "-threads",
                        2,
                        clip,
                    )
                observe_key = f"mouth-review-v{version}-line{n}"
                try:
                    view = checked_json(
                        gw,
                        observe_key,
                        "按连续播放观察，不提示台词。谁在说或能从上下文归属谁？正常听者反应镜可认可。"
                        "JSON 含 observation=实际依据，appearance=实际说者外观或?（已知外观可照录），"
                        "use=speaker/reaction/unknown，restart=natural/visible/unknown。仅人物正常原地开口循环算natural。"
                        + compact(list(actor_labels(actors).values())),
                        lambda d: (
                            isinstance(d.get("observation"), str)
                            and bool(d["observation"].strip())
                            and bool(d.get("appearance"))
                            and d.get("use") in ("speaker", "reaction", "unknown")
                            and d.get("restart") in ("natural", "visible", "unknown")
                        ),
                        [clip],
                    )
                    receipt = {
                        "version": version,
                        "out": [a, b],
                        "media_sha": sha(clip),
                        "line": n,
                        "attributed_role": observed_role(view["appearance"], actors),
                        **view,
                    }
                except (BudgetExceeded, MediaInputRejected) as e:
                    receipt = {
                        "executed": False,
                        "error": str(e),
                        "version": version,
                        "line": n,
                        "out": [a, b],
                        "observation_status": "failed",
                    }
            elif name == "finish_dialogue":
                gaps = dialogue_gaps(scores, focus, witnesses, current_line_reviews)
                stop = dialogue_stop(args["status"], gaps, replay_checks)
                now.update(**stop, reason=args["reason"])
                receipt = {
                    **stop,
                    "version": version,
                    "reason": args["reason"],
                    "file_sha": sha(film),
                }
                now["frozen"] = True
            else:
                edit = apply_ranges if name == "patch_dialogue_ranges" else apply_lines
                cuts = edit(
                    now["cuts"], lines, args["edits"], slot_map, pool, total
                )
                changes = [
                    i
                    for i, (a, b) in enumerate(zip(expand(now["cuts"]), expand(cuts)))
                    if a != b
                ]
                receipt = {
                    "version": version,
                    "changed_lines": [],
                    "changed_frames": 0,
                    "file_sha": sha(film),
                }
                if changes:
                    new = folder / f"v{version + 1}.mp4"
                    render(folder, cuts, new, total=total)
                    changed = set(changes)
                    affected = [
                        n
                        for n, l in enumerate(lines, 1)
                        if any(i in changed for i in range(*l["out"]))
                    ]
                    receipt.update(
                        version=version + 1,
                        changed_lines=affected,
                        changed_frames=len(changes),
                        file_sha=sha(new),
                    )
                    now.update(version=version + 1, cuts=cuts)
                    save(folder / f"v{version + 1}.json", {"cuts": cuts, **receipt})
                else:
                    receipt["reason"] = "逐帧相同，已复用当前版；可直接结束或换其他段"
            receipt["shown_experience"] = shown_refs(available_experience)
            refs = list(args.get("experience_refs", []))
            for job in args.get("jobs", []):
                refs.extend(job.get("args", {}).get("experience_refs", []))
            receipt["cited_experience"] = sorted(set(refs))
            if transfer:
                receipt["source_fact_frames"] = used_facts(transfer, now["cuts"])
            now["events"].append(
                {
                    "tool": name,
                    "args": args,
                    "call_id": msg["tool_calls"][0]["id"],
                    "result": receipt,
                }
            )
            now["history"] = call_receipts(msg, receipt)
            save(statefile, now)
            if now["frozen"]:
                break
        if not now["frozen"]:
            now.update(frozen=True, stop="step_budget")
        film = folder / f"v{now['version']}.mp4"
        stats = folder / f"v{now['version']}-mouths.json"
        if not stats.exists():
            save(stats, measure(film, now["cuts"], lines, pool, observed, total))
        save(statefile, now)
        final_focus = attribution(lines, now["cuts"], slot_map, looks)
        final_scores = read(stats)
        final_witness = folder / f"v{now['version']}-pose-evidence.json"
        if not final_witness.exists():
            save(
                final_witness,
                compare(
                    film,
                    now["cuts"],
                    [s for s in final_scores if not s["expected_frames"]],
                    pool,
                    slot_map,
                ),
            )
        poses = read(final_witness)
        story_review = review_changed_story(folder, frozen, now, story, sha(Path(os.environ["DIALOGUE_CLOCK"])), gw)
        missing_motion = [
            l["line"]
            for l in final_scores
            if not l["expected_frames"] and not poses.get(str(l["line"]))
        ]
        missing_primary = [
            l["line"] for l in final_focus if not l["clear"] or l["conflict"]
        ]
        final_gaps = dialogue_gaps(
            final_scores,
            final_focus,
            poses,
            [
                e["result"]
                for e in now["events"]
                if e["tool"] == "review_dialogue_line"
                and e["result"].get("version") == now["version"]
            ],
        )
        save(
            folder / "dialogue-frozen.json",
            {
                "version": now["version"],
                "sha256": sha(film),
                "file": str(film),
                "stop": now.get("stop", "model"),
                "cuts": now["cuts"],
                "story_review": story_review,
                "attribution": final_focus,
                "status": (
                    "incomplete"
                    if any(
                        v["disposition"]["kind"] == "unresolved"
                        for v in clock.get("coverage", {}).values()
                    )
                    else now.get("status", "incomplete")
                ),
                "unresolved_reference_turns": [
                    k
                    for k, v in clock.get("coverage", {}).items()
                    if v["disposition"]["kind"] == "unresolved"
                ],
                "model_requested_status": now.get("model_requested_status"),
                "pending_replay_at_stop": now.get("pending_replay"),
                "reason": now.get("reason"),
                "render_evidence": stop_observations(
                    final_scores, final_focus, now.get("reason"), total
                ),
                "pose_evidence": poses,
                "pending_motion": missing_motion,
                "pending_primary": missing_primary,
                "pending": final_gaps,
                "verified_dialogue": [
                    {"out": l["out"], "role": l["role"]}
                    for number, l in enumerate(lines, 1)
                    if number not in final_gaps and l.get("role") not in (None, "?")
                ],
                "source_restarts": repeated_source_ranges(now["cuts"]),
            },
        )
        return now
