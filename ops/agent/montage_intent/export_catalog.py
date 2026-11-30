"""Run on the configured media host to export all fields; pipe stdout to VIDEO_CATALOG."""

import argparse
import json
import math
from omni_story.agent.footage import Footage
from omni_story.agent.visual_story import source_rows

if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("library")
    library = Footage(cli.parse_args().library)
    scenes = {k: [v["characters"], v["record"]] for k, v in library.scenes.items()}
    windows = {}
    for key, row in source_rows(library, sorted(scenes)).items():
        frames = math.floor(row["seconds"] * 30 + 1e-6)
        if frames >= 8:
            windows[key] = {
                k: row[k]
                for k in (
                    "source",
                    "source_sha",
                    "start",
                    "end",
                    "action",
                    "speech",
                    "people",
                )
            }
            windows[key]["frames"] = frames
    print(
        json.dumps(
            {"scenes": scenes, "windows": windows}, ensure_ascii=False, default=str
        )
    )
