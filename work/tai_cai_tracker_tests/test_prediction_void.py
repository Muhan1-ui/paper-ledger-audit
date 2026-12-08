"""Offline tests for voiding frozen-but-unsettled predictions.

Synthetic ledgers only; the real paper ledger is never read or written.
"""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from outputs.tai_cai_tracker import cli
from outputs.tai_cai_tracker.ledger import (
    ALL_MARKET_OPTIONS,
    _content_hash,
    freeze_all_market_snapshot,
    freeze_prediction,
    invalidate_settlement,
    settle_prediction,
    verify_prediction_void,
    verify_settlement_invalidation,
    void_prediction,
)
from outputs.tai_cai_tracker.ledger_audit import ledger_audit

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
VOID_PAYLOAD = {
    "voided_at": "2026-03-01T12:00:00+00:00",
    "reason_code": "official_result_unavailable",
    "reason": "官方结果页未发布",
}


def _prediction(match_id="20990101001", kickoff_at="2099-01-01T20:00:00+08:00", role=None, captured_at="2099-01-01T18:00:00+08:00"):
    payload = {
        "market": "SPF",
        "match_id": match_id,
        "kickoff_at": kickoff_at,
        "captured_at": captured_at,
        "source_urls": {
            "S1": f"https://official.example.test/matches/{match_id}",
            "S2": f"https://odds.example.test/matches/{match_id}",
        },
        "outcomes": [
            {"label": "home_win", "probability": Decimal("0.50")},
            {"label": "draw", "probability": Decimal("0.30")},
            {"label": "away_win", "probability": Decimal("0.20")},
        ],
    }
    if role is not None:
        payload["prediction_role"] = role
    return freeze_prediction(payload)


def _write_jsonl(path, records):
    with Path(path).open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, default=str, ensure_ascii=False) + "\n")


def _line_count(path):
    return len(Path(path).read_text(encoding="utf-8").splitlines())


def _rehash(record):
    record = {key: value for key, value in record.items() if key != "content_hash"}
    record["content_hash"] = _content_hash(record)
    return record


def _all_market_snapshot(prediction):
    markets = {
        code: {"status": "skipped", "reason": "官方未发布"}
        for code in ALL_MARKET_OPTIONS
    }
    return freeze_all_market_snapshot({
        "schema_version": 2,
        "prediction_hash": prediction["content_hash"],
        "match_id": prediction["match_id"],
        "kickoff_at": prediction["kickoff_at"],
        "captured_at": prediction["captured_at"],
        "official_source_url": prediction["source_urls"]["S1"],
        "markets": markets,
    })


class PredictionVoidRecordTests(unittest.TestCase):
    def test_void_prediction_builds_verifiable_record(self):
        prediction = _prediction()
        record = void_prediction(prediction, VOID_PAYLOAD)

        verify_prediction_void(record)
        self.assertEqual(record["record_type"], "prediction_void")
        self.assertEqual(record["status"], "voided")
        self.assertEqual(record["prediction_hash"], prediction["content_hash"])
        self.assertEqual(record["match_id"], prediction["match_id"])
        self.assertEqual(record["kickoff_at"], prediction["kickoff_at"])
        self.assertEqual(
            set(record),
            {
                "record_type",
                "status",
                "prediction_hash",
                "voided_at",
                "reason_code",
                "reason",
                "match_id",
                "kickoff_at",
                "content_hash",
            },
        )

    def test_unknown_reason_code_is_rejected(self):
        prediction = _prediction()
        with self.assertRaises(ValueError):
            void_prediction(
                prediction,
                dict(VOID_PAYLOAD, reason_code="changed_my_mind"),
            )

    def test_non_string_reason_code_raises_value_error(self):
        prediction = _prediction()
        with self.assertRaises(ValueError):
            void_prediction(
                prediction,
                dict(VOID_PAYLOAD, reason_code=["official_result_unavailable"]),
            )
        record = void_prediction(prediction, VOID_PAYLOAD)
        record["reason_code"] = ["official_result_unavailable"]
        with self.assertRaises(ValueError):
            verify_prediction_void(record)

    def test_verify_settlement_invalidation_returns_record(self):
        prediction = _prediction()
        settlement = settle_prediction(
            prediction, "home_win", "https://official.example.test/results/1"
        )
        record = invalidate_settlement(settlement, {
            "settlement_hash": settlement["content_hash"],
            "prediction_hash": prediction["content_hash"],
            "invalidated_at": "2026-03-01T12:00:00+00:00",
            "reason_code": "identity_mismatch",
            "reason": "官方赛果对应错误场次",
            "official_result_url": "https://official.example.test/results/2",
            "official_result_identity": {
                "match_id": "20990101001",
                "match_num": "周日301",
                "match_date": "2099-01-01",
                "home_team": "Home",
                "away_team": "Away",
            },
        })

        self.assertIs(verify_settlement_invalidation(record), record)


