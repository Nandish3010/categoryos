"""Spend ledger: price table, atomic JSON persistence, budget checks."""

import json
import logging
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app import persist, scope
from app.config import settings
from app.errors import PublicBudgetExhausted, SpendCapExceeded

log = logging.getLogger("categoryos.ledger")

# USD per 1M tokens: (input, cached input, output)
_SPARK = (1.25, 0.15, 4.25)
_CONTRIB = (0.10, 0.002, 0.20)
TOKEN_PRICES: dict[str, tuple[float, float, float]] = {
    "muse-spark-1.1": _SPARK,
    "muse-spark-1.2": _SPARK,
    "muse-spark-1.3": _SPARK,
    "muse-spark-1.1-contributor": _CONTRIB,
    "muse-spark-1.2-contributor": _CONTRIB,
    "muse-spark-1.3-contributor": _CONTRIB,
    # Published price: $4 per 1M input tokens, $20 per 1M output tokens. The cached-input rate is our own assumption.
    "muse-wonder-1.0": (4.00, 0.20, 20.00),
    # TODO: Baseten open-weight pricing is not known yet; counted as $0 until confirmed.
    "muse-spark-open": (0.0, 0.0, 0.0),
    "meta-models/muse-spark-open": (0.0, 0.0, 0.0),
}
PER_IMAGE_USD = {"muse-image-1.0": 0.01, "sam-3.1": 2.50 / 1000}
PER_HOUR_USD = {"muse-voice-transcribe-1.0": 0.18}

_lock = threading.Lock()
# Estimated cost of model calls in flight: "" counts against the global cap, "public" against the public budget,
# "public:<ip>" / "sandbox:<ip>" against one address. In memory: one process serves the API.
_held: dict[str, float] = {}


def _empty() -> dict[str, Any]:
    return {"total_usd": 0.0, "calls": 0, "by_model": {}}


def price(model: str, usage: dict[str, float]) -> float:
    """Cost in USD for one call. usage keys: input_tokens, cached_tokens, output_tokens, images, hours."""
    if model in PER_IMAGE_USD:
        return PER_IMAGE_USD[model] * usage.get("images", 1)
    if model in PER_HOUR_USD:
        return PER_HOUR_USD[model] * usage.get("hours", 0)
    rates = TOKEN_PRICES.get(model)
    if rates is None:
        log.warning("no price for model %r; charging muse-spark-1.3 rates", model)
        rates = _SPARK
    cached = usage.get("cached_tokens", 0)
    fresh = max(usage.get("input_tokens", 0) - cached, 0)
    return (fresh * rates[0] + cached * rates[1] + usage.get("output_tokens", 0) * rates[2]) / 1_000_000


def read() -> dict[str, Any]:
    path = Path(settings.ledger_path)
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return _empty()


def total_usd() -> float:
    return float(read().get("total_usd", 0.0))


def record(model: str, usage: dict[str, float]) -> float:
    cost = price(model, usage)
    path = Path(settings.ledger_path)
    with _lock:
        data = read()
        data["total_usd"] = round(float(data.get("total_usd", 0.0)) + cost, 8)
        data["calls"] = int(data.get("calls", 0)) + 1
        entry = data["by_model"].setdefault(model, {"calls": 0, "usd": 0.0})
        entry["calls"] += 1
        entry["usd"] = round(entry["usd"] + cost, 8)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        os.replace(tmp, path)
    persist.notify()
    from app import public_live, sandbox_budget  # late: both import this module

    sc = scope.current()
    pc = public_live.current()
    if sc is not None and sc.ip_key:
        if sc.public:
            public_live.charge(sc.ip_key, cost)  # public live budget (no demo key)
        else:
            sandbox_budget.charge(sc.ip_key, cost)  # sandbox vendors: charge the caller's per-IP bucket too
    elif pc is not None:
        public_live.charge(pc.ip_key, cost)
    return cost


def _bucket() -> tuple[bool, str]:
    """(public, ip_key) of the per-address budget the current context spends from; ip_key "" when there is none."""
    from app import public_live

    sc = scope.current()
    pc = public_live.current()
    if sc is not None and sc.ip_key:
        return sc.public, sc.ip_key
    return (True, pc.ip_key) if pc is not None else (False, "")


def check_budget() -> None:
    from app import public_live, sandbox_budget

    public, ip = _bucket()
    if ip and public:
        public_live.check(ip)
        if _held.get("public", 0.0) >= public_live.remaining_total() or _held.get(f"public:{ip}", 0.0) >= public_live.remaining_ip(ip):
            raise PublicBudgetExhausted(cause="Calls already running use up what is left of the public live budget")
    elif ip:
        sandbox_budget.check(ip)
        if _held.get(f"sandbox:{ip}", 0.0) >= sandbox_budget.remaining(ip):
            raise SpendCapExceeded("Your free model budget for sandbox vendors is used up", cause="Calls already running use up what is left of it today")
    spent = total_usd() + _held.get("", 0.0)
    if spent >= settings.max_spend_usd:
        raise SpendCapExceeded(
            cause=f"Recorded and in-flight spend ${spent:.2f} is at or above MAX_SPEND_USD (${settings.max_spend_usd:.2f})"
        )
    if spent >= settings.warn_spend_usd:
        log.warning("spend $%.2f is at or above the warning threshold $%.2f", spent, settings.warn_spend_usd)


@contextmanager
def reserve(usd: float) -> Iterator[None]:
    """check_budget, then hold ``usd`` until the call ends, so parallel calls cannot all pass the same check. The real
    cost is added by record() as responses arrive; the hold is dropped on success and failure alike."""
    check_budget()
    public, ip = _bucket()
    keys = [""]
    if ip:
        keys += ["public", f"public:{ip}"] if public else [f"sandbox:{ip}"]
    for key in keys:
        _held[key] = _held.get(key, 0.0) + usd
    try:
        yield
    finally:
        for key in keys:
            _held[key] -= usd
            if _held[key] <= 1e-12:
                del _held[key]
