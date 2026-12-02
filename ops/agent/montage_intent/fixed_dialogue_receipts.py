"""Join a director decision to its wire attempt and preserve per-call outcomes."""

from pathlib import Path

from media_tools import read


def accepted_attempt(root, key, call_id):
    ledger = root / "ledger"
    folders = [ledger / key, *sorted(ledger.glob(key + "-fix*"))]
    previous = []
    for folder in folders:
        for reply in sorted(folder.glob("response*.json")):
            response = read(reply)["response"]
            req = read(reply.with_name(reply.name.replace("response", "request", 1)))
            record = {
                "request": req["key"],
                "wire": str(reply.relative_to(root)),
                "provider_response_id": response.get("id"),
                "media_sha": [Path(name).stem for name in req["media"]],
            }
            calls = [
                call["id"]
                for choice in response.get("choices", [])
                for call in choice["message"].get("tool_calls") or []
            ]
            if not (folder / "rejected.json").exists() and call_id in calls:
                return {**record, "earlier_attempts": previous}
            previous.append(record)
    raise RuntimeError(f"Missing provider receipt for {key}/{call_id}")


def errors_for_next_decision(events):
    # Forced observations may come between the batch response and the next free decision.
    for event in reversed(events):
        if event.get("tool") in ("record_source", "record_review"):
            continue
        return {
            key: value
            for key, value in event["result"].get("individual_results", {}).items()
            if value.get("status") == "rejected"
        }
    return {}


def read_outcomes(state):
    outcomes = {}
    for event in state["events"]:
        result = event["result"]
        for key, item in result.get("individual_results", {}).items():
            if item.get("status") in ("queued", "rejected"):
                outcomes[(event["step"], key)] = item["status"]
        if event["tool"] in ("watch_source", "watch_cut"):
            outcomes[(event["step"], event["call_id"])] = "queued"
        for origin in result.get("recorded_reads", []):
            outcomes[(origin["step"], origin["id"])] = "evidence_recorded"
    pending = {
        (ref["step"], ref["id"])
        for view in [state.get("watch"), *state.get("queue", [])]
        if view
        for ref in view.get("read_calls", [])
    }
    return [
        {
            "step": step,
            "id": key,
            "status": "legacy_unlinked"
            if status == "queued" and (step, key) not in pending
            else status,
        }
        for (step, key), status in outcomes.items()
    ]
