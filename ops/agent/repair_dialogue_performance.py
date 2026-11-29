"""Repair a frozen dialogue film from its cut receipts, observed cast and full-library nominations."""

import argparse
import hashlib
import json
import math
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from performance_evidence import cited_shots, recover_samples, trace, visible_run
from render_frozen_dialogue import native_asset, render

from omni_story.agent.footage import Footage
from omni_story.agent.frozen_timeline import align
from omni_story.agent.recorded_edit import Decisions, read
from omni_story.agent.session import digest
from omni_story.agent.visual_story import source_rows
from omni_story.api import QwenAPI
from omni_story.library.contracts import parse_model_json
from omni_story.library.state import write_json


def proxy(src, dest, silent):
    if not dest.exists():
        args = [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-i",
            str(src),
            "-vf",
            "scale=480:270"
            + (
                ",drawbox=x=0:y=ih*0.76:w=iw:h=ih*0.24:color=black:t=fill"
                if silent
                else ""
            ),
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-preset",
            "veryfast",
            "-crf",
            "23",
        ]
        args += ["-an"] if silent else ["-c:a", "aac"]
        subprocess.run(args + [str(dest)], check=True)
    return dest


def vision_json(text):
    clean = text.strip()
    if clean.startswith("```"):
        clean = clean.split("\n", 1)[-1].removesuffix("```").strip()
    try:
        value = json.loads(clean)
    except json.JSONDecodeError:
        return parse_model_json(text)
    if not isinstance(value, (list, dict)):
        raise TypeError("Expected structured vision evidence")
    return value


def watch(folder, name, film, prompt, fps=8):
    folder.mkdir(parents=True, exist_ok=True)
    key = digest([hashlib.sha256(film.read_bytes()).hexdigest(), prompt, fps])
    target = folder / (name + "-" + key[:12] + ".json")
    if not target.exists():
        api = QwenAPI()
        marker = target.with_suffix(".sent")
        with marker.open("x") as f:
            json.dump(
                {"key": key, "prompt": prompt, "model": api.cfg["model"], "fps": fps},
                f,
                ensure_ascii=False,
            )
        reply = api.request(prompt, media=film, fps=fps, tokens=2800)
        body = json.loads(reply["body_text"])
        write_json(
            target,
            {
                "model": body.get("model"),
                "usage": body.get("usage"),
                "status": reply["http_status"],
                "reply": body["choices"][0]["message"]["content"],
            },
        )
    return vision_json(read(target)["reply"])


def choose(model, stage, task, payload, options, n):
    def check(v):
        ids = v["ids"]
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= n
            or not all(isinstance(k, str) and k in options for k in ids)
        ):
            raise ValueError(f"给1至{n}个有效编号")
        return list(dict.fromkeys(ids))

    return model.ask(
        stage, task + ' 返回 JSON {"ids":["编号",...]}。', payload, check, 1200
    )


def as_source(row):
    v = dict(row)
    v.update(source=str(v["source"]), frames=math.floor(v["seconds"] * 30 + 1e-6))
    return v


def scene_recall(model, directory, library, phase, people, legend, excluded, round_id):
    previous = set()
    for f in sorted(directory.glob("page-*.json")):
        previous.update(k for values in read(f).values() for k in values)
    sites = (previous if round_id == 0 and previous else set(library.scenes)) - set(
        excluded
    )
    if not sites:
        return {}
    # Full-library fallback stays paged; no other editor's shortlist is shared.
    ordered = sorted(sites)
    nominees = []
    for i in range(0, len(ordered), 50):
        page = ordered[i : i + 50]
        desc = {k: library.scenes[k]["record"][:520] for k in page}
        nominees += choose(
            model,
            f"recall-{phase}-{round_id}-{i}",
            "当前素材缺少一眼可读的两人交谈。按外观、相向回应、同场明确的表演重挑。路过、图中角色和三人围观不能充作双方。选最有希望实看的至多三场。",
            {"target": [legend[p] for p in people], "scenes": desc},
            page,
            3,
        )
    rows = source_rows(library, nominees)
    desc = {
        k: [round(v["seconds"], 1), v.get("action", "")[:230], v.get("speech", "")[:60]]
        for k, v in rows.items()
    }
    picks = choose(
        model,
        f"windows-{phase}-{round_id}",
        "从这些新旧场景中提名最多六个实际播放窗口，优先明确看出双方相向交谈、有回应的连续镜，其次同场说听近景。尽量含不同构图和至少两个地点备选。",
        {"target": [legend[p] for p in people], "windows": desc},
        desc,
        6,
    )
    return {k: as_source(rows[k]) for k in picks}


