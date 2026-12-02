"""Run one independent whole-library first cut from reference, frozen voice and an optional donor."""

import argparse
import fcntl
import math
from pathlib import Path

from range_editor_v2 import run as edit
from render_frozen_dialogue import render

from omni_story.agent.first_cut_context import (
    memories,
    memory_snapshot,
    nominate,
    voice_rows,
)
from omni_story.agent.footage import Footage
from omni_story.agent.glm_footage import window_observation
from omni_story.agent.recorded_edit import Decisions, read
from omni_story.agent.session import digest
from omni_story.agent.visual_story import source_rows
from omni_story.library.media import sha256_file
from omni_story.library.state import write_json


def page_row(row):
    return [row["characters"], row["record"][:225]]


def plan_clock(model, task, context, observations, pool):
    maximum = max(s["frames"] for s in pool.values())

    def validate(v):
        cuts = v["cuts"]
        if (
            not isinstance(cuts, list)
            or not cuts
            or any(type(a) is not int for a in cuts)
        ):
            raise ValueError("cuts 须是整数起点列表")
        if cuts[0] != 0 or cuts != sorted(set(cuts)) or cuts[-1] >= task["frames"]:
            raise ValueError("剪点须从零递增且位于片内")
        lengths = [b - a for a, b in zip(cuts, cuts[1:] + [task["frames"]])]
        if any(n < 1 or n > maximum for n in lengths):
            raise ValueError(f"单刀最长为{maximum}帧")
        return lengths

    return model.ask(
        "rhythm",
        "根据现有录音和实看素材排首剪节奏，自定刀数。可跨句或在句内切，先建立人物方位。"
        "只输出 cuts 即成片帧起点数组，首项0，不写末帧。",
        {
            "context": context,
            "voice": voice_rows(task),
            "observed": observations,
            "frames": task["frames"],
            "max_length": maximum,
        },
        validate,
        2600,
    )


