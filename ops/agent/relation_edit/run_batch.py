"""Run a frozen manifest on one GLM with film-isolated checkpoints and a shared batch budget."""

import argparse
from pathlib import Path
import os
import subprocess
import sys

from action_io import run_lock
from case_metrics import summarize
from media_tools import read, save, sha
from preflight import check
from run_case import FrozenArtifactError, production_code_sha, verify_frozen_media


def save_dispatch(path, snapshot):
    save(path, snapshot)
    alerts = []
    for row in snapshot["cases"]:
        signals = {}
        if row.get("exit_code") and row.get("recovery_status") != "evaluated":
            signals["exit_code"] = row["exit_code"]
        if row.get("status") in (
            "provider_unknown",
            "stage_failed",
            "invalid_artifact",
            "missing_artifact",
        ):
            signals["status"] = row["status"]
        for stage in ("production", "evaluation"):
            metrics = row.get(stage, {})
            for key in ("unsettled", "unknown_usage"):
                if metrics.get(key):
                    signals[f"{stage}.{key}"] = metrics[key]
        if signals:
            alerts.append({"case": row["id"], "signals": signals})
    save(
        path.with_name("alerts.json"),
        {"processed": len(snapshot["cases"]), "open": alerts},
    )


def reconcile(batch):
    """Refresh dispatch accounting from bound on-disk evidence, without provider access."""
    with run_lock(batch / "dispatch"):
        path = batch / "dispatch/results.json"
        snapshot = read(path)
        for row in snapshot["cases"]:
            root = batch / row["id"]
            with run_lock(root):
                metrics = summarize(root)
                outcome = metrics["outcome"]
                backup = root / "unavailable-outcome.json"
                recovering = (
                    outcome.get("status") in ("invalid_artifact", "missing_artifact")
                    and backup.is_file()
                )
                if recovering:
                    outcome = read(backup)
                final = outcome.get("final", {})
                if not final.get("file"):
                    if outcome.get("status") in (
                        "invalid_artifact",
                        "missing_artifact",
                    ):
                        row.update(
                            status=outcome["status"],
                            quality_status="unverified",
                            autonomous_finish=False,
                            recovery_status="artifact_unavailable",
                            evaluation_status="unverified",
                        )
                    continue
                episode = read(root / "episode.json")
                pre = read(root / "preflight.json")
                ref, clock = episode["reference"], episode["timing"]["clock"]
                stage = (
                    "edit/B"
                    if final == outcome.get("initial_edit")
                    or final.get("from_stage") == "initial_edit"
                    else "speech"
                )
                if (
                    ref != pre["reference_sha256"]
                    or clock != pre["clock_sha256"]
                    or episode["timing"]["audio"] != pre["audio_hash"]
                ):
                    raise ValueError("冻结源输入指纹不一致")
                try:
                    verify_frozen_media(
                        final,
                        root / stage,
                        pre["audio_hash"],
                        pre["frames"],
                        outcome.get("initial_edit"),
                    )
                except FrozenArtifactError as error:
                    row.update(
                        status=error.status,
                        quality_status="unverified",
                        autonomous_finish=False,
                        recovery_status="artifact_unavailable",
                        evaluation_status="unverified",
                        reason=str(error),
                    )
                    row.pop("evaluation_result_sha256", None)
                    save(backup, outcome)
                    save(
                        root / "outcome.json",
                        {
                            "status": error.status,
                            "quality_status": "unverified",
                            "expected_sha256": final.get("sha256"),
                            "reason": str(error),
                            "resume_at": "edit" if stage == "edit/B" else "speech",
                        },
                    )
                    save(root / "metrics.json", summarize(root))
                    continue
                if recovering:
                    save(root / "outcome.json", outcome)
                    backup.unlink()
                    metrics = summarize(root)
                    row.update(
                        status=outcome["status"],
                        quality_status=outcome.get("quality_status", "unverified"),
                        recovery_status="media_verified",
                        autonomous_finish=outcome.get("autonomous_finish"),
                    )
                    row.pop("reason", None)
                    save(root / "metrics.json", metrics)
                folder = f"{final['sha256'][:16]}-{ref[:12]}-cues-{clock[:12]}"
                report = root / "independent-eval" / folder / "result.json"
                if not report.exists():
                    continue
                result = read(report)
                if (
                    result["film_sha"] != final["sha256"]
                    or result["reference_sha"] != ref
                ):
                    raise ValueError("评测与冻结作品不符")
                verdict = result["verdict"]["status"]
                previous = {
                    key: row.get(key)
                    for key in (
                        "exit_code",
                        "evaluation",
                        "evaluation_status",
                        "evaluation_result_sha256",
                        "recovery_status",
                    )
                }
                row.update(
                    production=metrics["production"],
                    evaluation=metrics["evaluation"],
                    status=outcome.get("status"),
                    quality_status=outcome.get("quality_status", "unverified"),
                    autonomous_finish=outcome.get("autonomous_finish"),
                    evaluation_status=verdict,
                    evaluation_result_sha256=sha(report),
                )
                if outcome.get("human_review"):
                    row["human_review"] = outcome["human_review"]
                row["recovery_status"] = (
                    "evaluated"
                    if verdict in ("rated", "needs_review")
                    and not metrics["evaluation"].get("unsettled")
                    else "unresolved"
                )
                if previous != {key: row.get(key) for key in previous}:
                    row.setdefault("prior_accounting", []).append(previous)
                save(root / "metrics.json", metrics)
        save_dispatch(path, snapshot)
        return snapshot


