"""Read source and anonymous output separately after freezing. Unverifiable answers remain unknown."""

import argparse
from math import isfinite
from pathlib import Path

from action_io import compact
from media_tools import (
    repeated_source_ranges,
    audio_hash,
    ff,
    inspect,
    proxy,
    read,
    save,
    sha,
)
from model_request import Gateway
from omni_story.agent.tool_contract import parse_record


def scene_read(raw):
    record = parse_record(raw["choices"][0])
    scenes = record["scenes"]
    if (
        not isinstance(record["retelling"], str)
        or not isinstance(scenes, list)
        or not scenes
    ):
        raise ValueError("missing free retelling or scene evidence")
    for s in scenes:
        if (
            not isinstance(s.get("people"), list)
            or not all(isinstance(p, str) and p for p in s["people"])
            or not s.get("evidence")
            or type(s.get("start_s")) not in (int, float)
            or not isfinite(s["start_s"])
            or s["start_s"] < 0
        ):
            raise ValueError("invalid scene observation")
    if any(a["start_s"] >= b["start_s"] for a, b in zip(scenes, scenes[1:])):
        raise ValueError("scene observations must be ordered in time")
    record["visible_continuity"] = [
        sorted((set(a["people"]) & set(b["people"])) - {"?", "未知"})
        for a, b in zip(scenes, scenes[1:])
    ]
    return record


def observed(gate, folder, key, prompt, path):
    response = gate.call(key, "qwen", prompt, [path], limit=2300)
    try:
        result = {"status": "observed", "observation": scene_read(response)}
    except (ValueError, KeyError, TypeError) as exc:
        result = {"status": "unknown", "why": str(exc)}
    result.update(media_sha=sha(path), tokens=response["usage"]["total_tokens"])
    save(folder / (key + ".json"), result)
    return result


def judge_proxy(source, target, silent):
    proxy(source, target, silent)
    if target.stat().st_size * 4 // 3 < 9_900_000:
        return
    streams = inspect(source)
    seconds = float(next(s["duration"] for s in streams if s["codec_type"] == "video"))
    audio_bps = (
        0
        if silent
        else int(
            next(s for s in streams if s["codec_type"] == "audio").get("bit_rate")
            or 160000
        )
    )
    video_bps = int(7_000_000 * 8 / seconds - audio_bps)
    if video_bps <= 0:
        raise ValueError("locked audio alone exceeds inline evaluator limit")
    ff(
        "-i",
        source,
        "-vf",
        "fps=12,scale=640:360",
        *(["-an"] if silent else ["-c:a", "copy"]),
        "-c:v",
        "libx264",
        "-b:v",
        video_bps,
        "-maxrate",
        video_bps,
        "-bufsize",
        video_bps,
        "-threads",
        2,
        target,
    )
    if target.stat().st_size * 4 // 3 >= 10_000_000:
        raise ValueError("judge proxy exceeds inline limit")


