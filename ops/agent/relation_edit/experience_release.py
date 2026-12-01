"""Freeze an experience arm or qualify a single candidate Skill on frozen paired runs."""

import argparse
from pathlib import Path

from case_metrics import summarize
from media_tools import read, save, sha
from omni_story.agent.experience import snapshot, publish
from omni_story.agent.session import digest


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


def compare_case(root, packet):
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
    candidates = {
        r["ref"]
        for r in read(packet)["snapshot"]["records"]
        if r.get("track") == "candidate"
    }
    if candidates and not candidates.intersection(log["executed_cited_refs"]):
        raise ValueError("candidate Skill 未被模型在实际动作中引用")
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
        mb, sb, tb, stop_b = compare_case(right, trial_packet)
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
    q = sub.add_parser("qualify")
    for arg in ("store", "baseline", "candidate", "report"):
        q.add_argument(arg, type=Path)
    q.add_argument("--pair", nargs=2, type=Path, action="append", required=True)
    args = parser.parse_args()
    if args.action == "freeze":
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
