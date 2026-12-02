"""Installed command line for the single-model production agent."""

import argparse
import json
from pathlib import Path


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="omni-video-agent", description="Single-model reference-dialogue editor"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser(
        "produce", help="Select from the whole catalog, edit and freeze the result"
    )
    inputs = run.add_mutually_exclusive_group(required=True)
    inputs.add_argument(
        "--reference-video",
        type=Path,
        help="Read the original reference video with the chosen model",
    )
    run.add_argument(
        "--clock",
        type=Path,
        help="Timed dialogue JSON bound to --audio; required with --reference-video",
    )
    inputs.add_argument(
        "--reference-state",
        type=Path,
        help="Reference understanding with scenes and locked clock",
    )
    sources = run.add_mutually_exclusive_group(required=True)
    sources.add_argument(
        "--catalog", type=Path, help="Full text catalog with scenes and windows"
    )
    sources.add_argument(
        "--source-clip",
        action="append",
        type=Path,
        help="Fixed-pool edit; repeat once per source clip",
    )
    run.add_argument(
        "--audio", type=Path, required=True, help="Original audio bound to the clock"
    )
    run.add_argument("--run", type=Path, required=True)
    run.add_argument("--provider", choices=("glm", "luna"), default="glm")
    args = parser.parse_args(argv)

    from ..application.usecases.produce import produce
    from ..composition import production_gateway

    if bool(args.reference_video) != bool(args.clock):
        parser.error("--reference-video and --clock must be supplied together")
    result = produce(
        args.run.resolve(),
        args.reference_state or args.reference_video,
        args.catalog,
        args.audio,
        args.provider,
        production_gateway,
        clock_file=args.clock,
        clips=args.source_clip or (),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("film") else 2


if __name__ == "__main__":
    raise SystemExit(main())
