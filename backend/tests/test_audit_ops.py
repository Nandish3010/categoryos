from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.ops import api as ops_api
from app.ops import outbox
from app.ops.dates import resolve_eta


@pytest.fixture
def client():
    ops_api.reset()
    with TestClient(app) as c:
        yield c
    ops_api.reset()


def _draft():
    return outbox.put({"id": "DR-T", "kind": "t", "body": "Hello", "figures": [{"status": "rejected", "shown": "999"}]})


def test_a_blocked_edit_leaves_the_draft_untouched(client):
    _draft()
    with pytest.raises(outbox.DraftBlocked):
        outbox.approve("DR-T", "We owe 999")
    d = outbox.get("DR-T")
    assert (d["body"], d["edited"], d["status"]) == ("Hello", False, "pending")


def test_an_oversized_edit_is_refused(client):
    _draft()
    assert client.post("/api/ops/outbox/DR-T/approve", json={"body": "x" * 10_001}).status_code == 422
    assert outbox.get("DR-T")["status"] == "pending"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/ops/impact"),
        ("post", "/api/ops/catalog/fixes/x/approve"),
        ("post", "/api/ops/catalog/fixes/x/reject"),
        ("post", "/api/ops/catalog/bulk-approve"),
        ("post", "/api/ops/catalog/bulk-reject"),
        ("post", "/api/ops/inventory-health/actions/x/approve"),
        ("post", "/api/ops/price-watch/actions/x/approve"),
        ("post", "/api/ops/promotions/payday/approve"),
        ("post", "/api/ops/promotions/payday/reject"),
    ],
)
def test_live_mode_needs_the_key_where_a_model_can_run(client, monkeypatch, method, path):
    monkeypatch.setattr(settings, "model_mode", "live")
    monkeypatch.setattr(settings, "model_api_key", "test-key")
    monkeypatch.setattr(settings, "live_stages", "")
    monkeypatch.setattr(settings, "demo_key", "k")
    r = getattr(client, method)(path, **({"json": {}} if method == "post" else {}))
    assert r.status_code == 403


def test_round_the_clock_alone_is_no_date():
    assert resolve_eta("we are on it 24/7", date(2026, 10, 26)) is None
