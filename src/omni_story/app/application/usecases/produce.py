"""Produce one reference-dialogue film with a locked soundtrack and resumable receipts."""

from dataclasses import dataclass
from pathlib import Path

from ...domain.catalog import Catalog
from ...infrastructure.footage import prepare
from ...infrastructure.media import ff, read, save, sha
from ..agents.dialogue_editor import execute_dialogue
from ..prompts.dialogue import BRIEF
from ..tools.actions import run_lock
from .selection import pick, read_reference


@dataclass
class Dialogue:
    lines: list
    scenes: list
    brief: str = BRIEF.format(scene="")


def edit_prepared(root, gateway, scenes):
    clock = read(root / "input" / "clock.json")
    dialogue = Dialogue(clock["lines"], scenes)
    result = execute_dialogue(root, gateway, "G11", "after", dialogue)
    version = result["final_version"]
    film = root / "runs" / "G11-after" / f"v{version}" / "film.mp4"
    if version >= 0 and not film.is_file():
        raise ValueError("Frozen edit references a missing film")
    return {**result, "film": str(film) if version >= 0 else None}


def produce(
    root: Path,
    reference: Path,
    catalog: Path | None,
    audio: Path,
    provider: str,
    gateway_factory,
    *,
    clock_file: Path | None = None,
    clips=(),
):
    """Freeze inputs, resolve candidate footage, then edit against the original audio clock."""
    with run_lock(root):
        binding = {
            "reference": sha(reference),
            "audio": sha(audio),
            "provider": provider,
        }
        if bool(catalog) == bool(clips):
            raise ValueError("Supply a catalog or a fixed source pool")
        if catalog is not None:
            binding["catalog"] = sha(catalog)
        else:
            binding["fixed_sources"] = [sha(clip) for clip in clips]
        if clock_file is not None:
            binding["clock"] = sha(clock_file)
        manifest = root / "production-input.json"
        if manifest.exists() and read(manifest) != binding:
            raise ValueError(
                "Inputs or model differ from this session. Choose a new run directory."
            )
        if not manifest.exists() and any(
            (root / path).exists()
            for path in ("ledger", "input", "runs", "freeze.json", "交付原片.json")
        ):
            raise ValueError(
                "This directory contains a different session. Choose a new run directory."
            )
        save(manifest, binding)
        frozen = root / "freeze.json"
        if frozen.exists():
            result = read(frozen)
            if result.get("film") and sha(Path(result["film"])) != result["film_sha"]:
                raise ValueError("The frozen film no longer matches its receipt")
            return result
        from ...infrastructure.audio_clock import check_clock
        from ...infrastructure.media import inspect

        if clock_file is None:
            reference_data = read(reference)
            clock = reference_data["clock"]
        else:
            clock = read(clock_file)
        check_clock(audio, clock)
        if not clock["lines"]:
            raise ValueError("Expected a timed dialogue cue sheet")
        gateway = gateway_factory(root, provider)
        if clock_file is not None:
            # Each request is bound to the source bytes, audio clock and model by the manifest.
            if not any(
                stream["codec_type"] == "video" for stream in inspect(reference)
            ):
                raise ValueError("Reference has no video stream")
            reference_data = read_reference(root, reference, gateway, clock)
            reference_data.update(clock=clock, reference_sha=binding["reference"])
        scenes = reference_data["scenes"]
        if not scenes:
            raise ValueError("Expected at least one reference scene")
        save(root / "reference-state.json", reference_data)
        selection = root / "交付原片.json"
        if not selection.exists():
            if catalog is not None:
                pick(root, Catalog(read(catalog)), reference_data, gateway=gateway)
            else:
                fixed = []
                for i, (file, signature) in enumerate(
                    zip(clips, binding["fixed_sources"]), 1
                ):
                    stream = next(
                        s for s in inspect(file) if s["codec_type"] == "video"
                    )
                    fixed.append(
                        {
                            "scene": f"S{i}",
                            "file": str(file.resolve()),
                            "sha256": signature,
                            "start": 0.0,
                            "end": float(stream["duration"]),
                        }
                    )
                save(selection, fixed)
        rows = read(selection)
        if not rows:
            result = {"status": "source_gap", "film": None}
        else:
            pool = root / "pool"
            pool.mkdir(exist_ok=True)
            videos = []
            for index, row in enumerate(rows, 1):
                # The reference scene is model data, so use a local filename we control.
                name = row["scene"]
                if (
                    not isinstance(name, str)
                    or not name.isascii()
                    or not name.isalnum()
                ):
                    name = f"scene-{index}"
                file = pool / (name + ".mp4")
                source = root / row["file"]
                if sha(source) != row["sha256"]:
                    raise ValueError("Selected source no longer matches its receipt")
                if not file.exists():
                    temp = file.with_suffix(".part.mp4")
                    ff(
                        "-i",
                        source,
                        "-map",
                        "0:v:0",
                        "-map",
                        "0:a?",
                        "-vf",
                        "scale=1280:720,fps=30",
                        "-threads",
                        2,
                        "-c:v",
                        "libx264",
                        "-preset",
                        "veryfast",
                        "-crf",
                        20,
                        "-c:a",
                        "aac",
                        temp,
                    )
                    temp.replace(file)
                videos.append(file.name)
            script = root / "lines.json"
            save(script, reference_data["clock"]["lines"])
            prepare(root, pool, script, audio, videos)
            participants = [
                {**scene, "participants": scene.get("participants", scene["roles"])}
                for scene in scenes
            ]
            result = edit_prepared(root, gateway, participants)
            if result["film"]:
                result["film_sha"] = sha(Path(result["film"]))
        save(frozen, result)
        return result