class ReadRecordsVoidValidationTests(unittest.TestCase):
    def test_void_referencing_no_prior_prediction_is_rejected(self):
        prediction = _prediction()
        void = void_prediction(prediction, VOID_PAYLOAD)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            _write_jsonl(ledger, [void])
            with self.assertRaises(ValueError):
                cli.read_records(ledger)

    def test_void_identity_mismatch_is_rejected(self):
        prediction = _prediction()
        void = _rehash(dict(void_prediction(prediction, VOID_PAYLOAD), match_id="20990101009"))
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            _write_jsonl(ledger, [prediction, void])
            with self.assertRaises(ValueError):
                cli.read_records(ledger)

    def test_duplicate_void_is_rejected(self):
        prediction = _prediction()
        first = void_prediction(prediction, VOID_PAYLOAD)
        second = void_prediction(
            prediction,
            dict(VOID_PAYLOAD, voided_at="2026-03-02T12:00:00+00:00", reason="再次作废"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            _write_jsonl(ledger, [prediction, first, second])
            with self.assertRaises(ValueError):
                cli.read_records(ledger)


class VoidedPredictionSettlementTests(unittest.TestCase):
    def test_settle_rejects_voided_prediction(self):
        prediction = _prediction()
        void = void_prediction(prediction, VOID_PAYLOAD)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            _write_jsonl(ledger, [prediction, void])
            with self.assertRaises(ValueError):
                cli.settle(
                    ledger,
                    prediction["content_hash"],
                    "home_win",
                    "https://official.example.test/results/1",
                )

    def test_all_market_settle_rejects_snapshot_of_voided_prediction(self):
        prediction = _prediction()
        void = void_prediction(prediction, VOID_PAYLOAD)
        snapshot = _all_market_snapshot(prediction)
        payload = {
            "snapshot_hash": snapshot["content_hash"],
            "official_result_url": "https://official.example.test/results/1",
            "final_score": {"home": 1, "away": 0},
            "markets": {},
        }
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            input_path = Path(tmp) / "result.json"
            _write_jsonl(ledger, [prediction, void, snapshot])
            input_path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ValueError):
                cli.all_market_settle(input_path, ledger)

    def test_sporttery_settle_batch_excludes_voided_predictions(self):
        prediction = _prediction()
        void = void_prediction(prediction, VOID_PAYLOAD)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            _write_jsonl(ledger, [prediction, void])
            summary = cli.sporttery_settle_batch(ledger)

        self.assertEqual(summary["pending_predictions"], 0)
        self.assertEqual(summary["items"], [])


class SettledPredictionVoidTests(unittest.TestCase):
    def test_settled_prediction_cannot_be_voided(self):
        prediction = _prediction()
        settlement = settle_prediction(
            prediction, "home_win", "https://official.example.test/results/1"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            _write_jsonl(ledger, [prediction, settlement])
            with self.assertRaises(ValueError):
                cli.void_unsettled_prediction(
                    ledger,
                    prediction["match_id"],
                    prediction["kickoff_at"],
                    "已有结算",
                )
            self.assertEqual(_line_count(ledger), 2)


class VoidPredictionCommandTests(unittest.TestCase):
    def test_second_void_is_already_voided_and_ledger_is_unchanged(self):
        prediction = _prediction()
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            _write_jsonl(ledger, [prediction])

            first = cli.void_unsettled_prediction(
                ledger, prediction["match_id"], prediction["kickoff_at"], "官方结果未发布"
            )
            lines_after_first = _line_count(ledger)
            second = cli.void_unsettled_prediction(
                ledger, prediction["match_id"], prediction["kickoff_at"], "重复调用"
            )

            self.assertEqual(first["status"], "voided")
            self.assertEqual(first["pending_remaining"], 0)
            self.assertEqual(second["status"], "already_voided")
            self.assertEqual(second["reason"], "官方结果未发布")
            self.assertEqual(_line_count(ledger), lines_after_first)
            self.assertEqual(lines_after_first, 2)

    def test_missing_or_ambiguous_match_is_rejected(self):
        kickoff_at = "2099-01-01T20:00:00+08:00"
        comparison_only = _prediction(role="comparison")
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            _write_jsonl(ledger, [comparison_only])
            with self.assertRaises(ValueError):
                cli.void_unsettled_prediction(
                    ledger, "20990101001", kickoff_at, "找不到 primary"
                )

        first = _prediction()
        second = _prediction(role=None)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            _write_jsonl(ledger, [first, second])
            with self.assertRaises(ValueError):
                cli.void_unsettled_prediction(
                    ledger, "20990101001", kickoff_at, "两条 primary"
                )


class SettlementQueueVoidTests(unittest.TestCase):
    def test_queue_excludes_voided_predictions(self):
        voided = _prediction(match_id="20990101001")
        pending = _prediction(match_id="20990101002")
        record = void_prediction(voided, VOID_PAYLOAD)

        queue = cli.settlement_queue([voided, pending, record])

        self.assertEqual(queue["pending_predictions"], 1)
        self.assertEqual(queue["voided_count"], 1)
        self.assertEqual(queue["items"][0]["prediction_hash"], pending["content_hash"])


class LedgerAuditVoidTests(unittest.TestCase):
    def test_stale_pending_skips_voided_predictions(self):
        kickoff_at = (NOW - timedelta(days=40)).isoformat()
        captured_at = (NOW - timedelta(days=41)).isoformat()
        voided = _prediction(match_id="20990101001", kickoff_at=kickoff_at, captured_at=captured_at)
        stale = _prediction(match_id="20990101002", kickoff_at=kickoff_at, captured_at=captured_at)
        void = void_prediction(voided, VOID_PAYLOAD)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            _write_jsonl(ledger, [voided, stale, void])
            result = ledger_audit(ledger, days=30, now=NOW)

        stale_pending = result["stale_pending"]
        self.assertEqual(stale_pending["count"], 1)
        self.assertEqual(stale_pending["voided_skipped"], 1)
        self.assertEqual(stale_pending["invalid_void"], 0)
        self.assertEqual(stale_pending["items"][0]["match_id"], "20990101002")


if __name__ == "__main__":
    unittest.main()