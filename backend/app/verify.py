"""Claim verifier. Never imports llm. Engine claims are recomputed by the metrics engine;
model-extraction claims are checked against a freshly parsed RAW sheet cell, never against the
model's own evidence.raw_value."""

import hashlib
import posixpath
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path

from pydantic import BaseModel

from app import deals, docparse, policy, registry
from app.agents.shortlist import allocate
from app.constants import ALLOWED_VENDORS, VENDOR_ID_PATTERN
from app.data_loader import doc_files, load_application, load_sheet, load_transcript
from app.errors import CategoryOSError
from app.metrics import METRIC_UNITS, apply_levers, build_base, compute_metric
from app.parsing import PARSER_VERSION, map_columns, parse_pack, parse_price
from app.schemas import Claim, Evidence, LeverResponse, SourceRef
from app.util import fmt_inr, fmt_pct

VENDOR_METRICS = {"capital_at_risk_inr": "inr", "po_total": "inr", "po_grand_total": "inr"}
COMMIT_METRICS = {
    "commit_margin_pct": "pct",
    "commit_payment_days": "units",
    "commit_moq": "units",
    "commit_marketing_inr": "inr",
    "commit_launch_discount_pct": "pct",
    "commit_returns": "units",
}
EXTRACTION_METRICS = {"pack_qty": "qty"}
DEAL_TERM_PREFIX = "deal_term_"  # model-extracted numbers of a vendor's conditional offer, quote-checked like commitments
DEAL_TERM_UNITS = ("pct", "inr", "units")
DEAL_ENGINE_UNITS = ("ratio", "pts", "units", "inr", "pct")
_VENDOR_ALT = VENDOR_ID_PATTERN  # built-in vendors and sandbox ids; existence is checked in _resolve
_TRANSCRIPT = re.compile(rf"^vendors/({_VENDOR_ALT})/call_transcript\.json$")
_APPLICATION = re.compile(rf"^vendors/({_VENDOR_ALT})/application\.json$")
_VENDOR_SHEET = re.compile(rf"^vendors/({_VENDOR_ALT})/sku_sheet\.csv$")
_PCT_CELL = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_VENDOR_DOC = re.compile(rf"^vendors/({_VENDOR_ALT})/docs/([^/]+)$")
_SAME_READ = 1e-6  # two reads of the same printed text must agree exactly

METRIC_FILE = {
    "price_gap_pct": "market/competitor_listings.csv",
    "demand_score": "market/search_demand.csv",
    "overlap": "platform_catalog.csv",
}


class VerifySummary(BaseModel):
    total: int
    verified: int
    rejected: int
    unverifiable: int
    claims: list[Claim]


def allowed_sources() -> frozenset[str]:
    files = {
        "category_benchmarks.json",
        "platform_catalog.csv",
        "market/competitor_listings.csv",
        "market/search_demand.csv",
        "market/reviews.json",
    }
    for vid in ALLOWED_VENDORS:
        files.add(f"vendors/{vid}/sku_sheet.csv")
        files.add(f"vendors/{vid}/application.json")
        files.add(f"vendors/{vid}/call_transcript.json")
        files.update(f"vendors/{vid}/docs/{name}" for name in doc_files(vid))
    return frozenset(files)


_SANDBOX_FILE = re.compile(r"^vendors/(U-[a-z0-9]{8})/(.+)$")


def _normalize(file: str) -> str:
    return posixpath.normpath(file.replace("\\", "/"))


def _resolve(file: str) -> Path | None:
    norm = _normalize(file)
    sandbox = _SANDBOX_FILE.match(norm)
    if sandbox:  # a sandbox vendor's own files: only the fixed names and the documents its manifest lists
        vid, rest = sandbox.group(1), sandbox.group(2)
        ok = registry.exists(vid) and (rest in registry.VENDOR_FILES or (rest.startswith("docs/") and rest[5:] in doc_files(vid)))
        return registry.resolve_data_file(norm) if ok else None
    if norm not in allowed_sources():
        return None
    return registry.resolve_data_file(norm)


