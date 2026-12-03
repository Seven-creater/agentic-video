"""Execute one receipt-locked GLM or Qwen request on the model host."""

import base64
import fcntl
import hashlib
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path
from urllib.error import HTTPError

from app.infrastructure.model_gateway import (
    decision_messages,
    fits_inline,
    provider_slot,
)
from app.infrastructure.storage import write_json


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # 3xx 也不能导致自动重发。


def http_post(url, headers, payload):
    request = urllib.request.Request(
        url, json.dumps(payload).encode(), headers, method="POST"
    )
    with urllib.request.build_opener(NoRedirect()).open(
        request, timeout=180
    ) as response:
        return json.load(response)


def main():
    req = json.load(sys.stdin)
    key = req["key"]
    if req.get("engine") not in ("glm", "qwen"):
        raise ValueError("unsupported engine")
    if not re.fullmatch("[a-zA-Z0-9_-]+", key):
        raise ValueError("invalid request id")
    root = Path(os.environ["MONTAGE_WORKER_HOME"])
    cfg = Path(
        os.environ.get(
            "MONTAGE_SERVER_CONFIG", "/home/ubuntu/apps/agentic-video/server.json"
        )
    )
    folder = root / "receipts" / key
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        signature = hashlib.sha256(
            json.dumps(req, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        sent = folder / "sent"
        reply = folder / "response.json"
        if sent.exists():
            if sent.read_text() != signature:
                raise RuntimeError(
                    "idempotency_conflict: key reused with different request"
                )
            if not reply.exists():
                raise RuntimeError(
                    "provider_unknown: no response; reconcile before retrying"
                )
        else:
            slots = (
                Path(
                    os.environ.get("MONTAGE_PROVIDER_SLOT_DIR", root / "provider-slots")
                )
                / req["engine"]
            )
            with provider_slot(
                slots, int(os.environ.get("MONTAGE_PROVIDER_CONCURRENCY", 3))
            ):
                start = time.monotonic()
                files = [root / "media" / m for m in req["media"]]
                for f in files:
                    if hashlib.sha256(f.read_bytes()).hexdigest() != f.stem:
                        raise ValueError("uploaded media fingerprint mismatch")
                if req["engine"] == "glm":
                    key_value = (
                        os.environ.get("Z_AI_API_KEY")
                        or json.loads(cfg.with_name("credentials.json").read_text())[
                            "Z_AI_API_KEY"
                        ]
                    )
                    content = []
                    for f in files:
                        kind = "video" if f.suffix == ".mp4" else "image"
                        mime = "video/mp4" if kind == "video" else "image/jpeg"
                        url = (
                            "data:"
                            + mime
                            + ";base64,"
                            + base64.b64encode(f.read_bytes()).decode()
                        )
                        content.append(
                            {"type": kind + "_url", kind + "_url": {"url": url}}
                        )
                    content.append({"type": "text", "text": req["prompt"]})
                    payload = {
                        "model": "glm-5.3-flash",
                        "messages": decision_messages(
                            {
                                "role": "user",
                                "content": content if files else req["prompt"],
                            },
                            req.get("history", []),
                        ),
                        "temperature": 0.2,
                        "max_tokens": req["max_tokens"],
                        "thinking": {"type": "disabled"},
                    }
                    wire_roles = [m["role"] for m in payload["messages"]]
                    if req["tools"]:
                        payload.update(tools=req["tools"], tool_choice="auto")
                    else:
                        payload["response_format"] = {"type": "json_object"}
                    with sent.open("x") as f:
                        f.write(signature)
                    try:
                        answer = http_post(
                            "https://open.bigmodel.cn/api/coding/paas/v4/chat/completions",
                            {
                                "Authorization": "Bearer " + key_value,
                                "Content-Type": "application/json",
                            },
                            payload,
                        )
                    except HTTPError as e:
                        answer = {
                            "error": {
                                "code": e.code,
                                "message": e.read().decode(errors="replace")[:700],
                            }
                        }
                else:
                    assert (
                        len(files) == 1
                        and files[0].suffix == ".mp4"
                        and not req["tools"]
                    )
                    if not os.environ.get("DASHSCOPE_API_KEY"):
                        os.environ["DASHSCOPE_API_KEY"] = json.loads(
                            cfg.with_name("credentials.json").read_text()
                        )["DASHSCOPE_API_KEY"]
                    from eval.qwen import QwenAPI

                    client = QwenAPI()
                    if not fits_inline(files[0].stat().st_size):
                        print("bridge_preflight_failed", file=sys.stderr)
                        raise SystemExit(78)
                    with sent.open("x") as f:
                        f.write(signature)
                    answer = json.loads(
                        client.request(
                            req["prompt"],
                            media=files[0],
                            fps=8,
                            tokens=req["max_tokens"],
                        )["body_text"]
                    )
                for c in answer.get("choices", []):
                    c.get("message", {}).pop("reasoning_content", None)
                write_json(
                    reply,
                    {
                        "response": answer,
                        "seconds": round(time.monotonic() - start, 3),
                        "message_roles": wire_roles if req["engine"] == "glm" else None,
                    },
                )
        print(reply.read_text())


if __name__ == "__main__":
    main()
