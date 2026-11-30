"""Account for planner, native tool and video calls on a sealed GLM first cut."""

from collections import Counter

from .recorded_edit import read


def call_usage(responses, missing=0):
    requests = list(responses)
    known = [r["usage"] for r in requests if r.get("usage")]
    return {
        "requests": len(requests) + missing,
        "missing_usage": len(requests) + missing - len(known),
        "input": sum(u.get("prompt_tokens", 0) for u in known),
        "output": sum(u.get("completion_tokens", 0) for u in known),
        "total": sum(u["total_tokens"] for u in known),
        "models": dict(Counter(r["model"] for r in requests if r.get("model"))),
    }


def planner_receipts(folder):
    responses = [
        read(f)["response"] for f in folder.glob("decisions/*/provider-*.json")
    ]
    missing = sum(
        not f.with_name("provider-" + f.stem.split("-")[-1] + ".json").exists()
        for f in folder.glob("decisions/*/submitted-*.json")
    )
    return call_usage(responses, missing)


def media_receipts(folder):
    responses = [read(f) for f in folder.rglob("vision-*.json")]
    missing = sum(
        not f.with_suffix(".json").is_file() for f in folder.rglob("vision-*.sent")
    )
    return call_usage(responses, missing)


def production_audit(root, group):
    folder = root / group
    model = read(folder / "manifest.json")["production_model"]
    edit = read(folder / "editor/edit.json")
    raw = [read(f) for f in (folder / "editor").glob("call-*.json")]
    stages = {
        "planning": planner_receipts(folder),
        "source_viewing": media_receipts(folder / "auditions"),
        "editing": call_usage(raw),
    }
    shared = {
        "reference": media_receipts(root / "shared/reference"),
        "bridge": planner_receipts(root / "shared"),
    }
    for stage in [*stages.values(), *shared.values()]:
        if set(stage["models"]) != {model}:
            raise ValueError(f"制作回执的模型不一致: {stage['models']}")
    native = [e for e in edit["events"] if e["who"] == "model"]
    return {
        "production_model": model,
        "stages": stages,
        "shared": shared,
        "native_tools": dict(Counter(e["tool"] for e in native)),
        "tool_rejections": sum(e["status"] == "rejected" for e in native),
        "host_tools": dict(
            Counter(e["tool"] for e in edit["events"] if e["who"] == "harness")
        ),
        "audited_windows": len(read(folder / "selection.json")["windows"]),
    }
