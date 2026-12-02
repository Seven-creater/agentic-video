"""Preserve scene participants and recheck ambiguous single-speaker clocks against the reference."""

from pathlib import Path

from action_io import compact
from media_tools import ff, read, save, sha

from omni_story.agent.tool_contract import parse_record


def review_speakers(root, reference, context, gateway):
    clock = read(root / "input/clock.json")
    lines = clock["lines"]
    speakers = list(dict.fromkeys(row["role"] for row in lines))
    actors = list(
        dict.fromkeys(p for s in context["scenes"] for p in s["participants"])
    )
    if len(speakers) != 1 or len(actors) <= 1 or not reference:
        return lines
    folder = root / "reference-review"
    folder.mkdir(exist_ok=True)
    clip = folder / "reference.mp4"
    if not clip.exists():
        ff(
            "-i",
            reference,
            "-vf",
            "setpts=0.5*PTS,fps=6,scale=512:-2",
            "-af",
            "atempo=2",
            "-c:v",
            "libx264",
            "-threads",
            2,
            "-c:a",
            "aac",
            clip,
        )
    prompt = (
        "独立复核参考片原声对白。视频为原片两倍速，表中的时间为原片30fps帧号。场内人可以只听不说。"
        '按真实说者用角色序号，无法辨认填0。仅输出 JSON {"speakers":[每句一个整数]}。'
        + compact(
            {
                "scene_roles": dict(enumerate(actors, 1)),
                "cues": [[i, l["out"], l["text"]] for i, l in enumerate(lines, 1)],
            }
        )
    )
    for attempt in range(2):
        response = gateway.call(f"cue-ref{attempt}", "glm", prompt, [clip], limit=1800)
        try:
            ids = parse_record(response["choices"][0])["speakers"]
            if (
                not isinstance(ids, list)
                or len(ids) != len(lines)
                or any(type(i) != int or not 0 <= i <= len(actors) for i in ids)
            ):
                raise ValueError("每个编号都需要一项有效角色序号或0")
            result = [
                {**line, "role": actors[i - 1] if i else line["role"]}
                for i, line in zip(ids, lines)
            ]
            save(
                folder / "result.json",
                {
                    "reference_sha": sha(Path(reference)),
                    "actors": actors,
                    "answers": ids,
                    "uncertain_used_previous": [
                        n for n, i in enumerate(ids, 1) if not i
                    ],
                    "lines": result,
                },
            )
            return result
        except (ValueError, KeyError, TypeError) as exc:
            prompt += "\n上次返回没有满足字段契约：" + str(exc)
    save(
        folder / "unresolved.json",
        {"reason": "speaker evidence incomplete; previous assignments retained"},
    )
    return lines
