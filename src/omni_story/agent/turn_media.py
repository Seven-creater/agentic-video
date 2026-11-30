"""Measure the recorded stem clock and apply checked, picture-only splices."""

from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from omni_story.agent.edit_loop import portion
from omni_story.agent.frozen_timeline import align
from omni_story.agent.recorded_edit import read
from omni_story.library.media import sha256_file
from omni_story.library.state import write_json
from .source_frames import trace
from .source_frames import ff, framecount, map_projected, native_asset, stream_hash


def recording_clock(film, cues, stems):
    def pcm(path):
        return np.frombuffer(
            ff("-i", path, "-ar", "48000", "-ac", "1", "-f", "f32le", "-"), dtype="<f4"
        ).astype(float)

    pad = 48000
    mix = np.pad(pcm(film), (pad, pad))
    result = []
    for cue in cues:
        stem = stems[str(cue["id"])]
        if sha256_file(stem["path"]) != stem["sha256"]:
            raise ValueError("Recording changed for cue " + str(cue["id"]))
        sig = pcm(stem["path"])
        expected = cue["speech"][0] + pad
        lo, hi = max(0, expected - pad), min(len(mix) - len(sig), expected + pad)
        zone = mix[lo : hi + len(sig)]
        fft_size = 1 << ((len(zone) + len(sig) - 1).bit_length())
        cross = np.fft.irfft(
            np.fft.rfft(zone, fft_size) * np.fft.rfft(sig[::-1], fft_size), fft_size
        )[len(sig) - 1 : len(zone)]
        energy = np.r_[0, np.cumsum(zone**2)]
        corr = cross / np.sqrt(
            np.maximum(1e-12, energy[len(sig) :] - energy[: -len(sig)]) * np.sum(sig**2)
        )
        pos = int(corr.argmax())
        if corr[pos] < 0.8:
            raise ValueError("Cannot verify waveform for cue " + str(cue["id"]))
        start = lo + pos - pad
        rms = np.sqrt(
            np.mean(np.pad(sig**2, (0, (-len(sig)) % 480)).reshape(-1, 480), axis=1)
        )
        active = np.flatnonzero(rms > max(0.003, 0.035 * rms.max()))
        a, b = cue["speech"]
        voiced = sorted(
            {
                i
                for j in active
                for i in range(
                    max(a // 1600, (start + int(j) * 480) // 1600),
                    min(
                        (b + 1599) // 1600, (start + (int(j) + 1) * 480 + 1599) // 1600
                    ),
                )
            }
        )
        result.append(
            dict(
                id=cue["id"],
                sha256=stem["sha256"],
                start_sample=start,
                correlation=round(float(corr[pos]), 6),
                active=voiced,
            )
        )
    return result


def assembled(cuts, patches, total):
    result = []
    pos = 0
    for p in sorted(patches, key=lambda x: x["out"][0]):
        a, b = p["out"]
        if not pos <= a < b <= total or p["cut"]["frames"] != b - a:
            raise ValueError("Overlapping or invalid scoped patch")
        result.extend(portion(cuts, pos, a))
        result.append(p["cut"])
        pos = b
    return result + portion(cuts, pos, total)


def decoded(path):
    return [
        line.rsplit(",", 1)[-1].strip()
        for line in ff("-i", path, "-an", "-f", "framemd5", "-").decode().splitlines()
        if line and not line.startswith("#")
    ]


def sources_for(cuts, pool, cache):
    return {k: native_asset(cache, pool[k]) for k in sorted({c["shot"] for c in cuts})}


def project(cues, cuts, pool, assets, total, clock):
    actual = []
    for cut in cuts:
        stamp = assets[cut["shot"]][1]
        off = cut["offset"]
        actual.extend(
            (i, stamp["time_base"]) for i in stamp["pts"][off : off + cut["frames"]]
        )
    measured = {r["id"]: r["active"] for r in clock}
    timeline = align(
        [dict(c, voiced=measured[c["id"]]) for c in cues], cuts, pool, total
    )
    return map_projected(timeline, actual, cuts)


def render_scoped(folder, parent, patches, pool, cache, cues, clock, total, stable):
    cuts = assembled(parent["cuts"], patches, total)
    assets = sources_for(cuts, pool, cache)
    spans = trace(cuts, pool, {k: v[1] for k, v in assets.items()}, stable)
    if sum(x["unapproved"] for x in spans) > sum(
        x["unapproved"] for x in parent["trace"]
    ):
        raise ValueError("Introduces an unverified action replay")
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / "film.mp4"
    with TemporaryDirectory(dir=folder) as tmp:
        args = ["-i", parent["film"]]
        filters = []
        last = "0:v"
        for i, p in enumerate(patches, 1):
            c = p["cut"]
            a, b = p["out"]
            off = c["offset"]
            args += ["-i", assets[c["shot"]][0]]
            crop = c.get("crop")
            transform = (
                f",crop={crop[2]}:{crop[3]}:{crop[0]}:{crop[1]},scale=960:540,setsar=1"
                if crop
                else ""
            )
            filters.append(
                f"[{i}:v]trim=start_frame={off}:end_frame={off + b - a},setpts=PTS-STARTPTS{transform},tpad=start={a}:start_mode=clone[p{i}]"
            )
            filters.append(
                f"[{last}][p{i}]overlay=format=yuv420:enable='between(n,{a},{b - 1})'[v{i}]"
            )
            last = f"v{i}"
        fresh = Path(tmp) / "film.mp4"
        ff(
            *args,
            "-filter_complex",
            ";".join(filters),
            "-map",
            f"[{last}]",
            "-map",
            "0:a",
            "-c:a",
            "copy",
            "-c:v",
            "libx264",
            "-crf",
            "0",
            "-preset",
            "fast",
            "-threads",
            "2",
            "-movflags",
            "+faststart",
            fresh,
        )
        old, new = decoded(parent["film"]), decoded(fresh)
        allowed = {i for p in patches for i in range(*p["out"])}
        changed = [i for i, (x, y) in enumerate(zip(old, new)) if x != y]
        if (
            len(old) != total
            or len(new) != total
            or not set(changed) <= allowed
            or framecount(fresh) != total
        ):
            raise ValueError("Modified unapproved pictures")
        # Compare each rendered patch against its independently trimmed and reframed input.
        for p in patches:
            c = p["cut"]
            a, b = p["out"]
            off = c["offset"]
            crop = c.get("crop")
            vf = f"trim=start_frame={off}:end_frame={off + b - a}"
            if crop:
                vf += f",crop={crop[2]}:{crop[3]}:{crop[0]}:{crop[1]},scale=960:540"
            rows = (
                ff("-i", assets[c["shot"]][0], "-an", "-vf", vf, "-f", "framemd5", "-")
                .decode()
                .splitlines()
            )
            wanted = [
                s.rsplit(",", 1)[-1].strip()
                for s in rows
                if s and not s.startswith("#")
            ]
            if wanted != new[a:b]:
                raise ValueError("Rendered patch differs from submitted source frames")
        if stream_hash(fresh, "a") != parent["audio_hash"]:
            raise ValueError("Changed AAC recording")
        fresh.replace(dest)
    mapping = project(cues, cuts, pool, assets, total, clock)
    write_json(folder / "frames.json", mapping)
    return dict(
        film=str(dest),
        sha=sha256_file(dest),
        audio_hash=parent["audio_hash"],
        cuts=cuts,
        trace=spans,
        frame_map=str(folder / "frames.json"),
        changed=changed,
    )
