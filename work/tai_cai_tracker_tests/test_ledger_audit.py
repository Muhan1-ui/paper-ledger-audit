"""Offline tests for the ledger-audit subcommand.

Fabricates a synthetic immutable ledger and prematch scheduler log in temp dirs;
no real ledger is read and no network is used.
"""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from outputs.tai_cai_tracker.ledger import _content_hash
from outputs.tai_cai_tracker.ledger_audit import (
    _run_counts,
    format_ledger_audit,
    ledger_audit,
)

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)


def _ts(days_ago=0):
    return (NOW - timedelta(days=days_ago)).isoformat()


def _write_jsonl(path, records):
    with Path(path).open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _prediction(match_id, kickoff_at, content_hash, captured_at=None, role="primary", **extra):
    record = {
        "record_type": "prediction",
        "match_id": match_id,
        "kickoff_at": kickoff_at,
        "content_hash": content_hash,
        "captured_at": captured_at or _ts(),
    }
    if role is not None:
        record["prediction_role"] = role
    record.update(extra)
    return record


def _scheduler(timestamp, mode="prematch", status="completed", **extra):
    record = {"mode": mode, "status": status, "timestamp": timestamp}
    record.update(extra)
    return record


def _void(prediction, **overrides):
    record = {
        "record_type": "prediction_void",
        "status": "voided",
        "prediction_hash": prediction["content_hash"],
        "voided_at": _ts(),
        "reason_code": "official_result_unavailable",
        "reason": "官方结果未发布",
        "match_id": prediction["match_id"],
        "kickoff_at": prediction["kickoff_at"],
    }
    record.update(overrides)
    record["content_hash"] = _content_hash(record)
    return record


def _run(ledger_records, scheduler_records, days=30):
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        ledger = tmp_path / "ledger.jsonl"
        scheduler = tmp_path / "scheduler.jsonl"
        _write_jsonl(ledger, ledger_records)
        _write_jsonl(scheduler, scheduler_records)
        return ledger_audit(ledger, scheduler_path=scheduler, days=days, now=NOW)


