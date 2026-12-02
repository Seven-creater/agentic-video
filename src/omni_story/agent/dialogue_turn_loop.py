"""Autonomous, scoped repair loop for an existing 30 fps film and its original 48 kHz recording."""

import os
from pathlib import Path

from omni_story.agent.edit_loop import event
from omni_story.agent.recorded_edit import read
from omni_story.agent.session import Session, digest
from omni_story.library.media import sha256_file
from omni_story.library.state import write_json
from .source_frames import trace
from .source_frames import stream_hash
from .turn_editor import decide
from .turn_media import project, recording_clock, render_scoped, sources_for
from .turn_watch import review


def issues_from(report, state, cues, actors):
    mapping = {v["id"]: v for v in read(state["frame_map"])}
    issues = []
    for i, c in enumerate(cues):
        failures = [
            r
            for r in report["clauses"]
            if r["line"] == c["id"] and r["status"] != "pass"
        ]
        if not failures:
            continue
        a, b = c["speech"]
        hi = (b + 1599) // 1600
        if i + 1 < len(cues):
            hi = min(hi, cues[i + 1]["speech"][0] // 1600)
        if a // 1600 >= hi:
            continue
        active = mapping[c["id"]]["recording"]
        context = [[x["role"], x["text"]] for x in cues[max(0, i - 1) : i + 2]]
        issues.append(
            dict(
                line=c["id"],
                actor=actors[c["role"]],
                text=c["text"],
                neighbors=context,
                out=[a // 1600, hi],
                source=[
                    dict(
                        out=s["output"],
                        shot=s["shot"],
                        offset=s["shot_in"],
                        pts=[s["source_pts"][0], s["source_pts"][-1]],
                        time_base=s["source_time_base"],
                        crop=s["geometry"],
                    )
                    for s in active
                ],
                failures=[
                    dict(
                        clause=r["clause"],
                        status=r["status"],
                        heard=[o["heard_votes"] for o in r["observations"]],
                    )
                    for r in failures
                ],
            )
        )
    return issues


def quality(review):
    values = review["clauses"]
    return (
        sum(r["status"] == "pass" for r in values),
        -sum(r["status"] == "wrong" for r in values),
    )


def improved(parent, candidate, patches):
    edited = {p["line"] for p in patches}

    def scoped(review):
        return quality(
            {"clauses": [r for r in review["clauses"] if r["line"] in edited]}
        )

    return scoped(candidate) > scoped(parent) and quality(candidate) >= quality(parent)


def initialize(folder, cfg, case, cache):
    cues = case["cues"]
    parent = Path(cfg["parent"])
    film = parent / "film.mp4"
    sha = sha256_file(film)
    cuts = read(parent / "edit.json")["cuts"]
    clock = event(
        folder,
        "align_recordings",
        dict(film=sha, stems=cfg["stems"], schedule=[c["speech"] for c in cues]),
        lambda: recording_clock(film, cues, cfg["stems"]),
    )
    assets = sources_for(cuts, cfg["pool"], cache)
    mapping = event(
        folder,
        "map_source_frames",
        dict(film=sha, cuts=cuts),
        lambda: project(cues, cuts, cfg["pool"], assets, case["frames"], clock),
    )
    if [r["recording"] for r in mapping] != [
        r["recording"] for r in read(parent / "frames.json")
    ]:
        raise ValueError("Parent has different executed source frames")
    write_json(folder / "frames.json", mapping)
    state = dict(
        film=str(film),
        sha=sha,
        audio_hash=stream_hash(film, "a"),
        cuts=cuts,
        frame_map=str(folder / "frames.json"),
        trace=trace(
            cuts, cfg["pool"], {k: a[1] for k, a in assets.items()}, cfg["stable"]
        ),
    )
    write_json(folder / "state.json", state)
    return state, clock


def run(args):
    if not os.environ.get("DASHSCOPE_API_KEY"):
        os.environ["DASHSCOPE_API_KEY"] = read(
            args.server.with_name("credentials.json")
        )["DASHSCOPE_API_KEY"]
    cfg = read(args.turn_inputs)
    case = read(args.case_dir / "case.json")
    root = args.output
    cues = case["cues"]
    pool = cfg["pool"]
    cfg.setdefault("stable", [])
    actors = {role: "R" + str(i) for i, role in enumerate(case["cast"], 1)}
    legend = {actors[k]: v for k, v in case["cast"].items()}
    parent = Path(cfg["parent"])
    signature = digest(
        [
            case,
            cfg,
            args.rounds,
            [
                (k, sha256_file(parent / k))
                for k in ("film.mp4", "edit.json", "frames.json")
            ],
            [
                sha256_file(Path(__file__).with_name(name + ".py"))
                for name in (
                    "dialogue_turn_loop",
                    "turn_watch",
                    "turn_editor",
                    "turn_media",
                )
            ],
        ]
    )
    with Session(root) as session, session.lock("frozen-turn-loop"):
        lock = root / "signature.json"
        if lock.exists() and read(lock) != signature:
            raise ValueError("Frozen cut, inputs or workflow changed; use a new run")
        write_json(lock, signature)
        for stem in cfg["stems"].values():
            if sha256_file(stem["path"]) != stem["sha256"]:
                raise ValueError("Changed source recording")
        for path in {r["source"]: r["source_sha"] for r in pool.values()}.items():
            if sha256_file(path[0]) != path[1]:
                raise ValueError("Changed source film")
        first = root / "round-00"
        first.mkdir(exist_ok=True)
        state, clock = initialize(first, cfg, case, args.cache)
        report = review(first, state, cues, actors, legend)
        write_json(first / "review.json", report)
        history = []
        past = []
        bank = root / "auditions"
        bank.mkdir(exist_ok=True)
        for i in range(1, args.rounds + 1):
            problems = issues_from(report, state, cues, actors)
            if not problems:
                break
            folder = root / f"round-{i:02}"
            folder.mkdir(exist_ok=True)
            ck = folder / "round.json"
            if ck.exists():
                row = read(ck)
                if row["parent"] != state["sha"]:
                    raise ValueError("Broken checkpoint chain")
            else:
                write_json(folder / "issues.json", problems)
                proposal = decide(
                    folder,
                    state,
                    problems,
                    cfg,
                    args.cache,
                    args.server,
                    actors,
                    legend,
                    past,
                    bank,
                )
                patches = proposal["patches"]
                write_json(folder / "proposal.json", proposal)
                row = dict(parent=state["sha"], proposal=proposal, adopt=False)
                if patches:
                    candidate = event(
                        folder,
                        "render_verify_scope",
                        dict(parent=state["sha"], patches=patches),
                        lambda: render_scoped(
                            folder,
                            state,
                            patches,
                            pool,
                            args.cache,
                            cues,
                            clock,
                            case["frames"],
                            cfg["stable"],
                        ),
                    )
                    observed = review(folder, candidate, cues, actors, legend)
                    write_json(folder / "review.json", observed)
                    row.update(
                        candidate=candidate,
                        quality=quality(observed),
                        parent_quality=quality(report),
                        adopt=improved(report, observed, patches),
                    )
                write_json(ck, row)
            if (
                row.get("candidate")
                and sha256_file(row["candidate"]["film"]) != row["candidate"]["sha"]
            ):
                raise ValueError("Candidate file disagrees with checkpoint")
            history.append(
                dict(
                    round=i,
                    parent=row["parent"],
                    adopt=row["adopt"],
                    quality=row.get("quality"),
                )
            )
            print(
                "round",
                i,
                "adopt",
                row["adopt"],
                "score",
                row.get("quality"),
                "patches",
                len(row["proposal"]["patches"]),
                flush=True,
            )
            past.extend(row["proposal"]["patches"])
            if row["adopt"]:
                state = row["candidate"]
                report = read(folder / "review.json")
            if not row["proposal"]["patches"] and len(list(bank.glob("*.json"))) >= len(
                pool
            ):
                break
        write_json(
            root / "result.json",
            dict(state=state, review=report, history=history, actors=actors),
        )
        return state
