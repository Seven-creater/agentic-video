"""Idempotent bridge to configured production and blinded readout models."""

import base64
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError


def decision_messages(current, history):
    if not history:
        return [current]
    return [
        {"role": "user", "content": "以下是此前操作和执行回执，供下一次剪辑决策核对。"},
        *history,
        current,
    ]


@contextmanager
def provider_slot(folder, count):
    """Limit simultaneous dispatches across processes sharing this provider bridge."""
    if count < 1:
        raise ValueError("provider concurrency must be positive")
    folder.mkdir(parents=True, exist_ok=True)
    while True:
        for index in range(count):
            with (folder / str(index)).open("a") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                yield
                return
        time.sleep(0.1)


def fits_inline(size):
    return 4 * ((size + 2) // 3) < 10_000_000


def worker():
    from omni_story.agent.recorded_edit import Decisions
    from omni_story.api import QwenAPI
    from omni_story.library.question_first import http_post
    from omni_story.library.state import write_json

    req = json.load(sys.stdin)
    key = req["key"]
    if req.get("engine") not in ("glm", "qwen"):
        raise ValueError("unsupported engine")
    if not re.fullmatch("[a-zA-Z0-9_-]+", key):
        raise ValueError("invalid request id")
    root = Path(os.environ.get("MONTAGE_WORKER_HOME", Path(__file__).resolve().parent))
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
                    client = Decisions(folder, cfg)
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
                        "model": client.model,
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
                            client.url,
                            {
                                "Authorization": "Bearer " + client.key,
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
                    os.environ["DASHSCOPE_API_KEY"] = json.loads(
                        cfg.with_name("credentials.json").read_text()
                    )["DASHSCOPE_API_KEY"]
                    client = QwenAPI()
                    if not getattr(
                        client, "temporary_upload", False
                    ) and not fits_inline(files[0].stat().st_size):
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


class ProviderRejected(RuntimeError):
    """A reply was recorded from the provider; replaying the same key will return it again."""


class MediaInputRejected(ProviderRejected):
    """A recorded provider rejection of this media input."""


def provider_rejection(error, media):
    detail = error.get("message", "")
    if media and str(error.get("code")) == "400" and isinstance(detail, str):
        try:
            body = json.loads(detail)
        except ValueError:
            body = {}
        cause = body.get("error", {}) if isinstance(body, dict) else {}
        if (
            isinstance(cause, dict)
            and str(cause.get("code")) == "1210"
            and re.search(
                r"视频|图片|图像|video|image", str(cause.get("message")), re.IGNORECASE
            )
        ):
            return MediaInputRejected(str(error)[:650])
    return ProviderRejected(str(error)[:650])


class Gateway:
    def __init__(self, root):
        from omni_story.app.infrastructure.request_budget import RequestBudget

        self.budgets = {}
        root.mkdir(parents=True, exist_ok=True)
        with (root / "request-namespace").open("a+") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.seek(0)
            self.namespace = stream.read().strip()
            if not self.namespace:
                self.namespace = uuid.uuid4().hex
                stream.write(self.namespace)
                stream.flush()
                os.fsync(stream.fileno())
        self.batch_budget = None
        if os.environ.get("MONTAGE_BATCH_DB"):
            self.batch_budget = RequestBudget(
                Path(os.environ["MONTAGE_BATCH_DB"]),
                "all",
                int(os.environ["MONTAGE_BATCH_CALLS"]),
                int(os.environ["MONTAGE_BATCH_TOKENS"]),
            )
        self.case_budget = None
        if os.environ.get("MONTAGE_CASE_DB"):
            self.case_budget = RequestBudget(
                Path(os.environ["MONTAGE_CASE_DB"]),
                "case",
                int(os.environ["MONTAGE_CASE_CALLS"]),
                int(os.environ["MONTAGE_CASE_TOKENS"]),
            )
        self.root = root
        self.judge_budget = self.batch_budget
        if os.environ.get("MONTAGE_JUDGE_BATCH_DB"):
            self.judge_budget = RequestBudget(
                Path(os.environ["MONTAGE_JUDGE_BATCH_DB"]),
                "evaluation",
                int(os.environ["MONTAGE_JUDGE_BATCH_CALLS"]),
                int(os.environ["MONTAGE_JUDGE_BATCH_TOKENS"]),
            )
        self.configure_transport()
        self.uploaded = set()
        self.lock = threading.Lock()
        self.slots = threading.Semaphore(3)

    def configure_transport(self):
        self.remote = os.environ["MONTAGE_SSH"]
        self.sync = os.environ["MONTAGE_SYNC"]
        self.host = os.environ["MONTAGE_HOST"]
        self.dest = os.environ["MONTAGE_REMOTE_DIR"]

    def set_budget(self, prefix, calls, tokens):
        from omni_story.app.infrastructure.request_budget import (
            RATE_LIMITED,
            RequestBudget,
            response_status,
        )

        self.root.mkdir(exist_ok=True, parents=True)
        budget = RequestBudget(self.root / "budget.sqlite", prefix, calls, tokens)
        self.budgets[prefix] = budget
        for reply in (self.root / "ledger").glob(prefix + "*/response*.json"):
            action = reply.parent.name
            if any(
                action.startswith(other) and len(other) > len(prefix)
                for other in self.budgets
            ):
                continue
            suffix = reply.stem[len("response") :]
            request = reply.with_name("request" + suffix + ".json")
            if not request.exists():
                continue
            req = json.loads(request.read_text())
            response = json.loads(reply.read_text())["response"]
            usage = (response.get("usage") or {}).get("total_tokens")
            status = response_status(response)
            budget.restore(req["key"], usage, tokens, status)
            if status == RATE_LIMITED:
                upstream = (
                    (self.case_budget, self.batch_budget)
                    if req["engine"] in ("glm", "openai")
                    else (self.judge_budget,)
                )
                for account in (budget, *upstream):
                    if account:
                        account.settle(req["key"], usage, status)

    def call(self, key, engine, prompt, media=(), tools=(), limit=1500, history=()):
        from contextlib import ExitStack

        if engine == "qwen" and (
            len(media) != 1 or Path(media[0]).suffix.lower() != ".mp4" or tools
        ):
            raise ValueError("Qwen 评测接口要求单个 MP4 附件且无工具；未发出请求")
        folder = self.root / "ledger" / key
        folder.mkdir(parents=True, exist_ok=True)
        with ExitStack() as stack:
            lock = stack.enter_context((folder / "request.lock").open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX)
            if engine == "qwen" and (
                not (folder / "request.json").exists()
                or (
                    (folder / "not-sent.json").exists()
                    and not (folder / "response.json").exists()
                )
            ):
                size = Path(media[0]).stat().st_size
                if not fits_inline(size):
                    from omni_story.app.infrastructure.media import save

                    save(
                        folder / "not-sent.json",
                        {
                            "key": self.namespace + "-" + key,
                            "sent": False,
                            "reason": "inline_video_exceeds_existing_10mb_contract",
                            "bytes": size,
                        },
                    )
                    raise MediaInputRejected(
                        "inline_video_exceeds_existing_10mb_contract before dispatch"
                    )
            return self._send(key, engine, prompt, media, tools, limit, history)

    def upload_media(self, file, name, folder):
        from omni_story.app.infrastructure.media import save

        # This stage has not sent a model request. Content-addressed uploads can be retried.
        record = folder / ("upload-" + name + ".json")
        argv = [
            self.sync,
            str(file.resolve(strict=True)),
            self.host + ":" + self.dest + "/media/" + name,
        ]
        for attempt in range(1, 4):
            try:
                subprocess.run(argv, check=True, capture_output=True, timeout=120)
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as err:
                transient = isinstance(
                    err, subprocess.TimeoutExpired
                ) or err.returncode in (10, 12, 30, 35, 255)
                save(
                    record,
                    {
                        "media": name,
                        "attempts": attempt,
                        "status": "upload_failed",
                        "model_request_sent": False,
                        "retryable": transient,
                    },
                )
                if not transient or attempt == 3:
                    raise RuntimeError(
                        f"upload_failed before model dispatch: {name}"
                    ) from err
                time.sleep(attempt)
            else:
                if record.exists():
                    save(
                        record,
                        {
                            "media": name,
                            "attempts": attempt,
                            "status": "upload_recovered",
                            "model_request_sent": False,
                        },
                    )
                return

    def _send(self, key, engine, prompt, media, tools, limit, history):
        from omni_story.app.infrastructure.media import read, save, sha

        folder = self.root / "ledger" / key
        folder.mkdir(parents=True, exist_ok=True)
        batch_budget = self.judge_budget if engine == "qwen" else self.batch_budget
        names = []
        for f in media:
            name = sha(f) + f.suffix
            names.append(name)
            with self.lock:
                if (
                    name not in self.uploaded
                    and not (folder / "response.json").exists()
                ):
                    self.upload_media(f, name, folder)
                    self.uploaded.add(name)
        for n in range(4):
            suffix = "" if n == 0 else "-retry" + str(n)
            req = {
                "key": self.namespace + "-" + key + suffix,
                "engine": engine,
                "prompt": prompt,
                "tools": list(tools),
                "media": names,
                "max_tokens": limit,
            }
            if history:
                req["history"] = list(history)
            budget = next(
                (
                    self.budgets[p]
                    for p in sorted(self.budgets, key=len, reverse=True)
                    if key.startswith(p)
                ),
                None,
            )
            request = folder / ("request" + suffix + ".json")
            result = folder / ("response" + suffix + ".json")
            previous_unknown = (
                request.exists()
                and not (folder / ("not-sent" + suffix + ".json")).exists()
            )
            if request.exists():
                recorded = read(request)
                if recorded["key"] == key + suffix:
                    req["key"] = recorded[
                        "key"
                    ]  # carry an existing receipt across upgrades
                if recorded != req:
                    raise ValueError(
                        "idempotency_conflict: local request inputs changed: " + key
                    )
            else:
                save(request, req)
            if not result.exists():
                accounts = [
                    b
                    for b in (
                        budget,
                        self.case_budget if engine == "glm" else None,
                        batch_budget,
                    )
                    if b
                ]
                unsent = folder / ("not-sent" + suffix + ".json")
                if accounts:
                    # Text byte bound and a conservative media allowance; unresolved attempts keep the reservation.
                    from omni_story.app.infrastructure.media import inspect

                    media_allowance = 0
                    for path in media:
                        if path.suffix == ".mp4":
                            stream = next(
                                s for s in inspect(path) if s["codec_type"] == "video"
                            )
                            media_allowance += max(
                                2048, int(float(stream["duration"]) * 1024) + 2048
                            )
                        else:
                            media_allowance += 4096
                    estimate = (
                        len(
                            json.dumps(
                                [prompt, tools, history], ensure_ascii=False
                            ).encode()
                        )
                        + media_allowance
                        + limit
                        + 512
                    )
                    from omni_story.app.infrastructure.request_budget import (
                        BudgetExceeded,
                    )

                    try:
                        reserved = []
                        for account in accounts:
                            try:
                                account.reserve(req["key"], estimate)
                                reserved.append(account)
                            except BudgetExceeded:
                                if not previous_unknown:
                                    for previous in reserved:
                                        previous.cancel_unsent(req["key"])
                                raise
                    except BudgetExceeded as error:
                        if not previous_unknown:
                            save(
                                unsent,
                                {
                                    "key": req["key"],
                                    "sent": False,
                                    "reason": str(error),
                                },
                            )
                        else:
                            save(
                                folder / ("recovery-blocked" + suffix + ".json"),
                                {"key": req["key"], "sent": None, "reason": str(error)},
                            )

                        raise
                unsent.unlink(missing_ok=True)
                with self.slots:
                    import shlex

                    package = os.environ.get(
                        "MONTAGE_REMOTE_PACKAGE", "../firstcut_transfer_1130/branch/src"
                    )
                    interpreter = os.environ.get(
                        "MONTAGE_REMOTE_PYTHON", "../../.venv/bin/python"
                    )
                    python = shlex.quote(interpreter)
                    command = (
                        f"if cd {shlex.quote(self.dest)} && command -v {python} >/dev/null && test -r model_request.py; "
                        f"then PYTHONPATH={shlex.quote(package)} exec {python} model_request.py; "
                        "else echo bridge_preflight_failed >&2; exit 78; fi"
                    )
                    transport = folder / ("transport" + suffix + ".json")
                    payload = json.dumps(req, ensure_ascii=False)
                    for transport_attempt in range(1, 4):
                        # The remote worker locks the exact request key and checks its payload
                        # signature before sending anything to the provider.
                        try:
                            run = subprocess.run(
                                [self.remote, command],
                                input=payload,
                                capture_output=True,
                                text=True,
                                timeout=480,
                            )
                        except subprocess.TimeoutExpired:
                            note, retryable = "response timeout", True
                        else:
                            if not run.returncode:
                                try:
                                    envelope = json.loads(run.stdout)
                                    if not isinstance(envelope.get("response"), dict):
                                        raise ValueError("missing response envelope")
                                except (AttributeError, ValueError):
                                    note, retryable = "unreadable bridge response", True
                                else:
                                    save(result, envelope)
                                    break
                            elif (
                                run.returncode == 78
                                and run.stderr.strip().endswith(
                                    "bridge_preflight_failed"
                                )
                                and not previous_unknown
                            ):
                                for account in accounts:
                                    account.cancel_unsent(req["key"])
                                save(
                                    folder / ("not-sent" + suffix + ".json"),
                                    {
                                        "key": req["key"],
                                        "sent": False,
                                        "reason": "bridge_preflight_failed",
                                    },
                                )
                                save(
                                    transport,
                                    {
                                        "wire_key": req["key"],
                                        "status": "bridge_preflight_failed",
                                    },
                                )
                                raise RuntimeError(
                                    "bridge_preflight_failed before model dispatch"
                                )
                            else:
                                note = run.stderr[-700:]
                                if (
                                    "provider_unknown:" in note
                                    or "idempotency_conflict:" in note
                                ):
                                    raise RuntimeError(note)
                                retryable = run.returncode == 255
                        previous_unknown = True
                        save(
                            folder / ("transport" + suffix + ".json"),
                            {
                                "wire_key": req["key"],
                                "attempt": transport_attempt,
                                "retryable": retryable,
                                "status": "reply_unknown",
                            },
                        )
                        if not retryable or transport_attempt == 3:
                            raise RuntimeError(f"provider_unknown {req['key']}: {note}")
                        time.sleep(transport_attempt)
                    transport = folder / ("transport" + suffix + ".json")
                    if transport.exists():
                        save(
                            transport,
                            {
                                "wire_key": req["key"],
                                "attempt": transport_attempt,
                                "status": "same_key_recovered",
                            },
                        )
            from omni_story.app.infrastructure.request_budget import response_status

            response = read(result)["response"]
            for account in (
                budget,
                self.case_budget if engine == "glm" else None,
                batch_budget,
            ):
                if not account:
                    continue
                usage = (response.get("usage") or {}).get("total_tokens")
                account.settle(
                    req["key"],
                    usage,
                    response_status(response),
                )
            if response.get("choices"):
                expected = {"glm": "glm-5.3-flash", "qwen": "qwen3.8-omni-flash"}[
                    engine
                ]
                if (
                    response.get("model") != expected
                    or type((response.get("usage") or {}).get("total_tokens"))
                    is not int
                ):
                    raise ValueError(
                        "provider response model or token receipt mismatch"
                    )
                return response
            error = response.get("error", {})
            if str(error.get("code")) not in ("429", "1302", "1305"):
                raise provider_rejection(error, media)
            time.sleep(2 * (n + 1))
        raise RuntimeError("provider throttling persisted")


if __name__ == "__main__":
    worker()
