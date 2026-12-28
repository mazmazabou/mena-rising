"""Tests for MENA Rising price reconciliation, FRED weekly oil fix, and send guardrail.

Run with:
    python3 -m unittest test_reconcile.py -v
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

PIPELINE_DIR = Path(__file__).resolve().parent
if str(PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINE_DIR))

# Allow running unit tests locally even if the Resend SDK isn't installed in the global Python.
if "resend" not in sys.modules:
    try:
        import resend as _resend  # noqa: F401
    except ModuleNotFoundError:
        _stub_resend = types.ModuleType("resend")

        class _StubBroadcasts:
            class SendParams(dict):
                pass

            @staticmethod
            def create(*args, **kwargs):
                raise AssertionError("Broadcasts.create should not be called in tests")

            @staticmethod
            def send(*args, **kwargs):
                raise AssertionError("Broadcasts.send should not be called in tests")

        _stub_resend.Broadcasts = _StubBroadcasts
        sys.modules["resend"] = _stub_resend

import collect_data
import generate_brief
import reconcile
import send_newsletter


# ── Issue #037 and #038 Fixtures (actual production numbers) ─────────────────

ISSUE_037_BRIEF = {
    "issue": {"number": "037", "weekOf": "December 21, 2026"},
    "headline": "Saudi PIF confirms EA merger into Savvy Entertainment as Gulf capital keeps flowing",
    "ticker": [
        {"label": "EGP/USD", "value": "53.89", "change": None},
        {"label": "Brent Crude", "value": "$83.33", "change": None},
        {"label": "SAR/USD", "value": "3.75", "change": 0},
        {"label": "Saudi GDP Growth", "value": "4.5%", "change": None},
        {"label": "Egypt Inflation", "value": "14.1%", "change": None},
        {"label": "Turkey Inflation", "value": "34.9%", "change": None},
    ],
    "bottomLine": (
        "Oil is a weaker tailwind than a week ago, with Brent at $83.33 and WTI at $77.73 "
        "against $101.36 and $84.21 in issue 036; the feeds' own weekly changes (-1.1% and -1.8%) "
        "do not reconcile with that gap and should be verified before drawing conclusions."
    ),
    "macroPulse": [
        {"country": "Saudi Arabia", "flag": "🇸🇦", "metric": "GDP Growth", "value": 4.5, "unit": "%", "change": 0.2, "sparkline": [2.8, 3.4, 3.9, 4.1, 4.3, 4.5]},
    ] * 12,
    "notableFlows": ["Flow 1", "Flow 2", "Flow 3", "Flow 4"],
    "dealsToWatch": [
        {"name": "Deal 1", "parties": "A · B", "value": "$1B", "status": "Active"},
        {"name": "Deal 2", "parties": "A · B", "value": "$2B", "status": "Active"},
        {"name": "Deal 3", "parties": "A · B", "value": "$3B", "status": "Active"},
    ],
    "laborSignals": {
        "youthUnemployment": [
            {"country": "Jordan", "value": 40.0},
            {"country": "Morocco", "value": 35.8},
            {"country": "Egypt", "value": 18.5},
            {"country": "Turkey", "value": 16.0},
        ],
        "aiAdoption": [
            {"country": "UAE", "rank": 1, "score": 78},
            {"country": "Saudi Arabia", "rank": 2, "score": 72},
            {"country": "Qatar", "rank": 3, "score": 63},
            {"country": "Bahrain", "rank": 4, "score": 55},
            {"country": "Egypt", "rank": 5, "score": 44},
        ],
        "techJobs": {"trend": "up", "change": 12, "context": "Hiring remains steady."},
    },
    "risks": [
        {"level": "HIGH", "title": "Risk 1", "description": "Desc 1", "countries": ["Saudi Arabia"]},
        {"level": "MEDIUM", "title": "Risk 2", "description": "Desc 2", "countries": ["Egypt"]},
        {"level": "LOW", "title": "Risk 3", "description": "Desc 3", "countries": ["UAE"]},
    ],
}

ISSUE_038_SHIPPED_BRIEF = {
    "issue": {"number": "038", "weekOf": "December 28, 2026"},
    "headline": "PIF enlists 18 fund managers for property as Brent rebounds above $90",
    "ticker": [
        {"label": "EGP/USD", "value": "53.83", "change": 0},
        {"label": "Brent Crude", "value": "$93.05", "change": None},
        {"label": "SAR/USD", "value": "3.75", "change": 0},
        {"label": "UAE GDP Growth (2025)", "value": "6.2%", "change": None},
        {"label": "Turkey Inflation (2025)", "value": "34.9%", "change": None},
        {"label": "Qatar Current Account (2025)", "value": "14.8% of GDP", "change": None},
    ],
    "bottomLine": (
        "Saudi Arabia's PIF has struck real estate deals with 18 fund managers. "
        "Oil has rebounded from a four-month low: Brent at $93.05 and WTI at $86.64 compare "
        "with $83.33 and $77.73 in issue 037, although the feed's weekly changes of 1.1% and 2.6% "
        "do not reconcile with that gap and should be verified before conclusions are drawn."
    ),
    "macroPulse": copy.deepcopy(ISSUE_037_BRIEF["macroPulse"]),
    "notableFlows": [
        "PIF struck real estate deals with 18 fund managers.",
        "Qatar and South Korea signed a three-year LNG supply agreement.",
        "A UAE investor exited a 49% stake before a Senate deadline.",
        "The US approved a possible $12B Saudi missile-warning and satellite deal.",
    ],
    "dealsToWatch": copy.deepcopy(ISSUE_037_BRIEF["dealsToWatch"]),
    "laborSignals": copy.deepcopy(ISSUE_037_BRIEF["laborSignals"]),
    "risks": [
        {
            "level": "HIGH",
            "title": "Missile attacks on Riyadh and Iran threats lift the regional risk premium",
            "description": (
                "Since last week: Houthi missile debris killed two women in Riyadh, "
                "and Brent printed $93.05 against $83.33 in issue 037, although the feed's 1.1% "
                "weekly change does not match that gap. No GDELT events were available to confirm "
                "the scale of attacks."
            ),
            "countries": ["Saudi Arabia", "Yemen", "Iran"],
        },
        {
            "level": "MEDIUM",
            "title": "Oil rebound raises import-bill pressure for Egypt, Turkey and Jordan",
            "description": "Brent at $93.05 and WTI at $86.64 reverse last week's easing for net importers.",
            "countries": ["Egypt", "Turkey", "Jordan"],
        },
        {
            "level": "LOW",
            "title": "US political scrutiny of Gulf crypto ties",
            "description": "Direct macro impact is limited for the UAE.",
            "countries": ["UAE"],
        },
    ],
}

ISSUE_038_UNFIXED_PAYLOAD = {
    "commodities": {
        "brent_crude": {
            "value": 93.05,
            "change_pct": 1.1,
            "sparkline": [83.33, 85.39, 92.59, 90.39, 92.01, 93.05],
        },
        "wti_crude": {
            "value": 86.64,
            "change_pct": 2.6,
            "sparkline": [77.73, 80.1, 83.67, 83.67, 84.47, 86.64],
        },
    },
    "fx": {
        "USD_SAR": {"rate": 3.75, "change_pct": 3.2},
        "USD_AED": {"rate": 3.6726, "change_pct": 0.0},
        "USD_EGP": {"rate": 53.83, "change_pct": -0.0},
    },
}

# Actual daily FRED observations around Issue #037 (Dec 15) and Issue #038 (Dec 22)
FRED_BRENT_DAILY = [
    {"date": "2026-12-08", "value": 101.36},
    {"date": "2026-12-09", "value": 95.70},
    {"date": "2026-12-10", "value": 90.83},
    {"date": "2026-12-11", "value": 84.37},
    {"date": "2026-12-14", "value": 84.28},
    {"date": "2026-12-15", "value": 83.33},
    {"date": "2026-12-16", "value": 85.39},
    {"date": "2026-12-17", "value": 92.59},
    {"date": "2026-12-18", "value": 90.39},
    {"date": "2026-12-21", "value": 92.01},
    {"date": "2026-12-22", "value": 93.05},
]

FRED_WTI_DAILY = [
    {"date": "2026-12-08", "value": 84.21},
    {"date": "2026-12-09", "value": 83.93},
    {"date": "2026-12-10", "value": 83.75},
    {"date": "2026-12-11", "value": 79.00},
    {"date": "2026-12-14", "value": 79.19},
    {"date": "2026-12-15", "value": 77.73},
    {"date": "2026-12-16", "value": 80.10},
    {"date": "2026-12-17", "value": 83.67},
    {"date": "2026-12-18", "value": 83.67},
    {"date": "2026-12-21", "value": 84.47},
    {"date": "2026-12-22", "value": 86.64},
]


class TestFredWeeklyOilCalculation(unittest.TestCase):
    """Root-cause fix: daily FRED oil series must compute ~7-day weekly % change."""

    def test_fred_daily_brent_and_wti_compute_true_weekly_change(self):
        brent = collect_data._oil_from_records(FRED_BRENT_DAILY)
        wti = collect_data._oil_from_records(FRED_WTI_DAILY)

        self.assertEqual(brent["value"], 93.05)
        self.assertEqual(brent["change_pct"], 11.7)
        self.assertEqual(brent["as_of"], "2026-12-22")
        self.assertEqual(brent["prev_date"], "2026-12-15")

        self.assertEqual(wti["value"], 86.64)
        self.assertEqual(wti["change_pct"], 11.5)
        self.assertEqual(wti["as_of"], "2026-12-22")
        self.assertEqual(wti["prev_date"], "2026-12-15")

    def test_fred_daily_handles_holiday_7_days_ago(self):
        # Drop 2026-12-15 (holiday) — should fall back to 2026-12-14 (84.28)
        without_dec15 = [r for r in FRED_BRENT_DAILY if r["date"] != "2026-12-15"]
        brent = collect_data._oil_from_records(without_dec15)
        self.assertEqual(brent["prev_date"], "2026-12-14")
        self.assertEqual(brent["change_pct"], round((93.05 - 84.28) / 84.28 * 100, 1))

    def test_yfinance_weekly_records_still_work(self):
        weekly = [
            {"date": "2026-12-07", "value": 84.77},
            {"date": "2026-12-14", "value": 90.02},
            {"date": "2026-12-21", "value": 90.80},
            {"date": "2026-12-28", "value": 87.96},
        ]
        res = collect_data._oil_from_records(weekly)
        self.assertEqual(res["value"], 87.96)
        self.assertEqual(res["prev_date"], "2026-12-21")
        self.assertEqual(res["change_pct"], round((87.96 - 90.80) / 90.80 * 100, 1))


class TestPayloadReconciliation(unittest.TestCase):
    """Stage 1 guardrail: strip unverified feed % changes before prompting Claude."""

    def test_strips_mismatched_038_brent_wti_and_sar_changes(self):
        sanitized, discrepancies = reconcile.reconcile_payload(
            ISSUE_038_UNFIXED_PAYLOAD, ISSUE_037_BRIEF
        )
        assets_flagged = {d["asset"] for d in discrepancies}
        self.assertEqual(assets_flagged, {"brent_crude", "wti_crude", "USD_SAR"})

        # Unverified % changes stripped; verified price levels preserved
        self.assertEqual(sanitized["commodities"]["brent_crude"]["value"], 93.05)
        self.assertIsNone(sanitized["commodities"]["brent_crude"]["change_pct"])
        self.assertEqual(sanitized["commodities"]["wti_crude"]["value"], 86.64)
        self.assertIsNone(sanitized["commodities"]["wti_crude"]["change_pct"])
        self.assertEqual(sanitized["fx"]["USD_SAR"]["rate"], 3.75)
        self.assertIsNone(sanitized["fx"]["USD_SAR"]["change_pct"])

        # EGP/USD (53.83 vs 53.89 = -0.1%, feed -0.0%, diff 0.1 pp <= 1.0 pp) kept
        self.assertEqual(sanitized["fx"]["USD_EGP"]["change_pct"], 0.0)

    def test_reconciled_038_payload_passes_cleanly(self):
        fixed_payload = copy.deepcopy(ISSUE_038_UNFIXED_PAYLOAD)
        fixed_payload["commodities"]["brent_crude"]["change_pct"] = 11.7
        fixed_payload["commodities"]["wti_crude"]["change_pct"] = 11.5
        fixed_payload["fx"]["USD_SAR"]["change_pct"] = 0.0

        sanitized, discrepancies = reconcile.reconcile_payload(fixed_payload, ISSUE_037_BRIEF)
        self.assertEqual(discrepancies, [])
        self.assertEqual(sanitized["commodities"]["brent_crude"]["change_pct"], 11.7)
        self.assertEqual(sanitized["commodities"]["wti_crude"]["change_pct"], 11.5)


class TestBriefGuardrailsAndCaveats(unittest.TestCase):
    """Stage 2 guardrail: reject unreconciled prices or subscriber-facing caveats."""

    def test_shipped_038_brief_blocked_for_caveats(self):
        errors, _ = generate_brief.validate_brief(ISSUE_038_SHIPPED_BRIEF, previous=ISSUE_037_BRIEF)
        self.assertGreaterEqual(len(errors), 3)
        joined = "\n".join(errors)
        self.assertIn("bottomLine", joined)
        self.assertIn("risks[0].description", joined)
        self.assertIn("GDELT", joined)

    def test_unverified_038_numbers_without_caveat_still_blocked(self):
        # Even if Claude writes NO caveat, publishing +1.1% Brent and +2.6% WTI
        # against #037 ($83.33 / $77.73) must be caught and blocked.
        bad_brief = copy.deepcopy(ISSUE_038_SHIPPED_BRIEF)
        bad_brief["ticker"][1]["change"] = 1.1  # Brent $93.05 vs $83.33 (+11.7%)
        bad_brief["bottomLine"] = (
            "Saudi PIF struck real estate deals with 18 fund managers. "
            "Brent rose 1.1% to $93.05 while WTI gained 2.6% to $86.64."
        )
        bad_brief["risks"][0]["description"] = (
            "Since last week: missile debris struck Riyadh and Brent traded at $93.05 (+1.1%)."
        )

        errors = reconcile.check_brief_guardrails(bad_brief, ISSUE_037_BRIEF)
        joined = "\n".join(errors)
        self.assertIn("Brent Crude", joined)
        self.assertIn("WTI Crude", joined)
        self.assertIn("+11.7%", joined)
        self.assertIn("+11.5%", joined)

    def test_clean_reconciled_038_brief_passes(self):
        clean_brief = copy.deepcopy(ISSUE_038_SHIPPED_BRIEF)
        clean_brief["ticker"][1]["change"] = 11.7
        clean_brief["bottomLine"] = (
            "Saudi PIF struck real estate deals with 18 fund managers. "
            "Brent rose 11.7% to $93.05 while WTI gained 11.5% to $86.64."
        )
        clean_brief["risks"][0]["description"] = (
            "Since last week: missile debris killed two women in Riyadh and Brent rose 11.7% to $93.05."
        )

        errors, _ = generate_brief.validate_brief(clean_brief, previous=ISSUE_037_BRIEF)
        self.assertEqual(errors, [])

    def test_clean_stripped_038_brief_passes(self):
        # Price-only (stripped % changes, ticker change=None, no caveat) must pass cleanly
        stripped_brief = copy.deepcopy(ISSUE_038_SHIPPED_BRIEF)
        stripped_brief["ticker"][1]["change"] = None
        stripped_brief["bottomLine"] = (
            "Saudi PIF struck real estate deals with 18 fund managers as Brent traded at $93.05 "
            "and WTI at $86.64."
        )
        stripped_brief["risks"][0]["description"] = (
            "Since last week: missile debris killed two women in Riyadh while Brent traded at $93.05."
        )

        errors, _ = generate_brief.validate_brief(stripped_brief, previous=ISSUE_037_BRIEF)
        self.assertEqual(errors, [])

    def test_strip_unverified_ticker_changes_helper(self):
        brief = copy.deepcopy(ISSUE_038_SHIPPED_BRIEF)
        brief["ticker"][1]["change"] = 1.1  # bogus
        brief["ticker"][2]["change"] = 3.2  # bogus SAR/USD
        stripped = reconcile.strip_unverified_ticker_changes(brief, ISSUE_037_BRIEF)
        self.assertEqual({s["asset"] for s in stripped}, {"brent_crude", "USD_SAR"})
        self.assertIsNone(brief["ticker"][1]["change"])
        self.assertIsNone(brief["ticker"][2]["change"])
        self.assertEqual(brief["ticker"][0]["change"], 0)  # EGP/USD untouched

    def test_fx_local_currency_direction_in_prose(self):
        prior = {"marketSnapshot": {"USD_EGP": 52.75}}
        brief = copy.deepcopy(ISSUE_038_SHIPPED_BRIEF)
        brief["ticker"][0] = {"label": "EGP/USD", "value": "54.17", "change": 2.7}
        brief["ticker"][1] = {"label": "Brent Crude", "value": "$93.05", "change": None}
        brief["bottomLine"] = "The Egyptian pound has weakened 2.7% to 54.17 per dollar."
        brief["risks"][0]["description"] = "Since last week: security risks remain elevated."
        self.assertEqual(reconcile.check_brief_guardrails(brief, prior), [])

        # Wrong % on EGP must fail
        brief["bottomLine"] = "The Egyptian pound has weakened 9.5% to 54.17 per dollar."
        errors = reconcile.check_brief_guardrails(brief, prior)
        self.assertEqual(len(errors), 1)
        self.assertIn("EGP/USD", errors[0])

    def test_prose_prior_extraction_crosses_decimal_percent(self):
        # Like #036: "while WTI gained just 0.8% to $84.21"
        prior = {
            "ticker": [{"label": "Brent Crude", "value": "$101.36", "change": 6.5}],
            "bottomLine": "Brent rose 6.5% to $101.36, while WTI gained just 0.8% to $84.21.",
        }
        extracted = reconcile.extract_prior_prices(prior)
        self.assertEqual(extracted["brent_crude"], 101.36)
        self.assertEqual(extracted["wti_crude"], 84.21)


class TestNewsletterSendGate(unittest.TestCase):
    """Stage 3 guardrail: send_newsletter.py blocks Resend broadcast on violation."""

    def test_send_newsletter_blocks_shipped_038_before_calling_resend(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive_dir = tmp_path / "archive"
            archive_dir.mkdir()
            (archive_dir / "issue-037.json").write_text(json.dumps(ISSUE_037_BRIEF))
            latest_path = tmp_path / "latest_brief.json"
            latest_path.write_text(json.dumps(ISSUE_038_SHIPPED_BRIEF))

            with (
                mock.patch.object(send_newsletter, "OUTPUT_FILE", latest_path),
                mock.patch.object(send_newsletter, "ARCHIVE_DIR", archive_dir),
                mock.patch.object(send_newsletter, "RESEND_API_KEY", "re_test"),
                mock.patch.object(send_newsletter, "RESEND_AUDIENCE_ID", "aud_test"),
                mock.patch.object(send_newsletter.resend.Broadcasts, "create") as mock_create,
            ):
                with self.assertRaises(SystemExit) as ctx:
                    send_newsletter.send_newsletter()
                self.assertEqual(ctx.exception.code, 1)
                mock_create.assert_not_called()

    def test_send_newsletter_blocks_unverified_038_percent_change_without_caveat(self):
        bad_brief = copy.deepcopy(ISSUE_038_SHIPPED_BRIEF)
        bad_brief["ticker"][1]["change"] = 1.1
        bad_brief["bottomLine"] = "Brent climbed 1.1% to $93.05 and WTI rose 2.6% to $86.64."
        bad_brief["risks"][0]["description"] = "Since last week: Riyadh faced missile debris."

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive_dir = tmp_path / "archive"
            archive_dir.mkdir()
            (archive_dir / "issue-037.json").write_text(json.dumps(ISSUE_037_BRIEF))
            latest_path = tmp_path / "latest_brief.json"
            latest_path.write_text(json.dumps(bad_brief))

            with (
                mock.patch.object(send_newsletter, "OUTPUT_FILE", latest_path),
                mock.patch.object(send_newsletter, "ARCHIVE_DIR", archive_dir),
                mock.patch.object(send_newsletter, "RESEND_API_KEY", "re_test"),
                mock.patch.object(send_newsletter, "RESEND_AUDIENCE_ID", "aud_test"),
                mock.patch.object(send_newsletter.resend.Broadcasts, "create") as mock_create,
            ):
                with self.assertRaises(SystemExit) as ctx:
                    send_newsletter.send_newsletter()
                self.assertEqual(ctx.exception.code, 1)
                mock_create.assert_not_called()

    def test_send_newsletter_allows_clean_reconciled_038_brief(self):
        clean_brief = copy.deepcopy(ISSUE_038_SHIPPED_BRIEF)
        clean_brief["ticker"][1]["change"] = 11.7
        clean_brief["bottomLine"] = "Brent climbed 11.7% to $93.05 and WTI rose 11.5% to $86.64."
        clean_brief["risks"][0]["description"] = "Since last week: Riyadh faced missile debris."

        with tempfile.TemporaryDirectory() as tmp:
            archive_dir = Path(tmp) / "archive"
            archive_dir.mkdir()
            (archive_dir / "issue-037.json").write_text(json.dumps(ISSUE_037_BRIEF))
            errors = send_newsletter.verify_brief_for_send(clean_brief, archive_dir=archive_dir)
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
