"""A run sees one immutable experience snapshot and the narrative of its own reference."""

import json
import os
from pathlib import Path

from omni_story.agent.experience import context, shot_facts, validate
from omni_story.agent.session import digest
from media_tools import read, save, sha


def narrative(reference):
    scenes = reference.get("scenes", [])
    modes = [s.get("mode", "unknown") for s in scenes]
    people = {s["id"]: set(s.get("people", [])) for s in scenes}
    scene_modes = {s["id"]: mode for s, mode in zip(scenes, modes)}
    on_screen_turns = [
        t
        for t in reference.get("turns", [])
        if t.get("mode") == "dialogue"
        or (
            t.get("mode") is None
            and (
                scene_modes.get(t.get("scene")) in ("dialogue", "unknown")
                or (
                    scene_modes.get(t.get("scene")) == "mixed"
                    and t.get("speaker") in people.get(t.get("scene"), set())
                )
            )
        )
    ]
    return {
        "scenes": [
            {
                "id": s["id"],
                **{k: s[k] for k in ("a", "b", "kind", "flex") if k in s},
                "mode": m,
                "people": s.get("people", []),
                "goal": s.get("goal", ""),
            }
            for s, m in zip(scenes, modes)
        ],
        "has_dialogue": bool(on_screen_turns) or "dialogue" in modes,
        "unresolved": reference.get("checks", []),
        "unattributed_turns": [
            {"scene": t.get("scene"), "a": t.get("a"), "b": t.get("b")}
            for t in reference.get("turns", [])
            if t.get("mode") == "unknown"
        ],
    }


def pinned():
    path = os.environ.get("EDIT_EXPERIENCE")
    if not path:
        return None
    bundle = read(Path(path))
    if bundle["snapshot"]["sha256"] != digest(bundle["snapshot"]["records"]):
        raise ValueError("经验快照内容已变")
    if (
        not bundle.get("training_references")
        or os.environ["TASK_REFERENCE_SHA"] in bundle["training_references"]
    ):
        raise ValueError("经验来源缺失或包含当前参考")
    if bundle["catalog_sha256"] != sha(Path(os.environ["VIDEO_CATALOG"])):
        raise ValueError("经验素材库与本批不符")
    for row in bundle["snapshot"]["records"]:
        validate(row)
    return bundle["snapshot"]


def experience_packet(stage, reference, windows, signals=()):
    snap = pinned()
    if snap is None:
        return {}
    goal = json.dumps(narrative(reference), ensure_ascii=False)
    info = context(snap, stage, goal + "\n" + "\n".join(signals))
    facts = {k: hits for k, row in windows.items() if (hits := shot_facts(snap, row))}
    return {"snapshot": snap["sha256"], **info, "source_facts": facts}


def decision_experience(packet, schemas):
    """Make references optional and limit procedural steps to tools available on this turn."""
    for schema in schemas:
        schema["function"]["parameters"]["properties"].pop("experience_refs", None)
    if not packet:
        return {}
    names = {s["function"]["name"] for s in schemas}
    refs = {v["ref"] for v in packet["cases"]}
    refs.update(f["ref"] for facts in packet["source_facts"].values() for f in facts)
    info = dict(packet)
    if "skill" in packet:
        equivalents = {
            "search": ["search_windows", "reopen_library"],
            "scene": ["browse_scene", "inspect_windows"],
            "neighbors": ["browse_scene"],
            "look": ["inspect_source", "review_dialogue_line", "look_current"],
            "inspect_motion": ["review_dialogue_line", "inspect_source"],
            "audition": [
                "recast_or_recut_trial",
                "review_dialogue_line",
                "look_current",
            ],
            "decide": [
                "patch_timeline",
                "edit_dialogue_lines",
                "submit_timeline",
                "finish",
                "finish_dialogue",
                "confirm_cast",
                "confirm_handoff",
            ],
        }
        steps = []
        for s in packet["skill"]["steps"]:
            choices = [
                name
                for name in equivalents.get(s["tool"], [s["tool"]])
                if name in names
            ]
            if choices:
                steps.append({"available_tools": choices, "action": s["action"]})
        if steps:
            info["skill"] = {"ref": packet["skill"]["ref"], "steps": steps}
            refs.add(packet["skill"]["ref"])
        else:
            info.pop("skill")
    if refs:
        for schema in schemas:
            schema["function"]["parameters"]["properties"]["experience_refs"] = {
                "type": "array",
                "uniqueItems": True,
                "items": {"type": "string", "enum": sorted(refs)},
                "description": "可选，只列出实际用来做本次决定的经验编号",
            }
    return info


def shown_refs(packet):
    refs = [r["ref"] for r in packet.get("cases", [])]
    if packet.get("skill"):
        refs.append(packet["skill"]["ref"])
    return sorted(
        set(refs)
        | {f["ref"] for facts in packet.get("source_facts", {}).values() for f in facts}
    )


def used_facts(packet, cuts):
    from collections import Counter

    used = Counter()
    for cut in cuts:
        for fact in packet.get("source_facts", {}).get(cut["source"], []):
            a, b = round(fact["from_s"] * 30), round(fact["to_s"] * 30)
            n = max(0, min(b, cut["start"] + cut["frames"]) - max(a, cut["start"]))
            if n:
                used[fact["ref"]] += n
    return dict(used)


def bind_episode(root, catalog, reference, timing, experience, policy=None):
    manifest = {
        "catalog": sha(catalog),
        "reference": sha(reference),
        "timing": timing,
        "experience": sha(experience) if experience else None,
    }
    if policy is not None:
        manifest["policy"] = policy
    file = root / "episode.json"
    if file.exists() and read(file) != manifest:
        raise ValueError("该运行的输入或经验快照已变，请另开运行")
    save(file, manifest)
