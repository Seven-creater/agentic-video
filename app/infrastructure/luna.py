"""Scoped OpenAI production adapter. Qwen evaluation runs in a separate process."""

import base64
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw

from .media import inspect, read, save, sha
from .model_gateway import Gateway as Base
from .model_gateway import decision_messages, provider_slot
from .request_budget import BudgetExceeded

MODEL = "gpt-6-luna"
CAPTION = "媒体输入说明：本制作模型只能接收画面与文字。视频以标注相对时间的连续抽帧图提供；原配音依照逐句时钟固定。历史工具回执中的有音轨指文件属性。只能依据可见帧及已知对白判断，不可声称亲耳听过。"


def make_board(path, out):
    cap = cv2.VideoCapture(str(path))
    try:
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = float(cap.get(cv2.CAP_PROP_FPS))
        if not n or not fps:
            raise ValueError("unreadable video")
        ids = np.unique(
            np.linspace(0, n - 1, min(n, 24, max(2, round(n / fps * 4))), dtype=int)
        ).tolist()
        w, h, cols = 320, 180, 4
        view = Image.new(
            "RGB", (cols * w, ((len(ids) + cols - 1) // cols) * (h + 22)), "#242424"
        )
        draw = ImageDraw.Draw(view)
        for j, i in enumerate(ids):
            cap.set(cv2.CAP_PROP_POS_FRAMES, i)
            ok, frame = cap.read()
            if not ok:
                raise ValueError("failed decoding visual evidence")
            im = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            im.thumbnail((w, h))
            x = j % cols * w
            y = j // cols * (h + 22)
            view.paste(im, (x, y))
            draw.text((x + 4, y + h), f"{i / fps:.2f}s", fill="white")
        view.save(out, quality=88)
        return ids
    finally:
        cap.release()


def digest(obj):
    return hashlib.sha256(
        json.dumps(obj, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class LunaGateway(Base):
    def configure_transport(self):
        self.api_key = os.environ.get("OPENAI_API_KEY")
        self.slot_dir = (
            Path(
                os.environ.get(
                    "MONTAGE_PROVIDER_SLOT_DIR",
                    Path.home() / ".cache" / "agentic-video" / "provider-slots",
                )
            )
            / MODEL
        )

    def _send(self, key, engine, prompt, media, tools, limit, history):
        if engine != "glm":
            raise RuntimeError("wrong production model or credential unavailable")
        folder = self.root / "ledger" / key
        content = []
        attachments = []
        allowance = 0
        for j, file in enumerate(media):
            p = Path(file)
            suffix = p.suffix.lower()
            v = {"original": sha(p), "name": p.name}
            if suffix == ".mp4":
                target = folder / f"visual-{j}.jpg"
                v["frames"] = make_board(p, target)
                p = target
                allowance += max(
                    2048,
                    int(
                        float(
                            next(
                                st["duration"]
                                for st in inspect(file)
                                if st["codec_type"] == "video"
                            )
                        )
                        * 1024
                    )
                    + 2048,
                )
            else:
                allowance += 4096
            raw = p.read_bytes()
            v["sent_hash"] = hashlib.sha256(raw).hexdigest()
            attachments.append(v)
            mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
            content.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{mime};base64," + base64.b64encode(raw).decode(),
                        "detail": "high",
                    },
                }
            )
        # Make the modality change explicit on all edit/observation requests, including later text-only turns.
        note = CAPTION if (media or tools) else ""
        actual = prompt + ("\n" + note if note else "")
        if not tools:
            actual += "\nReturn one JSON object."
        content.append({"type": "text", "text": actual})
        messages = decision_messages(
            {"role": "user", "content": content if media else actual}, list(history)
        )
        payload = {
            "model": MODEL,
            "messages": messages,
            "reasoning_effort": "none",
            "max_completion_tokens": limit,
        }
        if tools:
            payload.update(tools=tools, tool_choice="auto")
        else:
            payload["response_format"] = {"type": "json_object"}
        # Summaries keep the exact prompts, attached file hashes and native response IDs.
        req = {
            "key": self.namespace + "-" + key,
            "model": MODEL,
            "engine": "openai",
            "prompt": actual,
            "history": list(history),
            "tools": list(tools),
            "max_tokens": limit,
            "media": attachments,
            "wire_sha": digest(payload),
        }
        rp = folder / "request.json"
        sent = folder / "sent.json"
        reply = folder / "response.json"
        if rp.exists() and read(rp) != req:
            if sent.exists() or reply.exists():
                raise RuntimeError("model request conflict after dispatch")
        save(rp, req)
        if reply.exists():
            obj = read(reply)["response"]
            if "error" in obj:
                raise RuntimeError("provider refused " + str(obj["error"])[:200])
            if not str(obj.get("model", "")).startswith(MODEL):
                raise RuntimeError("wrong returned model")
            return obj
        if sent.exists():
            raise RuntimeError(
                "unknown dispatched outcome; manual receipt reconciliation required"
            )
        if not self.api_key:
            raise RuntimeError("Set OPENAI_API_KEY for a new Luna request")
        longest = next(
            (
                x
                for x in sorted(self.budgets, key=len, reverse=True)
                if key.startswith(x)
            ),
            None,
        )
        accounts = [
            x
            for x in [self.budgets.get(longest), self.case_budget, self.batch_budget]
            if x
        ]
        estimate = (
            len(
                json.dumps(
                    [prompt, list(tools), list(history)], ensure_ascii=False
                ).encode()
            )
            + allowance
            + limit
            + 512
        )
        reserved = []
        try:
            for account in accounts:
                account.reserve(req["key"], estimate)
                reserved.append(account)
        except BudgetExceeded as e:
            for account in reserved:
                account.cancel_unsent(req["key"])
            save(folder / "not-sent.json", {"sent": False, "reason": str(e)})
            raise
        with provider_slot(
            self.slot_dir, int(os.environ.get("MONTAGE_PROVIDER_CONCURRENCY", "3"))
        ):
            wire = urllib.request.Request(
                "https://api.openai.com/v1/chat/completions",
                data=json.dumps(payload).encode(),
                headers={
                    "Authorization": "Bearer " + self.api_key,
                    "Content-Type": "application/json",
                },
            )
            started = time.time()
            save(sent, {"time": started, "wire_sha": req["wire_sha"]})
            try:
                with urllib.request.build_opener(NoRedirect()).open(
                    wire, timeout=170
                ) as fp:
                    obj = json.load(fp)
                    rid = fp.headers.get("x-request-id")
            except urllib.error.HTTPError as e:
                rid = e.headers.get("x-request-id")
                try:
                    err = json.loads(e.read())["error"]
                    message = str(err.get("message", "")).replace(
                        self.api_key, "[redacted]"
                    )
                except Exception:
                    err = {}
                    message = ""
                # Sensitive credentials may be partially echoed on an authentication error.
                if e.code in (401, 403):
                    message = "authentication or access refused"
                obj = {
                    "error": {
                        "status": e.code,
                        "code": err.get("code"),
                        "message": message[:300],
                    }
                }
            save(
                reply,
                {
                    "response": obj,
                    "seconds": round(time.time() - started, 3),
                    "request_id": rid,
                    "wire_sha": req["wire_sha"],
                    "message_roles": [m["role"] for m in messages],
                },
            )
            usage = obj.get("usage", {}).get("total_tokens")
            for a in accounts:
                a.settle(
                    req["key"],
                    usage,
                    "received" if usage is not None else "unknown_usage",
                )
            if "error" in obj:
                raise RuntimeError("provider refused " + str(obj["error"]))
            if not str(obj.get("model", "")).startswith(MODEL):
                raise RuntimeError("wrong returned model")
            return obj