def run(manifest, batch, films, limits, evaluate, experience):
    rows = read(manifest)
    films = films or list(rows)
    if not films or len(films) != len(set(films)) or set(films) - rows.keys():
        raise ValueError("批次片号为空、重复或不存在")
    if len(limits) != 4 or min(limits) <= 0:
        raise ValueError("制作和评测预算必须为正整数")
    plan = {
        "manifest_sha256": sha(manifest),
        "order": films,
        "limits": limits,
        "evaluate": evaluate,
        "experience_sha256": sha(experience) if experience else None,
        "code_sha": production_code_sha(),
        "stage_limits": {
            k: os.environ.get(k)
            for k in (
                "EDIT_CONTEXT_FOLD",
                "EDIT_STEP_LIMIT",
                "EDIT_CALL_LIMIT",
                "EDIT_TOKEN_LIMIT",
                "HANDOFF_CALLS",
                "HANDOFF_TOKENS",
                "SPEECH_REQUEST_LIMIT",
                "SPEECH_TOKEN_LIMIT",
            )
        },
        "catalog_sha256": sha(Path(os.environ["VIDEO_CATALOG"])),
        "inputs": [check(manifest, f, rows[f]) for f in films],
    }
    with run_lock(batch / "dispatch"):
        frozen = batch / "dispatch" / "plan.json"
        if frozen.exists() and read(frozen) != plan:
            raise ValueError("批次清单、音轨、代码、配额或经验包发生变化")
        save(frozen, plan)
        args = [sys.executable, str(Path(__file__).with_name("run_case.py"))]
        options = []
        for flag, value in zip(
            ("--max-calls", "--max-tokens", "--judge-calls", "--judge-tokens"), limits
        ):
            options.extend([flag, str(value)])
        if evaluate:
            options.append("--evaluate")
        if experience:
            options.extend(["--experience", str(experience.resolve())])
        environment = dict(os.environ)
        environment.pop("EDIT_EXPERIENCE", None)
        results = []
        for index, film in enumerate(films):
            # Equal per-case ceilings preserve both aggregate limits, including remainders.
            for name, limit in zip(
                ("MONTAGE_CASE_CALLS", "MONTAGE_CASE_TOKENS"), limits[:2]
            ):
                share, remainder = divmod(limit, len(films))
                environment[name] = str(share + int(index < remainder))
            folder = batch / film
            folder.mkdir(exist_ok=True)
            with (folder / "dispatch.log").open("a") as log:
                child = subprocess.run(
                    [
                        *args,
                        str(manifest.resolve()),
                        film,
                        str(batch.resolve()),
                        *options,
                    ],
                    env=environment,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            record = summarize(folder)
            result = {
                "id": film,
                "exit_code": child.returncode,
                "production": record["production"],
                "evaluation": record["evaluation"],
                "cohort": rows[film].get("cohort", "unclassified"),
                "status": record["outcome"].get("status", "unfinished"),
                "quality_status": record["outcome"].get("quality_status", "unverified"),
                "autonomous_finish": record["outcome"].get("autonomous_finish"),
            }
            if child.returncode:
                result["failure_log"] = str(folder / "dispatch.log")
            results.append(result)
            save_dispatch(
                batch / "dispatch" / "results.json",
                {"requested": len(films), "processed": len(results), "cases": results},
            )
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    if len(sys.argv) == 3 and sys.argv[1] == "--reconcile":
        reconcile(Path(sys.argv[2]))
        raise SystemExit(0)
    parser.epilog = "离线更新已恢复的评测账本：run_batch.py --reconcile BATCH"
    parser.add_argument("manifest", type=Path)
    parser.add_argument("batch", type=Path)
    parser.add_argument("--film", action="append")
    parser.add_argument(
        "--limits",
        nargs=4,
        required=True,
        type=int,
        metavar=("制作请求", "制作TOKEN", "评审请求", "评审TOKEN"),
    )
    parser.add_argument("--evaluate", action="store_true")
    parser.add_argument("--experience", type=Path)
    a = parser.parse_args()
    statuses = run(a.manifest, a.batch, a.film, a.limits, a.evaluate, a.experience)
    raise SystemExit(1 if any(row["exit_code"] for row in statuses) else 0)
