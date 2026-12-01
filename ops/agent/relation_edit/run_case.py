"""Run one manifest case from reference to frozen delivery; resume within its own episode."""

import argparse
import os
import hashlib
from pathlib import Path
import re
import subprocess
import shutil
import sys

from case_metrics import summarize
from action_io import run_lock
from media_tools import audio_hash, inspect, read, save, sha
from preflight import check
from task_context import bind_episode, narrative, pinned

OPS = Path(__file__).resolve().parents[1]


def production_code_sha():
    paths = [
        f
        for d in ("selection_handoff", "montage_intent", "relation_edit")
        for f in (OPS / d).glob("*.py")
    ]
    from omni_story import agent

    core = Path(next(iter(agent.__path__)))
    paths.extend(
        core / name
        for name in (
            "session.py",
            "experience.py",
            "tool_contract.py",
            "recorded_edit.py",
        )
    )
    return hashlib.sha256(
        "".join(f.name + sha(f) for f in sorted(paths)).encode()
    ).hexdigest()


def freeze_speech_budget(folder, parent, audio, expected_frames):
    # A budget stop is deterministic. Only a previously committed timeline may be delivered.
    path = Path(parent["file"])
    if sha(path) != parent["sha256"] or audio_hash(path) != audio_hash(audio):
        raise ValueError("budget fallback parent changed")
    selected = {**parent, "from_stage": "initial_edit"}
    checkpoint = folder / "dialogue-state.json"
    if checkpoint.is_file():
        state = read(checkpoint)
        path = folder / f"v{state['version']}.mp4"
        if state.get("contract", {}).get("parent") != parent["sha256"]:
            raise ValueError("budget checkpoint belongs to another parent")
        if path.exists():
            frames = int(
                next(s for s in inspect(path) if s["codec_type"] == "video")[
                    "nb_frames"
                ]
            )
            if (
                frames != expected_frames
                or sum(c["frames"] for c in state["cuts"]) != frames
                or audio_hash(path) != audio_hash(audio)
            ):
                raise ValueError(
                    "budget checkpoint failed timeline or audio verification"
                )
            selected = {
                "version": state["version"],
                "file": str(path),
                "sha256": sha(path),
                "cuts": state["cuts"],
                "from_stage": "speech_checkpoint",
            }
    selected.update(
        status="incomplete", stop="budget", reason="制作额度不足，保留最近已提交版本"
    )
    save(folder / "dialogue-frozen.json", selected)


