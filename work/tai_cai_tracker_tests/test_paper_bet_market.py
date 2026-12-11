"""Market-specific paper bet tests: HHAD generation, TTG ban, dedupe, by-market.

Covers the parallel HHAD market and the by-market report section. Everything is
built from synthetic records; no real ledger is read. Paper accounting only --
nothing here places, funds, or recommends a lottery bet.
"""

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from outputs.tai_cai_tracker.paper_bet import (
    _caliber_metrics,
    _select_market_bet,
    generate_bets,
    report,
)

MATCH_ID = "20260724001"
KICKOFF = "2026-07-24T20:00:00+08:00"


def make_snapshot(markets, content_hash="snap1", match_id=MATCH_ID, kickoff_at=KICKOFF):
    """Build a frozen ``all_market_snapshot`` carrying the given market tables."""
    return {
        "record_type": "all_market_snapshot",
        "status": "frozen",
        "content_hash": content_hash,
        "match_id": match_id,
        "kickoff_at": kickoff_at,
        "markets": markets,
    }


def make_market(probabilities, prizes):
    return {
        "probabilities": dict(probabilities),
        "official_fixed_prizes": dict(prizes),
    }


def make_spf_prediction(content_hash, match_id=MATCH_ID, kickoff_at=KICKOFF):
    """A frozen SPF prediction record that ``generate_bets`` will select from."""
    return {
        "record_type": "prediction",
        "status": "frozen",
        "market": "SPF",
        "content_hash": content_hash,
        "match_id": match_id,
        "kickoff_at": kickoff_at,
        "match_context": {"competition": "Test League", "home_team": "H", "away_team": "A"},
        "outcomes": [
            {"label": "home_win", "probability": 0.52},
            {"label": "draw", "probability": 0.28},
            {"label": "away_win", "probability": 0.20},
        ],
        "fixed_prizes": {"home_win": "2.0", "draw": "3.5", "away_win": "4.0"},
        "model": {},
    }


def make_settled_bet(bet_id, market, pnl, won, stake="10", odds="2.0", match_id=MATCH_ID):
    bet = {
        "bet_id": bet_id,
        "match_id": match_id,
        "kickoff_at": KICKOFF,
        "label": "home_win",
        "odds": odds,
        "stake": stake,
        "pnl": pnl,
        "won": won,
        "settled_at": "2026-07-25T00:00:00+00:00",
        "strategy": "ev_gt_0.0",
    }
    if market is not None:
        bet["market"] = market
    return bet


class MarketSelectionTests(unittest.TestCase):
    def test_hhad_positive_ev_generates_one_bet_with_hand_calc_ev(self):
        # EV(home)=0.55*2.0-1=+0.10, EV(draw)=0.25*3.2-1=-0.20,
        # EV(away)=0.20*4.5-1=-0.10 -> home is the sole positive-EV pick.
        snapshot = make_snapshot(
            {
                "hhad": make_market(
                    {"home_win": 0.55, "draw": 0.25, "away_win": 0.20},
                    {"home_win": "2.0", "draw": "3.2", "away_win": "4.5"},
                )
            }
        )

        bet, reason = _select_market_bet(
            "hhad", snapshot, Decimal("0"), 10.0, content_hash="abc123"
        )

        self.assertIsNone(reason)
        self.assertIsNotNone(bet)
        self.assertEqual(bet["market"], "hhad")
        self.assertEqual(bet["label"], "home_win")
        self.assertEqual(bet["odds"], "2.0")
        self.assertAlmostEqual(float(bet["ev"]), 0.10, places=4)

    def test_hhad_non_positive_ev_generates_no_bet(self):
        # Every option is EV <= 0: 0.45*2.0-1=-0.10, 0.30*3.0-1=-0.10,
        # 0.25*3.5-1=-0.125.
        snapshot = make_snapshot(
            {
                "hhad": make_market(
                    {"home_win": 0.45, "draw": 0.30, "away_win": 0.25},
                    {"home_win": "2.0", "draw": "3.0", "away_win": "3.5"},
                )
            }
        )

        bet, reason = _select_market_bet(
            "hhad", snapshot, Decimal("0"), 10.0, content_hash="abc123"
        )

        self.assertIsNone(bet)
        self.assertEqual(reason, "ev_not_above_threshold")

    def test_ttg_is_banned_even_when_ev_is_positive(self):
        # Positive EV by construction (0.6*2.0-1=+0.20); the ban must still fire.
        snapshot = make_snapshot(
            {
                "ttg": make_market(
                    {"home_win": 0.6, "draw": 0.2, "away_win": 0.2},
                    {"home_win": "2.0", "draw": "4.0", "away_win": "4.0"},
                )
            }
        )

        buffer = StringIO()
        with redirect_stdout(buffer):
            bet, reason = _select_market_bet(
                "ttg", snapshot, Decimal("0"), 10.0, content_hash="abc123"
            )

        self.assertIsNone(bet)
        self.assertEqual(reason, "banned_market")
        self.assertIn("跳过玩法 ttg", buffer.getvalue())


