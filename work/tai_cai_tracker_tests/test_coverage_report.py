"""Offline tests for the coverage-report subcommand wiring.

Fabricates an immutable ledger and a prematch scheduler log in a temp dir,
then exercises coverage_report() directly; no network access.
"""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from outputs.tai_cai_tracker.cli import coverage_report, format_coverage_report

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
FIVE_MARKETS = ("spf", "hhad", "crs", "ttg", "hafu")


def _ts(days_ago=1):
    return (NOW - timedelta(days=days_ago)).isoformat()


def _write_jsonl(path, records):
    with Path(path).open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _prematch(timestamp, items):
    return {"mode": "prematch", "timestamp": timestamp, "output": {"items": items}}


def _run(ledger_records, scheduler_records):
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        ledger = tmp_path / "ledger.jsonl"
        scheduler = tmp_path / "scheduler.jsonl"
        output = tmp_path / "coverage.jsonl"
        _write_jsonl(ledger, ledger_records)
        _write_jsonl(scheduler, scheduler_records)
        return coverage_report(
            days=7,
            ledger_path=ledger,
            scheduler_log_path=scheduler,
            output_path=output,
            now=NOW,
        )


class CoverageReportTests(unittest.TestCase):
    def test_freeze_rate_numerator_denominator(self):
        items = (
            [{"status": "frozen"}] * 3
            + [{"status": "blocked"}] * 2
            + [{"status": "observation_only"}]
        )
        summary = _run([], [_prematch(_ts(), items)])
        self.assertEqual(summary["freeze"]["numerator"], 3)
        self.assertEqual(summary["freeze"]["denominator"], 6)
        self.assertAlmostEqual(summary["freeze"]["rate"], 0.5)
        self.assertEqual(summary["block"]["numerator"], 2)
        self.assertEqual(summary["observation"]["numerator"], 1)

    def test_xg_coverage_counts_only_primary(self):
        ledger = [
            {
                "record_type": "prediction",
                "prediction_role": "primary",
                "captured_at": _ts(),
                "content_hash": "h1",
                "xg_inputs": {"evidence": {}},
            },
            {
                "record_type": "prediction",
                "prediction_role": "primary",
                "captured_at": _ts(),
                "content_hash": "h2",
            },
            {
                "record_type": "prediction",
                "prediction_role": "comparison",
                "captured_at": _ts(),
                "content_hash": "h3",
                "xg_inputs": {"evidence": {}},
            },
        ]
        summary = _run(ledger, [])
        self.assertEqual(summary["xg_coverage"]["denominator"], 2)
        self.assertEqual(summary["xg_coverage"]["numerator"], 1)
        self.assertAlmostEqual(summary["xg_coverage"]["rate"], 0.5)

    def test_understat_failure_is_listed_separately(self):
        items = [
            {
                "status": "frozen",
                "collection_diagnostics": {
                    "xg_source_cascade": [
                        {"provider": "Understat", "status": "unavailable"},
                        {"provider": "FotMob", "status": "selected"},
                        {"provider": "Wikipedia", "status": "unavailable"},
                    ]
                },
            }
        ]
        summary = _run([], [_prematch(_ts(), items)])
        self.assertEqual(summary["understat_retired"]["failure"], 1)
        self.assertNotIn("Understat", summary["sources"])
        availability = summary["source_availability_excluding_understat"]
        self.assertEqual(availability["success"], 1)
        self.assertEqual(availability["failure"], 1)
        self.assertEqual(availability["denominator"], 2)

    def test_five_market_requires_all_five_frozen(self):
        full = {code: {"status": "frozen"} for code in FIVE_MARKETS}
        partial = {
            "spf": {"status": "frozen"},
            "hhad": {"status": "pending"},
            "crs": {"status": "frozen"},
            "ttg": {"status": "frozen"},
            "hafu": {"status": "frozen"},
        }
        ledger = [
            {"record_type": "prediction", "prediction_role": "primary", "captured_at": _ts(), "content_hash": "h1"},
            {"record_type": "prediction", "prediction_role": "primary", "captured_at": _ts(), "content_hash": "h2"},
            {"record_type": "all_market_snapshot", "captured_at": _ts(), "prediction_hash": "h1", "markets": full},
            {"record_type": "all_market_snapshot", "captured_at": _ts(), "prediction_hash": "h2", "markets": partial},
        ]
        summary = _run(ledger, [])
        self.assertEqual(summary["five_market_snapshot"]["denominator"], 2)
        self.assertEqual(summary["five_market_snapshot"]["numerator"], 1)

    def test_json_summary_has_expected_keys(self):
        full = {code: {"status": "frozen"} for code in FIVE_MARKETS}
        ledger = [
            {
                "record_type": "prediction",
                "prediction_role": "primary",
                "captured_at": _ts(),
                "content_hash": "h1",
                "xg_inputs": {"evidence": {}},
            },
            {"record_type": "all_market_snapshot", "captured_at": _ts(), "prediction_hash": "h1", "markets": full},
        ]
        scheduler = [_prematch(_ts(), [{"status": "frozen"}, {"status": "blocked"}])]
        summary = _run(ledger, scheduler)
        parsed = json.loads(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        for key in ("freeze", "xg_coverage", "five_market_snapshot", "sources"):
            self.assertIn(key, parsed)
        self.assertIsInstance(parsed["freeze"]["numerator"], int)
        self.assertIsInstance(parsed["freeze"]["denominator"], int)
        self.assertIsInstance(parsed["xg_coverage"]["rate"], (int, float))
        self.assertIsInstance(parsed["five_market_snapshot"]["rate"], (int, float))

    def test_format_includes_ledger_audit_section(self):
        summary = _run([], [_prematch(_ts(), [{"status": "frozen"}])])
        text = format_coverage_report(summary)
        self.assertIn("台账体检", text)
        section = text.split("台账体检", 1)[1]
        gap_line, dup_line, stale_line = [
            line.strip() for line in section.strip().splitlines()[:3]
        ]
        self.assertRegex(gap_line, r"空窗 \d+ 天")
        self.assertRegex(dup_line, r"重复 primary \d+ 组")
        self.assertRegex(stale_line, r"超期未结算 \d+ 条")

    def test_eligible_gap_days_annotated(self):
        scheduler = [
            {
                "mode": "prematch",
                "status": "completed",
                "timestamp": _ts(2),
                "eligible_count": 5,
                "frozen_count": 0,
            }
        ]
        summary = _run([], scheduler)
        audit = summary["ledger_audit"]
        self.assertEqual(audit["window_gaps"]["count"], 1)
        self.assertEqual(audit["window_gaps"]["gaps"][0]["eligible_total"], 5)
        text = format_coverage_report(summary)
        self.assertIn("eligible>0 的 1 天", text)

    def test_empty_ledger_audit_still_prints_zeros(self):
        summary = _run([], [])
        summary["ledger_audit"] = {}
        text = format_coverage_report(summary)
        self.assertIn("台账体检", text)
        self.assertIn("空窗 0 天", text)
        self.assertIn("重复 primary 0 组", text)
        self.assertIn("超期未结算 0 条", text)

    def test_old_summary_without_audit_key_is_tolerated(self):
        summary = _run([], [])
        del summary["ledger_audit"]
        text = format_coverage_report(summary)
        self.assertIn("台账体检", text)
        self.assertIn("空窗 0 天", text)

    def test_pregame_no_sofascore_candidate(self):
        pregame_path = (
            Path(__file__).resolve().parents[2] / "outputs" / "tai_cai_tracker" / "pregame.py"
        )
        text = pregame_path.read_text(encoding="utf-8")
        self.assertNotIn('add_candidate("SofaScore"', text)
        self.assertIn('SofaScore split-xG stays retired', text)


if __name__ == "__main__":
    unittest.main()
