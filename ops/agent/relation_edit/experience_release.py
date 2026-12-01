"""Freeze an experience arm or qualify a single candidate Skill on frozen paired runs."""

import argparse
from pathlib import Path

from case_metrics import summarize
from media_tools import read, save, sha
from omni_story.agent.experience import snapshot, publish
from omni_story.agent.session import digest


def record_feedback(root, film_sha, text, span=None):
    from action_io import run_lock

    with run_lock(root):
        final = read(root / "outcome.json").get("final", {})
        file = Path(final.get("file") or "")
        if (
            not file.is_file()
            or final.get("sha256") != film_sha
            or sha(file) != film_sha
        ):
            raise ValueError("用户反馈与冻结视频不符")
        if not text.strip():
            raise ValueError("需要保留用户反馈原话")
        review = {"film_sha": film_sha, "scope": "whole_film", "text": text}
        if span is not None:
            frames = read(root / "preflight.json")["frames"]
            if (
                len(span) != 2
                or any(type(v) is not int for v in span)
                or not 0 <= span[0] < span[1] <= frames
            ):
                raise ValueError("反馈帧区间无效")
            review.update(scope="frames", out=list(span))
        active = root / "human-review.json"
        if active.is_file():
            prior = read(active)
            save(root / "human-feedback" / (digest(prior) + ".json"), prior)
        save(root / "human-feedback" / (digest(review) + ".json"), review)
        save(active, review)
        return review


def record_failure(root, destination):
    """Retain reproducible run failures independently of viewer feedback and Skill promotion."""
    outcome = read(root / "outcome.json")
    if outcome.get("final", {}).get("file"):
        raise ValueError("工程失败入口只收未交付运行，有成片反馈请绑定成片 SHA")
    episode = read(root / "episode.json")
    sources = {}
    for pattern in (
        "outcome.json",
        "failures/*.json",
        "**/ledger/*/rejected.json",
        "**/ledger/*/not-sent*.json",
        "selection/*/B/ensemble-events.json",
        "edit/B/state.json",
    ):
        for path in root.glob(pattern):
            sources[str(path.relative_to(root))] = sha(path)
    row = {
        "run": root.name,
        "reference_sha": episode["reference"],
        "outcome": outcome.get("status"),
        "stage": outcome.get("stage"),
        "policy": episode.get("policy"),
        "evidence": sources,
        "scope": "engineering_replay",
        "review": "unrated",
        "promotion": "none",
    }
    key = digest(row)
    path = destination / (key + ".json")
    save(path, row)
    return path


def freeze(store, library, catalog, donors, memory, track, out, candidate_id=None):
    if not donors:
        raise ValueError("provide donor reference files for provenance")
    value = {
        "catalog_sha256": sha(catalog),
        "library_sha256": sha(library),
        "training_references": sorted({sha(f) for f in donors}),
        "snapshot": snapshot(store, sha(library), memory, track),
    }
    if candidate_id:
        if track != "candidate":
            raise ValueError("candidate ID requires candidate track")
        candidate = next(
            (
                r
                for r in value["snapshot"]["records"]
                if r["id"] == candidate_id and r.get("track") == "candidate"
            ),
            None,
        )
        if candidate is None:
            raise ValueError("candidate revision unavailable")
        rows = [
            r
            for r in snapshot(store, sha(library), memory, "stable")["records"]
            if r["id"] != candidate_id
        ]
        rows.append(candidate)
        value["snapshot"].update(records=rows, sha256=digest(rows))
    if out.exists() and read(out) != value:
        raise ValueError("snapshot exists with different inputs")
    save(out, value)
    return value


def compare_case(root, packet, required_ref=None):
    manifest = read(root / "episode.json")
    if manifest["experience"] != sha(packet):
        raise ValueError("episode did not use declared snapshot")
    log = summarize(root)
    final = log["outcome"]["final"]
    if not final.get("file") or sha(Path(final["file"])) != final["sha256"]:
        raise ValueError("missing frozen media")
    report = read(
        root
        / "independent-eval"
        / (
            final["sha256"][:16]
            + "-"
            + manifest["reference"][:12]
            + "-cues-"
            + manifest["timing"]["clock"][:12]
        )
        / "result.json"
    )
    if (
        report["reference_sha"] != manifest["reference"]
        or report["film_sha"] != final["sha256"]
        or report["verdict"]["status"] != "rated"
        or log["production"].get("unsettled")
        or log["production"].get("unknown_usage")
        or log["outcome"].get("autonomous_finish") is not True
        or log["explicit_rechecks"]
    ):
        raise ValueError("trial unresolved or manually reopened")
    if required_ref and required_ref not in log["effective_cited_refs"]:
        raise ValueError("候选 Skill 未绑定到成功动作或仅被无改动的提交引用")
    score = {i["dimension"]: i["status"] for i in report["verdict"]["items"]}
    status = (
        log["outcome"].get("model_status")
        if log["outcome"]["status"] in ("model", "not_applicable")
        else log["outcome"]["status"]
    )
    status = log["outcome"].get("quality_status", status)
    if "policy" not in manifest:
        raise ValueError("historical run lacks frozen production policy")
    if log["explicit_rechecks"] or status not in ("complete", "incomplete"):
        raise ValueError("not an autonomous evaluated finish")
    return manifest, score, log["production"]["tokens"], status


