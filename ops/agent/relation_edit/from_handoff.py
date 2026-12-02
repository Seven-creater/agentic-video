"""Start the editing loop from the GLM-confirmed handoff and its reference evidence."""

import argparse
from pathlib import Path
from assets import load_assets, source_note
from media_tools import read, save
from start import r, ask


def prepare(directory, film, group):
    frozen = read(directory / film / group / "native-windows.json")
    if not frozen.get("confirmed"):
        raise ValueError("选材仍是草稿，尚无 GLM 确认的交接")
    picks = frozen["picks"]
    reference = read(directory / film / "reference-projection.json")
    pages = [read(p) for p in sorted((directory / film).glob("page*.json"))]
    common = {
        "reference": reference,
        "windows": frozen,
        "nominations": [
            {"picks": [row["id"] for row in page["picks"]], "evidence": page["picks"]}
            for page in pages
        ],
    }
    assets = load_assets([row["id"] for row in picks])
    notes = {
        row["id"]: {"proposed": row, "observed": source_note(row["id"], ask)}
        for row in picks
    }
    save(r / "initial-pool.json", assets)
    save(r / "initial-notes.json", notes)
    save(r / "common.json", common)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("handoff", type=Path)
    p.add_argument("film")
    p.add_argument("group")
    args = p.parse_args()
    prepare(args.handoff, args.film, args.group)