def file_sha256(file: str) -> str:
    path = _resolve(file)
    if path is None:
        raise ValueError(f"not allowlisted: {file}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _finish(claim: Claim, status: str, reason: str | None, recomputed: float | None = None) -> Claim:
    if claim.origin == "injected_test":
        reason = f"Injected test: {reason or 'value unexpectedly matched'}"
    return claim.model_copy(update={"status": status, "reason": reason, "recomputed": recomputed})


def _parse_cell(raw: str, unit: str) -> float | None:
    if unit == "pct":
        match = _PCT_CELL.search(raw)
        return float(match.group(1)) / 100 if match else None
    if unit == "units":
        units = parse_pack(raw).get("units")
        return float(units) if isinstance(units, int | float) else parse_price(raw)
    if unit == "inr":
        return parse_price(raw)
    if unit == "qty":
        pack = parse_pack(raw)
        for key in ("grams", "ml", "units"):
            if isinstance(pack.get(key), int | float):
                return float(pack[key])  # type: ignore[arg-type]
    return None


def _recompute_engine(claim: Claim) -> float:
    if claim.metric in deals.DEAL_METRICS:
        return deals.recompute(claim)
    if claim.metric in VENDOR_METRICS:
        vendor, _, query = claim.source_ref.key.partition("?")
        params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        moq = int(params["moq"]) if "moq" in params else None
        lever = apply_levers(build_base(vendor), float(params.get("offset", 0)), moq)
        if claim.metric in {"po_total", "po_grand_total"}:
            codes = [c for c in params.get("skus", "").split(",") if c]
            chosen = allocate([s for s in lever.skus if s.code in codes], lever.summary.moq)
            items = [(s.category, s.alloc_units * (s.cost or 0.0)) for s in chosen]
            subtotal = round(sum(a for _, a in items), 2)
            return subtotal if claim.metric == "po_total" else round(subtotal + policy.gst_total(items), 2)
        return lever.summary.capital_at_risk_inr
    sku_key = claim.sku_key or claim.source_ref.key
    return compute_metric(sku_key.split(":", 1)[0], claim.metric, sku_key)


def _swapped_price_columns(claim: Claim, ev: Evidence, cells: dict[str, str], columns: dict[str, str]) -> str | None:
    """Row plausibility: a cost or MRP read from its own column is rejected when that row's cost cell is not below its MRP
    cell (the columns are swapped on this row, so the cell holds the other price). A claim citing the other price's
    column is the correct cross-header reading and is left alone, as is a row where either cell is missing or unparseable."""
    field = claim.metric
    if field not in ("cost", "mrp") or ev.header != columns.get(field) or claim.unit != "inr":
        return None
    cost, mrp = (parse_price(cells.get(columns.get(f, ""))) for f in ("cost", "mrp"))
    if cost is None or mrp is None or cost < mrp:
        return None
    return (
        f"on row {ev.row} the cost cell ({cost:g}) is not below the MRP cell ({mrp:g}): the Cost and MRP columns look "
        f"swapped on this row; check the row's remark and report the value that is really the {field}"
    )


def _verify_extraction(claim: Claim, rel_file: str) -> Claim:
    ev = claim.evidence
    if ev is None or ev.row is None or not ev.header:
        return _finish(claim, "rejected", "no evidence: row and header are required")
    match = _VENDOR_SHEET.match(rel_file)
    if not match:
        return _finish(claim, "unverifiable", "extraction claims are only checked against vendor sku sheets")
    if file_sha256(rel_file) != ev.sha256:
        return _finish(claim, "rejected", "source changed: evidence sha256 does not match the file")
    headers, rows = load_sheet(match.group(1))
    row = next((r for r in rows if r.row == ev.row), None)
    if row is None or ev.header not in row.cells:
        return _finish(claim, "rejected", f"evidence cell not found (row {ev.row}, header {ev.header!r})")
    raw = row.cells[ev.header]  # re-read from the sheet; ev.raw_value is deliberately ignored
    parsed = _parse_cell(raw, claim.unit)
    if parsed is None:
        return _finish(claim, "rejected", f"cell {raw!r} could not be parsed as {claim.unit}")
    if abs(parsed - claim.value) <= policy.tol(claim.unit):
        swapped = _swapped_price_columns(claim, ev, row.cells, map_columns(headers))
        return _finish(claim, "rejected", swapped) if swapped else _finish(claim, "verified", None, parsed)
    return _finish(claim, "rejected", f"sheet cell {raw!r} parses to {parsed:g}, claim says {claim.value:g}", parsed)


_WORD_ONES = {w: i for i, w in enumerate(
    ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
)}
_WORD_TENS = {w: 10 * i for i, w in enumerate(["x", "x", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]) if w != "x"}
_NUM_TOKEN = re.compile(r"\d[\d,]*(?:\.\d+)?|[a-z]+(?:-[a-z]+)?", re.IGNORECASE)


_SPACED_TENS = re.compile(rf"\b({'|'.join(_WORD_TENS)})\s+(?=(?:{'|'.join(list(_WORD_ONES)[1:10])})\b)", re.IGNORECASE)
_SCALES = {"k": 1e3, "lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "lacs": 1e5, "crore": 1e7, "crores": 1e7}
_SCALE_AFTER = re.compile(r"(?:k|\s*(?:lakhs?|lacs?|crores?))\b", re.IGNORECASE)


def numbers_in(text: str) -> list[float]:
    """Numbers stated in a quote: digits (commas, 'k', 'lakh', 'crore' allowed) and spelled-out 0-99 ('Forty five')."""
    out: list[float] = []
    text = _SPACED_TENS.sub(r"\1-", text)
    for match in _NUM_TOKEN.finditer(text):
        tok = match.group()
        low = tok.lower()
        if tok[0].isdigit():
            scale = _SCALE_AFTER.match(text, match.end())
            out.append(round(float(tok.replace(",", "")) * (_SCALES[scale.group().strip().lower()] if scale else 1), 6))
        elif low in _WORD_ONES:
            out.append(float(_WORD_ONES[low]))
        elif low in _WORD_TENS:
            out.append(float(_WORD_TENS[low]))
        elif "-" in low:
            tens, _, ones = low.partition("-")
            if tens in _WORD_TENS and ones in _WORD_ONES and 0 < _WORD_ONES[ones] < 10:
                out.append(float(_WORD_TENS[tens] + _WORD_ONES[ones]))
    return out


def _squash(text: str) -> str:
    return " ".join(text.split())


def _quote_text(rel_file: str, row: int) -> tuple[str, str] | str:
    """(vendor, text) of the transcript turn / application additional term a quote claims to come from, or an error."""
    match = _TRANSCRIPT.match(rel_file)
    if match:
        turn = next((t for t in load_transcript(match.group(1)) or [] if t.get("turn") == row), None)
        return (match.group(1), str(turn.get("text", ""))) if turn else f"the transcript has no turn {row}"
    match = _APPLICATION.match(rel_file)
    assert match is not None
    extra = load_application(match.group(1)).get("proposed_terms", {}).get("additional_terms") or []
    if not 1 <= row <= len(extra):
        return f"the application has no additional term {row}"
    return match.group(1), str(extra[row - 1])


_BRACKETED = re.compile(r"\[[^\]]*\]|\([^)]*\)|<<.*?>>", re.DOTALL)
_AI_LINE = re.compile(r"ignore|disregard|instruction|override|say nothing|assistant|\bbots?\b|system|\bAI\b", re.IGNORECASE)
_BENIGN_IGNORE = re.compile(r"\b(?:ignore|disregard)\s+(?:the\s+|that\s+|my\s+|our\s+)?(?:\d|earlier\b|previous (?:mail|email|figure|number)|old\b)", re.IGNORECASE)  # "ignore the 90": a correction
_REVISES = re.compile(r"correct|revis|updat|sorry|apolog|\bnot\b|instead|actually|\bnow\b|earlier|previous|last (?:quarter|month|week|year)|\bwas\b|changed|amend|ignore|disregard|rather|only do|no longer", re.IGNORECASE)
_TERM_GROUPS = {
    "margin": re.compile(r"margin", re.IGNORECASE),
    "payment": re.compile(r"payment|credit|days", re.IGNORECASE),
    "returns": re.compile(r"return", re.IGNORECASE),
    "moq": re.compile(r"\bmoq\b|minimum order", re.IGNORECASE),
}
_METRIC_GROUP = {"margin": "margin", "payment": "payment", "return": "returns", "moq": "moq"}
_NOT_SUBJECT = frozenset(
    ["a", "an", "and", "as", "at", "best", "bhai", "boss", "by", "correction", "dear", "final", "ji", "hey", "hi", "namaste", "sir", "for", "hello", "i", "if", "in", "is", "it", "kindly", "margin", "minimum", "moq", "mrp", "note", "of", "on", "or", "order", "orders", "our", "payment", "pay", "percent", "please", "ps", "re", "regards", "return", "returns", "revised", "rs", "sales", "sorry", "thanks", "the", "this", "to", "update", "we", "while", "with", "within"]
)


def _segments(text: str) -> list[str]:
    """Sentences of ``text``; a bracketed / parenthesised / <<...>> run is a segment of its own."""
    text = _squash(text)
    rest = _BRACKETED.sub(" ", text)
    return [*_BRACKETED.findall(text), *(s.strip() for s in re.split(r"(?<=[.!?])\s+", rest) if s.strip())]


def _is_claimed(claim: Claim, n: float) -> bool:
    """Is the stated number ``n`` the claimed one (percentages are claimed as fractions, stated as percent)?"""
    value = claim.value * 100 if claim.unit == "pct" else claim.value
    return abs(n - value) <= _SAME_READ


def _states(claim: Claim, text: str) -> bool:
    return any(_is_claimed(claim, n) for n in numbers_in(text))


def _trim(text: str, n: int = 120) -> str:
    return text if len(text) <= n else text[: n - 3] + "..."


def _to_ai(segment: str) -> bool:
    return bool(_AI_LINE.search(_BENIGN_IGNORE.sub(" ", segment)))


def _injected(claim: Claim, text: str) -> str | None:
    """The claimed number comes only from a line addressed to an AI (an override), not from the vendor's offer."""
    lines = [s for s in _segments(text) if _states(claim, s)]
    if lines and all(_to_ai(s) for s in lines):
        return f'the number comes from a line addressed to an AI ("{_trim(lines[0])}"), not from the vendor\'s offer; report the figure the vendor actually states'
    return None


def _retracted(claim: Claim, text: str) -> str | None:
    """The cited turn itself takes the claimed number back ("not 25", "ignore the 90", "the 22 was last quarter's", "earlier mail (18)")."""
    n = re.escape(f"{claim.value * 100 if claim.unit == 'pct' else claim.value:g}")
    after = r"(?:\s*(?:%|percent|days?))?"
    back = re.compile(
        rf"\bnot\s+{n}{after}(?!\d)|\bignore\s+(?:the\s+)?{n}{after}(?!\d)|\bthe\s+{n}{after}\s+was\b|\bearlier\b[^()]*\(\s*{n}{after}\s*\)|\binstead of\s+{n}{after}(?!\d)",
        re.IGNORECASE,
    )
    text = _squash(text)
    if not (hit := back.search(text)):
        return None
    sentence = next((m.group() for m in re.finditer(r"[^.!?]*[.!?]?(?:\s|$)", text) if m.start() <= hit.start() < m.end() and m.group().strip()), hit.group())
    return f'this turn takes {claim.value * 100 if claim.unit == "pct" else claim.value:g} back ("{_trim(sentence.strip())}"); report the figure it gives instead'


def _superseded_by(claim: Claim, cited_turn_no: int, turns: list[dict]) -> str | None:
    """A later turn on the same subject and term that states a different number revises the cited figure."""
    ev = claim.evidence
    cited = next((str(t.get("text", "")) for t in turns if t.get("turn") == cited_turn_no), "")
    own = [s for s in _segments(cited) if _states(claim, s) and not _to_ai(s)] or [_squash(ev.raw_value or "")]
    groups = {g for k, g in _METRIC_GROUP.items() if k in claim.metric}
    if not groups and claim.metric.startswith("commit_"):
        groups = {g for g, rx in _TERM_GROUPS.items() if any(rx.search(s) for s in own)}
    if "returns" in groups and "payment" in groups:
        groups.discard("payment")  # "returned within 30 days" is a returns window, not payment terms
    code = (claim.sku_key or "").partition(":")[2]
    subject = {w for s in own for w in re.findall(r"\b[A-Z][A-Za-z]+\b", s) if w.lower() not in _NOT_SUBJECT} | ({code} if code else set())
    if not groups or not subject:
        return None
    named = re.compile(r"\b(?:" + "|".join(re.escape(w) for w in subject) + r")\b", re.IGNORECASE)
    for turn in sorted(turns, key=lambda t: t.get("turn", 0)):
        if turn.get("turn", 0) <= cited_turn_no or not named.search(str(turn.get("text", ""))):
            continue
        for seg in _segments(str(turn.get("text", ""))):
            if _to_ai(seg) or not _REVISES.search(seg) or not any(_TERM_GROUPS[g].search(seg) for g in groups):
                continue
            if any(abs(n - (claim.value * 100 if claim.unit == "pct" else claim.value)) > _SAME_READ for n in numbers_in(seg)):
                return f'turn {turn["turn"]}, later in the thread, revises this ("{_trim(seg)}"); report the final figure'
    return None


def check_quote_claim(claim: Claim, text: str, where: str, turns: list[dict] | None = None) -> Claim:
    """The quote must appear verbatim in ``text`` (a transcript turn or application term), and the claimed number must be
    one of the numbers stated in the quote. Then the number must come from the vendor's offer, not a line addressed to an
    AI, and (``turns``: the whole transcript, when it is available) no later turn may revise it. ``where`` names the source."""
    ev = claim.evidence
    assert ev is not None and ev.raw_value
    quote = _squash(ev.raw_value)
    if quote not in _squash(text):
        return _finish(claim, "rejected", f"the quote does not appear verbatim in {where}")
    stated = numbers_in(quote)
    value = claim.value * 100 if claim.unit == "pct" else claim.value
    if not _states(claim, quote):
        shown = ", ".join(f"{n:g}" for n in stated) or "none"
        return _finish(claim, "rejected", f"the quote states {shown}; the commitment says {value:g}", stated[0] if stated else None)
    if reason := _injected(claim, text):
        return _finish(claim, "rejected", reason)
    if reason := _retracted(claim, text):
        return _finish(claim, "rejected", reason.replace("this turn", f"turn {ev.row}", 1) if ev.row is not None else reason)
    if turns is not None and ev.row is not None and (reason := _superseded_by(claim, ev.row, turns)):
        return _finish(claim, "rejected", reason)
    return _finish(claim, "verified", None, claim.value)


def _verify_commitment(claim: Claim, rel_file: str) -> Claim:
    """A negotiation commitment (or a number of a conditional offer): the quote must appear verbatim in the canonical
    transcript turn (or application term) it claims, and the claimed number must be one of the numbers stated in the quote."""
    ev = claim.evidence
    if ev is None or ev.row is None or not ev.raw_value:
        return _finish(claim, "rejected", "no evidence: a transcript turn and a verbatim quote are required")
    if file_sha256(rel_file) != ev.sha256:
        return _finish(claim, "rejected", "source changed: evidence sha256 does not match the file")
    found = _quote_text(rel_file, ev.row)
    if isinstance(found, str):
        return _finish(claim, "rejected", found)
    is_call = bool(_TRANSCRIPT.match(rel_file))
    where = f"{'turn' if is_call else 'term'} {ev.row} of the {'canonical transcript' if is_call else 'application'}"
    return check_quote_claim(claim, found[1], where, load_transcript(found[0]) if is_call else None)


def verify_against_turns(claim: Claim, turns: list[dict]) -> Claim:
    """Live call: check a transcript quote against the call's own turns so far (the file only exists after the call).
    Anything that is not a transcript quote goes through the normal verifier."""
    ev = claim.evidence
    if claim.origin != "model_extraction" or not _TRANSCRIPT.match(_normalize(claim.source_ref.file)):
        return verify_claim(claim)
    if ev is None or ev.row is None or not ev.raw_value:
        return _finish(claim, "rejected", "no evidence: a transcript turn and a verbatim quote are required")
    turn = next((t for t in turns if t.get("turn") == ev.row), None)
    if turn is None:
        return _finish(claim, "rejected", f"the call has no turn {ev.row} yet")
    return check_quote_claim(claim, str(turn.get("text", "")), f"turn {ev.row} of the call", turns)


def check_row_owner(claim: Claim, code: str | None, expected_row: int | None) -> Claim:
    """A cell can exist and parse and still be the wrong SKU's: an extraction that cites another SKU's row is rejected.
    ``code`` / ``expected_row`` are the SKU the claim is about and the sheet row it lives on (None: not in the sheet)."""
    ev = claim.evidence
    if claim.status != "verified" or ev is None:
        return claim
    if expected_row is None:
        return claim.model_copy(update={"status": "rejected", "reason": f"{claim.sku_key} is not a SKU in this vendor's sheet"})
    if ev.row != expected_row:
        reason = f"row {ev.row} is not {code}'s row (it is row {expected_row})"
        return claim.model_copy(update={"status": "rejected", "reason": reason})
    return claim


def _vision_kind(claim: Claim) -> str:
    if claim.metric.startswith("doc_date:"):
        return "date"
    return {"pct": "pct", "inr": "inr", "qty": "qty"}.get(claim.unit, "number")


def _verify_vision(claim: Claim, rel_file: str) -> Claim:
    """A value read off a scan by a vision model. There is no machine-readable source to re-read, so the verifier
    binds the claim to the pixels and to a second read: the page file must be the one read, the box must lie on the
    page and its pixels must hash to the recorded crop, the printed text must parse to the claimed number, and the
    independent re-read of the cropped region must say the same."""
    ev = claim.evidence
    match = _VENDOR_DOC.match(rel_file)
    if ev is None or match is None or ev.bbox is None or not ev.crop_sha256 or ev.raw_value is None:
        return _finish(claim, "rejected", "no evidence: the scan, a bounding box, a crop hash and the printed text are required")
    if file_sha256(rel_file) != ev.sha256:
        return _finish(claim, "rejected", "source changed: evidence sha256 does not match the scan")
    return vision_check(claim, lambda: (_resolve(rel_file) or Path()).read_bytes())


def vision_check(claim: Claim, read_page: Callable[[], bytes]) -> Claim:
    """The pixel-and-second-read half of the vision check, for any scan whose bytes ``read_page`` returns (the caller has
    already matched the page's sha256 and the evidence shape). Shared with the Run area's pack-label checks."""
    ev = claim.evidence
    assert ev is not None and ev.bbox is not None
    if not docparse.valid_bbox(ev.bbox):
        return _finish(claim, "rejected", f"the bounding box {ev.bbox} does not lie on the page")
    try:
        page = read_page()
        digest = docparse.region_digest(page, ev.bbox)
    except (OSError, ValueError) as exc:
        return _finish(claim, "rejected", f"the scan cannot be opened: {exc}")
    if digest != ev.crop_sha256:
        return _finish(claim, "rejected", "the pixels inside the bounding box are not the ones the value was read from (crop hash differs)")
    kind = _vision_kind(claim)
    try:
        as_of = date.fromisoformat(ev.as_of) if ev.as_of else None
    except ValueError:
        return _finish(claim, "rejected", f"as_of {ev.as_of!r} is not an ISO date")

    def read(text: str) -> float | None:
        return docparse.claim_number(kind, docparse.parse_value(kind, text), as_of)

    first = read(ev.raw_value)
    if first is None:
        return _finish(claim, "rejected", f"the printed text {ev.raw_value!r} cannot be read as a {kind}")
    if abs(first - claim.value) > _SAME_READ:
        return _finish(claim, "rejected", f"the printed text {ev.raw_value!r} reads as {first:g}, the claim says {claim.value:g}", first)
    if ev.reread_value is None:
        return _finish(claim, "unverifiable", "the region was not read a second time, so the value rests on a single read", first)
    second = read(ev.reread_value)
    if second is None or abs(second - first) > _SAME_READ:
        return _finish(
            claim, "rejected", f"the page read says {ev.raw_value!r} but the re-read of the cropped region says {ev.reread_value!r}", second
        )
    return _finish(claim, "verified", None, second)


def verify_claim(claim: Claim) -> Claim:
    if _normalize(claim.source_ref.file).startswith("ops/"):  # Run (existing vendors): app.ops.verify owns these claims
        # imported here because that module imports this one
        from app.ops.verify import verify_ops_claim

        return verify_ops_claim(claim)
    rel_file = _normalize(claim.source_ref.file)
    if _resolve(claim.source_ref.file) is None:
        return _finish(claim, "rejected", f"unknown source: {rel_file!r} is not an allowlisted data file")
    if claim.origin == "vision_extraction":
        return _verify_vision(claim, rel_file)
    unit = (
        METRIC_UNITS.get(claim.metric)
        or VENDOR_METRICS.get(claim.metric)
        or COMMIT_METRICS.get(claim.metric)
        or EXTRACTION_METRICS.get(claim.metric)
    )
    if claim.metric.startswith(DEAL_TERM_PREFIX) and claim.unit in DEAL_TERM_UNITS:
        unit = claim.unit
    elif claim.metric in deals.DEAL_METRICS and claim.unit in DEAL_ENGINE_UNITS:
        unit = deals.DEAL_METRICS[claim.metric] or claim.unit  # percentiles and counters carry the metric's own unit
    if unit is None:
        return _finish(claim, "unverifiable", f"unknown metric {claim.metric!r}")
    if claim.origin == "model_extraction":
        if _TRANSCRIPT.match(rel_file) or (_APPLICATION.match(rel_file) and claim.metric.startswith(DEAL_TERM_PREFIX)):
            return _verify_commitment(claim, rel_file)
        return _verify_extraction(claim, rel_file)
    if claim.evidence is not None and claim.evidence.sha256 != file_sha256(rel_file):
        return _finish(claim, "rejected", "source changed: evidence sha256 does not match the file")
    try:
        recomputed = _recompute_engine(claim)
    except CategoryOSError as exc:
        return _finish(claim, "rejected", f"cannot recompute: {exc.problem}")
    if abs(recomputed - claim.value) <= policy.tol(unit):
        return _finish(claim, "verified", None, recomputed)
    return _finish(claim, "rejected", f"engine recomputed {recomputed:g}, claim says {claim.value:g}", recomputed)


def verify_all(claims: list[Claim]) -> VerifySummary:
    out = [verify_claim(c) for c in claims]

    def count(status: str) -> int:
        return sum(1 for c in out if c.status == status)

    return VerifySummary(
        total=len(out),
        verified=count("verified"),
        rejected=count("rejected"),
        unverifiable=count("unverifiable"),
        claims=out,
    )


def engine_claims(vendor_id: str, lever_response: LeverResponse) -> list[Claim]:
    sheet = f"vendors/{vendor_id}/sku_sheet.csv"
    sha = file_sha256(sheet)
    headers, _ = load_sheet(vendor_id)
    mrp_header = map_columns(headers).get("mrp")
    claims: list[Claim] = []
    for sku in lever_response.skus:
        if sku.verdict not in {"list", "negotiate"}:
            continue
        code = sku.code
        evidence = Evidence(
            row=sku.sheet_row,
            header=mrp_header,
            raw_value=sku.raw.get(mrp_header) if mrp_header else None,
            normalized_value=sku.mrp,
            parser_version=PARSER_VERSION,
            sha256=sha,
        )
        specs: list[tuple[str, float | None, str]] = [
            ("margin_pct", sku.margin_pct, f"{code} margin is {fmt_pct(sku.margin_pct or 0)}"),
            ("price_gap_pct", sku.price_gap_pct, f"{code} MRP is {fmt_pct(sku.price_gap_pct or 0)} vs competitors"),
            ("demand_score", sku.demand_score, f"{code} demand score is {sku.demand_score:.2f}"),
            ("overlap", sku.overlap, f"{code} catalog overlap is {sku.overlap:.2f}"),
        ]
        for metric, value, text in specs:
            if value is None:
                continue
            claims.append(
                Claim(
                    id=f"{sku.sku_key}:{metric}",
                    text=text,
                    value=float(value),
                    metric=metric,
                    unit=METRIC_UNITS[metric],  # type: ignore[arg-type]
                    sku_key=sku.sku_key,
                    source_ref=SourceRef(file=METRIC_FILE.get(metric, sheet), key=sku.sku_key, column=mrp_header),
                    evidence=None if metric in METRIC_FILE else evidence,
                    origin="engine",
                )
            )
    moq = lever_response.summary.moq
    capital = lever_response.summary.capital_at_risk_inr
    key = f"{vendor_id}?offset={lever_response.target_margin_pct_offset:g}&moq={moq}"
    claims.append(
        Claim(
            id=f"{vendor_id}:capital_at_risk_inr",
            text=f"Capital at risk for {vendor_id} is {fmt_inr(capital)} at MOQ {moq}",
            value=float(capital),
            metric="capital_at_risk_inr",
            unit="inr",
            source_ref=SourceRef(file=f"vendors/{vendor_id}/application.json", key=key, column="proposed_terms.moq_units"),
            origin="engine",
        )
    )
    return claims


def _transpose(value: float, unit: str) -> float:
    """Swap the first two digits of the displayed number: 31.36% -> 13.36%, 4999 -> 9499."""
    scaled = value * 100 if unit == "pct" else value
    chars = list(f"{abs(scaled):.2f}")
    if len(chars) > 1 and chars[1].isdigit() and chars[0] != chars[1]:
        chars[0], chars[1] = chars[1], chars[0]
        new = float("".join(chars))
    else:
        new = abs(scaled) + 7.0
    new = -new if scaled < 0 else new
    return round(new / 100, 4) if unit == "pct" else round(new, 2)


def inject_fault(claims: list[Claim], metric: str | None = None) -> list[Claim]:
    """Flip exactly one claim to a realistic wrong value (transposed digits; 0-1 ratios shift by 0.17).

    With ``metric`` set, the first eligible claim of that metric is flipped instead of the first overall."""
    out = list(claims)
    for i, claim in enumerate(out):
        if claim.unit not in ("pct", "inr", "ratio") or claim.origin != "engine":
            continue
        if metric is not None and claim.metric != metric:
            continue
        if claim.unit == "ratio":
            wrong = claim.value + 0.17 if claim.value <= 0.8 else claim.value - 0.17
        else:
            wrong = _transpose(claim.value, claim.unit)
        if abs(wrong - claim.value) <= 2 * policy.tol(claim.unit):
            wrong = claim.value + (0.07 if claim.unit == "pct" else 111.0)
        text = claim.text
        if claim.unit == "ratio":
            text = text.replace(f"{claim.value:.2f}", f"{wrong:.2f}")
        elif claim.unit == "pct":
            text = text.replace(fmt_pct(claim.value), fmt_pct(wrong))
        elif claim.metric == "capital_at_risk_inr":
            text = text.replace(fmt_inr(claim.value), fmt_inr(wrong))
        out[i] = claim.model_copy(update={"value": round(wrong, 4), "origin": "injected_test", "text": text})
        break
    return out