def audition(directory, cache, key, row, legend):
    out = directory / "auditions" / key.replace(":", "_")
    out.mkdir(exist_ok=True, parents=True)
    source, stamp = native_asset(cache, row)
    prompt = (
        "只看这段连续原画。外观代号 "
        + json.dumps(legend, ensure_ascii=False)
        + "。按构图、动作或人物变化分段，给每个适于剪入的连续区间；报告互动双方的朝向、谁在说或有回应。"
        "严格排除插图、气泡、片尾卡和远方围观。stable_close 只指可反复切回的固定说听近景，显眼手势、举物、转身、进食等即使在近景也填 action。"
        "kind 用 exchange（能看出双方呼应）、stable_close、action、other 之一；ids只填真正参与主要互动或特写的代号。"
        '输出JSON {"spans":[{"start":起秒,"end":止秒,"ids":["代号"],"kind":"exchange","evidence":"外观、动作与构图依据"}]}。片长'
        + str(round(row["frames"] / 30, 2))
        + "秒。"
    )
    answer = watch(out, "view", proxy(source, out / "source.mp4", True), prompt)
    if isinstance(answer, list) and len(answer) == 1 and "spans" in answer[0]:
        answer = answer[0]
    spans = answer.get("spans", []) if isinstance(answer, dict) else answer
    result = []
    for r in spans:
        if not isinstance(r, dict):
            continue
        try:
            a = max(0, math.ceil(float(r["start"]) * 30))
            b = min(row["frames"], math.floor(float(r["end"]) * 30))
            ids = r["ids"]
            kind = r["kind"]
            evidence = str(r["evidence"])
        except (KeyError, ValueError, TypeError):
            continue
        if (
            b - a >= 8
            and isinstance(ids, list)
            and set(ids) <= set(legend)
            and kind in ("exchange", "stable_close", "action", "other")
        ):
            result.append(
                {
                    "shot": key,
                    "a": a,
                    "b": b,
                    "ids": sorted(set(ids)),
                    "kind": kind,
                    "evidence": evidence,
                }
            )
    return result, stamp


def prepare(directory, output, server, cache, manifest):
    case = read(directory / "case.json")
    prior = directory / "revision"
    intent = read(prior / "intent.json")
    legend = intent["legend"]
    phases = manifest["phases"]
    pool = case["pool"].copy()
    pixels = read(prior / "pixels.json")
    restored = {}
    for k, rows in pixels.items():
        raw = prior / "samples" / k.replace(":", "-") / "pixels.json"
        if raw.exists():
            clean = recover_samples(rows, vision_json(read(raw)["reply"]), legend)
            restored[k] = sum(
                bool(b["ids"]) and not a["ids"] for a, b in zip(rows, clean)
            )
            pixels[k] = clean
    write_json(output / "sample-recovery.json", restored)
    previous = read(prior / "edit.json")["cuts"]
    model = Decisions(output, server)
    library = Footage(manifest["library"])
    shortlist = {}
    maps = {}

    def inspect_many(added):
        fresh = [k for k in added if k not in shortlist]
        with ThreadPoolExecutor(3) as workers:
            for k, (spans, stamp) in zip(
                fresh,
                workers.map(
                    lambda k: audition(output, cache, k, pool[k], legend), fresh
                ),
            ):
                shortlist[k] = spans
                maps[k] = stamp

    def anchors(i):
        need = set(intent["pairs"][i])
        return [
            s
            for spans in shortlist.values()
            for s in spans
            if s["kind"] == "exchange"
            and set(s["ids"]) == need
            and s["b"] - s["a"] >= min(24, phases[i]["end"] - phases[i]["start"])
        ]

    recalls = []
    for i, ph in enumerate(phases):
        need = intent["pairs"][i]
        threshold = min(24, ph["end"] - ph["start"])
        old_max = max((visible_run(v, need) for v in pixels.values()), default=0)
        if len(need) > 1 and old_max < threshold:
            more = scene_recall(model, directory, library, i, need, legend, [], 0)
            pool.update(more)
            recalls.append(
                {
                    "phase": i,
                    "reason": "no_sustained_pair_in_sampled_pool",
                    "prior_pair_run": old_max,
                    "added": list(more),
                }
            )
    inspect_many(pool)
    for i, ph in enumerate(phases):
        if len(intent["pairs"][i]) < 2 or anchors(i):
            continue
        excluded = {k.split(":")[0] for k in shortlist}
        more = scene_recall(
            model, directory, library, i, intent["pairs"][i], legend, excluded, 1
        )
        pool.update(more)
        inspect_many(more)
        recalls.append(
            {"phase": i, "reason": "no_verified_exchange", "added": list(more)}
        )
    spans = [v for values in shortlist.values() for v in values]
    safe = [(v["shot"], v["a"], v["b"]) for v in spans if v["kind"] == "stable_close"]
    old = trace(previous, pool, maps, safe)
    write_json(
        output / "evidence.json",
        {
            "spans": spans,
            "recalls": recalls,
            "old_trace": old,
            "anchors": [[v["shot"] for v in anchors(i)] for i in range(len(phases))],
            "intent": intent,
        },
    )
    write_json(output / "pool.json", pool)
    print(
        "audited",
        directory.name,
        len(pool),
        len(spans),
        [(a["phase"], a["added"]) for a in recalls],
        flush=True,
    )


