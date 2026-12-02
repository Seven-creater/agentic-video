"""Let the decision model observe actual video through its own endpoint."""

import base64
import hashlib
import json
import time
from pathlib import Path
from urllib.error import HTTPError

from omni_story.library.contracts import parse_model_json
from omni_story.library.question_first import http_post
from omni_story.library.state import write_json

from .recorded_edit import read
from .session import digest
from .source_frames import ff, native_asset


def observe(client, folder, media, question, validate):
    folder.mkdir(parents=True, exist_ok=True)
    video = Path(media).read_bytes()
    signature = digest([client.model, hashlib.sha256(video).hexdigest(), question])
    key = folder / "observation-input.json"
    header = {
        "model": client.model,
        "video_sha256": hashlib.sha256(video).hexdigest(),
        "prompt": question,
        "signature": signature,
    }
    if key.exists() and read(key) != header:
        raise ValueError("视觉输入发生变化，请新开运行目录")
    write_json(key, header)
    block = {
        "type": "video_url",
        "video_url": {
            "url": "data:video/mp4;base64," + base64.b64encode(video).decode()
        },
    }
    budget = 3500
    error = ""
    for index in range(4):
        receipt = folder / f"vision-{index}.json"
        if not receipt.exists():
            stamp = receipt.with_suffix(".sent")
            with stamp.open("x") as f:
                json.dump(
                    {
                        "signature": signature,
                        "attempt": index,
                        "max_tokens": budget,
                        "correction": error,
                    },
                    f,
                )
            message = [block, {"type": "text", "text": question + error}]
            try:
                response = http_post(
                    client.url,
                    {
                        "Authorization": "Bearer " + client.key,
                        "Content-Type": "application/json",
                    },
                    {
                        "model": client.model,
                        "messages": [{"role": "user", "content": message}],
                        "temperature": 0.2,
                        "max_tokens": budget,
                        "thinking": {"type": "disabled"},
                        "response_format": {"type": "json_object"},
                    },
                )
            except HTTPError as exc:
                response = {"error": {"code": exc.code}}
            for choice in response.get("choices", []):
                choice.get("message", {}).pop("reasoning_content", None)
            write_json(receipt, response)
        response = read(receipt)
        if response.get("error"):
            code = str(response["error"].get("code"))
            if code in {"429", "1302", "1305"}:
                time.sleep(2**index)
                continue
            raise RuntimeError(f"GLM video request failed: {code}")
        if response.get("model") != client.model:
            raise ValueError("制作端模型不一致")
        choice = response["choices"][0]
        try:
            value = validate(parse_model_json(choice["message"].get("content") or ""))
        except (KeyError, ValueError, TypeError, IndexError) as exc:
            error = "\n上一份输出未通过格式校验：" + str(exc)[:350]
            write_json(folder / f"invalid-{index}.json", {"error": error})
            if choice.get("finish_reason") == "length":
                budget = min(budget * 2, 14000)
            continue
        write_json(folder / "observed.json", value)
        return value
    raise ValueError("GLM 视觉观察未获得可用回执")


def window_observation(client, folder, key, row, cast, cache):
    source, _ = native_asset(cache, row)
    window = folder / key.replace(":", "_")
    window.mkdir(parents=True, exist_ok=True)
    clip = window / "source.mp4"
    if not clip.exists():
        ff(
            "-i",
            source,
            "-vf",
            "scale=480:270",
            "-an",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-crf",
            "21",
            clip,
        )
    legend = {
        f"P{i}": (name, appearance)
        for i, (name, appearance) in enumerate(cast.items(), 1)
    }
    appearances = {k: v[1] for k, v in legend.items()}
    question = (
        "直接看这段无声原画。按可辨镜头分段，列出真实看清的说听朝向、动作、谁主动张嘴，"
        "分清进食及反应，不能确认写?。人物只可用给出的外观编号或?。当地帧按30fps，起点含、终点不含，"
        f"窗口共{row['frames']}帧。不用等分，不凭同框推断说话。最多6段，用 JSON 对象 "
        '{"spans":[{"a":0,"b":12,"speaker":"P1或?","listener":"P2或?",'
        '"kind":"stable或action","visible":"具体画面依据"}]}。无法确认可返回空数组。外观图例：'
        + json.dumps(appearances, ensure_ascii=False)
    )

    def validate(value):
        raw = value["spans"]
        if not isinstance(raw, list) or len(raw) > 6:
            raise ValueError("spans 应是最多6段的数组")
        spans = []
        for v in raw:
            a, b = v["a"], v["b"]
            if (
                type(a) is not int
                or type(b) is not int
                or not 0 <= a < b <= row["frames"]
            ):
                raise ValueError(f"区间必须满足 0≤a<b≤{row['frames']}")
            if v["kind"] not in ("stable", "action"):
                raise ValueError("kind只能取stable或action")
            if not isinstance(v["visible"], str) or not v["visible"].strip():
                raise ValueError("需填写实际可见依据")
            spans.append(
                {
                    "a": a,
                    "b": b,
                    "kind": v["kind"],
                    "visible": v["visible"],
                    "speaker": legend.get(v["speaker"], ("?",))[0],
                    "listener": legend.get(v["listener"], ("?",))[0],
                }
            )
        return spans

    return observe(client, window, clip, question, validate)
