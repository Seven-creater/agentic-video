"""Blind audiovisual review and source auditions. Only the scorer reads the screenplay."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from omni_story.agent.edit_loop import event
from omni_story.agent.turn_review import attribute, blocks, combine
from omni_story.agent.recorded_edit import read
from omni_story.library.state import write_json
from .source_frames import ff, native_asset
from .session import digest
from omni_story.api import QwenAPI
from omni_story.library.contracts import parse_model_json
import hashlib


def vision_json(text):
    clean = text.strip()
    if clean.startswith("```"):
        clean = clean.split("\n", 1)[-1].removesuffix("```").strip()
    try:
        value = json.loads(clean)
    except json.JSONDecodeError:
        return parse_model_json(text)
    if not isinstance(value, (list, dict)):
        raise TypeError("Expected structured vision evidence")
    return value


def watch(folder, name, film, prompt, fps=8):
    folder.mkdir(parents=True, exist_ok=True)
    key = digest([hashlib.sha256(film.read_bytes()).hexdigest(), prompt, fps])
    target = folder / (name + "-" + key[:12] + ".json")
    if not target.exists():
        api = QwenAPI()
        marker = target.with_suffix(".sent")
        with marker.open("x") as f:
            json.dump(
                {"key": key, "prompt": prompt, "model": api.cfg["model"], "fps": fps},
                f,
                ensure_ascii=False,
            )
        reply = api.request(prompt, media=film, fps=fps, tokens=2800)
        body = json.loads(reply["body_text"])
        write_json(
            target,
            {
                "model": body.get("model"),
                "usage": body.get("usage"),
                "status": reply["http_status"],
                "reply": body["choices"][0]["message"]["content"],
            },
        )
    return vision_json(read(target)["reply"])


def review(folder, state, cues, actors, legend):
    prompt = (
        "带声连续看片，只抄实际听到的中文，不读屏幕内字幕。按听到的每个短句分行，即使同一人物连续说两句也逐句写。"
        "记说话人外观，听者/背影/配乐不能算说者。找不到嘴或声音依据用?。不给台本或实际轮序。人物外观编号"
        + json.dumps(legend, ensure_ascii=False)
        + '。输出 JSON {"turns":[{"heard":"原话","who":"外观编号或?",'
        '"visible":"据以归属的画面与动作"}]}。'
    )

    def one(pair):
        idx, group = pair
        a = group[0]["speech"][0] // 1600
        b = (group[-1]["speech"][1] + 1599) // 1600
        clip = folder / f"block-{idx}.mp4"

        def run():
            ff(
                "-i",
                state["film"],
                "-vf",
                f"trim=start_frame={a}:end_frame={b},setpts=PTS-STARTPTS,scale=640:360",
                "-af",
                f"atrim=start_sample={a * 1600}:end_sample={b * 1600},asetpts=PTS-STARTPTS",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                "-crf",
                "19",
                "-c:a",
                "aac",
                clip,
            )
            result = watch(folder, f"listen-{idx}", clip, prompt, 12)
            turns = result.get("turns", []) if isinstance(result, dict) else result
            if not isinstance(turns, list):
                raise ValueError("Invalid audiovisual review")
            for row in turns:
                if not isinstance(row.get("heard"), str):
                    raise ValueError("Missing heard words")
                if row.get("who") not in legend:
                    row["who"] = "?"
            return dict(
                out=[a, b], turns=turns, clauses=attribute(group, turns, actors)
            )

        return event(
            folder,
            "listen_without_script",
            dict(media=state["sha"], frames=[a, b], prompt=prompt),
            run,
        )

    with ThreadPoolExecutor(3) as ex:
        observations = list(ex.map(one, enumerate(blocks(cues))))
    return dict(
        blocks=observations, clauses=combine(x["clauses"] for x in observations)
    )


def inspect_source(folder, key, row, legend, cache):
    source, _ = native_asset(cache, row)
    prompt = (
        "观看这个原始素材窗口。遮挡、进食、画外字幕、同框、背影不能单独证明谁在说话。按画面实际变化分段。返回可连续剪入的说话或反应段。"
        "报告正对/侧对镜头且最像发声的一人、谁在听、嘴是否真的有动作。仅写看清的外观。"
        "给说者脸部中心相对全画面的小数坐标 x,y（范围0至1），用于收紧主体。对特写请区分主动开口与静止听者。"
        "区间用窗口内秒数，end不含末帧；单人的听者可写?。每个窗口最多6段。"
        "人物外观编号"
        + json.dumps(legend, ensure_ascii=False)
        + f"。窗口长{row['frames'] / 30:.3f}秒。"
        '输出JSON {"spans":[{"start":0,"end":1,"speaker":"编号或?","listener":"编号或?",'
        '"x":0.5,"y":0.5,"kind":"stable或action","visible":"实际发生的嘴部、手势、景别、视线"}]}。'
    )
    receipt = folder / (key.replace(":", "_") + ".json")
    if receipt.is_file():
        return read(receipt)
    directory = folder / key.replace(":", "_")
    directory.mkdir(parents=True, exist_ok=True)
    film = directory / "source.mp4"
    ff(
        "-i",
        source,
        "-vf",
        "scale=640:360",
        "-an",
        "-c:v",
        "libx264",
        "-threads",
        "1",
        "-crf",
        "19",
        film,
    )
    result = watch(directory, "audition", film, prompt, 8)
    from math import ceil, floor

    spans = []
    for v in result.get("spans", []) if isinstance(result, dict) else result:
        if not isinstance(v, dict):
            continue
        try:
            a = max(0, ceil(float(v["start"]) * 30))
            b = min(row["frames"], floor(float(v["end"]) * 30))
            x, y = float(v["x"]), float(v["y"])
            if a >= b or not (0 <= x <= 1 and 0 <= y <= 1):
                continue
            spans.append(
                dict(
                    a=a,
                    b=b,
                    speaker=v["speaker"] if v["speaker"] in legend else "?",
                    listener=v.get("listener", "?"),
                    center=[x, y],
                    kind=v.get("kind", "action"),
                    visible=str(v["visible"])[:170],
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    write_json(receipt, spans)
    return spans
