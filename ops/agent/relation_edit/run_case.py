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


class FrozenArtifactError(ValueError):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status = status


def verify_frozen_media(record, folder, expected_audio, frames, parent=None):
    file = Path(record.get("file") or "")
    if not file.is_file():
        raise FrozenArtifactError("missing_artifact", f"冻结视频缺失: {file}")
    digest = sha(file)
    if record.get("sha256") != digest:
        raise FrozenArtifactError("invalid_artifact", "冻结视频指纹不符")
    version = record.get("version")
    timeline = folder / f"v{version}.json"
    cuts = record.get("cuts")
    if timeline.is_file():
        try:
            witness = read(timeline)
            if not isinstance(witness, dict):
                raise ValueError("时间线需要对象")
        except (OSError, ValueError) as err:
            raise FrozenArtifactError(
                "invalid_artifact", f"无法读取提交时间线: {err}"
            ) from err
        signature = witness.get("sha256") or witness.get("file_sha")
        if (signature and signature != digest) or (
            cuts is not None and cuts != witness.get("cuts")
        ):
            raise FrozenArtifactError("invalid_artifact", "提交的时间线与冻结记录不符")
        cuts = witness.get("cuts")
    if cuts is None and parent and parent.get("sha256") == digest:
        cuts = parent.get("cuts")
    if not cuts:
        raise FrozenArtifactError("missing_artifact", "缺少该版本的剪辑时间线")
    try:
        streams = inspect(file)
        from fractions import Fraction

        video = next(s for s in streams if s["codec_type"] == "video")
        actual = int(video["nb_frames"])
        for cut in cuts:
            if (
                not isinstance(cut["source"], str)
                or not cut["source"]
                or type(cut["start"]) is not int
                or cut["start"] < 0
                or type(cut["frames"]) is not int
                or cut["frames"] <= 0
            ):
                raise ValueError("冻结时间线含无效源段")
        if (
            Fraction(video["avg_frame_rate"]) != 30
            or actual != frames
            or sum(c["frames"] for c in cuts) != actual
            or audio_hash(file) != expected_audio
        ):
            raise ValueError("冻结帧数、时间线长度或原配音校验失败")
    except (
        ValueError,
        KeyError,
        TypeError,
        StopIteration,
        ZeroDivisionError,
        subprocess.SubprocessError,
    ) as err:
        raise FrozenArtifactError("invalid_artifact", str(err)) from err
    return cuts


def changed_story_scenes(story, before, after):
    from media_tools import expand

    old, new = expand(before), expand(after)
    if len(old) != len(new):
        raise ValueError("两版不在同一配音时钟")
    return [
        s["id"]
        for s in story.get("scenes", [])
        if s.get("kind", "main") == "main"
        and old[max(0, round(s["a"] * 30) - 1) : round(s["b"] * 30) + 1]
        != new[max(0, round(s["a"] * 30) - 1) : round(s["b"] * 30) + 1]
    ]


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
            "context_fold": os.environ.get("EDIT_CONTEXT_FOLD","0"),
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
            files = expected.get(name, [])
            if name == "judge":
                folder = f"{final['sha256'][:16]}-{sha(reference)[:12]}-cues-{sha(clock)[:12]}"
                files = [root / "independent-eval" / folder / "result.json"]
            if done.exists():
                receipts = read(done).get("outputs", {})
                if {Path(k).resolve() for k in receipts} == {f.resolve() for f in files} and all(
                    Path(p).is_file() and sha(Path(p)) == h for p, h in receipts.items()
                ):
                    return
                if name in ("edit", "speech") and all(f.is_file() for f in files):
                    failure = {
                        "status": "invalid_artifact",
                        "stage": name,
                        "resume_at": name,
                        "quality_status": "unverified",
                        "reason": "冻结清单和阶段回执不符",
                    }
                    save(root / "outcome.json", failure)
                    save(root / "metrics.json", summarize(root))
                    raise FrozenArtifactError(failure["status"], failure["reason"])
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
                if "bridge_preflight_failed before model dispatch" in tail:
                    category = "bridge_unavailable"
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
        expected_audio, frames = audio_hash(audio), read(clock)["total_frames"]

        def verify(record, folder, stage):
            try:
                return verify_frozen_media(
                    record, folder, expected_audio, frames, frozen
                )
            except FrozenArtifactError as error:
                failure = {
                    "status": error.status,
                    "quality_status": "unverified",
                    "stage": stage,
                    "reason": str(error),
                    "resume_at": stage,
                    "expected_sha256": record.get("sha256"),
                }
                save(root / "outcome.json", failure)
                save(root / "metrics.json", summarize(root))
                raise

        if (
            frozen.get("file")
            or frozen.get("cuts")
            or frozen.get("version", -1) >= 0
            or frozen.get("status") == "complete"
        ):
            verify(frozen, parent, "edit")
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
        original_pending = frozen.get("pending_scenes", [])
        pending_story = list(original_pending)
        if final is not frozen:
            cuts = verify(
                final,
                parent if final.get("from_stage") == "initial_edit" else mouth,
                "speech",
            )
            affected = changed_story_scenes(story, frozen["cuts"], cuts)
            certificate = final.get("story_review") or {}
            verified = (
                certificate.get("film_sha") == final["sha256"]
                and certificate.get("parent_sha") == frozen["sha256"]
                and certificate.get("clock_sha") == sha(clock)
            )
            pending_story = sorted(
                (set(original_pending) - set(affected))
                | {
                    s
                    for s in affected
                    if not verified
                    or (certificate.get("scenes", {}).get(s) or {}).get("supported")
                    is not True
                }
            )
        parent_verified = frozen.get("status") == "complete"
        # A later complete stop may clear precisely the earlier, demonstrable blockers.
        # An explicit incomplete stop, a budget stop, or an unverified cast stays visible.
        if (
            not parent_verified
            and frozen.get("model_requested_status") == "complete"
            and final.get("stop") == "model"
            and final.get("status") == "complete"
            and (original_pending or frozen.get("pending"))
            and (parent / "state.json").is_file()
        ):
            parent_state = read(parent / "state.json")
            cast_ok = (parent_state.get("ensemble") or {}).get(
                "feasible_from_visible_pairs"
            ) is not False
            cue_ranges = [row["out"] for row in read(clock).get("lines", [])]
            from collections import defaultdict

            role_frames = defaultdict(set)
            for item in final.get("verified_dialogue", []):
                role_frames[item["role"]].update(range(*item["out"]))
            ownership = parent_state.get("expected_speakers", {})
            covered = True
            for cue in frozen.get("pending", []):
                expected = ownership.get(str(cue), [])
                if not expected or not 1 <= cue <= len(cue_ranges):
                    covered = False
                    break
                for item in expected:
                    role, span = (
                        (item["role"], item["out"])
                        if isinstance(item, dict)
                        else (item, cue_ranges[cue - 1])
                    )
                    if not set(range(*span)).issubset(role_frames[role]):
                        covered = False
            parent_verified = cast_ok and covered and not pending_story
        quality = (
            "complete"
            if (
                parent_verified and final.get("status") == "complete"
                and not pending_story
                and not final.get("pending")
            )
            else "incomplete"
        )
        save(
            root / "outcome.json",
            {
                "quality_status": quality,
                "parent_pending_scenes": original_pending,
                "final_pending_scenes": pending_story,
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
                "first_cut": str(parent / "v0.mp4")
                if (parent / "v0.mp4").is_file()
                else None,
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