def run(root, group, server):
    folder = root / group
    folder.mkdir(parents=True, exist_ok=True)
    task = read(root / "task.json")
    subtitle_finish = task.pop("full_frame_subtitles", None)
    store = Footage(task["library"])
    lib_sha = sha256_file(store.root / "scene_pick/scenes.json")
    ref = read(root / "shared/observation.json")
    with_context = group[1] == "1"
    with_memory = group[3] == "1"
    snap = (
        memory_snapshot(read(root / "donor.json"), task["reference_sha"], lib_sha)
        if with_memory
        else None
    )
    model = Decisions(folder, server)
    state = read(root / "shared/reference-state.json")
    if (
        state["model"] != model.model
        or state["reference_sha"] != task["reference_sha"]
        or state["audio_sha"] != task["audio_sha"]
        or state["observed"] != digest(ref)
    ):
        raise ValueError("参考理解的模型、证据或配音版本不匹配")
    base = {"summary": ref["summary"], "cast": task["cast"]}
    if with_context:
        base["reference_voice"] = read(root / "shared/bridge.json")
        if state["joined"] != digest(base["reference_voice"]):
            raise ValueError("逐句关系不属于本次参考理解")
    search_text = ref["summary"] + " " + " ".join(c["text"] for c in task["cues"])
    ledger = {}

    def stage(name, sources):
        bundle = dict(base)
        if with_memory:
            value = memories(snap, search_text, sources)
            ledger[name] = value
            bundle["prior_evidence"] = value
        return bundle

    keys = sorted(store.scenes)
    source_bounds = {
        k: {
            "source_sha": s.get("source_sha256") or store.default_source,
            "start": s["source_start_s"],
            "end": s["source_end_s"],
        }
        for k, s in store.scenes.items()
    }
    pages = [keys[i : i + 65] for i in range(0, len(keys), 65)]
    manifest = {
        "reference": task["reference_sha"],
        "audio": task["audio_sha"],
        "index": lib_sha,
        "production_model": model.model,
        "context": with_context,
        "memory": with_memory,
        "skill": False,
        "repair_rounds": 0,
        "pages": pages,
        "donor": read(root / "donor.json")["evidence_sha256"] if with_memory else None,
        "inputs": digest([task, base, snap]),
    }
    lock = folder / "manifest.json"
    if lock.exists() and read(lock) != manifest:
        raise ValueError("运行输入已变化，需独立的工作目录")
    write_json(lock, manifest)
    nominees = []
    for i, page in enumerate(pages):
        label = f"page-{i:02}"
        ctx = stage(label, {k: source_bounds[k] for k in page})
        nominees.extend(
            nominate(
                model,
                label,
                "从本页找最值得用于这些人物关系和故事的真实场景，考虑前后可接的不同表演。",
                {"brief": ctx, "scenes": {k: page_row(store.scenes[k]) for k in page}},
                page,
                4,
            )
        )
    nominees = sorted(set(nominees))
    scenes = nominate(
        model,
        "scenes",
        "挑下一步实看素材的场景，照顾整部短片各段所需对手与背景。",
        {
            "brief": stage("scenes", {k: source_bounds[k] for k in nominees}),
            "scenes": {k: store.scenes[k]["record"][:600] for k in nominees},
        },
        nominees,
        6,
    )
    raw = source_rows(store, scenes)
    sources = {}
    for k, r in raw.items():
        frames = math.floor(r["seconds"] * 30 + 1e-6)
        if frames >= 8:
            sources[k] = dict(r, source=str(r["source"]), frames=frames)
    windows = nominate(
        model,
        "windows",
        "从全部给出的窗中选出来看片的组合，考虑实际说听构图、同场反打及衔接；允许相邻窗。",
        {
            "brief": stage("windows", sources),
            "windows": {
                k: [r["frames"], r["action"], r["speech"], r["people"]]
                for k, r in sources.items()
            },
        },
        sources,
        12,
    )
    write_json(
        folder / "selection.json",
        {
            "nominees": nominees,
            "scenes": scenes,
            "offered": list(sources),
            "windows": windows,
        },
    )
    pool = {k: sources[k] for k in windows}
    evidence = {}
    cache = folder / "assets"
    protected = []
    for k, row in pool.items():
        spans = window_observation(
            model, folder / "auditions", k, row, task["cast"], cache
        )
        evidence[k] = {"frames": row["frames"], "spans": spans}
        note = "；".join(
            f"[{v['a']},{v['b']}) {v['speaker']}→{v['listener']} {v['kind']} {v['visible']}"
            for v in spans
        )
        row["observation"] = note or "本次看片未得到可定位区间"
        row["action"] = row["observation"] + "。原目录线索：" + row["action"]
        for span in spans:
            if span["kind"] == "action":
                origin = round(row["start"] * 30)
                protected.append(
                    [row["source_sha"], origin + span["a"], origin + span["b"]]
                )
    edit_context = stage("first_cut", pool)
    write_json(folder / "memory-read.json", ledger)
    lengths = plan_clock(model, task, edit_context, evidence, pool)
    data = {
        "name": group,
        "goal": ref["summary"],
        "cast": task["cast"],
        "cues": task["cues"],
        "frames": task["frames"],
        "audio": str((root / task["audio"]).resolve()),
        "pool": pool,
        "baseline": [{"frames": n} for n in lengths],
        "protected": protected,
        "facts": [],
        "skill": [],
        "case": [],
        "relation_context": edit_context,
    }
    write_json(folder / "case.json", data)
    target = folder / "editor"
    edit(data, target, "ct11", server)
    render({**data, "full_frame_subtitles": subtitle_finish}, target, cache)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("group", choices=["c0m0", "c0m1", "c1m0", "c1m1"])
    p.add_argument("--server", type=Path, required=True)
    args = p.parse_args()
    root = args.root.resolve()
    server = args.server.resolve()
    required = root / "shared/reference-state.json"
    if not required.exists():
        from prepare_first_cut import prepare

        with (root / "prepare.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not required.exists():
                prepare(root, server)
    run(root, args.group, server)
