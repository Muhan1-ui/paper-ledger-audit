"""Offline tests for the ledger-audit subcommand.

Fabricates a synthetic immutable ledger and prematch scheduler log in temp dirs;
no real ledger is read and no network is used.
"""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from outputs.tai_cai_tracker.ledger_audit import ledger_audit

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


def _scheduler(timestamp, mode="prematch", status="completed"):
    return {"mode": mode, "status": status, "timestamp": timestamp}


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
        # Scheduler completed prematch on 3 days; ledger only covers 2 of them.
        scheduler = [
            _scheduler("2026-02-27T09:00:00+08:00"),
            _scheduler("2026-02-28T09:00:00+08:00"),
            _scheduler("2026-03-01T09:00:00+08:00"),
            _scheduler("2026-02-26T09:00:00+08:00", status="failed"),
            _scheduler("2026-02-26T09:00:00+08:00", mode="review"),
        ]
        ledger = [
            _prediction("A1", _ts(-1), "h1", captured_at="2026-02-27T08:00:00+08:00"),
            _prediction("A2", _ts(-1), "h2", captured_at="2026-02-28T08:00:00+08:00"),
        ]
        result = _run(ledger, scheduler)
        self.assertEqual(result["window_gaps"]["dates"], ["2026-03-01"])
        self.assertEqual(result["window_gaps"]["count"], 1)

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
        self.assertEqual(result["counts"], {"window_gaps": 0, "duplicate_primary": 0, "stale_pending": 0})


if __name__ == "__main__":
    unittest.main()
