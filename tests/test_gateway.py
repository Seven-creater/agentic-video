"""Provider accounting, idempotency and transport failures on the production path."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.infrastructure import model_gateway as model_request
from app.infrastructure.media import read
from app.infrastructure.model_gateway import Gateway
from app.infrastructure.request_budget import BudgetExceeded, RequestBudget
from eval import qwen as api


def test_provider_slot_released_on_worker_death(tmp_path):
    from app.infrastructure.model_gateway import provider_slot

    code = (
        "from pathlib import Path; from app.infrastructure.model_gateway import provider_slot; import sys,time\n"
        "with provider_slot(Path(sys.argv[1]),1):\n print('locked',flush=True); time.sleep(60)"
    )
    p = subprocess.Popen(
        [sys.executable, "-c", code, str(tmp_path)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert p.stdout.readline().strip() == "locked"
        import fcntl

        with (tmp_path / "0").open("a") as handle:
            with pytest.raises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        p.kill()
        p.wait(timeout=5)
    with provider_slot(tmp_path, 1):
        pass


def test_bridge_start_failure_refunds_only_proven_unsent(tmp_path, monkeypatch):

    for k in ("MONTAGE_SSH", "MONTAGE_SYNC", "MONTAGE_HOST", "MONTAGE_REMOTE_DIR"):
        monkeypatch.setenv(k, "fixture")
    for k in ("MONTAGE_BATCH_DB", "MONTAGE_CASE_DB", "MONTAGE_JUDGE_BATCH_DB"):
        monkeypatch.delenv(k, raising=False)
    gateway = model_request.Gateway(tmp_path)
    gateway.set_budget("edit-", 3, 30000)
    rc = SimpleNamespace(returncode=78, stderr="bridge_preflight_failed", stdout="")
    monkeypatch.setattr(model_request.subprocess, "run", lambda *a, **kw: rc)
    with pytest.raises(RuntimeError, match="before model dispatch"):
        gateway.call("edit-1", "glm", "question")
    record = tmp_path / "ledger/edit-1/not-sent.json"
    assert read(record)["sent"] is False
    assert gateway.budgets["edit-"].snapshot()["remaining_requests"] == 3
    # A crashed earlier sender could have reached the provider before leaving a receipt.
    record.unlink()
    with pytest.raises(RuntimeError, match="provider_unknown"):
        gateway.call("edit-1", "glm", "question")
    assert not record.exists()
    assert gateway.budgets["edit-"].snapshot()["remaining_requests"] == 2
    from app.infrastructure.request_budget import BudgetExceeded, RequestBudget

    gateway.case_budget = RequestBudget(tmp_path / "new-scope.sqlite", "case", 1, 1)
    with pytest.raises(BudgetExceeded):
        gateway.call("edit-1", "glm", "question")
    assert not record.exists()
    assert read(record.with_name("recovery-blocked.json"))["sent"] is None
    assert gateway.budgets["edit-"].snapshot()["remaining_requests"] == 2


def test_unreadable_transport_reuses_key_and_reservation(tmp_path, monkeypatch):

    for k in ("MONTAGE_SSH", "MONTAGE_SYNC", "MONTAGE_HOST", "MONTAGE_REMOTE_DIR"):
        monkeypatch.setenv(k, "fixture")
    for k in ("MONTAGE_BATCH_DB", "MONTAGE_CASE_DB", "MONTAGE_JUDGE_BATCH_DB"):
        monkeypatch.delenv(k, raising=False)
    sent = []

    def send(*args, **kwargs):
        sent.append(json.loads(kwargs["input"])["key"])
        return SimpleNamespace(
            returncode=0,
            stdout="{"
            if len(sent) == 1
            else json.dumps(
                {
                    "response": {
                        "model": "glm-5.3-flash",
                        "usage": {"total_tokens": 18},
                        "choices": [{"message": {"content": "ok"}}],
                    }
                }
            ),
        )

    monkeypatch.setattr(model_request.subprocess, "run", send)
    monkeypatch.setattr(model_request.time, "sleep", lambda _: None)
    g = model_request.Gateway(tmp_path)
    g.set_budget("edit-", 3, 30000)
    assert g.call("edit-1", "glm", "question")["usage"]["total_tokens"] == 18
    assert len(sent) == 2 and len(set(sent)) == 1
    assert g.budgets["edit-"].snapshot()["remaining_requests"] == 2


def test_same_key_scoped_to_run_and_unknown_prevents_double_charge(
    tmp_path, monkeypatch
):

    for k in ["MONTAGE_SSH", "MONTAGE_SYNC", "MONTAGE_HOST", "MONTAGE_REMOTE_DIR"]:
        monkeypatch.setenv(k, "stub")
    monkeypatch.setenv("MONTAGE_BATCH_DB", str(tmp_path / "all.sqlite"))
    monkeypatch.setenv("MONTAGE_BATCH_CALLS", "2")
    monkeypatch.setenv("MONTAGE_BATCH_TOKENS", "30000")
    monkeypatch.delenv("MONTAGE_JUDGE_BATCH_DB", raising=False)
    sent = []

    def send(*a, **kw):
        sent.append(json.loads(kw["input"])["key"])
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "response": {
                        "model": "glm-5.3-flash",
                        "usage": {"total_tokens": 11},
                        "choices": [{"message": {"content": "ok"}}],
                    }
                }
            ),
        )

    monkeypatch.setattr(model_request.subprocess, "run", send)
    for film in ["a", "a", "b"]:
        g = Gateway(tmp_path / film)
        g.set_budget("mouth-", 4, 10000)
        g.call("mouth-reference", "glm", film)
    assert len(sent) == len(set(sent)) == 2
    g = Gateway(tmp_path / "c")
    g.set_budget("mouth-", 4, 10000)
    with pytest.raises(BudgetExceeded):
        g.call("mouth-reference", "glm", "c")
    assert len(sent) == 2 and g.budgets["mouth-"].snapshot()["remaining_requests"] == 4


def test_retry_media_before_provider_dispatch(tmp_path, monkeypatch):
    import subprocess

    for key in ["MONTAGE_SSH", "MONTAGE_SYNC", "MONTAGE_HOST", "MONTAGE_REMOTE_DIR"]:
        monkeypatch.setenv(key, "test")
    gate = Gateway(tmp_path)
    file = tmp_path / "frame.jpg"
    file.write_bytes(b"pic")
    attempts = []

    def send(*args, **kw):
        attempts.append(args)
        if len(attempts) == 1:
            raise subprocess.CalledProcessError(255, ["sync"])

    monkeypatch.setattr(model_request.subprocess, "run", send)
    monkeypatch.setattr(model_request.time, "sleep", lambda _: None)
    gate.upload_media(file, "pic.jpg", tmp_path)
    receipt = json.loads((tmp_path / "upload-pic.jpg.json").read_text())
    assert (
        receipt["attempts"] == 2
        and receipt["status"] == "upload_recovered"
        and not receipt["model_request_sent"]
    )
    assert not list(tmp_path.glob("**/request.json"))


def test_transport_retry_checks_identical_remote_receipt(tmp_path, monkeypatch):

    for k in ("MONTAGE_SSH", "MONTAGE_SYNC", "MONTAGE_HOST", "MONTAGE_REMOTE_DIR"):
        monkeypatch.setenv(k, "mock")
    for k in ("MONTAGE_BATCH_DB", "MONTAGE_JUDGE_BATCH_DB"):
        monkeypatch.delenv(k, raising=False)
    keys = []

    def wire(*args, **kw):
        keys.append(kw["input"])
        if len(keys) == 1:
            return SimpleNamespace(returncode=255, stderr="connection closed")
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "response": {
                        "model": "glm-5.3-flash",
                        "usage": {"total_tokens": 30},
                        "choices": [{"message": {"content": "ack"}}],
                    }
                }
            ),
        )

    monkeypatch.setattr(model_request.subprocess, "run", wire)
    monkeypatch.setattr(model_request.time, "sleep", lambda s: None)
    gw = Gateway(tmp_path)
    gw.set_budget("tag", 1, 12000)
    assert gw.call("tag", "glm", "test") == gw.call("tag", "glm", "test")
    assert len(keys) == 2 and keys[0] == keys[1]
    assert gw.budgets["tag"].snapshot()["known_tokens"] == 30
    assert (
        json.loads((tmp_path / "ledger/tag/transport.json").read_text())["status"]
        == "same_key_recovered"
    )


def test_case_allocation_preserves_calls_for_dialogue_and_unspent_for_other_film(
    tmp_path, monkeypatch
):
    import json
    from types import SimpleNamespace

    from app.infrastructure.model_gateway import Gateway
    from app.infrastructure.request_budget import BudgetExceeded

    for k in ("MONTAGE_SSH", "MONTAGE_SYNC", "MONTAGE_HOST", "MONTAGE_REMOTE_DIR"):
        monkeypatch.setenv(k, "stub")
    monkeypatch.setenv("MONTAGE_BATCH_DB", str(tmp_path / "batch.db"))
    monkeypatch.setenv("MONTAGE_BATCH_CALLS", "3")
    monkeypatch.setenv("MONTAGE_BATCH_TOKENS", "60000")
    monkeypatch.setenv("MONTAGE_CASE_DB", str(tmp_path / "film1.db"))
    monkeypatch.setenv("MONTAGE_CASE_CALLS", "1")
    monkeypatch.setenv("MONTAGE_CASE_TOKENS", "30000")
    sent = []

    def send(*args, **kw):
        sent.append(json.loads(kw["input"])["key"])
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "response": {
                        "model": "glm-5.3-flash",
                        "usage": {"total_tokens": 17},
                        "choices": [{"message": {"content": "ok"}}],
                    }
                }
            ),
        )

    monkeypatch.setattr(model_request.subprocess, "run", send)
    g = Gateway(tmp_path / "edit")
    g.call("first", "glm", "draft")
    with pytest.raises(BudgetExceeded):
        g.call("second", "glm", "new request")
    assert g.batch_budget.snapshot()["remaining_requests"] == 2
    monkeypatch.setenv("MONTAGE_CASE_CALLS", "2")
    g = Gateway(tmp_path / "speech")
    g.call("line", "glm", "watch line")
    g.call("line", "glm", "watch line")
    monkeypatch.setenv("MONTAGE_CASE_DB", str(tmp_path / "film2.db"))
    Gateway(tmp_path / "next").call("first", "glm", "draft")
    assert len(sent) == len(set(sent)) == 3


def test_authoritative_throttle_reconciles_three_budgets_without_refunding_calls(
    tmp_path, monkeypatch
):
    import json

    from app.infrastructure.model_gateway import Gateway
    from app.infrastructure.request_budget import (
        RATE_LIMITED,
        RequestBudget,
        response_status,
    )

    for name in ("MONTAGE_SSH", "MONTAGE_SYNC", "MONTAGE_HOST", "MONTAGE_REMOTE_DIR"):
        monkeypatch.setenv(name, "stub")
    for name in ("CASE", "BATCH"):
        monkeypatch.setenv(f"MONTAGE_{name}_DB", str(tmp_path / (name + ".db")))
        monkeypatch.setenv(f"MONTAGE_{name}_CALLS", "2")
        monkeypatch.setenv(f"MONTAGE_{name}_TOKENS", "100")
    gw = Gateway(tmp_path / "selection")
    stage = RequestBudget(gw.root / "budget.sqlite", "handoff-", 2, 100)
    for budget in (stage, gw.case_budget, gw.batch_budget):
        budget.reserve("attempt", 90)
        budget.settle("attempt", None, "unknown_usage")
    error = {"error": {"code": 429, "message": json.dumps({"error": {"code": "1302"}})}}
    folder = gw.root / "ledger/handoff-page"
    folder.mkdir(parents=True)
    (folder / "request.json").write_text(
        json.dumps({"key": "attempt", "engine": "glm"})
    )
    (folder / "response.json").write_text(json.dumps({"response": error}))
    gw.set_budget("handoff-", 2, 100)
    gw.set_budget("handoff-", 2, 100)
    for budget in (stage, gw.case_budget, gw.batch_budget):
        snap = budget.snapshot()
        assert (snap["remaining_requests"], snap["remaining_unreserved_tokens"]) == (
            1,
            100,
        )
        assert (snap["unsettled_requests"], snap["rate_limited_requests"]) == (0, 1)
        with budget.connect() as db:
            assert db.execute(
                "SELECT used,status FROM attempts WHERE key='attempt'"
            ).fetchone() == (None, RATE_LIMITED)
    assert (
        response_status({"error": {"code": 429, "message": "gateway error"}})
        == "unknown_usage"
    )
    assert response_status({**error, "usage": {"total_tokens": 7}}) == "received"


def test_budget_concurrent_admission_and_pending_cost(tmp_path):
    budget = RequestBudget(tmp_path / "db", "session", 24, 10000)
    for i in range(23):
        budget.reserve(str(i), 20)
        budget.settle(str(i), 10, "received")

    def take(key):
        try:
            budget.reserve(key, 200)
            return True
        except BudgetExceeded:
            return False

    with ThreadPoolExecutor(3) as pool:
        assert sum(pool.map(take, ["retry", "child", "other"])) == 1
    with budget.connect() as db:
        assert db.execute(
            "select count(*),sum(used is null) from attempts"
        ).fetchone() == (24, 1)


def test_only_media_specific_provider_error_is_handled_as_local_observation():
    from app.infrastructure.model_gateway import (
        MediaInputRejected,
        ProviderRejected,
        provider_rejection,
    )

    error = {
        "code": 400,
        "message": '{"error":{"code":"1210","message":"视频输入格式/解析错误"}}',
    }
    assert isinstance(provider_rejection(error, ["clip.mp4"]), MediaInputRejected)
    for other, media in [
        (error, []),
        ({**error, "code": 401}, ["clip.mp4"]),
        ({"code": 400, "message": "bad schema"}, ["clip.mp4"]),
    ]:
        assert type(provider_rejection(other, media)) is ProviderRejected


def test_timeout_preserves_redacted_headers_and_partial_evidence_without_retry(
    tmp_path, monkeypatch
):
    calls = []
    key = "synthetic-private-key"

    def failed(argv, **kw):
        calls.append(argv)
        assert key not in repr(argv)
        header = Path(argv[argv.index("--dump-header") + 1])
        header.write_text("HTTP/1.1 200 OK\nx-request-id: actual-request-123\n")
        return SimpleNamespace(
            returncode=28,
            stdout=b'{"partial":\n200',
            stderr=(
                "timeout " + key + " https://a.aliyuncs.com/?Signature=secret"
            ).encode(),
        )

    monkeypatch.setattr(api.subprocess, "run", failed)
    with pytest.raises(api.APITransportError) as caught:
        api.curl_json("curl", "https://example.test", key, "POST", dict(text="hello"))
    error = caught.value
    assert len(calls) == 1 and error.response is None
    assert (
        error.evidence["http_status"] == 200
        and error.evidence["request_id"] == "actual-request-123"
    )
    assert not error.evidence["complete_json"]
    assert key not in json.dumps(error.evidence) and "Signature=" not in json.dumps(
        error.evidence
    )
    assert not Path(calls[0][calls[0].index("--dump-header") + 1]).exists()
