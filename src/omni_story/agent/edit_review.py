"""Blind observations of rendered dialogue, without the script or the source catalog."""

import json
from pathlib import Path

from omni_story.api import QwenAPI
from omni_story.library.contracts import parse_model_json
from omni_story.library.media import sha256_file
from omni_story.library.state import write_json

from . import media
from .session import digest

MASK = [{"x": 0.08, "y": 0.80, "w": 0.84, "h": 0.19}]
SILENT = """作为首次看片的观众，只看无声无字幕的表演。按成片秒数描述各角色外观、共同物、谁主动、对方怎样回应、开头到结尾发生什么变化。区分确实看见与推测。不要给剪辑者补故事。"""
SOUND = """首次看这条带声无字幕的短片，按实际听到的不同声音逐轮记下短句或关键词、出现时间，以及此时在画面里谁说、谁听、是否有回答或回避。请明确声音与画面相符或相抵的一处，并说明结尾；不确定就标不明。绝不能根据画面猜台词。"""
RUBRIC = """返回 JSON，包含 account（中文，带时间的实际观察），heard（按顺序听到的原话短语数组，无声填空），scores（四个整数）。place 表示人物和共同任务可辨，handoff 表示能辨认互动双方、交接或有意的沉默，turn 表示双方关系或态度的变化能由前因后果读出，fit 表示声音与表演相符。每项 0=不清楚或矛盾，1=部分清楚，2=有连续的具体证据。无声的 fit 填 null。不要因为猜出地点就给交接或变化满分。"""


def observe(folder, film, silent, *, independent=False):
    folder, film = Path(folder), Path(film)
    folder.mkdir(parents=True, exist_ok=True)
    prompt = (SILENT if silent else SOUND) + RUBRIC
    if independent:
        prompt = "独立交付盲看。请用你自己的观察复述这段戏，忽略全部画中文字。" + prompt
    key = digest([sha256_file(film), prompt, silent, MASK])
    item = folder / key
    item.mkdir(exist_ok=True)
    out = item / "accepted.json"
    if out.exists():
        return json.loads(out.read_text())
    proxy = item / "clip.mp4"
    if not proxy.is_file():
        media.proxy(
            film, 0, media.duration(film), proxy, masks=MASK, silent=silent, fps=8
        )
    api = QwenAPI()
    for attempt in range(2):
        receipt = item / f"response-{attempt}.json"
        started = item / f"request-{attempt}.json"
        if not receipt.exists():
            if started.exists():
                raise RuntimeError(f"unconfirmed review request in {item}")
            write_json(
                started,
                {
                    "prompt": prompt,
                    "media_sha256": sha256_file(proxy),
                    "model": api.cfg["model"],
                    "silent": silent,
                },
            )
            response = api.request(prompt, media=proxy, fps=6, tokens=1700)
            body = json.loads(response["body_text"])
            write_json(receipt, {"status": response["http_status"], "body": body})
        reply = json.loads(receipt.read_text())
        if reply["status"] != 200:
            raise RuntimeError(
                f"review HTTP {reply['status']}: {str(reply['body'].get('error', {}))[:300]}"
            )
        try:
            val = parse_model_json(reply["body"]["choices"][0]["message"]["content"])
            if not val["account"] or not isinstance(val["heard"], list):
                raise ValueError("missing blind account")
            for name in ("place", "handoff", "turn", "fit"):
                if name == "fit" and silent:
                    val["scores"][name] = None
                elif val["scores"][name] not in (0, 1, 2):
                    raise ValueError("invalid blind score")
            if not silent and not val["heard"]:
                raise ValueError("audio was not recognized")
        except (ValueError, KeyError, TypeError) as exc:
            if attempt == 1:
                raise ValueError(f"unusable blind review: {item}") from exc
            continue
        write_json(out, val)
        return val
