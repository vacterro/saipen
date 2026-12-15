"""Regression tests for NH-3 lean validation diagnostics presentation.

Verifies that human-facing validation output separates blocking problems,
actionable current warnings, grouped historical/advisory findings, and explicit
next actions without losing counts, structured JSON detail, diagnostic
identities, or exit-code semantics.

Run standalone:
    python tools/test_nh3_lean_diagnostics.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from saipen_engine import findings  # noqa: E402


class LeanDiagnosticsSummaryTests(unittest.TestCase):
    def test_four_section_order_and_blocking_visibility(self) -> None:
        failures = ["cross-doc drift [saicritic-assignment] -- broken proof binding"]
        warnings = {
            "history-retention": [f"BOARD.md:{i} retired historical record" for i in range(1, 195)],
            "translation-stale": [f"README.{lang}.md stale" for lang in ("ru", "ja", "ee", "de")],
            "release-ledger": ["4 release(s) have a CHANGELOG entry but no git tag: v8.0.2"],
            "board-soft-cap": ["BOARD.md is 263 KB"],
        }
        rendered = findings.format_validation_summary(failures, warnings, all_warnings=False)
        lines = [line for _, line in rendered]
        text = "\n".join(lines)

        idx_blocking = text.index("--- Blocking problems (1) ---")
        idx_actionable = text.index("--- Actionable warnings (2 across 2 category(ies)) ---")
        idx_historical = text.index(
            "--- Historical / advisory findings (198 across 2 category(ies); "
            "separate from operational validity) ---"
        )
        idx_next = text.index("--- Next actions ---")
        self.assertLess(idx_blocking, idx_actionable)
        self.assertLess(idx_actionable, idx_historical)
        self.assertLess(idx_historical, idx_next)

        # Blocking failure is prominently rendered in section 1 without duplicating FAIL: lines.
        self.assertIn(f"BLOCKING: {failures[0]}", lines)
        self.assertFalse(any(ln.startswith("FAIL: ") for ln in lines))

        # Repeated historical/translation categories collapse to one grouped line each.
        hr_lines = [ln for ln in lines if ln.startswith("WARN [history-retention]:")]
        ts_lines = [ln for ln in lines if ln.startswith("WARN [translation-stale]:")]
        self.assertEqual(len(hr_lines), 1)
        self.assertIn("194 finding(s) grouped", hr_lines[0])
        self.assertEqual(len(ts_lines), 1)
        self.assertIn("4 finding(s) grouped", ts_lines[0])

        # Actionable warnings keep their verbatim lines.
        self.assertIn(
            "WARN [release-ledger]: 4 release(s) have a CHANGELOG entry but no git tag: v8.0.2",
            lines,
        )
        self.assertIn("WARN [board-soft-cap]: BOARD.md is 263 KB", lines)

    def test_single_historical_warning_keeps_verbatim_detail(self) -> None:
        warnings = {
            "accepted-legacy-debt": ["AD-000001 accepted at E-3"],
        }
        rendered = findings.format_validation_summary([], warnings, all_warnings=False)
        lines = [line for _, line in rendered]
        self.assertIn("WARN [accepted-legacy-debt]: AD-000001 accepted at E-3", lines)
        self.assertTrue(any("separate from operational validity" in ln for ln in lines))

    def test_all_warnings_route_preserves_every_individual_record(self) -> None:
        warnings = {
            "history-retention": [f"item-{i}" for i in range(5)],
            "translation-stale": [f"loc-{i}" for i in range(4)],
        }
        rendered = findings.format_validation_summary([], warnings, all_warnings=True)
        lines = [line for _, line in rendered]
        for i in range(5):
            self.assertIn(f"WARN [history-retention]: item-{i}", lines)
        for i in range(4):
            self.assertIn(f"WARN [translation-stale]: loc-{i}", lines)

    def test_partition_does_not_lose_warnings_or_alter_identities(self) -> None:
        warnings = {
            "history-retention": ["BOARD.md:115 ticket T-2280 retired"],
            "translation-stale": ["README.ru.md stale"],
            "release-ledger": ["4 release(s) lack tags"],
            "accepted-work-loss": ["SRC-466 closed as SOURCE_WORK_LOST"],
        }
        original_keys = {
            findings.classify("warning", msg, category=cat)["finding_key"]
            for cat, msgs in warnings.items()
            for msg in msgs
        }
        actionable, historical = findings.partition_warnings(warnings)
        recombined = {**actionable, **historical}
        self.assertEqual(
            sum(len(v) for v in recombined.values()),
            sum(len(v) for v in warnings.values()),
        )
        recombined_keys = {
            findings.classify("warning", msg, category=cat)["finding_key"]
            for cat, msgs in recombined.items()
            for msg in msgs
        }
        self.assertEqual(original_keys, recombined_keys)
        self.assertIn("release-ledger", actionable)
        self.assertIn("history-retention", historical)
        self.assertIn("translation-stale", historical)
        self.assertIn("accepted-work-loss", historical)

    def test_cli_human_refusal_surfaces_blocking_problems(self) -> None:
        import saipen as cli

        payload = {
            "ok": False,
            "code": "CONFORMANCE_UNHEALTHY",
            "detail": "conformance is CURRENT_FAIL: canonical validator reports FAIL",
            "conformance_status": {
                "status": "CURRENT_FAIL",
                "receipt": {
                    "blocking_findings": {
                        "problem_count": 1,
                        "warning_count": 207,
                        "problems": [
                            {
                                "rule_id": "cross_doc_drift",
                                "detail": "cross-doc drift [saicritic-assignment] -- broken",
                            }
                        ],
                    }
                },
            },
            "canonical_next_command": "saipen validate",
        }
        lines = cli._human_refusal_lines(payload)
        self.assertIn("conformance: CURRENT_FAIL", lines)
        self.assertIn("blocking (1):", lines)
        self.assertIn("  - cross-doc drift [saicritic-assignment] -- broken", lines)


if __name__ == "__main__":
    unittest.main()