class MarketGenerationTests(unittest.TestCase):
    def test_duplicate_same_match_market_yields_one_bet(self):
        # Two frozen predictions for the same fixture (different hashes) would
        # both pass EV; match-level dedupe must keep exactly one.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger_path = tmp_path / "ledger.jsonl"
            out_path = tmp_path / "bets.jsonl"
            ledger = [
                make_spf_prediction("aaaa1111"),
                make_spf_prediction("bbbb2222"),
            ]
            ledger_path.write_text(
                "\n".join(json.dumps(row) for row in ledger) + "\n", encoding="utf-8"
            )

            new_bets = generate_bets(ledger_path, out_path, threshold=0.0, stake=10.0)

        self.assertEqual(len(new_bets), 1)
        self.assertNotIn("market", new_bets[0])  # SPF bet carries no market field


class MatchAggregationTests(unittest.TestCase):
    def test_spf_and_hhad_same_match_collapse_to_one_observation(self):
        # Same fixture: SPF +5, HHAD -10. Match caliber = (5-10)/(10+10) = -0.25
        # over ONE observation, not two independent samples.
        bets = [
            make_settled_bet("s1", None, "5.00", True),
            make_settled_bet("h1", "hhad", "-10.00", False),
        ]

        metrics = _caliber_metrics(bets)

        self.assertEqual(metrics["n_bet_id"], 2)
        self.assertEqual(metrics["n_matches"], 1)
        self.assertEqual(metrics["match"]["n"], 1)
        self.assertAlmostEqual(float(metrics["match"]["roi"]), -0.25, places=10)


class ParallelMarketGateTests(unittest.TestCase):
    """ENABLE_PARALLEL_MARKET gating and the "kickoff must be in the future" gate."""

    def _ledger_with_hhad(self, kickoff):
        """A frozen SPF prediction + same-fixture HHAD snapshot with positive EV."""
        prediction = make_spf_prediction("aaaa1111", kickoff_at=kickoff)
        snapshot = make_snapshot(
            {
                "hhad": make_market(
                    {"home_win": 0.55, "draw": 0.25, "away_win": 0.20},
                    {"home_win": "2.0", "draw": "3.2", "away_win": "4.5"},
                )
            },
            content_hash="snap1",
            kickoff_at=kickoff,
        )
        return [prediction, snapshot]

    def test_switch_off_generates_no_hhad(self):
        # Default ENABLE_PARALLEL_MARKET is False; a future fixture with a
        # positive-EV HHAD table must still yield no hhad bet, and the run must
        # print the one-line "strategy off" notice. SPF is left untouched.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger_path = tmp_path / "ledger.jsonl"
            out_path = tmp_path / "bets.jsonl"
            ledger = self._ledger_with_hhad("2099-01-01T20:00:00+08:00")
            ledger_path.write_text(
                "\n".join(json.dumps(row) for row in ledger) + "\n", encoding="utf-8"
            )

            buffer = StringIO()
            with redirect_stdout(buffer):
                new_bets = generate_bets(
                    ledger_path, out_path, threshold=0.0, stake=10.0
                )

        self.assertFalse(any(bet.get("market") == "hhad" for bet in new_bets))
        self.assertTrue(any(bet.get("market") is None for bet in new_bets))
        self.assertIn("跳过让球(hhad)：策略默认关闭", buffer.getvalue())

    def test_switch_on_but_started_match_generates_no_hhad(self):
        # Switch forced on, but the fixture kicked off in the past: the kickoff
        # gate must still block hhad and count it in skipped_started.
        stats: dict[str, int] = {}
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger_path = tmp_path / "ledger.jsonl"
            out_path = tmp_path / "bets.jsonl"
            ledger = self._ledger_with_hhad("2000-01-01T20:00:00+08:00")
            ledger_path.write_text(
                "\n".join(json.dumps(row) for row in ledger) + "\n", encoding="utf-8"
            )

            buffer = StringIO()
            with patch(
                "outputs.tai_cai_tracker.paper_bet.ENABLE_PARALLEL_MARKET", True
            ), redirect_stdout(buffer):
                new_bets = generate_bets(
                    ledger_path, out_path, threshold=0.0, stake=10.0, stats=stats
                )

        self.assertFalse(any(bet.get("market") == "hhad" for bet in new_bets))
        self.assertEqual(stats.get("skipped_started"), 1)


class ByMarketReportTests(unittest.TestCase):
    def test_report_prints_by_market_section_with_spf_and_hhad_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger_path = tmp_path / "ledger.jsonl"
            out_path = tmp_path / "bets.jsonl"
            ledger_path.write_text("", encoding="utf-8")
            bets = [
                make_settled_bet("s1", None, "5.00", True),
                make_settled_bet("h1", "hhad", "-10.00", False),
            ]
            out_path.write_text(
                "\n".join(json.dumps(row) for row in bets) + "\n", encoding="utf-8"
            )

            buffer = StringIO()
            with redirect_stdout(buffer):
                report(ledger_path, out_path, current_threshold=0.0)

        output = buffer.getvalue()
        self.assertIn("== 按玩法拆分", output)
        section = output.split("== 按玩法拆分", 1)[1]
        self.assertRegex(section, r"(?m)^\s+spf\b")
        self.assertRegex(section, r"(?m)^\s+hhad\b")


if __name__ == "__main__":
    unittest.main()
