"""Freeze the shared observation and its adaptation to the declared target audio."""

import argparse
from pathlib import Path

from omni_story.agent.first_cut_context import REFERENCE_QUESTION, bridge
from omni_story.agent.glm_footage import observe
from omni_story.agent.recorded_edit import Decisions, read
from omni_story.agent.session import digest
from omni_story.library.media import sha256_file
from omni_story.library.state import write_json


def prepare(root, server):
    shared = root / "shared"
    shared.mkdir(parents=True, exist_ok=True)
    task = read(root / "task.json")
    for field in ("reference", "audio"):
        if sha256_file(root / task[field]) != task[field + "_sha"]:
            raise ValueError(f"{field} changed")
    model = Decisions(shared, server)

    def validate(observation):
        if not isinstance(observation.get("summary"), str) or not observation.get(
            "segments"
        ):
            raise ValueError("需要 summary 及分段后的真实参考观察")
        return observation

    observation = observe(
        model,
        shared / "reference",
        root / task["reference"],
        REFERENCE_QUESTION,
        validate,
    )
    write_json(shared / "observation.json", observation)
    linked = bridge(model, observation, task)
    write_json(shared / "bridge.json", linked)
    write_json(
        shared / "reference-state.json",
        {
            "model": model.model,
            "reference_sha": task["reference_sha"],
            "audio_sha": task["audio_sha"],
            "observed": digest(observation),
            "joined": digest(linked),
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--server", type=Path, required=True)
    args = parser.parse_args()
    prepare(args.root.resolve(), args.server.resolve())
