"""Shared JSON and native call loop. Keep raw drafts out of published state."""

import fcntl
import json
from contextlib import contextmanager

from app.infrastructure.media import save
from app.tools.contracts import (
    Rejected,
    parse_record,
)


@contextmanager
def run_lock(folder):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "run.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def checked_json(
    gateway, key, prompt, check, media=(), limit=1800, attempts=3, repair_context=None
):
    feedback = ""
    for attempt in range(attempts):
        tag = key if not attempt else f"{key}-fix{attempt}"
        answer = gateway.call(tag, "glm", prompt + feedback, media, limit=limit)
        choice = answer["choices"][0]
        try:
            value = parse_record(choice)
            if check and check(value) is False:
                raise ValueError("参数没有通过该任务的范围或字段检查")
            return value
        except (ValueError, KeyError, TypeError) as error:
            raw = choice["message"].get("content") or ""
            feedback = "\n未执行。上次草稿 " + raw + "\n错误 " + str(error)
            if choice.get("finish_reason") == "length":
                feedback = (
                    "\n上次输出截断，未发表。各项依据请只写一句，限于请求的区间与字段。"
                )
            if repair_context and isinstance(error, Rejected):
                scoped = repair_context(value, error)
                if scoped:
                    prompt = scoped
            save(
                gateway.root / "ledger" / tag / "rejected.json",
                {
                    "draft": raw,
                    "error": str(error),
                    "finish_reason": choice.get("finish_reason"),
                },
            )
    raise ValueError(key + feedback[-650:])


def fn(name, description, properties, optional=()):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": [key for key in properties if key not in optional],
                "additionalProperties": False,
            },
        },
    }
