"""Cross-check live entry points using frozen EDLs, frame-accurate trial clips and an isolated provider."""

import argparse
import contextlib
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json
import sys
import tempfile

from media_tools import read, save
from selection_trial import (
    edit_from_endpoints,
    observe_trial,
    validate_bindings,
    local_segments,
)
from handoff import retrieve
import model_request


def error(fn):
    try:
        fn()
    except (ValueError, RuntimeError, TimeoutError) as e:
        return str(e)
    raise AssertionError("expected rejection")


def run(root, archive, catalog):
    root.mkdir(exist_ok=True, parents=True)
    pool = read(archive / "initial-pool.json")
    led = archive / "ledger"

    def original(group):
        m = read(next(led.glob("*-" + group + "-edl/response.json")))["response"][
            "choices"
        ][0]["message"]
        return json.loads(m["tool_calls"][0]["function"]["arguments"])["cuts"]

    a, b = original("A"), original("B")
    total = a[-1]["end"]
    at = error(lambda: edit_from_endpoints(a, total, pool))
    assert [(e["row"], e["available"], e["deficit"]) for e in json.loads(at)] == [
        (1, 114, 93),
        (5, 46, 9),
    ]
    locations = []
    for i, v in enumerate(b):
        bad = [dict(row) for row in b]
        bad[i]["start"] = pool[v["source"]]["frames"]
        issues = json.loads(error(lambda: edit_from_endpoints(bad, total, pool)))
        locations.append(issues[0]["row"])
        assert locations[-1] == i + 1
    record = read(archive / "B/trial0/receipt.json")
    seen = []

    def observe(n, q, p):
        seen.append(n)
        return {"visible": "离线观察占位，只测回执和媒体，并未评价内容"}

    base = observe_trial(root / "trial0", record["proposal"], pool, observe)
    repeat = observe_trial(root / "trial1", record["proposal"], pool, observe, base)
    assert (
        repeat["change"]["same_file"]
        and not repeat["change"]["changed_parts"]
        and len(seen) == 3
    )
    import copy

    plan = copy.deepcopy(record["proposal"])
    row = plan["anchors"][1]
    row["start"] = (
        1 if row["start"] == 0 and row["frames"] < pool[row["source"]]["frames"] else 0
    )
    if row["start"] == record["proposal"]["anchors"][1]["start"]:
        row["frames"] -= 1
    changed = observe_trial(root / "trial2", plan, pool, observe, repeat)
    assert changed["change"]["changed_parts"] == [2] and len(seen) == 4
    before = retrieve(read(catalog)["scenes"], "AB -> BC")
    assert before["match_count"] == 0 and not before["matches"]
    k = next(iter(pool))
    assignment = dict(role="a", actor="x", frame=0, source=k, evidence="观察")
    conflict = error(
        lambda: validate_bindings([assignment, dict(assignment, actor="y")], pool)
    )
    assert [
        v["frames"]
        for v in local_segments(
            [dict(source=k, start=0, frames=2), dict(source=k, start=0)], 241, 254, pool
        )
    ] == [2, 11]
    with tempfile.TemporaryDirectory() as d:
        calls = []
        req = {
            "key": "one",
            "engine": "glm",
            "prompt": "test",
            "media": [],
            "tools": [],
            "max_tokens": 20,
        }

        def post(*args):
            calls.append(1)
            if req["key"] == "two":
                raise TimeoutError("offline after transmission")
            return {"choices": [{"message": {"content": "{}"}}]}

        def invoke():
            with (
                patch.object(sys, "stdin", StringIO(json.dumps(req))),
                contextlib.redirect_stdout(StringIO()),
            ):
                model_request.worker()

        with (
            patch.object(model_request, "__file__", str(Path(d) / "worker.py")),
            patch(
                "omni_story.agent.recorded_edit.Decisions",
                return_value=SimpleNamespace(model="mock", url="offline", key="unused"),
            ),
            patch("omni_story.library.question_first.http_post", side_effect=post),
        ):
            invoke()
            invoke()
            count_after_cached = len(calls)
            req["prompt"] = "changed"
            conflict_code = error(invoke)
            req["key"] = "two"
            raw = error(invoke)
            unknown = error(invoke)
    assert (
        count_after_cached == 1
        and len(calls) == 2
        and "idempotency_conflict" in conflict_code
        and "provider_unknown" in unknown
    )
    answer = {
        "historical_cut_errors": json.loads(at),
        "individual_locations": locations,
        "actual_renders": 3,
        "changed_parts": [repeat["change"], changed["change"]],
        "model_stubs_called_each_trial": [3, 0, 1],
        "zero_match": before,
        "cast_conflict": conflict,
        "local_clock_frames": [2, 11],
        "worker_known_sends": count_after_cached,
        "worker_total_sends": len(calls),
        "worker_conflict": conflict_code,
        "worker_unknown": unknown,
    }
    save(root / "checks.json", answer)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("root", "archive", "catalog"):
        p.add_argument(k, type=Path)
    a = p.parse_args()
    run(a.root, a.archive, a.catalog)
