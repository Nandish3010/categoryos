import asyncio

import pytest
from fastapi.testclient import TestClient

from app import ledger, llm, main, runner
from app.config import settings
from app.errors import SpendCapExceeded, StageNotReviewable


@pytest.fixture
def client():
    with TestClient(main.app) as c:
        yield c


def _live(monkeypatch):
    monkeypatch.setattr(settings, "model_mode", "live")
    monkeypatch.setattr(settings, "model_api_key", "test-key")
    monkeypatch.setattr(settings, "demo_key", "secret")


def test_query_vendor_id_does_not_skip_the_demo_key(client, monkeypatch):
    _live(monkeypatch)
    res = client.post("/api/price-requests?vendor_id=U-aaaaaaaa", json={"vendor_id": "E001", "email": "x"})
    assert res.json()["code"] == "demo_key_required"


def test_approve_needs_the_demo_key_when_live(client, monkeypatch):
    run_id = client.post("/api/vendors/V001/runs").json()["run_id"]
    monkeypatch.setattr(main, "any_live", lambda: True)  # the run itself stays mock
    res = client.post(f"/api/runs/{run_id}/stages/research/approve", json={"metrics_hash": "x"})
    assert res.json()["code"] == "demo_key_required"


def test_anonymous_run_starts_are_rate_limited(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_min", 1)
    assert client.post("/api/vendors/V001/runs").status_code == 202
    assert client.post("/api/vendors/V001/runs").json()["code"] == "rate_limited"


@pytest.mark.parametrize("path", ["/api/price-requests", "/api/uploads"])
def test_body_cap_holds_without_content_length(client, monkeypatch, path):
    monkeypatch.setattr(main, "MAX_BODY", 100)
    monkeypatch.setattr(main, "MAX_UPLOAD_BODY", 100)
    kind = "application/json" if path.endswith("requests") else "multipart/form-data; boundary=b"
    chunks = iter([b"--b\r\n" + b"x" * 80, b"x" * 80])  # an iterator body is sent chunked
    res = client.post(path, content=chunks, headers={"Content-Type": kind, "Origin": "http://localhost:3000"})
    assert (res.status_code, res.json()["code"]) == (413, "upload_too_large")
    assert res.headers["access-control-allow-origin"] == "http://localhost:3000"


def test_concurrent_approves_start_the_next_phase_once(monkeypatch):
    async def go():
        started, release = [], asyncio.Event()

        async def slow(run_id, stage, metrics_hash):
            started.append(stage)
            await release.wait()

        monkeypatch.setattr(runner, "_approve", slow)
        first = asyncio.create_task(runner.approve("r", "research", "h"))
        await asyncio.sleep(0)
        with pytest.raises(StageNotReviewable):
            await runner.approve("r", "research", "h")
        release.set()
        await first
        await runner.approve("r", "research", "h")  # released afterwards
        assert started == ["research", "research"]

    asyncio.run(go())


def test_parallel_calls_cannot_all_pass_the_spend_cap(monkeypatch):
    async def go():
        _live(monkeypatch)
        monkeypatch.setattr(settings, "max_spend_usd", 0.001)
        release = asyncio.Event()

        async def fake_live(*args, **kwargs):
            await release.wait()
            raise RuntimeError("provider failed")

        monkeypatch.setattr(llm, "_live", fake_live)
        calls = [asyncio.create_task(llm.call("intake", [], task="t")) for _ in range(3)]
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(*calls, return_exceptions=True)
        assert sorted(type(r).__name__ for r in results) == ["RuntimeError", SpendCapExceeded.__name__, SpendCapExceeded.__name__]
        ledger.check_budget()  # the failed call released its hold

    asyncio.run(go())
