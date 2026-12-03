"""Verify the deployed worker protocol with no provider traffic."""

import hashlib
import io
import json

import pytest

from app import worker
from eval import qwen


@pytest.mark.parametrize("engine", ["glm", "qwen"])
def test_dispatch_and_reentry(engine, tmp_path, monkeypatch, capsys):
    media = tmp_path / "media"
    media.mkdir()
    raw = b"local media fixture"
    name = hashlib.sha256(raw).hexdigest() + ".mp4"
    (media / name).write_bytes(raw)
    monkeypatch.setenv("MONTAGE_WORKER_HOME", str(tmp_path))
    monkeypatch.setenv("MONTAGE_PROVIDER_SLOT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("Z_AI_API_KEY", "offline")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "offline")

    calls = []
    answer = {
        "choices": [{"message": {"content": "{}", "reasoning_content": "unused"}}],
        "usage": {"total_tokens": 5},
    }

    def post(url, headers, payload):
        assert url == "https://open.bigmodel.cn/api/coding/paas/v4/chat/completions"
        calls.append(payload)
        return answer

    def curl(_curl, _endpoint, _key, method, payload):
        assert method == "POST"
        calls.append(payload)
        return {"body_text": json.dumps(answer)}

    monkeypatch.setattr(worker, "http_post", post)
    monkeypatch.setattr(qwen, "curl_json", curl)
    req = {
        "engine": engine,
        "key": "fixture01",
        "media": [name],
        "prompt": "JSON",
        "tools": [],
        "history": [],
        "max_tokens": 100,
    }

    def run():
        monkeypatch.setattr(worker.sys, "stdin", io.StringIO(json.dumps(req)))
        worker.main()
        return json.loads(capsys.readouterr().out)

    first = run()
    assert run() == first and len(calls) == 1
    assert "reasoning_content" not in first["response"]["choices"][0]["message"]
    assert calls[0]["model"] == (
        "glm-5.3-flash" if engine == "glm" else "qwen3.8-omni-flash"
    )
    assert calls[0]["max_tokens"] == 100
    assert any(p["type"] == "video_url" for p in calls[0]["messages"][0]["content"])
    req["prompt"] = "different"
    with pytest.raises(RuntimeError, match="idempotency_conflict"):
        run()
    assert len(calls) == 1