def audit_choices(output):
    catalog = read(output / "pool.json")
    rows = []
    for f in sorted((output / "decisions").glob("*/accepted.json")):
        choice = read(f)
        if not isinstance(choice, dict) or "id" not in choice or "why" not in choice:
            continue
        message = read(f.with_name("input.json"))[0]["content"]
        inputs = json.loads(message.split("\n", 1)[1])
        plans = inputs.get("plans", inputs.get("verified_options", {}))
        if choice["id"] in plans:
            row = cited_shots(str(choice["why"]), plans[choice["id"]], catalog)
            rows.append(dict(stage=f.parent.name, id=choice["id"], **row))
    write_json(output / "decision-audit.json", rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for k in ("case-dir", "output", "manifest", "cache", "server"):
        parser.add_argument("--" + k, type=Path, required=True)
    parser.add_argument(
        "--stage", choices=("prepare", "edit", "review", "run"), default="run"
    )
    parser.add_argument(
        "--score-phases",
        type=int,
        nargs="*",
        help="Dialogue phase indices to verify on screen",
    )
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if not os.environ.get("DASHSCOPE_API_KEY"):
        os.environ["DASHSCOPE_API_KEY"] = read(
            args.server.with_name("credentials.json")
        )["DASHSCOPE_API_KEY"]
    manifest = read(args.manifest)
    input_files = [
        args.case_dir / "case.json",
        args.case_dir / "revision/edit.json",
        args.case_dir / "revision/intent.json",
        args.manifest,
        *sorted(args.case_dir.glob("page-*.json")),
    ]
    signature = digest(
        [hashlib.sha256(f.read_bytes()).hexdigest() for f in input_files]
    )
    lock = args.output / "input-signature.json"
    if lock.exists() and read(lock) != signature:
        raise ValueError(
            "Changed footage, recording, or editorial state requires a fresh output directory"
        )
    write_json(lock, signature)
    if args.stage == "prepare" or (
        args.stage == "run" and not (args.output / "evidence.json").exists()
    ):
        prepare(args.case_dir, args.output, args.server, args.cache, manifest)
    if args.stage == "edit" or (
        args.stage == "run" and not (args.output / "film/verified.json").exists()
    ):
        finish(args.case_dir, args.output, args.server, args.cache, manifest)
    if args.stage in ("review", "run"):
        from verify_dialogue_cut import review_timeline

        pairs = read(args.output / "evidence.json")["intent"]["pairs"]
        indices = (
            args.score_phases
            if args.score_phases is not None
            else [i for i, p in enumerate(pairs) if len(p) > 1]
        )
        review_timeline(
            args.case_dir, args.output, manifest, args.server, args.cache, indices
        )
        audit_choices(args.output)


def expand_windows(directory, output, server, cache, manifest, phase_id, need):
    """Try real windows across all scenes when the available performances cannot fill a phase."""
    from omni_story.agent.footage import terms

    case = read(directory / "case.json")
    info = read(output / "evidence.json")
    pool = read(output / "pool.json")
    intent = info["intent"]
    legend = intent["legend"]
    by_name = case["relation_context"].get("演员编号", {})
    known = {
        by_name[n] for n, k in intent["actors"].items() if k in need and n in by_name
    }
    query = set(terms(" ".join(legend[k] for k in need)))
    library = Footage(manifest["library"])
    rows = source_rows(library, sorted(library.scenes))
    ranked = []
    for k, row in rows.items():
        if k in pool or row["seconds"] < 0.8:
            continue
        ids = set(row["people"])
        story = row["action"] + " " + row["speech"]
        pair_score = (
            12 if known and known == ids else 4 if known and known <= ids else 0
        )
        interaction = sum(
            2
            for token in (
                "面对面",
                "面向",
                "对视",
                "交谈",
                "回应",
                "对话",
                "对方",
                "说话",
            )
            if token in story
        )
        appearance = len(query & set(terms(row["action"]))) / max(1, len(query))
        ranked.append((pair_score + interaction + appearance, k))
    desc = {}
    per_scene = {}
    for score, k in sorted(ranked, key=lambda v: (-v[0], v[1])):
        scene = k.split(":")[0]
        if per_scene.get(scene, 0) >= 2:
            continue
        v = rows[k]
        desc[k] = [round(v["seconds"], 2), v["people"], v["action"], v["speech"]]
        per_scene[scene] = per_scene.get(scene, 0) + 1
        if len(desc) >= 48:
            break
    if not desc:
        raise ValueError("All library windows exhausted")
    chosen = choose(
        Decisions(output, server),
        f"expand-performance-{phase_id}",
        "根据真实素材窗描述选至多八条供实际看连续原片。首选两位目标人物持续相向、说听有回应的画面。选多个有足够可剪时长的构图，能找到同一对人的正反打也选上。",
        {
            "target": [legend[k] for k in need],
            "identity_hint": sorted(known),
            "windows": desc,
        },
        desc,
        8,
    )

    def observe(k):
        src = as_source(rows[k])
        spans, _ = audition(output, cache, k, src, legend)
        return k, src, spans

    with ThreadPoolExecutor(3) as workers:
        for k, src, spans in workers.map(observe, chosen):
            pool[k] = src
            info["spans"].extend(spans)
    info["recalls"].append(
        {
            "phase": phase_id,
            "reason": "insufficient_editable_coverage",
            "library_scenes": len(library.scenes),
            "windows_examined": len(rows),
            "shortlist": list(desc),
            "added": chosen,
        }
    )
    info["anchors"] = [
        [
            s["shot"]
            for s in info["spans"]
            if s["kind"] == "exchange"
            and set(s["ids"]) == set(pair)
            and s["b"] - s["a"] >= min(24, ph["end"] - ph["start"])
        ]
        for ph, pair in zip(manifest["phases"], intent["pairs"])
    ]
    write_json(output / "pool.json", pool)
    write_json(output / "evidence.json", info)


def finish(directory, output, server, cache, manifest, can_expand=True):
    from performance_evidence import performance_options

    evidence = read(output / "evidence.json")
    pool = read(output / "pool.json")
    spans = evidence["spans"]
    intent = evidence["intent"]
    case = read(directory / "case.json")
    model = Decisions(output, server)
    maps = {k: native_asset(cache, row)[1] for k, row in pool.items()}
    actual = []
    events = []
    proof = []
    for i, phase in enumerate(manifest["phases"]):
        need = intent["pairs"][i]
        options = performance_options(
            spans, pool, maps, phase, need, case["cues"], actual
        )
        if not options:
            if can_expand:
                expand_windows(directory, output, server, cache, manifest, i, need)
                return finish(
                    directory, output, server, cache, manifest, can_expand=False
                )
            raise ValueError(
                f"Insufficient verified performance for phase {i} after full-library expansion"
            )
        cards = {f"P{j + 1}": cuts for j, cuts in enumerate(options)}
        inputs = {
            "phase": phase,
            "roles": intent["legend"],
            "participants": need,
            "lines": [
                [c["a"], c["role"], c["text"]]
                for c in case["cues"]
                if phase["start"] <= c["a"] < phase["end"]
            ],
            "previous": proof[-1]["selected"][-1:] if proof else [],
            "plans": cards,
        }

        def check(v, cards=cards):
            k = v["id"]
            if k not in cards:
                raise ValueError("请选择输入中一个可执行的编号")
            return k

        k = model.ask(
            f"edit-performance-{i}",
            '从能按原配音完整播放的方案中选最像真实交谈的一组。优先双方有回应、空间和动作连贯；明确动作只演一次，可以切回重复使用的普通说听近景。考虑上段如何进入以及换搭档能否看懂。返回JSON {"id":"方案编号","why":"支持选择的画面依据"}。',
            inputs,
            check,
            1000,
        )
        rows = cards[k]
        proof.append({"phase": i, "id": k, "selected": rows})
        actual.extend(
            {field: r[field] for field in ("shot", "offset", "frames")} for r in rows
        )
        events.append(
            {
                "tool": "choose_performance",
                "phase": i,
                "accepted": k,
                "alternatives": len(cards),
            }
        )
    safe = [(v["shot"], v["a"], v["b"]) for v in spans if v["kind"] == "stable_close"]
    ledger = trace(actual, pool, maps, safe)
    if sum(v["unapproved"] for v in ledger):
        raise ValueError("Action replay found before export")
    target = output / "film"
    target.mkdir(exist_ok=True)
    signature = digest(
        [
            actual,
            case["audio"],
            case["frames"],
            [
                (k, pool[k]["source_sha"], pool[k]["start"])
                for k in sorted({c["shot"] for c in actual})
            ],
        ]
    )
    if (target / "edit.json").exists() and read(target / "edit.json")[
        "signature"
    ] != signature:
        raise ValueError("Use a fresh destination for a different edit")
    write_json(output / "selection.json", proof)
    write_json(output / "trace.json", ledger)
    write_json(
        target / "edit.json",
        {
            "cuts": actual,
            "events": events,
            "signature": signature,
            "mapping": align(case["cues"], actual, pool, case["frames"]),
        },
    )
    render(dict(case, pool=pool), target, cache)
    print("rendered", directory.name, len(actual), flush=True)


if __name__ == "__main__":
    main()
