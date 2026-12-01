"""Summarize actual requests, tool calls and actions, preserving failure and stop outcomes."""

import argparse
from collections import Counter
from pathlib import Path

from media_tools import read, save
from request_budget import RATE_LIMITED, response_status


def summarize(root):
    counts = {"production": Counter(), "evaluation": Counter()}
    for reqfile in root.glob("**/ledger/*/request*.json"):
        req = read(reqfile)
        target = counts["evaluation" if req["engine"] == "qwen" else "production"]
        suffix = reqfile.stem[len("request") :]
        response = reqfile.with_name("response" + suffix + ".json")
        if not response.exists():
            target[
                "unsent"
                if reqfile.with_name("not-sent" + suffix + ".json").exists()
                else "unsettled"
            ] += 1
            continue
        envelope = read(response)
        reply = envelope["response"]
        target["provider_seconds_sum"] += envelope.get("seconds", 0)
        target["responses"] += 1
        usage = reply.get("usage") or {}
        if type(usage.get("total_tokens")) is int:
            target["tokens"] += usage["total_tokens"]
        elif response_status(reply) == RATE_LIMITED:
            target["rate_limited_without_usage"] += 1
        else:
            target["unknown_usage"] += 1
        if not reply.get("choices"):
            target["provider_failures"] += 1
        for choice in reply.get("choices", []):
            target["tool_proposals"] += len(choice["message"].get("tool_calls") or [])
        if reqfile.with_name("rejected.json").exists() and not suffix:
            target["validation_rejections"] += 1
    events = []
    pre = read(root / "preflight.json") if (root / "preflight.json").is_file() else {}
    seconds = pre.get("frames", 0) / 30
    if seconds:
        for stats in counts.values():
            stats["tokens_per_minute"] = round(stats.get("tokens", 0) * 60 / seconds, 1)
    for f in [
        root / "B/state.json",
        root / "dialogue-state.json",
        *root.glob("selection/*/B/ensemble-events.json"),
        *root.glob("selection/*/B/native-events.json"),
        root / "edit/B/state.json",
        root / "speech/dialogue-state.json",
    ]:
        if f.exists():
            record = read(f)
            events.extend(
                record if isinstance(record, list) else record.get("events", [])
            )
    noops = [e for e in events if e.get("result", {}).get("changed_frames") == 0]
    return {
        **{k: dict(v) for k, v in counts.items()},
        "audio_seconds": seconds or None,
        "cohort": pre.get("cohort", "unclassified"),
        "actions": dict(Counter(e["tool"] for e in events)),
        "zero_frame_edits": len(noops),
        "explicit_rechecks": sum(e["tool"].startswith("recheck") for e in events),
        "cited_refs": [
            r
            for e in events
            for r in e.get("result", {}).get(
                "cited_experience", e.get("args", {}).get("experience_refs", [])
            )
        ],
        "outcome": read(root / "outcome.json")
        if (root / "outcome.json").exists()
        else {"status": "unfinished"},
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    a = p.parse_args()
    save(a.root / "metrics.json", summarize(a.root))
