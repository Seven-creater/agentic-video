"""Run the matching no-feedback editing controls, with their own receipts and budget."""

import argparse
import os
from pathlib import Path

from omni_story.library.state import write_json

from .edit_loop import blind, compare, decide, load_parent, measure, read, render
from .edit_loop_eval import evaluate
from .session import Session, digest


def run_controls(parent, root):
    initial, sources, evidence, cast, voices, manifest = load_parent(parent)
    server = Path(manifest["server"])
    os.environ.setdefault(
        "DASHSCOPE_API_KEY",
        read(server.with_name("credentials.json"))["DASHSCOPE_API_KEY"],
    )
    run = read(root / "result.json")
    if initial["sha"] != run["baseline"]["sha"]:
        raise ValueError("对照组与实验组父片不符")
    audit = root / "controls"
    audit.mkdir(exist_ok=True)
    bank = audit / "voice-bank"
    bank.mkdir(exist_ok=True)
    # Both fixed-audio proposals start from the original film, independently.
    # The one-pass audio edit starts from the same retained picture as dialogue-1.
    report = {}
    for phase in ("picture", "dialogue"):
        baseline = initial if phase == "picture" else run["winners"]["picture"]
        reviews = {r["candidate"]["sha"]: r["review"] for r in run["rounds"]}
        reviews[initial["sha"]] = run["baseline_review"]
        best, best_review = baseline, reviews[baseline["sha"]]
        rows = []
        trials = (
            sum(r["stage"].startswith("picture-") for r in run["rounds"])
            if phase == "picture"
            else 1
        )
        for n in range(1, trials + 1):
            directory = audit / f"{phase}-{n}"
            directory.mkdir(exist_ok=True)
            path = directory / "control.json"
            signature = digest([baseline["sha"], best["sha"], phase, n])
            if path.is_file():
                row = read(path)
                if row["signature"] != signature:
                    raise ValueError("对照输入已改变")
            else:
                plan = decide(
                    directory,
                    server,
                    phase,
                    baseline,
                    {},
                    evidence,
                    cast,
                    {"independent_take": n},
                )
                candidate = render(
                    directory, bank, server, baseline, plan, sources, voices
                )
                review = blind(directory, candidate)
                decision = compare(
                    directory, server, phase, best, candidate, best_review, review
                )
                row = {
                    "signature": signature,
                    "candidate": candidate,
                    "review": review,
                    "plan": plan["plan"],
                    "decision": decision,
                    "metrics": measure(directory),
                }
                write_json(path, row)
            rows.append(row)
            if row["decision"]["adopt"] or phase == "dialogue":
                best, best_review = row["candidate"], row["review"]
        directory = audit / (phase + "-audit")
        directory.mkdir(exist_ok=True)
        comparison = evaluate(
            directory, best, run["winners"][phase], silent=phase == "picture"
        )
        report[phase] = {"rounds": rows, "best": best, "against_loop": comparison}
        write_json(audit / "result.json", report)
        print(phase, comparison["outcome"], flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--parent", type=Path, required=True)
    p.add_argument("--run", type=Path, required=True)
    args = p.parse_args()
    with Session(args.run) as session, session.lock("control-edits"):
        run_controls(args.parent.resolve(), session.root)


if __name__ == "__main__":
    main()
