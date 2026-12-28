"""MENA Rising Pipeline — Price Reconciliation & Subscriber Caveat Guardrail

Reconciles market prices (oil, FX) against their stated weekly % changes and
the prior published issue, strips unverified feed changes before generation,
and blocks publishing/sending if discrepancies or internal data-warning caveats
leak into a brief.
"""

from __future__ import annotations

import copy
import json
import logging
import re
from pathlib import Path

from config import ARCHIVE_DIR, MANIFEST_FILE, PRICE_CHANGE_TOLERANCE_PP

log = logging.getLogger(__name__)


# ── Asset Label Mapping ──────────────────────────────────────────────────────

# Canonical asset keys used across data_payload.json and marketSnapshot.
TICKER_LABEL_TO_ASSET = {
    "brent crude": "brent_crude",
    "brent": "brent_crude",
    "wti crude": "wti_crude",
    "wti": "wti_crude",
    "egp/usd": "USD_EGP",
    "usd/egp": "USD_EGP",
    "sar/usd": "USD_SAR",
    "usd/sar": "USD_SAR",
    "aed/usd": "USD_AED",
    "usd/aed": "USD_AED",
}

ASSET_DISPLAY_NAMES = {
    "brent_crude": "Brent Crude",
    "wti_crude": "WTI Crude",
    "USD_EGP": "EGP/USD",
    "USD_SAR": "SAR/USD",
    "USD_AED": "AED/USD",
}

# Direction verbs for prose move extraction.
_UP_VERBS = (
    "rose", "rises", "rising", "gained", "gains", "climbed", "climbs",
    "jumped", "jumps", "surged", "surges", "rebounded", "rebounds",
    "edged up", "ticked up", "moved up", "added", "up", "higher",
)
_DOWN_VERBS = (
    "fell", "falls", "falling", "dropped", "drops", "slipped", "slips",
    "declined", "declines", "eased", "eases", "retreated", "retreats",
    "edged down", "ticked down", "moved down", "lost", "down", "lower",
)
# Local currency strength verbs (for "Egyptian pound weakened X% to 54.17"):
# local currency weakening => USD/local rate rises (+).
_FX_WEAKEN_VERBS = ("weakened", "weakens", "depreciated", "depreciates", "slid", "fell", "dropped")
_FX_STRENGTHEN_VERBS = ("strengthened", "strengthens", "appreciated", "appreciates", "firmed", "rose", "gained")


# ── Subscriber-Facing Caveat Patterns ────────────────────────────────────────

# Matches internal data-quality warnings or pipeline/feed meta-commentary that
# must never be printed to subscribers.
CAVEAT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "internal feed reference",
        re.compile(r"\b(?:the\s+)?(?:price\s+|data\s+)?feeds?(?:['\u2019]s|s['\u2019])?\b", re.IGNORECASE),
    ),
    (
        "reconciliation disclaimer",
        re.compile(r"\bdo(?:es)?\s+not\s+(?:reconcile|match)\b", re.IGNORECASE),
    ),
    (
        "verification caveat",
        re.compile(
            r"\b(?:should\s+be\s+verified|needs?\s+(?:checking|verification)|"
            r"verified\s+before\s+(?:drawing\s+)?conclusions|"
            r"before\s+conclusions\s+are\s+drawn)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "internal GDELT reference",
        re.compile(r"\bGDELT\b"),
    ),
    (
        "pipeline/API outage note",
        re.compile(
            r"\b(?:returned\s+no\s+data|not\s+live\s+WDI\s+readings|"
            r"data\s+discrepanc(?:y|ies)|unverified\s+figure|"
            r"reconciliation\s+(?:error|mismatch|warning))\b",
            re.IGNORECASE,
        ),
    ),
]


# ── Price Parsing & Prior-Issue Extraction ───────────────────────────────────