def run(manifest, film, batch, evaluate=False):
    if not re.fullmatch(r"[\w-]+", film, re.ASCII):
        raise ValueError("film must be an ASCII case identifier")
    row = read(manifest)[film]
    root = batch.resolve() / film
    with run_lock(root):
        save(root / "preflight.json", check(manifest, film, row))
        reference = Path(row["reference"])
        asr = Path(row["asr"])
        audio = Path(row["audio"])
        if sha(reference) != row["reference_sha256"] or read(asr)[
            "source_sha256"
        ] != sha(reference):
            raise ValueError("reference fingerprint mismatch")
        clock = Path(row.get("clock", manifest.parent / (film + "-clock.json")))
        os.environ.update(TASK_REFERENCE_SHA=sha(reference))
        experience = os.environ.get("EDIT_EXPERIENCE")
        pinned()
        policy = {
            "glm": "glm-5.3-flash",
            "judge": "qwen3.8-omni-flash",
            "group": "B",
            "budgets": {
                k: os.environ.get(k, default)
                for k, default in (
                    ("EDIT_STEP_LIMIT", "24"),
                    ("HANDOFF_CALLS", "64"),
                    ("HANDOFF_TOKENS", "700000"),
                    ("EDIT_CALL_LIMIT", "24"),
                    ("EDIT_TOKEN_LIMIT", "125000"),
                    ("SPEECH_REQUEST_LIMIT", "56"),
                    ("SPEECH_TOKEN_LIMIT", "350000"),
                )
            },
            "case_budget": {
                "calls": int(
                    os.environ.get(
                        "MONTAGE_CASE_CALLS", os.environ.get("MONTAGE_BATCH_CALLS", 220)
                    )
                ),
                "tokens": int(
                    os.environ.get(
                        "MONTAGE_CASE_TOKENS",
                        os.environ.get("MONTAGE_BATCH_TOKENS", 2100000),
                    )
                ),
                "dialogue_reserve_fraction": 0.25,
            },
            "code_sha": production_code_sha(),
        }
        bind_episode(
            root,
            Path(os.environ["VIDEO_CATALOG"]),
            reference,
            {"clock": sha(clock), "asr": sha(asr), "audio": audio_hash(audio)},
            Path(experience) if experience else None,
            policy,
        )
        if experience:
            local_packet = root / "pinned-experience.json"
            if local_packet.exists() and sha(local_packet) != sha(Path(experience)):
                raise ValueError("已冻结的经验包发生变化")
            if not local_packet.exists():
                temp = local_packet.with_suffix(".tmp")
                shutil.copyfile(experience, temp)
                temp.replace(local_packet)
            os.environ["EDIT_EXPERIENCE"] = str(local_packet)
        refroot, select, edit = root / "reference", root / "selection", root / "edit"
        env = dict(
            os.environ,
            REFERENCE_RECORDS=str(refroot),
            SELECTION_RUN_DIR=str(select),
            EDIT_RUN_DIR=str(edit),
            EDIT_RUN_KEY="case-" + film,
            HANDOFF_GROUPS="B",
            EDIT_AUDIO=str(audio),
            REFERENCE_ASR=str(asr),
            REFERENCE_RECORD=str(refroot / film / "scoped-local.json"),
            EDIT_INPUT_DIR=str(refroot / film),
            DIALOGUE_CLOCK=str(clock),
        )
        expected = {
            "reference": [refroot / film / "scoped-local.json"],
            "nominate": [
                select / film / "B/windows.json",
                select / film / "reference-projection.json",
            ],
            "select": [select / film / "B/native-windows.json"],
            "handoff": [
                edit / "initial-pool.json",
                edit / "initial-notes.json",
                edit / "common.json",
            ],
            "edit": [edit / "B/frozen.json"],
            "speech": [root / "speech/dialogue-frozen.json"],
        }

        case_calls = policy["case_budget"]["calls"]
        case_tokens = policy["case_budget"]["tokens"]

        def step(name, script, *args, overrides=None):
            done = root / (name + "-done.json")
            if done.exists():
                receipts = read(done).get("outputs", {})
                if receipts and all(
                    Path(p).is_file() and sha(Path(p)) == h for p, h in receipts.items()
                ):
                    return
            # Once the reference is known, pure visual/narration cases use their entire share.
            dialogue = (
                name == "reference"
                or narrative(read(refroot / film / "scoped-local.json")["record"])[
                    "has_dialogue"
                ]
            )
            protect = dialogue and name not in ("speech", "judge")
            hold_calls = case_calls // 4 if protect else 0
            hold_tokens = case_tokens // 4 if protect else 0
            stage_env = dict(
                MONTAGE_CASE_DB=str(root / "budget.sqlite"),
                MONTAGE_CASE_CALLS=str(case_calls - hold_calls),
                MONTAGE_CASE_TOKENS=str(case_tokens - hold_tokens),
            )
            save(
                root / (name + "-allocation.json"),
                {
                    "case_calls": case_calls,
                    "case_tokens": case_tokens,
                    "held_for_dialogue_calls": hold_calls,
                    "held_for_dialogue_tokens": hold_tokens,
                },
            )
            logfile = root / (name + ".log")
            with logfile.open("a") as log:
                log_start = log.tell()
                proc = subprocess.run(
                    [sys.executable, OPS / script, *map(str, args)],
                    env={**env, **stage_env, **(overrides or {})},
                    stdout=log,
                    stderr=log,
                )
            if proc.returncode:
                log_end = logfile.stat().st_size
                with logfile.open("rb") as stream:
                    stream.seek(max(log_start, log_end - 3000))
                    tail = stream.read().decode(errors="replace")
                category = "budget" if "BudgetExceeded" in tail else "stage_failed"
                if "provider_unknown" in tail:
                    category = "provider_unknown"
                if "upload_failed before model dispatch" in tail:
                    category = "media_upload_failed"
                failure = {
                    "status": category,
                    "stage": name,
                    "exit_code": proc.returncode,
                    "resume_at": name,
                    "log": str(logfile),
                    "log_byte_range": [log_start, log_end],
                }
                prior = len(list((root / "failures").glob(name + "-*.json")))
                save(root / "failures" / f"{name}-{prior + 1}.json", failure)
                if (
                    name == "speech"
                    and category == "budget"
                    and (edit / "B/frozen.json").exists()
                ):
                    save(root / "speech-budget.json", failure)
                    freeze_speech_budget(
                        root / "speech",
                        read(edit / "B/frozen.json"),
                        audio,
                        read(clock)["total_frames"],
                    )
                else:
                    if name == "judge":
                        save(root / "evaluation-failure.json", failure)
                    else:
                        old = edit / "B/frozen.json"
                        if old.exists():
                            failure["last_frozen"] = read(old)
                        save(root / "outcome.json", failure)
                    save(root / "metrics.json", summarize(root))
                    raise RuntimeError(f"{name}: {category}, see {logfile}")
            files = expected.get(name, [])
            if name == "judge":
                folder = (
                    final["sha256"][:16]
                    + "-"
                    + sha(reference)[:12]
                    + "-cues-"
                    + sha(clock)[:12]
                )
                files = [root / "independent-eval" / folder / "result.json"]
            if not files or not all(f.is_file() for f in files):
                raise ValueError("stage lacks result: " + name)
            save(done, {"finished": True, "outputs": {str(f): sha(f) for f in files}})

        step(
            "reference",
            "selection_handoff/read_reference.py",
            refroot,
            film,
            reference,
            asr,
        )
        step("nominate", "selection_handoff/run.py", film)
        step("select", "selection_handoff/native.py", film, "B")
        slate = read(select / film / "B/native-windows.json")
        if not slate.get("confirmed"):
            save(
                root / "outcome.json",
                {
                    "status": "incomplete_selection",
                    "gap": slate.get("gap"),
                    "quality_status": "incomplete",
                    "stage_stops": {
                        "selection": slate.get("stop", slate.get("status"))
                    },
                    "autonomous_finish": slate.get("stop") == "model",
                },
            )
            save(root / "metrics.json", summarize(root))
            return
        step("handoff", "relation_edit/from_handoff.py", select, film, "B")
        step("edit", "relation_edit/edit.py", "B")
        parent = edit / "B"
        frozen = read(parent / "frozen.json")
        final = frozen
        story = narrative(read(refroot / film / "scoped-local.json")["record"])
        mouth = root / "speech"
        if frozen.get("file") and story["has_dialogue"]:
            step(
                "speech",
                "relation_edit/edit.py",
                "B",
                "--dialogue-pass",
                parent,
                "--reference-video",
                reference,
                overrides={"EDIT_RUN_DIR": str(mouth), "EDIT_OPEN_LIBRARY": "1"},
            )
            final = read(mouth / "dialogue-frozen.json")
        # A successful dialogue patch does not certify the unchanged narrative of its parent.
        pending_story = frozen.get("pending_scenes", [])
        quality = (
            "complete"
            if (
                frozen.get("status") == final.get("status") == "complete"
                and not pending_story
                and not final.get("pending")
            )
            else "incomplete"
        )
        save(
            root / "outcome.json",
            {
                "quality_status": quality,
                "parent_pending_scenes": pending_story,
                "initial_edit": frozen,
                "stage_stops": {
                    "edit": frozen.get("status"),
                    "speech": final.get("stop", final.get("status"))
                    if final is not frozen
                    else "not_applicable",
                },
                "autonomous_finish": frozen.get("status") in ("complete", "incomplete")
                and (
                    final is frozen or final.get("stop") in ("model", "not_applicable")
                ),
                "final": final,
                "narrative": story,
                "status": final.get("stop", final.get("status")),
                "model_status": final.get("status"),
                "model_requested_status": {
                    "edit": frozen.get("model_requested_status"),
                    "speech": final.get("model_requested_status")
                    if final is not frozen
                    else None,
                },
                "first_cut": str(parent / "v0.mp4"),
            },
        )
        if evaluate and final.get("file"):
            step(
                "judge",
                "relation_edit/evaluate_case.py",
                root,
                reference,
                "--clock",
                clock,
            )
        save(root / "metrics.json", summarize(root))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("manifest", type=Path)
    p.add_argument("film")
    p.add_argument("batch", type=Path)
    p.add_argument("--evaluate", action="store_true")
    p.add_argument("--experience", type=Path)
    p.add_argument(
        "--max-calls", type=int, default=int(os.environ.get("MONTAGE_BATCH_CALLS", 220))
    )
    p.add_argument(
        "--max-tokens",
        type=int,
        default=int(os.environ.get("MONTAGE_BATCH_TOKENS", 2100000)),
    )
    p.add_argument("--judge-calls", type=int, default=120)
    p.add_argument("--judge-tokens", type=int, default=500000)
    a = p.parse_args()
    if min(a.max_calls, a.max_tokens, a.judge_calls, a.judge_tokens) <= 0:
        p.error("budgets must be positive")
    with run_lock(a.batch / "protocol"):
        limits = {
            "production": [a.max_calls, a.max_tokens],
            "evaluation": [a.judge_calls, a.judge_tokens],
        }
        path = a.batch / "protocol" / "limits.json"
        if path.exists() and read(path) != limits:
            raise ValueError("批次预算已冻结")
        save(path, limits)
    os.environ.update(
        MONTAGE_BATCH_DB=str(a.batch.resolve() / "budget.sqlite"),
        MONTAGE_BATCH_CALLS=str(a.max_calls),
        MONTAGE_BATCH_TOKENS=str(a.max_tokens),
        MONTAGE_JUDGE_BATCH_DB=str(a.batch.resolve() / "judge-budget.sqlite"),
        MONTAGE_JUDGE_BATCH_CALLS=str(a.judge_calls),
        MONTAGE_JUDGE_BATCH_TOKENS=str(a.judge_tokens),
    )
    if a.experience:
        os.environ["EDIT_EXPERIENCE"] = str(a.experience.resolve())
    run(a.manifest, a.film, a.batch, a.evaluate)
