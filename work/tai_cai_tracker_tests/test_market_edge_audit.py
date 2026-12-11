"""Tests for the read-only five-market edge audit (``scripts/market_edge_audit.py``).

Constructed data only. Everything here is paper accounting — no bet is placed.
"""

import importlib.util
import unittest
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "market_edge_audit.py"
_spec = importlib.util.spec_from_file_location("market_edge_audit", _SCRIPT)
mea = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mea)


class IndependenceTests(unittest.TestCase):
    def test_prize_derived_probability_is_not_independent(self):
        # q = {a: 0.5, b: 0.25, c: 0.25}; probs copied from q within tolerance.
        prizes = {"a": 2.0, "b": 4.0, "c": 4.0}
        probs = {"a": 0.5, "b": 0.25, "c": 0.25}
        self.assertFalse(mea.is_independent(prizes, probs))

    def test_probability_with_independent_info_is_independent(self):
        prizes = {"a": 2.0, "b": 4.0, "c": 4.0}
        probs = {"a": 0.6, "b": 0.2, "c": 0.2}
        self.assertTrue(mea.is_independent(prizes, probs))


class PayoffTests(unittest.TestCase):
    def test_hit_and_miss_payoff_with_string_prize(self):
        # prize string "2.50" -> float; hit pays stake*(prize-1), miss loses stake.
        self.assertAlmostEqual(mea.payoff(2.5, True), 15.0)
        self.assertAlmostEqual(mea.payoff(2.5, False), -10.0)

        obs_hit = mea._observe(
            {"h": "2.50", "d": "4.00", "a": "4.00"},
            {"h": "0.60", "d": "0.20", "a": "0.20"},
            "h",
        )
        self.assertTrue(obs_hit["independent"])
        self.assertTrue(obs_hit["placed"])
        self.assertTrue(obs_hit["hit"])
        self.assertAlmostEqual(obs_hit["payoff"], 15.0)

        obs_miss = mea._observe(
            {"h": "2.50", "d": "4.00", "a": "4.00"},
            {"h": "0.60", "d": "0.20", "a": "0.20"},
            "a",
        )
        self.assertTrue(obs_miss["placed"])
        self.assertFalse(obs_miss["hit"])
        self.assertAlmostEqual(obs_miss["payoff"], -10.0)

    def test_no_bet_when_ev_not_positive(self):
        # probs = devig -> not independent -> never placed.
        obs = mea._observe(
            {"a": 2.0, "b": 4.0, "c": 4.0},
            {"a": 0.5, "b": 0.25, "c": 0.25},
            "a",
        )
        self.assertFalse(obs["independent"])
        self.assertFalse(obs["placed"])


class EmptyInputTests(unittest.TestCase):
    def test_empty_input_does_not_crash_and_reports_n_zero(self):
        per_market = mea.collect([])
        self.assertEqual(set(per_market), set(mea.MARKETS))
        for mk in mea.MARKETS:
            stats = mea.summarize(per_market[mk])
            self.assertEqual(stats["n"], 0)
            self.assertEqual(stats["n_bets"], 0)
            self.assertIsNone(stats["roi"])
            self.assertFalse(stats["sufficient"])
        # Markdown rendering over empty data must not raise.
        results = {mk: mea.summarize(per_market[mk]) for mk in mea.MARKETS}
        self.assertIn("纸面回测，非实盘", mea.build_markdown(results))


class CollectLinkTests(unittest.TestCase):
    def test_settlement_links_to_snapshot_by_content_hash(self):
        snapshot = {
            "record_type": "all_market_snapshot",
            "content_hash": "C1",
            "prediction_hash": "P1",
            "markets": {
                "spf": {
                    "official_fixed_prizes": {"h": "2.00", "d": "4.00", "a": "4.00"},
                    "probabilities": {"h": "0.60", "d": "0.20", "a": "0.20"},
                }
            },
        }
        settlement = {
            "record_type": "all_market_settlement",
            "snapshot_hash": "C1",  # real data points at content_hash
            "markets": {"spf": {"actual_option": "h", "hit": True}},
        }
        per_market = mea.collect([snapshot, settlement])
        self.assertEqual(len(per_market["spf"]), 1)
        self.assertTrue(per_market["spf"][0]["placed"])
        self.assertTrue(per_market["spf"][0]["hit"])


if __name__ == "__main__":
    unittest.main()