def parse_price(raw) -> float | None:
    """Parse a numeric price from float/int or formatted string like '$93.05'."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    if not text:
        return None
    match = re.search(r"-?\d[\d,]*(?:\.\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0).replace(",", ""))
    except ValueError:
        return None


def _canonical_asset(label: str) -> str | None:
    if not label:
        return None
    return TICKER_LABEL_TO_ASSET.get(label.strip().lower())


def extract_market_snapshot(data_payload: dict) -> dict[str, float]:
    """Extract a clean {asset: price} snapshot from data_payload.json."""
    snapshot: dict[str, float] = {}
    for name, vals in (data_payload.get("commodities") or {}).items():
        if isinstance(vals, dict):
            price = parse_price(vals.get("value"))
            if price is not None:
                snapshot[name] = round(price, 4)
    for pair, vals in (data_payload.get("fx") or {}).items():
        if isinstance(vals, dict):
            rate = parse_price(vals.get("rate"))
            if rate is not None:
                snapshot[pair] = round(rate, 4)
    return snapshot


def _extract_prose_commodity_prices(brief: dict) -> dict[str, float]:
    """Fallback extractor for commodity prices mentioned only in prose (e.g. WTI in #037)."""
    texts = [brief.get("bottomLine", "")]
    texts.extend(brief.get("notableFlows", []) or [])
    for r in brief.get("risks", []) or []:
        if isinstance(r, dict):
            texts.append(r.get("description", ""))
    combined = "\n".join(str(t) for t in texts if t)

    prices: dict[str, float] = {}
    patterns = {
        "brent_crude": re.compile(r"\bBrent(?:\s+Crude)?\b(?:(?!\.\s)[^$\n]){0,50}\$(\d+(?:\.\d+)?)", re.IGNORECASE),
        "wti_crude": re.compile(r"\bWTI(?:\s+Crude)?\b(?:(?!\.\s)[^$\n]){0,50}\$(\d+(?:\.\d+)?)", re.IGNORECASE),
    }
    for asset, pat in patterns.items():
        match = pat.search(combined)
        if match:
            prices[asset] = float(match.group(1))
    return prices


def extract_prior_prices(previous_brief: dict | None) -> dict[str, float]:
    """Extract tracked asset prices from the prior issue brief.

    Checks structured marketSnapshot first, then ticker, then macroPulse, and
    finally prose mentions (needed for archived issues like #037 where WTI
    appeared in bottomLine rather than the ticker).
    """
    if not previous_brief:
        return {}

    prices: dict[str, float] = {}

    # 1. Structured marketSnapshot (written by pipeline going forward)
    snapshot = previous_brief.get("marketSnapshot")
    if isinstance(snapshot, dict):
        for asset, val in snapshot.items():
            parsed = parse_price(val)
            if parsed is not None:
                prices[asset] = parsed

    # 2. Ticker items
    for item in previous_brief.get("ticker", []) or []:
        if not isinstance(item, dict):
            continue
        asset = _canonical_asset(item.get("label", ""))
        if asset and asset not in prices:
            parsed = parse_price(item.get("value"))
            if parsed is not None:
                prices[asset] = parsed

    # 3. MacroPulse items (only direct market-rate metrics)
    for item in previous_brief.get("macroPulse", []) or []:
        if not isinstance(item, dict):
            continue
        asset = _canonical_asset(item.get("metric", ""))
        if asset and asset not in prices:
            parsed = parse_price(item.get("value"))
            if parsed is not None:
                prices[asset] = parsed

    # 4. Prose fallback for commodities not in ticker (e.g., WTI in historical issues)
    prose_prices = _extract_prose_commodity_prices(previous_brief)
    for asset, val in prose_prices.items():
        if asset not in prices:
            prices[asset] = val

    return prices


def load_prior_issue(
    brief: dict,
    archive_dir: Path | None = None,
    manifest_file: Path | None = None,
) -> dict | None:
    """Load the archived issue immediately preceding `brief`."""
    resolved_archive = archive_dir if archive_dir is not None else ARCHIVE_DIR
    try:
        curr_num = int(brief.get("issue", {}).get("number", "0"))
    except (TypeError, ValueError):
        return None
    if curr_num <= 1:
        return None

    direct_path = resolved_archive / f"issue-{curr_num - 1:03d}.json"
    if direct_path.exists():
        try:
            return json.loads(direct_path.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning("Could not read prior issue %s: %s", direct_path, e)

    m_path = manifest_file or (resolved_archive / MANIFEST_FILE.name)
    if m_path.exists():
        try:
            manifest = json.loads(m_path.read_text(encoding="utf-8"))
            prior_entries = [e for e in manifest if isinstance(e, dict) and int(e.get("issue", 0)) < curr_num]
            if prior_entries:
                prior_entries.sort(key=lambda e: int(e["issue"]), reverse=True)
                cand = resolved_archive / prior_entries[0]["filename"]
                if cand.exists():
                    return json.loads(cand.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning("Could not resolve prior issue from manifest %s: %s", m_path, e)

    return None


# ── Core Reconciliation Math ─────────────────────────────────────────────────

def implied_pct_change(current_price: float, prior_price: float) -> float | None:
    """Compute percentage change implied by current_price vs prior_price."""
    if prior_price is None or prior_price == 0:
        return None
    return round(((current_price - prior_price) / prior_price) * 100, 1)


def check_price_reconciliation(
    asset: str,
    current_price: float,
    prior_price: float,
    stated_pct: float,
    tolerance_pp: float = PRICE_CHANGE_TOLERANCE_PP,
    location: str = "",
) -> dict | None:
    """Return a discrepancy dict if stated_pct disagrees with implied_pct beyond tolerance_pp."""
    implied = implied_pct_change(current_price, prior_price)
    if implied is None:
        return None
    diff_pp = round(abs(float(stated_pct) - implied), 2)
    if diff_pp <= tolerance_pp:
        return None

    label = ASSET_DISPLAY_NAMES.get(asset, asset)
    loc_prefix = f"[{location}] " if location else ""
    message = (
        f"{loc_prefix}{label}: current {current_price} vs prior {prior_price} implies "
        f"{implied:+.1f}%, but stated change is {float(stated_pct):+.1f}% "
        f"(discrepancy {diff_pp:.1f} pp > {tolerance_pp:.1f} pp tolerance)"
    )
    return {
        "asset": asset,
        "label": label,
        "location": location,
        "current_price": current_price,
        "prior_price": prior_price,
        "stated_pct": float(stated_pct),
        "implied_pct": implied,
        "diff_pp": diff_pp,
        "tolerance_pp": tolerance_pp,
        "message": message,
    }


# ── Stage 1: Pre-Generation Payload Reconciliation ───────────────────────────

def reconcile_payload(
    data_payload: dict,
    previous_brief: dict | None,
    tolerance_pp: float = PRICE_CHANGE_TOLERANCE_PP,
) -> tuple[dict, list[dict]]:
    """Reconcile collected commodity & FX percent changes against the prior issue.

    Returns (sanitized_payload, discrepancies). Any feed `change_pct` that
    disagrees with the prior issue beyond `tolerance_pp` is stripped (set to
    None) so the model never receives conflicting numbers.
    """
    sanitized = copy.deepcopy(data_payload)
    prior_prices = extract_prior_prices(previous_brief)
    if not prior_prices:
        return sanitized, []

    discrepancies: list[dict] = []

    for name, vals in (sanitized.get("commodities") or {}).items():
        if not isinstance(vals, dict):
            continue
        curr = parse_price(vals.get("value"))
        stated = vals.get("change_pct")
        prev = prior_prices.get(name)
        if curr is None or stated is None or prev is None:
            continue
        disc = check_price_reconciliation(name, curr, prev, stated, tolerance_pp, location="payload.commodities")
        if disc:
            disc["action"] = "stripped_change_pct"
            vals["change_pct"] = None
            discrepancies.append(disc)

    for pair, vals in (sanitized.get("fx") or {}).items():
        if not isinstance(vals, dict):
            continue
        curr = parse_price(vals.get("rate"))
        stated = vals.get("change_pct")
        prev = prior_prices.get(pair)
        if curr is None or stated is None or prev is None:
            continue
        disc = check_price_reconciliation(pair, curr, prev, stated, tolerance_pp, location="payload.fx")
        if disc:
            disc["action"] = "stripped_change_pct"
            vals["change_pct"] = None
            discrepancies.append(disc)

    return sanitized, discrepancies


# ── Stage 2 & 3: Brief Reconciliation & Caveat Guardrail ─────────────────────

def _iter_subscriber_texts(brief: dict) -> list[tuple[str, str]]:
    """Return (field_path, text) pairs for all subscriber-facing prose in a brief."""
    fields: list[tuple[str, str]] = []
    if isinstance(brief.get("headline"), str):
        fields.append(("headline", brief["headline"]))
    if isinstance(brief.get("bottomLine"), str):
        fields.append(("bottomLine", brief["bottomLine"]))
    for i, flow in enumerate(brief.get("notableFlows", []) or []):
        if isinstance(flow, str):
            fields.append((f"notableFlows[{i}]", flow))
    for i, deal in enumerate(brief.get("dealsToWatch", []) or []):
        if isinstance(deal, dict):
            for k in ("name", "parties", "value", "status"):
                if isinstance(deal.get(k), str):
                    fields.append((f"dealsToWatch[{i}].{k}", deal[k]))
    for i, risk in enumerate(brief.get("risks", []) or []):
        if isinstance(risk, dict):
            if isinstance(risk.get("title"), str):
                fields.append((f"risks[{i}].title", risk["title"]))
            if isinstance(risk.get("description"), str):
                fields.append((f"risks[{i}].description", risk["description"]))
    tech_jobs = (brief.get("laborSignals") or {}).get("techJobs")
    if isinstance(tech_jobs, dict) and isinstance(tech_jobs.get("context"), str):
        fields.append(("laborSignals.techJobs.context", tech_jobs["context"]))
    return fields


def find_data_caveats(brief: dict) -> list[str]:
    """Detect internal data-warning or feed-discrepancy caveats in subscriber text."""
    findings: list[str] = []
    for field_path, text in _iter_subscriber_texts(brief):
        for label, pattern in CAVEAT_PATTERNS:
            match = pattern.search(text)
            if match:
                findings.append(
                    f"Subscriber-facing data caveat in {field_path} ({label}: '{match.group(0)}')"
                )
    return findings


def _signed_pct_from_verb(pct_str: str, verb: str, is_local_currency_subject: bool = False) -> float:
    raw = float(pct_str)
    if pct_str.startswith(("+", "-")):
        return raw
    v = verb.strip().lower()
    if is_local_currency_subject:
        # "Egyptian pound weakened 2.7% to 54.17" => USD/EGP rose +2.7%
        if v in _FX_STRENGTHEN_VERBS:
            return -abs(raw)
        return abs(raw)
    if v in _DOWN_VERBS:
        return -abs(raw)
    return abs(raw)


_COMMODITY_MOVE_VERB_GROUP = "|".join(
    sorted(_UP_VERBS + _DOWN_VERBS, key=len, reverse=True)
)
_FX_LOCAL_VERB_GROUP = "|".join(
    sorted(_FX_WEAKEN_VERBS + _FX_STRENGTHEN_VERBS, key=len, reverse=True)
)

# Commodity prose patterns:
#   1) "Brent rose 1.1% to $93.05" / "WTI gained 2.6% to $86.64"
#   2) "Brent at $93.05 (+1.1%)" / "Brent at $93.05, up 1.1%" / "WTI to $86.64, down 1.8%"
_COMMODITY_PROSE_SPECS = [
    ("brent_crude", r"\bBrent(?:\s+Crude)?\b"),
    ("wti_crude", r"\bWTI(?:\s+Crude)?\b"),
]

_PROSE_COMMODITY_PATTERNS: list[tuple[str, str, re.Pattern[str]]] = []
for _asset, _name_re in _COMMODITY_PROSE_SPECS:
    _PROSE_COMMODITY_PATTERNS.append((
        _asset,
        "verb_before_price",
        re.compile(
            rf"{_name_re}\b[^.,;\n]{{0,25}}\b(?P<verb>{_COMMODITY_MOVE_VERB_GROUP})\s+"
            rf"(?:by\s+)?(?:just\s+|only\s+)?(?P<pct>[+-]?\d+(?:\.\d+)?)%\s+to\s+\$(?P<price>\d+(?:\.\d+)?)",
            re.IGNORECASE,
        ),
    ))
    _PROSE_COMMODITY_PATTERNS.append((
        _asset,
        "price_before_pct",
        re.compile(
            rf"{_name_re}\b[^.,;\n]{{0,20}}\$(?P<price>\d+(?:\.\d+)?)"
            rf"(?:\s*\(\s*(?:(?P<verb1>{_COMMODITY_MOVE_VERB_GROUP})\s+)?(?P<pct1>[+-]?\d+(?:\.\d+)?)%[^)]*\)"
            rf"|\s*[,;\u2014\u2013-]\s*(?:(?P<verb2>{_COMMODITY_MOVE_VERB_GROUP})\s+(?:by\s+)?(?P<pct2>[+-]?\d+(?:\.\d+)?)%"
            rf"|(?P<pct3>[+-]\d+(?:\.\d+)?)%))",
            re.IGNORECASE,
        ),
    ))

# Local currency prose pattern:
#   "Egyptian pound has weakened 2.7% to 54.17"
_EGP_LOCAL_PROSE_RE = re.compile(
    rf"\bEgyptian\s+pound\b[^.,;\n]{{0,20}}\b(?P<verb>{_FX_LOCAL_VERB_GROUP})\s+"
    rf"(?:by\s+)?(?P<pct>[+-]?\d+(?:\.\d+)?)%\s+to\s+(?P<price>\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


def _extract_prose_price_claims(brief: dict) -> list[tuple[str, str, float, float]]:
    """Extract (location, asset, price, signed_pct) claims from brief prose."""
    claims: list[tuple[str, str, float, float]] = []
    for field_path, text in _iter_subscriber_texts(brief):
        for asset, kind, pat in _PROSE_COMMODITY_PATTERNS:
            for m in pat.finditer(text):
                price = float(m.group("price"))
                if kind == "verb_before_price":
                    signed = _signed_pct_from_verb(m.group("pct"), m.group("verb"))
                else:
                    pct_str = m.group("pct1") or m.group("pct2") or m.group("pct3")
                    verb = m.group("verb1") or m.group("verb2") or ""
                    signed = _signed_pct_from_verb(pct_str, verb)
                claims.append((field_path, asset, price, signed))

        for m in _EGP_LOCAL_PROSE_RE.finditer(text):
            price = float(m.group("price"))
            signed = _signed_pct_from_verb(m.group("pct"), m.group("verb"), is_local_currency_subject=True)
            claims.append((field_path, "USD_EGP", price, signed))

    return claims


def reconcile_brief(
    brief: dict,
    previous_brief: dict | None,
    tolerance_pp: float = PRICE_CHANGE_TOLERANCE_PP,
) -> list[str]:
    """Reconcile ticker, market macroPulse, and prose price/% claims against previous_brief.

    Returns a list of human-readable error strings (empty if reconciled).
    """
    prior_prices = extract_prior_prices(previous_brief)
    if not prior_prices:
        return []

    errors: list[str] = []

    # 1. Ticker items
    for i, item in enumerate(brief.get("ticker", []) or []):
        if not isinstance(item, dict):
            continue
        asset = _canonical_asset(item.get("label", ""))
        if not asset or asset not in prior_prices:
            continue
        curr = parse_price(item.get("value"))
        stated = item.get("change")
        if curr is None or stated is None:
            continue
        disc = check_price_reconciliation(
            asset, curr, prior_prices[asset], stated, tolerance_pp, location=f"ticker[{i}]"
        )
        if disc:
            errors.append(disc["message"])

    # 2. Direct market-rate macroPulse items (if present)
    for i, item in enumerate(brief.get("macroPulse", []) or []):
        if not isinstance(item, dict):
            continue
        asset = _canonical_asset(item.get("metric", ""))
        if not asset or asset not in prior_prices:
            continue
        curr = parse_price(item.get("value"))
        stated = item.get("change")
        if curr is None or stated is None:
            continue
        disc = check_price_reconciliation(
            asset, curr, prior_prices[asset], stated, tolerance_pp, location=f"macroPulse[{i}]"
        )
        if disc:
            errors.append(disc["message"])

    # 3. Prose price + stated % move claims
    for location, asset, price, signed_pct in _extract_prose_price_claims(brief):
        if asset not in prior_prices:
            continue
        disc = check_price_reconciliation(
            asset, price, prior_prices[asset], signed_pct, tolerance_pp, location=location
        )
        if disc:
            errors.append(disc["message"])

    return errors


def strip_unverified_ticker_changes(
    brief: dict,
    previous_brief: dict | None,
    tolerance_pp: float = PRICE_CHANGE_TOLERANCE_PP,
) -> list[dict]:
    """Strip any ticker item's `change` (set to None) if it disagrees with prior_brief."""
    prior_prices = extract_prior_prices(previous_brief)
    if not prior_prices:
        return []

    stripped: list[dict] = []
    for i, item in enumerate(brief.get("ticker", []) or []):
        if not isinstance(item, dict):
            continue
        asset = _canonical_asset(item.get("label", ""))
        if not asset or asset not in prior_prices:
            continue
        curr = parse_price(item.get("value"))
        stated = item.get("change")
        if curr is None or stated is None:
            continue
        disc = check_price_reconciliation(
            asset, curr, prior_prices[asset], stated, tolerance_pp, location=f"ticker[{i}]"
        )
        if disc:
            disc["action"] = "stripped_ticker_change"
            item["change"] = None
            stripped.append(disc)
    return stripped


def check_brief_guardrails(
    brief: dict,
    previous_brief: dict | None,
    tolerance_pp: float = PRICE_CHANGE_TOLERANCE_PP,
) -> list[str]:
    """Run all subscriber-safety guardrails (price reconciliation + caveat check)."""
    errors = reconcile_brief(brief, previous_brief, tolerance_pp=tolerance_pp)
    errors.extend(find_data_caveats(brief))
    return errors
