import asyncio
import hashlib

import pytest

from app import policy
from app.agents import launch, shortlist
from app.agents import pricereq as pa
from app.errors import PriceRequestDecided, PriceRequestInvalid
from app.metrics import apply_levers, build_base
from app.schemas import Claim, Evidence, SourceRef
from app.verify import _is_claimed, numbers_in, verify_all


@pytest.fixture(autouse=True)
def fresh():
    pa.reset_state()
    yield
    pa.reset_state()
    policy.reset()


def check(quote, value, metric, price_list=None, key="GW-01"):
    req = pa.Request("PR-S001", "E006", pa._today(), "v", "s", quote, price_list or quote, "price_list.txt")
    source = "price_list" if price_list else "email.txt"
    claim = Claim(
        id="t", text="t", value=value, metric=metric, unit="units" if metric == "price_req_period" else "inr", origin="model_extraction",
        source_ref=SourceRef(file=f"price_requests/{req.id}/{source}", key=key),
        evidence=Evidence(raw_value=quote, parser_version="1", sha256=hashlib.sha256(req.text_for(source).encode()).hexdigest()),
    )
    return pa.check_claim(claim, req).status == "verified"


def test_quote_reads_are_exact():
    claim = Claim(id="t", text="t", value=0.23, metric="commit_margin_pct", unit="pct", origin="model_extraction", source_ref=SourceRef(file="f", key="k"))
    assert not _is_claimed(claim, 22.0) and _is_claimed(claim, 23.0)


def test_cost_is_bound_to_role_and_sku():
    q = "GW-01: 100 to 115"
    assert check(q, 100, "price_req_old_cost") and check(q, 115, "price_req_new_cost")
    assert not check(q, 115, "price_req_old_cost") and not check(q, 100, "price_req_new_cost")
    assert not check(q, 115, "price_req_new_cost", key="GW-02")
    assert check("new rate 115 (was 100)", 115, "price_req_new_cost")
    assert not check("1,500 to 1,600", 500, "price_req_old_cost") and check("1,500 to 1,600", 1500, "price_req_old_cost")


def test_word_numbers_scales_and_periods():
    assert numbers_in("Forty five days") == [45.0]
    assert numbers_in("1.5 lakh or 5k") == [150000.0, 5000.0]
    assert not check("every 3 months", 30, "price_req_period")
    assert check("1,500 units/month", 30, "price_req_period")


def test_concurrent_approve_and_reject_only_one_wins():
    async def both():
        req = pa.get_request("PR-001")
        return await asyncio.gather(
            pa.decide(req, "approve", "head_of_category", None, None), pa.decide(req, "reject", "head_of_category", None, None), return_exceptions=True
        )

    results = asyncio.run(both())
    assert sum(isinstance(r, PriceRequestDecided) for r in results) == 1


def test_submitted_inbox_is_capped():
    for _ in range(pa.MAX_SUBMITTED):
        pa.submit("E001", "hi", "", "v", "s", None)
    with pytest.raises(PriceRequestInvalid):
        pa.submit("E001", "hi", "", "v", "s", None)


def test_po_allocates_the_moq_over_the_overridden_shortlist():
    lever = apply_levers(build_base("V001"))
    rejected = next(s for s in lever.skus if s.verdict == "reject" and s.cost is not None)
    skus = [*(s for s in lever.skus if s.verdict in {"list", "negotiate"}), rejected]
    skus = sorted(skus, key=lambda s: lever.skus.index(s))
    chosen = shortlist.allocate(skus, lever.summary.moq)
    terms = {k: {"value": 0, "source": "application"} for k in launch.NEGOTIATE_TO_TERMS}
    po, claims = launch.build_po("V001", 0, lever.summary.moq, chosen, terms, "2026-10-27")
    assert sum(line["units"] for line in po["lines"]) == lever.summary.moq and rejected.code in {line["code"] for line in po["lines"]}
    assert verify_all(claims).rejected == 0


def test_a_dropped_line_needs_a_higher_tier():
    policy.save_overrides({"verifier": {"max_self_corrections": 0}})
    _a, ev = asyncio.run(pa.evaluate(pa.get_request("PR-003")))
    assert ev.approval.tier.role != "category_executive" and any("NP-02" in r for r in ev.approval.reasons)


def test_floor_met_only_with_support_is_said():
    _a, ev = asyncio.run(pa.evaluate(pa.get_request("PR-001")))
    for r in ev.lines:
        if r.new_margin_pct < min(r.floor_margin_pct, r.current_margin_pct) - 1e-6 and r.decision == "accept":
            assert "only with the vendor's support" in r.why and "stays at or above" not in " ".join(r.reasons)