class LedgerAuditTests(unittest.TestCase):
    def test_window_gaps_lists_days_without_predictions(self):
        # Scheduler completed prematch on 3 past days; ledger covers 2 of them.
        # Today (2026-03-01) is still in progress and must not be a gap.
        scheduler = [
            _scheduler("2026-02-26T09:00:00+08:00", eligible_count=4, frozen_count=1),
            # Counts may also sit in the line's JSON output payload.
            _scheduler(
                "2026-02-26T21:00:00+08:00",
                output=['{"eligible_count": 2, "frozen_count": 1}'],
            ),
            _scheduler("2026-02-27T09:00:00+08:00", eligible_count=3, frozen_count=3),
            _scheduler("2026-02-28T09:00:00+08:00", eligible_count=3, frozen_count=2),
            _scheduler("2026-03-01T09:00:00+08:00", eligible_count=5, frozen_count=0),
            _scheduler("2026-02-25T09:00:00+08:00", status="failed"),
            _scheduler("2026-02-25T09:00:00+08:00", mode="review"),
        ]
        ledger = [
            _prediction("A1", _ts(-1), "h1", captured_at="2026-02-27T08:00:00+08:00"),
            _prediction("A2", _ts(-1), "h2", captured_at="2026-02-28T08:00:00+08:00"),
        ]
        result = _run(ledger, scheduler)
        gaps = result["window_gaps"]
        self.assertEqual(gaps["dates"], ["2026-02-26"])
        self.assertEqual(gaps["count"], 1)
        self.assertEqual(
            gaps["gaps"],
            [
                {
                    "date": "2026-02-26",
                    "prematch_runs": 2,
                    "eligible_total": 6,
                    "frozen_total": 2,
                }
            ],
        )

    def test_today_with_collection_but_no_prediction_is_not_a_gap(self):
        scheduler = [
            _scheduler("2026-02-28T09:00:00+08:00", eligible_count=1, frozen_count=1),
            _scheduler("2026-03-01T09:00:00+08:00", eligible_count=5, frozen_count=0),
        ]
        ledger = [
            _prediction("T1", _ts(-1), "h1", captured_at="2026-02-28T08:00:00+08:00"),
        ]
        result = _run(ledger, scheduler)
        self.assertEqual(result["window_gaps"]["dates"], [])
        self.assertEqual(result["window_gaps"]["gaps"], [])
        self.assertEqual(result["window_gaps"]["count"], 0)

    def test_gap_with_zero_eligible_still_listed(self):
        scheduler = [_scheduler("2026-02-25T09:00:00+08:00")]
        result = _run([], scheduler)
        self.assertEqual(
            result["window_gaps"]["gaps"],
            [
                {
                    "date": "2026-02-25",
                    "prematch_runs": 1,
                    "eligible_total": 0,
                    "frozen_total": 0,
                }
            ],
        )

    def test_duplicate_primary_flags_same_match(self):
        ledger = [
            _prediction("周五201", "2026-03-05T20:00:00+08:00", "abcdef0123456789", role="primary"),
            # Missing prediction_role is treated as primary.
            _prediction("周五201", "2026-03-05T20:00:00+08:00", "ffffffff00000000", role=None),
            _prediction("周六202", "2026-03-06T20:00:00+08:00", "cccccccc00000000", role="comparison"),
            _prediction("周六202", "2026-03-06T20:00:00+08:00", "dddddddd00000000", role="primary"),
        ]
        result = _run(ledger, [])
        groups = result["duplicate_primary"]["groups"]
        self.assertEqual(result["duplicate_primary"]["count"], 1)
        self.assertEqual(groups[0]["match_id"], "周五201")
        self.assertEqual(groups[0]["count"], 2)
        self.assertEqual(groups[0]["content_hashes"], ["abcdef01", "ffffffff"])

    def test_stale_pending_reports_overdue_unsent_settled(self):
        ledger = [
            _prediction(
                "周日301",
                _ts(40),
                "stalehash0000000",
                match_context={"home_team": "Home", "away_team": "Away"},
            ),
            _prediction("周日302", _ts(40), "settledhash00000"),
            {
                "record_type": "settlement",
                "prediction_hash": "settledhash00000",
                "content_hash": "s1",
            },
        ]
        result = _run(ledger, [])
        items = result["stale_pending"]["items"]
        self.assertEqual(result["stale_pending"]["count"], 1)
        self.assertEqual(items[0]["match_id"], "周日301")
        self.assertEqual(items[0]["days_overdue"], 40)
        self.assertEqual(items[0]["home_team"], "Home")
        self.assertEqual(items[0]["away_team"], "Away")

    def test_invalid_void_does_not_suppress_stale_pending(self):
        stale = _prediction("周日301", _ts(40), "stalehash0000000")
        void = _void(stale)
        del void["reason"]
        void.pop("content_hash")
        void["content_hash"] = _content_hash(void)
        result = _run([stale, void], [])
        stale_pending = result["stale_pending"]
        self.assertEqual(stale_pending["count"], 1)
        self.assertEqual(stale_pending["voided_skipped"], 0)
        self.assertEqual(stale_pending["invalid_void"], 1)
        self.assertEqual(stale_pending["items"][0]["match_id"], "周日301")

    def test_void_with_mismatched_identity_is_counted_invalid(self):
        stale = _prediction("周日301", _ts(40), "stalehash0000000")
        result = _run([stale, _void(stale, match_id="周日999")], [])
        stale_pending = result["stale_pending"]
        self.assertEqual(stale_pending["count"], 1)
        self.assertEqual(stale_pending["voided_skipped"], 0)
        self.assertEqual(stale_pending["invalid_void"], 1)

    def test_run_counts_normalizes_output_shapes(self):
        self.assertEqual(
            _run_counts({"output": ['{"eligible_count": 2, "frozen_count": 1}']}),
            (2, 1),
        )
        self.assertEqual(
            _run_counts({"output": {"eligible_count": 3, "frozen_count": 2}}),
            (3, 2),
        )
        self.assertEqual(
            _run_counts({"output": '{"eligible_count": 4, "frozen_count": 3}'}),
            (4, 3),
        )

    def test_run_counts_none_line_counts_fall_back_to_output(self):
        self.assertEqual(
            _run_counts({
                "eligible_count": None,
                "frozen_count": None,
                "output": [{"eligible_count": 5, "frozen_count": 4}],
            }),
            (5, 4),
        )

    def test_all_clean_yields_empty_sections(self):
        scheduler = [_scheduler("2026-02-27T09:00:00+08:00")]
        ledger = [
            _prediction("M1", _ts(-1), "hash1", captured_at="2026-02-27T08:00:00+08:00"),
            _prediction("M2", _ts(-1), "hash2", captured_at="2026-02-27T08:00:00+08:00"),
        ]
        result = _run(ledger, scheduler)
        self.assertEqual(result["window_gaps"]["count"], 0)
        self.assertEqual(result["duplicate_primary"]["count"], 0)
        self.assertEqual(result["stale_pending"]["count"], 0)
        self.assertEqual(result["counts"], {
            "window_gaps": 0,
            "duplicate_primary": 0,
            "duplicate_primary_historical": 0,
            "duplicate_primary_recent": 0,
            "stale_pending": 0,
        })

    def test_duplicate_primary_before_cutoff_is_historical(self):
        ledger = [
            _prediction("旧201", "2026-09-13T20:00:00+08:00", "old1", role="primary"),
            _prediction("旧201", "2026-09-13T20:00:00+08:00", "old2", role="primary"),
        ]
        result = _run(ledger, [])
        group = result["duplicate_primary"]["groups"][0]
        self.assertTrue(group["is_historical"])
        self.assertEqual(result["counts"]["duplicate_primary_historical"], 1)
        self.assertEqual(result["counts"]["duplicate_primary_recent"], 0)

    def test_duplicate_primary_after_cutoff_is_recent(self):
        ledger = [
            _prediction("新201", "2026-12-01T20:00:00+08:00", "new1", role="primary"),
            _prediction("新201", "2026-12-01T20:00:00+08:00", "new2", role="primary"),
        ]
        result = _run(ledger, [])
        group = result["duplicate_primary"]["groups"][0]
        self.assertFalse(group["is_historical"])
        self.assertEqual(result["counts"]["duplicate_primary_historical"], 0)
        self.assertEqual(result["counts"]["duplicate_primary_recent"], 1)

    def test_text_output_splits_historical_and_recent_counts(self):
        ledger = [
            _prediction("旧201", "2026-09-13T20:00:00+08:00", "old1", role="primary"),
            _prediction("旧201", "2026-09-13T20:00:00+08:00", "old2", role="primary"),
            _prediction("新201", "2026-12-01T20:00:00+08:00", "new1", role="primary"),
            _prediction("新201", "2026-12-01T20:00:00+08:00", "new2", role="primary"),
        ]
        text = format_ledger_audit(_run(ledger, []))
        self.assertIn("重复 primary 2 组（历史遗留 1、近期新增 1）", text)
        self.assertIn("旧201 @ 2026-09-13T20:00:00+08:00", text)
        self.assertIn("(历史)", text)

    def test_text_output_accepts_old_format_summary_without_new_keys(self):
        # A pre-upgrade summary: counts lacks the two split keys, groups lack
        # is_historical. format_ledger_audit must not raise a KeyError.
        old_summary = {
            "generated_at": "2026-09-21T00:00:00+08:00",
            "checked_days": 30,
            "window_gaps": {"dates": [], "gaps": [], "count": 0},
            "duplicate_primary": {
                "count": 1,
                "groups": [
                    {
                        "match_id": "旧201",
                        "kickoff_at": "2026-09-13T20:00:00+08:00",
                        "count": 2,
                        "content_hashes": ["old1", "old2"],
                    }
                ],
            },
            "stale_pending": {"items": [], "count": 0},
            "counts": {"window_gaps": 0, "duplicate_primary": 1, "stale_pending": 0},
        }
        text = format_ledger_audit(old_summary)
        self.assertIn("重复 primary", text)


if __name__ == "__main__":
    unittest.main()
