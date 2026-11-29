"""Check the delivered relationship without revealing the requested participants to the viewer."""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor

from performance_evidence import performance_options, trace
from render_frozen_dialogue import native_asset, render
from repair_dialogue_performance import watch
from review_action_restarts import attribute
from review_dialogue_performance import review

from omni_story.agent.frozen_timeline import align
from omni_story.agent.recorded_edit import Decisions, read
from omni_story.library.state import write_json


def participant_rows(reply):
    if isinstance(reply, list) and len(reply) == 1:
        reply = reply[0]
    if not isinstance(reply, dict):
        return {}
    rows = reply.get("segments", [])
    return {
        v["phase"]: set(v["pair"])
        for v in rows
        if isinstance(v, dict)
        and type(v.get("phase")) is int
        and isinstance(v.get("pair"), list)
        and all(isinstance(k, str) for k in v["pair"])
    }


def validate_window(folder, cache, span, pool, legend):
    k = span["shot"]
    a, b = span["a"], span["b"]
    name = f"{k.replace(':', '_')}-{a}-{b}"
    folder.mkdir(exist_ok=True, parents=True)
    clip = folder / (name + ".mp4")
    if not clip.exists():
        native, _ = native_asset(cache, pool[k])
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-i",
                str(native),
                "-vf",
                f"trim=start_frame={a}:end_frame={b},setpts=PTS-STARTPTS,scale=512:288,drawbox=x=0:y=ih*0.76:w=iw:h=ih*0.24:color=black:t=fill",
                "-an",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                "-crf",
                "20",
                str(clip),
            ],
            check=True,
        )
    prompt = (
        "报告这个连续片段里互为说话对象的主要人物。仅有同一背景、都朝镜头看、路过、画外露头不能证明他们互相交流。"
        "外观图例 "
        + json.dumps(legend, ensure_ascii=False)
        + "。图例外人物填other；来源不明填unknown。"
        '先逐人核对耳朵、头饰和颜色，食物、帽子不能充当耳朵。输出JSON {"pair":["代号"],"evidence":"分辨外观及相互看、说、听或回应的具体依据"}。'
    )
    v = watch(folder, name, clip, prompt)
    if isinstance(v, list) and len(v) == 1:
        v = v[0]
    return {"span": span, "actual": v if isinstance(v, dict) else {}}


