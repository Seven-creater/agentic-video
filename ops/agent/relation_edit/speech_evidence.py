"""Bind a fixed dub and cast to candidate mouth motion in the selected footage."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from speaker_focus import actor_labels, observed_role

import numpy as np
from action_io import UnresolvedDraft, checked_json, compact, fn, native_action
from dialogue_loop import board, indexed_frames
from media_tools import read, save, sha
from omni_story.library.dialogue_mouth_detail import (
    major_picture_changes,
    sampled_frames,
)
from omni_story.library.dialogue_mouth_tracks import candidates, sheet, witness_frames


def reference_speakers(gateway, root, reference, media, bounds, roles):
    # Check both sides of the source cuts. A subtitle or a visible listener alone cannot name a speaker.
    images = []
    for i, (a, b) in enumerate(bounds, 1):
        frames = sorted({a, (a + b) // 2, b - 1})
        images.extend(
            (im, f"line {i} reference F{n}")
            for n, im in zip(frames, indexed_frames(media, frames))
        )
    pages = []
    for start in range(0, len(images), 15):
        path = root / f"reference-lines-{start}.jpg"
        board(images[start : start + 15], path, 3)
        pages.append(path)
    prompt = (
        "看原片和附图（30fps，原配音时钟）。按声音连续性、原字幕及相邻说话动态，为每条音轨区间识别谁在说。"
        "短ASR并非剧本真值，画面切到听者不代表换说者。单句跨人或听不出填 ? 并说明。不要按下一人填空档。"
        '返回 {"lines":[{"n":1,"role":"角色ID或?","heard":"实际台词或未知","why":"简洁的音画依据"}]}。'
        + compact(
            {
                "roles": roles,
                "原片参考记录": reference,
                "逐句成片帧": list(enumerate(bounds, 1)),
            }
        )
    )

    def validate(result):
        rows = result["lines"]
        if [v.get("n") for v in rows] != list(range(1, len(bounds) + 1)):
            raise ValueError("逐句按时钟编号返回，无遗漏或重复")
        if any(
            v.get("role") not in {*roles, "?"} or not v.get("why") or not v.get("heard")
            for v in rows
        ):
            raise ValueError("角色须属于原片或 ?，并提供听到的词和依据")
        return True

    return checked_json(
        gateway, "mouth-reference", prompt, validate, [media, *pages], limit=3400
    )["lines"]


def scan_window(source, clip, folder, actors, gateway):
    labels = list(actor_labels(actors).values())
    frames = sampled_frames(clip["path"], step=1)
    if len(frames) != clip["frames"]:
        raise ValueError(f"源帧数不一致 {source}")
    boundaries = major_picture_changes(frames)
    tracks = []
    for i, (a, b, points) in enumerate(candidates(frames, 30)):
        ns = witness_frames(points)
        if len(ns) < 3 or any(a < cut < b for cut in boundaries):
            continue
        path = folder / f"{source.replace(':', '_')}-{i}.jpg"
        sheet(frames, points, path)
        # Measure the actual seam, excluding the caption band. GLM separately checks for repeated gestures.
        first, last = (frames[n][25:315:4, ::4].astype(float) for n in (a, b - 1))
        seam = round(float(np.abs(first - last).mean()), 2)
        tracks.append(
            {
                "id": f"{source}@{a}-{b}.{i}",
                "source": source,
                "start": a,
                "end": b,
                "witness": ns,
                "seam_pixel_mae": seam,
                "path": path,
                "center": [[p[0] / 640, p[1] / 360] for p in points.values()],
                "widths": [p[2] / 640 for p in points.values()],
            }
        )
    accepted, observations = [], []
    for offset in range(0, len(tracks), 4):
        block = tracks[offset : offset + 4]
        ids = [t["id"] for t in block]
        prompt = (
            "按附图顺序看，每张图都只判断蓝框中央追踪部位。真实帧按顺序排列。认清头饰、耳朵、脸。"
            "嘴反复张合且没有吃东西才是 speech；眼、手、字幕、鼻子变化填 other。仅站着或字幕出现不能证明说话。"
            "看不清填 unknown。stable 表示头、手和身体基本原地、没举物转身或进出画，重复这个区间可自然衔接。"
            '返回 {"rows":[{"id":"原ID","role":"编号或?","motion":"speech/other/unknown","stable":true,"why":"可见的开闭与动作"}]}。'
            + compact({"已知外观名，其他演员可直接写外观": labels, "顺序": ids})
        )
        # Previously recorded responses can be recovered when every source id and identity is unambiguous.
        # Do not guess from a number, an ambiguous alias, or a missing row.
        prior_key = "mouth-source-" + source.replace(":", "_") + "-" + str(offset)
        out = None
        for file in sorted(
            (gateway.root / "ledger").glob(prior_key + "*/response.json")
        ):
            if file.parent.name != prior_key and not file.parent.name.startswith(
                prior_key + "-fix"
            ):
                continue
            try:
                response = read(file)["response"]["choices"][0]
                if response.get("finish_reason") == "length":
                    continue
                result = json.loads(response["message"]["content"])
                if [v["id"] for v in result["rows"]] != ids:
                    continue
                for row in result["rows"]:
                    token = row["role"]
                    if token not in {*actors, "?"}:
                        codes = set(re.findall(r"C[0-9]+", token))
                        matches = [
                            r
                            for r, look in actors.items()
                            if codes and codes == set(re.findall(r"C[0-9]+", look))
                        ]
                        if len(matches) != 1:
                            raise ValueError("ambiguous role")
                        row["role"] = matches[0]
                    if (
                        row["motion"] not in {"speech", "other", "unknown"}
                        or type(row["stable"]) is not bool
                        or not row["why"]
                    ):
                        raise ValueError("invalid observation")
                out = result
                break
            except (ValueError, TypeError, KeyError):
                continue
        if out is None:
            properties = {
                "role": {"type": "string", "minLength": 1},
                "motion": {"type": "string", "enum": ["speech", "other", "unknown"]},
                "stable": {"type": "boolean"},
                "why": {"type": "string", "minLength": 1},
            }
            # Fixed argument keys bind each attachment to exactly one row; no IDs to copy from an image.
            cols = {
                f"image_{i + 1}": {
                    "type": "object",
                    "properties": properties,
                    "required": list(properties),
                    "additionalProperties": False,
                }
                for i in range(len(block))
            }
            try:
                name, args, message = native_action(
                    gateway,
                    prior_key + "-structured",
                    "每张附图是一个追踪目标，依次写到对应的 image_1 等参数。演员role填写实际可见外观；匹配已知外观时原样照录，其他人直接写外观。"
                    + prompt.split("返回")[0]
                    + compact(labels),
                    [fn("record_mouths", "按附图分别登记实际嘴部动作及演员。", cols)],
                    media=[t["path"] for t in block],
                    limit=2400,
                    split_observation="record_mouths",
                )
            except UnresolvedDraft as exc:
                # A rejected observation cannot create a usable slot. Retain the gap
                # without discarding other clips or the next block of this source.
                rows = [
                    {
                        "id": t["id"],
                        "source": source,
                        "start": t["start"],
                        "end": t["end"],
                        "witness": t["witness"],
                        "image": t["path"].name,
                        "motion": "unknown",
                        "role": "?",
                        "stable": False,
                        "why": str(exc),
                        "status": "unverified",
                    }
                    for t in block
                ]
                observations.extend(rows)
                save(
                    folder / (source.replace(":", "_") + f"-receipt-{offset}.json"),
                    {"status": "unverified", "rows": rows, "rejection": exc.receipt},
                )
                continue
            out = {
                "rows": [
                    dict(
                        args[f"image_{i + 1}"],
                        id=t["id"],
                        observed_actor=args[f"image_{i + 1}"]["role"],
                        role=observed_role(args[f"image_{i + 1}"]["role"], actors),
                    )
                    for i, t in enumerate(block)
                ]
            }
            save(
                folder / (source.replace(":", "_") + f"-receipt-{offset}.json"),
                {
                    "call_id": message["tool_calls"][0]["id"],
                    "calls": message["tool_calls"],
                    "tool": name,
                    "rows": out["rows"],
                },
            )
        for tr, ans in zip(block, out["rows"]):
            obs = {
                **ans,
                "source": source,
                "start": tr["start"],
                "end": tr["end"],
                "witness": tr["witness"],
                "seam_pixel_mae": tr["seam_pixel_mae"],
                "image": tr["path"].name,
            }
            observations.append(obs)
            if ans["motion"] == "speech" and ans["role"] in actors:
                accepted.append(
                    {
                        **obs,
                        "actor": ans["role"],
                        "loopable": ans["stable"] and tr["seam_pixel_mae"] <= 12,
                        "center": tr["center"],
                        "widths": tr["widths"],
                    }
                )
    return {"slots": accepted, "observations": observations}


def prepare(gateway, folder, pool, cast, reference, media, bounds):
    folder.mkdir(exist_ok=True, parents=True)
    actors = {r["role"]: r["actor"] for r in cast}
    contract = {
        "reference": sha(media),
        "reference_record": reference,
        "bounds": bounds,
        "actors": actors,
        "sources": {k: sha(Path(v["path"])) for k, v in pool.items()},
    }
    path = folder / "contract.json"
    if path.exists() and read(path) != contract:
        raise ValueError("证据输入已更改，请使用新运行目录")
    save(path, contract)

    def source(k):
        f = folder / (k.replace(":", "_") + ".json")
        if not f.exists():
            save(f, scan_window(k, pool[k], folder, actors, gateway))
        return k, read(f)

    clock = folder / "speakers.json"
    with ThreadPoolExecutor(3) as jobs:
        ref = (
            None
            if clock.exists()
            else jobs.submit(
                reference_speakers,
                gateway,
                folder,
                reference,
                media,
                bounds,
                list(actors),
            )
        )
        scans = [jobs.submit(source, k) for k in pool]
        if ref is not None:
            save(clock, ref.result())
        observed = dict(f.result() for f in scans)
    return read(clock), observed