def blind_cues(clock):
    """Expose only times. ASR text, production casting, cuts and inferred owners stay hidden."""
    rows = clock["lines"]
    if not rows:
        return []
    return [
        {
            "id": i + 1,
            "a": round(rows[i]["out"][0] / clock["fps"], 3),
            "b": round(rows[i]["out"][1] / clock["fps"], 3),
        }
        for i in sorted({0, len(rows) // 2, len(rows) - 1})
    ]


def compare_cues(rows, reads, ids, conflict):
    observations = {}
    for mode in ("source", "sound"):
        raw = reads[mode].get("observation", {}).get("cue_observations", [])
        observations[mode] = (
            {
                i: [r for r in raw if isinstance(r, dict) and r.get("id") == i]
                for i in ids
            }
            if isinstance(raw, list)
            else {}
        )
    result = []
    for i in ids:
        pair = [observations[k].get(i, []) for k in ("source", "sound")]
        matches = (
            [r for r in rows if isinstance(r, dict) and r.get("id") == i]
            if isinstance(rows, list)
            else []
        )
        if any(len(r) != 1 for r in pair) or len(matches) != 1:
            result.append(
                {"id": i, "status": "unknown", "why": "缺少独立可比的单项观察"}
            )
            continue
        before, after = [r[0] for r in pair]
        r = matches[0]
        if before.get("kind") in ("narration", "silent") and not conflict:
            status = "na"
        elif (
            conflict
            or before.get("kind") != "dialogue"
            or after.get("kind") not in ("dialogue", "narration", "silent")
            or not all(v.get("evidence") for v in (before, after))
            or not r.get("why")
            or r.get("status") not in ("pass", "fail", "unknown")
        ):
            status = "unknown"
        else:
            status = r["status"]
        result.append(
            {
                "id": i,
                "status": status,
                "why": r.get("why"),
                "reference": before,
                "film": after,
            }
        )
    return result


def check_restarts(gate, folder, film, runs):
    if not runs:
        return {"status": "not_applicable", "checked": []}
    from request_budget import BudgetExceeded

    samples = sorted(runs, key=lambda r: r["out"][1] - r["out"][0], reverse=True)[:2]
    clips = []
    for i, row in enumerate(samples):
        a, b = row["out"]
        clip = folder / f"anonymous-motion-{i}.mp4"
        ff(
            "-ss",
            str(max(0, a - 9) / 30),
            "-i",
            film,
            "-t",
            str((b - max(0, a - 9) + 9) / 30),
            "-vf",
            "fps=30,scale=640:-2",
            "-an",
            "-threads",
            2,
            clip,
        )
        clips.append(clip)
    prompt = (
        "依次静音观察这些匿名短片，每段先自由描述演员和具体动作，再记是否出现动作重置。"
        "原地持续讲话的嘴部变化可以自然重复。JSON observations数组，每项 id=从1起的片号，"
        "motion=natural/visible_restart/unknown，evidence=实际看到了什么。"
    )
    key, attachment = "eval-motion-excerpts", clips[0]
    if len(clips) > 1:
        attachment = folder / "anonymous-motion-joined.mp4"
        args = [arg for clip in clips for arg in ("-i", clip)]
        inputs = "".join(f"[{i}:v]" for i in range(len(clips)))
        ff(
            *args,
            "-filter_complex",
            f"{inputs}concat=n={len(clips)}:v=1:a=0[v]",
            "-map",
            "[v]",
            "-an",
            "-threads",
            2,
            attachment,
        )
        boundaries, offset = [], 0
        for i, clip in enumerate(clips, 1):
            length = int(
                next(
                    s["nb_frames"] for s in inspect(clip) if s["codec_type"] == "video"
                )
            )
            boundaries.append(
                {
                    "id": i,
                    "start_s": round(offset / 30, 3),
                    "end_s": round((offset + length) / 30, 3),
                }
            )
            offset += length
        prompt += (
            "一份连续附件，按以下局部时码分别判断；跨样本边界的切换不算动作重启。"
            + compact(boundaries)
        )
        key = "eval-motion-joined"
    try:
        raw = gate.call(key, "qwen", prompt, [attachment], limit=1200)
        record = parse_record(raw["choices"][0])
        rows = record if isinstance(record, list) else record["observations"]
        if (
            not isinstance(rows, list)
            or [v["id"] for v in rows] != list(range(1, len(samples) + 1))
            or any(
                v.get("motion") not in ("natural", "visible_restart", "unknown")
                or not v.get("evidence")
                for v in rows
            )
        ):
            raise ValueError("片号、观察或动作证据不完整")
    except (BudgetExceeded, ValueError, KeyError, TypeError) as err:
        return {"status": "unknown", "why": str(err), "checked": []}
    status = (
        "fail"
        if any(v["motion"] == "visible_restart" for v in rows)
        else "unknown"
        if len(samples) < len(runs) or any(v["motion"] == "unknown" for v in rows)
        else "pass"
    )
    return {
        "status": status,
        "checked": [
            {**v, "timeline": s, "clip_sha": sha(p)}
            for v, s, p in zip(rows, samples, clips)
        ],
    }


def ground_replay_rating(item, playback, duration_s):
    if playback.get("status") == "fail":
        item.update(
            status="fail",
            evidence="冻结成片原速复看确认动作重启",
            checked=playback["checked"],
        )
        return
    if item.get("status") != "fail":
        return
    intervals = item.get("output_intervals_s")
    if (
        isinstance(intervals, list)
        and len(intervals) == 2
        and all(
            isinstance(span, list)
            and len(span) == 2
            and all(type(t) in (int, float) and isfinite(t) for t in span)
            and 0 <= span[0] < span[1] <= duration_s
            for span in intervals
        )
        and intervals[0][1] <= intervals[1][0]
    ):
        return
    item.update(
        status="unknown",
        raw_judge_evidence=item.get("evidence", ""),
        evidence="未同时定位成片内动作的首次出现与再次开始，重播判定待核。",
    )


def run(root, reference, clock=None):
    outcome = read(root / "outcome.json")
    final = outcome["final"]
    film = Path(final["file"])
    if sha(film) != final["sha256"] or read(root / "episode.json")["reference"] != sha(
        reference
    ):
        raise ValueError("frozen input mismatch")
    anchors = []
    if clock is not None:
        if sha(clock) != read(root / "episode.json")["timing"]["clock"]:
            raise ValueError("blind timeline differs from frozen audio clock")
        anchors = blind_cues(read(clock))
    folder = (
        root
        / "independent-eval"
        / (
            sha(film)[:16]
            + "-"
            + sha(reference)[:12]
            + ("-cues-" + sha(clock)[:12] if clock is not None else "-audio3")
        )
    )
    folder.mkdir(parents=True, exist_ok=True)
    gate = Gateway(folder)
    longest = max(
        float(next(s["duration"] for s in inspect(p) if s["codec_type"] == "video"))
        for p in (film, reference)
    )
    gate.set_budget("eval-", 5, max(100000, int(longest * 1024) + 100000))
    prompt = (
        "先自由复述实际内容，逐场记录，不预设人数、换人或对白。按外观给可辨人物取稳定短名；不确定写?。"
        "带声时注明画内对白、画外叙述或音乐，能认出发言者才记。只报告看到的动作重播及其正片时间。"
        '另外独立填 heard_speech 为 yes/no/unknown，mode 为 dialogue/narration/visual/mixed/unknown。has_interaction、on_screen_dialogue 单独填 yes/no/unknown，画外旁白不算画内对白。返回 JSON {"retelling":"自由复述","heard_speech":"yes或no或unknown","mode":"实际表达形式","has_interaction":"yes/no/unknown","on_screen_dialogue":"yes/no/unknown","scenes":[{"start_s":0,"people":["可见人物短名"],'
        '"evidence":"可见的动作与关系","speech":"说者以及实际听到的内容或未知"}],"uncertain":"疑点"}。'
    )
    reads = {}
    for key, path, silent in [
        ("source", reference, False),
        ("silent", film, True),
        ("sound", film, False),
    ]:
        media = folder / (key + ".mp4")
        if not media.exists():
            judge_proxy(path, media, silent)
        cue_prompt = ""
        if anchors and not silent:
            cue_prompt = (
                "对这些时段各独立填 cue_observations:[{id,kind:dialogue/narration/silent/unknown,appearance:说者外观或未知,role:在场景的功能或未知,evidence:实际听见看见什么}]。同段多人交替请列出。"
                + compact(anchors)
            )
        reads[key] = observed(gate, folder, "eval-" + key, prompt + cue_prompt, media)
    same_audio = audio_hash(folder / "source.mp4") == audio_hash(folder / "sound.mp4")
    heard = [
        reads[k].get("observation", {}).get("heard_speech", "unknown")
        for k in ("source", "sound")
    ]
    conflict = same_audio and (
        heard[0] != heard[1] or any(x not in ("yes", "no") for x in heard)
    )
    control = {
        "identical_encoded_audio": same_audio,
        "independent_speech_answers": heard,
        "audio_observation_conflict": conflict,
    }
    raw_verdict = None
    if any(x["status"] != "observed" for x in reads.values()):
        verdict = {"status": "unknown", "why": "至少一份独立观察不可用"}
    else:
        question = (
            "冻结后对下面三份独立观察做比对。允许演员外观、道具、情绪和取景替换。"
            "按参考的表达形式判断内容和关系。旁白不考察画内口型；单场不考察跨场换人。"
            "不得把推测当作证据。自由复述、人物列表或声画判断互相冲突的项目必须填unknown。"
            '返回 {items:[{dimension:"story/relationship/speaker/replay",status:"pass/fail/unknown/na",'
            'evidence:"引用参考与成片的观察并说明依据"}]}，四项各一次。'
            + compact(
                {
                    "媒体实测": control,
                    "三份独立复述": {k: v["observation"] for k, v in reads.items()},
                }
            )
            + "原声指纹一致时不得以漏听台词判定没有配音。若声画感知冲突，受影响项填unknown。"
        )
        question += "replay 只衡量成片内部显著动作是否从头再放。它与是否复刻原片是两件事。判 fail 时在该 item 的 output_intervals_s 填成片内按时间先后、互不重叠的两段秒数 [[a,b],[c,d]] 并说明重置了哪个动作。无法定位填 unknown。"
        if anchors:
            question += "另外返回 cue_scores:[{id,status:pass/fail/unknown/na,why:依据}]。比较同一时段独立辨认的人物在对白中的作用，允许演员外观更换；配音相同或脸在画面本身不能证明归属。证据不足填unknown。"
        # Qwen's bridge accepts a single video; give the actual sound film again for adjudication.
        answer = gate.call(
            "eval-adjudicate-replay-v2", "qwen", question, [folder / "sound.mp4"], limit=1700
        )
        try:
            verdict = parse_record(answer["choices"][0])
            from copy import deepcopy

            raw_verdict = deepcopy(verdict)
            items = verdict["items"]
            if (
                len(items) != 4
                or {i["dimension"] for i in items}
                != {"story", "relationship", "speaker", "replay"}
                or any(
                    i["status"] not in {"pass", "fail", "unknown", "na"}
                    or not i.get("evidence")
                    for i in items
                )
            ):
                raise ValueError("invalid rubric")
            mode = reads["source"]["observation"].get("mode")
            source_read = reads["source"]["observation"]
            for item in items:
                if item["dimension"] in ("story", "replay") and item["status"] == "na":
                    item.update(
                        status="unknown",
                        evidence="成片有画面，该项可评；评审答不适用，需复核。原判 "
                        + item["evidence"],
                    )
                elif (
                    item["dimension"] == "relationship"
                    and source_read.get("has_interaction") == "no"
                ):
                    item.update(status="na", evidence="独立参考复述没有人物互动要求")
                elif item["dimension"] == "speaker" and (
                    mode in ("narration", "visual")
                    or source_read.get("on_screen_dialogue") == "no"
                ):
                    item.update(
                        status="na",
                        evidence="参考为画外叙述或视觉表现，无画内对白说者要求",
                    )
                elif item["status"] == "na" and item["dimension"] in ("relationship","speaker"):
                    item.update(status="unknown", evidence="参考观察没有明确支持不适用，须复核。原判 "+item["evidence"])
                elif conflict and item["dimension"] in ("speaker", "story"):
                    item.update(
                        status="unknown",
                        evidence="相同音轨在独立复述中出现不一致，需另核声画叙事。原判 "
                        + item["evidence"],
                    )
            if anchors:
                comparisons = compare_cues(
                    verdict.get("cue_scores", []),
                    reads,
                    [a["id"] for a in anchors],
                    conflict,
                )
                verdict["cue_scores"] = comparisons
                speaker = next(i for i in items if i["dimension"] == "speaker")
                if speaker["status"] == "pass" and any(
                    r["status"] in ("unknown", "fail") for r in comparisons
                ):
                    speaker.update(
                        status="unknown",
                        evidence="整片判过与分段独立观察不一致，须复核",
                    )
            verdict["status"] = (
                "needs_review"
                if any(i["status"] == "unknown" for i in items)
                else "rated"
            )
        except (KeyError, ValueError, TypeError) as e:
            verdict = {"status": "unknown", "why": str(e)}
    # Inspect frozen mappings only after anonymous observations and verdicts have been recorded.
    speech_state = root / "speech/dialogue-state.json"
    cuts = final.get("cuts", [])
    if speech_state.exists() and final.get("from_stage") != "initial_edit":
        cuts = read(speech_state)["cuts"]
    restarts = repeated_source_ranges(cuts)
    playback = check_restarts(gate, folder, film, restarts)
    # A blind judge can describe a blinking/gesturing loop as two people talking.
    # Compare its answer after the read; no production answer is shown to the evaluator.
    slots_path = root / "speech/speech-slots.json"
    looks_path = root / "speech/evidence/whole-shot-attribution.json"
    slots = read(slots_path) if slots_path.is_file() else {}
    looks = read(looks_path) if looks_path.is_file() else {}
    for check in playback["checked"]:
        loop = check["timeline"]
        motion = sorted(
            {
                looks.get(k, {}).get("replay_motion", "unknown")
                for k, v in slots.items()
                if v["source"] == loop["source"]
                and v["start"] <= loop["start"]
                and loop["start"] + loop["period"] <= v["end"]
            }
        )
        check["separate_production_observations"] = motion
        if (
            check["motion"] == "natural"
            and motion != ["stationary_speech"]
            and playback["status"] == "pass"
        ):
            playback["status"] = "unknown"
            playback["reason"] = "盲评认为自然，源段动作证据缺失或有冲突，保留分歧"

    outcome = read(root / "outcome.json")
    duration_s = float(next(s["duration"] for s in inspect(film) if s["codec_type"] == "video"))
    for item in verdict.get("items", []):
        if item["dimension"] == "replay":
            ground_replay_rating(item, playback, duration_s)
        if item["dimension"] == "replay" and restarts and playback["status"] != "pass":
            if item["status"] != "fail":
                item.update(
                    status=playback["status"],
                    evidence="冻结后原速局部复核：" + str(playback["checked"])[:700],
                )
        if (
            item["dimension"] == "speaker"
            and item["status"] == "na"
            and outcome.get("narrative", {}).get("has_dialogue")
        ):
            item.update(
                status="unknown",
                evidence="独立盲读与制作侧对参考表达形式不一致，留待人工；不计说者通过。",
            )
    if any(i.get("status") == "unknown" for i in verdict.get("items", [])):
        verdict["status"] = "needs_review"
    human = read(root / "human-review.json") if (root / "human-review.json").is_file() else None
    save(
        folder / "result.json",
        {
            "film_sha": sha(film),
            "reference_sha": sha(reference),
            "reads": reads,
            "judge": "qwen3.8-omni-flash",
            "audio_control": control,
            "blind_cue_times": anchors,
            "exact_source_restarts_after_blind_read": restarts,
            "independent_restart_review": playback,
            "blind_verdict": raw_verdict,
            "adjudicated_verdict": verdict,
            "human_review": human
            if human and human.get("film_sha") == sha(film)
            else None,
            "verdict": verdict,
        },
    )
    return verdict


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("reference", type=Path)
    parser.add_argument("--clock", type=Path)
    args = parser.parse_args()
    run(args.root, args.reference, args.clock)
