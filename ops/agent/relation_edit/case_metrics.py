"""Summarize actual requests, tool calls and actions, preserving failure and stop outcomes."""

import argparse
from collections import Counter
from pathlib import Path

from media_tools import read, save
from request_budget import RATE_LIMITED, response_status


def executed_refs(event):
    result = event.get("result", event.get("receipt", {}))
    if not result or event["tool"] == "rejected" or result.get("executed") is False:
        return set()
    args = event.get("args", {})
    if "individual_results" not in result:
        return set(result.get("cited_experience", args.get("experience_refs", [])))
    children = result["individual_results"]
    jobs = [
        job
        for key in ("queries", "inspections", "reads", "jobs")
        for job in args.get(key, [])
    ]
    if not jobs and event.get("call_id"):
        jobs = [{"id": event["call_id"], "args": args}]
    return {
        ref
        for job in jobs
        if job.get("id") in children
        and "error" not in job
        and children[job["id"]].get("executed") is not False
        for ref in job.get("args", {}).get("experience_refs", [])
    }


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
            calls = choice["message"].get("tool_calls") or []
            target["tool_proposals"] += len(calls)
            for call in calls:
                if call["function"]["name"] in (
                    "finish",
                    "finish_dialogue",
                    "finish_without_pool",
                ):
                    target["stop_proposals"] += 1
                    if reqfile.with_name("rejected.json").exists() and not suffix:
                        target["rejected_stop_proposals"] += 1
        if reqfile.with_name("rejected.json").exists() and not suffix:
            target["validation_rejections"] += 1
            has_tools = bool(req.get("tools"))
            target["rejected_native_responses" if has_tools else "rejected_observations"] += 1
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
    # A proposal, a native action and an accepted observation have different denominators.
    search_queries = []
    children = Counter()
    library_access = Counter()
    shown_refs = Counter()
    for e in events:
        args = e.get("args", {})
        result = e.get("result", e.get("receipt", {}))
        individual = result.get("individual_results", {})
        if e["tool"] in (
            "search_windows",
            "reopen_library",
            "browse_scene",
            "inspect_dialogue_window",
            "add_windows",
            "inspect_windows",
        ):
            if result.get("executed") is not False:
                library_access[e["tool"]] += 1
        if e["tool"] in (
            "parallel_search",
            "browse_scene_batch",
            "inspect_dialogue_window_batch",
        ):
            kind = (
                "search_windows"
                if e["tool"] == "parallel_search"
                else e["tool"].removesuffix("_batch")
            )
            library_access[kind] += sum(
                r.get("executed") is not False for r in individual.values()
            )
        for r in individual.values():
            children[
                "rejected_or_failed"
                if r.get("executed") is False
                else "partial"
                if r.get("observed", {}).get("partial")
                else "returned"
            ] += 1
        jobs = (
            [(args, result)]
            if e["tool"] == "search_windows"
            else [
                (q["args"], individual.get(q["id"], {}))
                for q in args.get("queries", [])
                if "args" in q
            ]
            if e["tool"] == "parallel_search"
            else []
        )
        for q, r in jobs:
            search_queries.append(
                {
                    "query": q,
                    "status": r.get("status"),
                    "strict_search_executed": r.get("strict_search_executed"),
                    "actor_match_count": r.get("actor_match_count"),
                    "lexical_match_count": r.get("lexical_match_count"),
                    "observed_on_page": r.get("observed_on_page"),
                    "offered": sorted(
                        r.get("windows", {}).keys()
                        | r.get("suggested_windows", {}).keys()
                    ),
                }
            )
        shown_refs.update(result.get("shown_experience", []))
    outcome = (
        read(root / "outcome.json")
        if (root / "outcome.json").is_file()
        else {"status": "unfinished"}
    )
    timeline = None
    for path in [
        root / "speech/dialogue-state.json",
        root / "edit/B/state.json",
        root / "B/state.json",
    ]:
        if path.exists():
            state = read(path)
            if state.get("cuts") is not None:
                timeline = {row["source"] for row in state["cuts"]}
                break
    for query in search_queries:
        query["in_last_timeline"] = (
            sorted(timeline.intersection(query["offered"]))
            if timeline is not None
            else None
        )
    review_file = root / "human-review.json"
    if review_file.exists():
        review = read(review_file)
        if outcome.get("final", {}).get("sha256") == review.get(
            "film_sha"
        ) and review.get("film_sha"):
            outcome["human_review"] = review
    initial_pool = next(
        (
            path
            for path in (root / "edit/initial-pool.json", root / "initial-pool.json")
            if path.is_file()
        ),
        None,
    )
    initial_only = timeline <= set(read(initial_pool)) if timeline and initial_pool else None
    noops = [e for e in events if e.get("result", {}).get("changed_frames") == 0]
    return {
        **{k: dict(v) for k, v in counts.items()},
        "audio_seconds": seconds or None,
        "cohort": pre.get("cohort", "unclassified"),
        "actions": dict(Counter(e["tool"] for e in events)),
        "search_queries": search_queries,
        "library_access": dict(library_access),
        "read_children": dict(children),
        "shown_refs": dict(shown_refs),
        "zero_frame_edits": len(noops),
        "queries_without_final_use": (
            sum(not q["in_last_timeline"] for q in search_queries)
            if timeline is not None
            else None
        ),
        "final_uses_initial_pool_only": initial_only,
        "explicit_rechecks": sum(e["tool"].startswith("recheck") for e in events),
        "executed_cited_refs": sorted(
            {ref for e in events for ref in executed_refs(e)}
        ),
        "effective_cited_refs": sorted(
            {
                ref
                for e in events
                if e.get("result", {}).get("changed_frames") != 0
                for ref in executed_refs(e)
            }
        ),
        "changed_cited_refs": sorted(
            {
                ref
                for e in events
                if e.get("result", {}).get("changed_frames", 0) > 0
                for ref in executed_refs(e)
            }
        ),
        "cited_refs": [
            r
            for e in events
            for r in e.get("result", {}).get(
                "cited_experience", e.get("args", {}).get("experience_refs", [])
            )
        ],
        "outcome": outcome,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    a = p.parse_args()
    save(a.root / "metrics.json", summarize(a.root))
