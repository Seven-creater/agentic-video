"""Validate the exact reference, matching ASR, and locked narration track for each case."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from audio_clock import check_clock
from media_tools import audio_hash, inspect, read, save, sha


def check(manifest, film, row):
    reference, asr, audio = [Path(row[k]) for k in ("reference", "asr", "audio")]
    spec = read(asr)
    clock = Path(row.get("clock", manifest.parent / (film + "-clock.json")))
    timing = read(clock)
    ref_sha = sha(reference)
    if (
        ref_sha != row["reference_sha256"]
        or ref_sha != spec.get("source_sha256")
        or timing.get("source_sha256") != ref_sha
    ):
        raise ValueError("reference/ASR/clock mismatch")
    if timing.get("asr_sha256") != sha(asr):
        raise ValueError("clock from another ASR")
    if not row.get("range"):
        raise ValueError("missing production range")
    streams = inspect(reference)
    if not {"audio", "video"} <= {s["codec_type"] for s in streams}:
        raise ValueError("reference lacks media streams")
    if (
        abs(spec["source_end_s"] - max(float(s.get("duration") or 0) for s in streams))
        > 0.25
        or spec["source_start_s"] != 0
    ):
        raise ValueError("ASR range differs from reference")
    total, cues = check_clock(audio, timing)
    return {
        "id": film,
        "cohort": row.get("cohort", "unclassified"),
        "reference_sha256": ref_sha,
        "audio_hash": audio_hash(audio),
        "asr_sha256": sha(asr),
        "clock_sha256": sha(clock),
        "frames": total,
        "cues": len(cues),
        "range": row["range"],
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("manifest", type=Path)
    p.add_argument("report", type=Path)
    a = p.parse_args()

    def one(pair):
        film, row = pair
        try:
            return {"status": "ready", **check(a.manifest, film, row)}
        except (OSError, KeyError, ValueError) as e:
            return {"status": "invalid", "id": film, "why": str(e)}

    with ThreadPoolExecutor(3) as pool:
        rows = list(pool.map(one, read(a.manifest).items()))
    hashes = [r["reference_sha256"] for r in rows if r["status"] == "ready"]
    ok = len(hashes) == len(rows) == len(set(hashes))
    save(a.report, {"valid": ok, "cases": rows, "unique_sources": len(set(hashes))})
    raise SystemExit(0 if ok else 1)