def review_timeline(directory, output, manifest, server, cache, phases_to_score):
    case = read(directory / "case.json")
    evidence = read(output / "evidence.json")
    intent = evidence["intent"]
    pool = read(output / "pool.json")
    maps = {k: native_asset(cache, v)[1] for k, v in pool.items()}
    phases = manifest["phases"]
    labels = intent["legend"]
    model = Decisions(output, server)
    safe = [
        (v["shot"], v["a"], v["b"])
        for v in evidence["spans"]
        if v["kind"] == "stable_close"
    ]
    selection = read(output / "selection.json")
    first = output / "film"
    candidates = evidence["spans"]
    tracks = [s["selected"] for s in selection]
    rejected = {}
    for attempt in range(4):
        folder = first if attempt == 0 else output / f"review-edit-{attempt}"
        if attempt:
            folder.mkdir(exist_ok=True)
            cuts = [
                {k: v[k] for k in ("shot", "offset", "frames")}
                for rows in tracks
                for v in rows
            ]
            ledger = trace(cuts, pool, maps, safe)
            if any(v["unapproved"] for v in ledger):
                raise ValueError("Action replay after review")
            write_json(folder / "trace.json", ledger)
            write_json(folder / "selection.json", tracks)
            if (folder / "edit.json").exists() and read(folder / "edit.json")[
                "cuts"
            ] != cuts:
                raise ValueError(
                    "An existing rendered revision has different source cuts"
                )
            write_json(
                folder / "edit.json",
                {
                    "cuts": cuts,
                    "events": [],
                    "mapping": align(case["cues"], cuts, pool, case["frames"]),
                },
            )
            render(dict(case, pool=pool), folder, cache)
        review_dir = output / "after" if attempt == 0 else folder / "after"
        r = (
            read(review_dir / "review.json")
            if (review_dir / "review.json").exists()
            else review(folder / "film.mp4", review_dir, phases, labels)
        )
        seen = participant_rows(r["participants"])
        failed = [
            i for i in phases_to_score if seen.get(i, set()) != set(intent["pairs"][i])
        ]
        if not failed and len(phases_to_score) > 1:
            first_i, last_i = phases_to_score[0], phases_to_score[-1]
            common = set(intent["pairs"][first_i]) & set(intent["pairs"][last_i])
            report = r["participants"]
            if isinstance(report, list) and len(report) == 1:
                report = report[0]
            if (
                not isinstance(report, dict)
                or set(report.get("continuing", [])) != common
            ):
                failed.append(last_i)
        result = attribute(
            folder / "film.mp4",
            review_dir / "motion",
            r["action"],
            read((output if attempt == 0 else folder) / "trace.json"),
        )
        for issue in result["findings"]:
            if issue["status"] == "restart":
                again = issue["inspected_frames"][1][0]
                affected = next(
                    i for i, p in enumerate(phases) if p["start"] <= again < p["end"]
                )
                if affected not in failed:
                    failed.append(affected)
        if not failed and not result["unapproved_frames"]:
            status = "needs_visual_check" if result["unresolved"] else "verified"
            write_json(
                output / "selection-status.json",
                {
                    "status": status,
                    "film": str(folder / "film.mp4"),
                    "attempt": attempt,
                    "review": str(review_dir / "review.json"),
                    "motion": result,
                },
            )
            return
        if attempt == 3:
            break
        for i in failed:
            need = intent["pairs"][i]
            target = set(need)
            tested = [
                s
                for s in candidates
                if s["kind"] == "exchange" and set(s["ids"]) == target
            ]

            def inspect(s):
                return validate_window(output / "probe", cache, s, pool, labels)

            with ThreadPoolExecutor(3) as workers:
                probes = list(workers.map(inspect, tested))
            write_json(output / f"probe-phase-{i}.json", probes)
            valid = [
                p["span"] for p in probes if set(p["actual"].get("pair", [])) == target
            ]
            # Keep the scene spatially coherent around a visually verified conversation.
            sites = {v["shot"].split(":")[0] for v in valid}
            usable = valid + [
                s
                for s in candidates
                if s["kind"] == "stable_close"
                and set(s["ids"]) <= target
                and s["shot"].split(":")[0] in sites
            ]
            previous = [c for rows in tracks[:i] for c in rows]
            plans = performance_options(
                usable, pool, maps, phases[i], need, case["cues"], previous, limit=16
            )
            old_key = lambda cuts: tuple(
                (v["shot"], v["offset"], v["frames"]) for v in cuts
            )
            rejected.setdefault(i, set()).add(old_key(tracks[i]))
            choices = {}
            for cuts in plans:
                if old_key(cuts) in rejected[i]:
                    continue
                full = [
                    c for rows in (tracks[:i] + [cuts] + tracks[i + 1 :]) for c in rows
                ]
                if all(v["unapproved"] == 0 for v in trace(full, pool, maps, safe)):
                    choices[f"P{len(choices) + 1}"] = cuts
            if not choices:
                raise ValueError(f"No verified alternate coverage in phase {i}")

            def choose(v, choices=choices):
                key = v["id"]
                if key not in choices:
                    raise ValueError("invalid plan")
                return key

            k = model.ask(
                f"repair-visible-pair-{i}-{attempt}",
                "观众刚刚把这一段的主要对话对象认成了另一组。选择可以让人从具体动作和构图认出当前双方、视线有交接、在场景内完整呈现谈话的选项。返回JSON含id及why。",
                {
                    "cast": labels,
                    "need": need,
                    "observed": r["participants"],
                    "verified_options": choices,
                },
                choose,
                1000,
            )
            tracks[i] = choices[k]
    write_json(
        output / "selection-status.json",
        {"status": "unresolved", "failed_phases": failed},
    )
    raise ValueError("Rendered relationship remains unclear")
