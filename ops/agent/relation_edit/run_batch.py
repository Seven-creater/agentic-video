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
from run_case import production_code_sha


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
            save(
                batch / "dispatch" / "results.json",
                {"requested": len(films), "processed": len(results), "cases": results},
            )
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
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
