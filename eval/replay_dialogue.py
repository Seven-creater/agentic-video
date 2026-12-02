"""Recompile a frozen dialogue edit; compare every source range and the output fingerprint."""

import argparse
import json
from pathlib import Path

from omni_story.app.domain.timeline import casting, compile_plan
from omni_story.app.infrastructure.media import read, sha


def replay(root):
    clock = read(root / "input/clock.json")
    sources = read(root / "input/sources.json")
    folder = root / "runs/G11-after"
    version = read(folder / "final.json")["final_version"]
    if version < 0:
        raise ValueError("This session ended without a film")
    output = folder / f"v{version}"
    receipt = read(output / "edit.json")
    _, roles = casting(clock["lines"], [])
    cuts, cues = compile_plan(
        receipt["casting"], clock["lines"], roles, clock["total_frames"], sources
    )
    if (
        cuts != receipt["cuts"]
        or cues != receipt["clock"]
        or sha(output / "film.mp4") != receipt["sha256"]
    ):
        raise ValueError(f"Timeline or film differs from the frozen receipt in {root}")
    return {"frames": clock["total_frames"], "cuts": len(cuts), "cues": len(cues)}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("runs", type=Path, nargs="+")
    for root in cli.parse_args().runs:
        print(json.dumps({"run": str(root), **replay(root)}, ensure_ascii=False))