def qualify(a, b, base_packet, trial_packet, pairs):
    if not pairs or a["snapshot"]["memory"] != b["snapshot"]["memory"]:
        raise ValueError("match memory settings and provide paired runs")
    if (
        a["library_sha256"] != b["library_sha256"]
        or a["catalog_sha256"] != b["catalog_sha256"]
    ):
        raise ValueError("library changed")
    old = {r["id"]: r for r in a["snapshot"]["records"]}
    new = {r["id"]: r for r in b["snapshot"]["records"]}
    changed = [k for k in old.keys() | new.keys() if old.get(k) != new.get(k)]
    if (
        len(changed) != 1
        or (row := new.get(changed[0], {})).get("kind") != "skill"
        or row.get("track") != "candidate"
    ):
        raise ValueError("change exactly one candidate Skill")
    seen = set()
    outcomes = []
    for left, right in pairs:
        ma, sa, ta, stop_a = compare_case(left, base_packet)
        mb, sb, tb, stop_b = compare_case(right, trial_packet, required_ref=row["ref"])
        if {k: v for k, v in ma.items() if k != "experience"} != {
            k: v for k, v in mb.items() if k != "experience"
        }:
            raise ValueError("paired runs differ in inputs or policy")
        ref = ma["reference"]
        if ref in seen or ref in set(
            a["training_references"] + b["training_references"]
        ):
            raise ValueError("duplicate holdout or training leakage")
        seen.add(ref)
        good = lambda x: x == "complete"
        comparable = sa.keys() == sb.keys() and all(
            (sa[k] == "na") == (sb[k] == "na") for k in sa
        )
        regression = not comparable or any(
            sa[k] == "pass" and sb.get(k) != "pass" for k in sa
        )
        outcomes.append(
            {
                "reference": ref,
                "baseline": sa,
                "candidate": sb,
                "tokens": [ta, tb],
                "stops": [stop_a, stop_b],
                "regressed": regression or (good(stop_a) and not good(stop_b)),
            }
        )
    quality_floor = all(
        o["stops"][1] == "complete"
        and o["candidate"].get("story") == "pass"
        and all(v in ("pass", "na") for v in o["candidate"].values())
        for o in outcomes
    )
    cheaper = all(ta > 0 and tb <= ta * 0.95 for ta, tb in (o["tokens"] for o in outcomes))
    better = any(
        any(
            o["candidate"][k] == "pass" and o["baseline"][k] == "fail"
            for k in o["baseline"]
        )
        for o in outcomes
    )
    passed = (
        len(seen) >= 2
        and all(not o["regressed"] for o in outcomes)
        and quality_floor and (cheaper or better)
    )
    return row, {
        "qualified": passed,
        "pairs": outcomes,
        "candidate": row["ref"],
        "baseline_packet": sha(base_packet),
        "candidate_packet": sha(trial_packet),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    f = sub.add_parser("freeze")
    for arg in ("store", "library", "catalog", "out"):
        f.add_argument(arg, type=Path)
    f.add_argument("--donor", type=Path, action="append", required=True)
    f.add_argument("--memory", action="store_true")
    f.add_argument("--candidate-id")
    f.add_argument(
        "--track", choices=["baseline", "stable", "candidate"], default="stable"
    )
    feedback = sub.add_parser("feedback")
    failure = sub.add_parser("failure-case")
    failure.add_argument("root", type=Path)
    failure.add_argument("destination",type=Path)
    feedback.add_argument("root", type=Path)
    feedback.add_argument("--film-sha", required=True)
    feedback.add_argument("--text", required=True)
    feedback.add_argument("--frames", type=int, nargs=2)
    q = sub.add_parser("qualify")
    for arg in ("store", "baseline", "candidate", "report"):
        q.add_argument(arg, type=Path)
    q.add_argument("--pair", nargs=2, type=Path, action="append", required=True)
    args = parser.parse_args()
    if args.action == "failure-case":
        print(record_failure(args.root, args.destination))
    elif args.action == "feedback":
        record_feedback(args.root, args.film_sha, args.text, args.frames)
    elif args.action == "freeze":
        freeze(
            args.store,
            args.library,
            args.catalog,
            args.donor,
            args.memory,
            args.track,
            args.out,
            args.candidate_id,
        )
    else:
        a, b = read(args.baseline), read(args.candidate)
        row, result = qualify(a, b, args.baseline, args.candidate, args.pair)
        save(args.report, result)
        if result["qualified"]:
            current = snapshot(args.store, b["library_sha256"], True, "candidate")
            if not any(r == row for r in current["records"]):
                raise ValueError("candidate revision changed")
            stable = {
                k: v
                for k, v in row.items()
                if k not in ("ref", "revision", "evidence_sha256")
            }
            publish(
                args.store,
                b["library_sha256"],
                [dict(stable, track="stable")],
                sha(args.report),
                expected_revision=(row["id"], row["revision"]),
            )
