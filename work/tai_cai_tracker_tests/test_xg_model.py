import unittest
from datetime import datetime, timedelta, timezone

from outputs.tai_cai_tracker import xg_model
from outputs.tai_cai_tracker.fixture_identity import LEAGUE_MAP

UCL = LEAGUE_MAP["欧冠"]


def ev(league, mid, ko, hid, hname, aid, aname, hxg, axg):
    return {
        "league_id": league,
        "match_id": mid,
        "kickoff_utc": ko,
        "home_id": hid,
        "home_name": hname,
        "away_id": aid,
        "away_name": aname,
        "home_xg": hxg,
        "away_xg": axg,
        "fetched_at": "2026-01-01T00:00:00Z",
    }


class PoissonTest(unittest.TestCase):
    def test_reference_values(self):
        p_home, p_draw, p_away = xg_model.poisson_1x2(1.5, 1.2)
        self.assertGreaterEqual(p_home, 0.42)
        self.assertLessEqual(p_home, 0.46)
        self.assertAlmostEqual(p_home + p_draw + p_away, 1.0, places=9)

    def test_sums_to_one_exactly(self):
        for lh, la in [(0.15, 4.5), (2.0, 2.0), (3.3, 0.4)]:
            probs = xg_model.poisson_1x2(lh, la)
            self.assertLess(abs(sum(probs) - 1.0), 1e-9)
            self.assertTrue(all(p >= 0 for p in probs))


class TeamFormTest(unittest.TestCase):
    def _rows(self):
        return [
            ev("L", "m1", "2026-01-01T12:00:00Z", "T1", "A", "T2", "B", 2.0, 1.0),
            ev("L", "m2", "2026-01-11T12:00:00Z", "T1", "A", "T3", "C", 1.0, 1.0),
            ev("L", "m3", "2026-01-21T12:00:00Z", "T4", "D", "T1", "A", 1.5, 0.5),
            # future match must be ignored
            ev("L", "m4", "2026-03-01T12:00:00Z", "T1", "A", "T5", "E", 99.0, 0.0),
        ]

    def test_excludes_future_and_counts_three(self):
        form = xg_model.team_form(self._rows(), "L", "T1", "2026-02-01T00:00:00Z")
        self.assertIsNotNone(form)
        self.assertEqual(form["n_raw"], 3)
        # future 99.0 must not leak into the weighted average
        self.assertLess(form["attack"], 3.0)
        self.assertGreater(form["weight"], 0)

    def test_two_matches_returns_none(self):
        rows = self._rows()[:2]
        form = xg_model.team_form(rows, "L", "T1", "2026-02-01T00:00:00Z")
        self.assertIsNone(form)

    def test_recency_weighting_favours_recent(self):
        rows = [
            ev("L", "old", "2026-01-01T12:00:00Z", "T1", "A", "T2", "B", 0.0, 1.0),
            ev("L", "mid", "2026-01-15T12:00:00Z", "T1", "A", "T3", "C", 0.0, 1.0),
            ev("L", "new", "2026-01-30T12:00:00Z", "T1", "A", "T4", "D", 3.0, 1.0),
        ]
        form = xg_model.team_form(rows, "L", "T1", "2026-02-01T00:00:00Z", half_life_days=30)
        # simple average would be 1.0; recency pulls it above that
        self.assertGreater(form["attack"], 1.0)


class LeagueBaselineTest(unittest.TestCase):
    def _rows(self, n):
        return [
            ev("L", f"m{i}", "2026-01-01T12:00:00Z", f"H{i}", "H", f"A{i}", "A", 1.0 + i * 0.1, 0.5)
            for i in range(n)
        ]

    def test_below_ten_returns_none(self):
        self.assertIsNone(xg_model.league_baseline(self._rows(9), "L", "2026-02-01T00:00:00Z"))

    def test_at_ten_returns_means(self):
        base = xg_model.league_baseline(self._rows(10), "L", "2026-02-01T00:00:00Z")
        self.assertIsNotNone(base)
        self.assertEqual(base["n"], 10)
        self.assertAlmostEqual(base["away"], 0.5)
        self.assertGreater(base["home"], 1.0)


class ExpectedGoalsTest(unittest.TestCase):
    def test_equal_forms_returns_baseline(self):
        base = {"home": 1.5, "away": 1.1, "n": 12}
        avg = (base["home"] + base["away"]) / 2.0
        form = {"attack": avg, "defence": avg, "n_raw": 5, "weight": 5.0}
        lh, la = xg_model.expected_goals(form, form, base)
        self.assertAlmostEqual(lh, base["home"], places=6)
        self.assertAlmostEqual(la, base["away"], places=6)

    def test_clamped(self):
        base = {"home": 1.5, "away": 1.1, "n": 12}
        strong = {"attack": 50.0, "defence": 0.0, "n_raw": 5, "weight": 5.0}
        weak = {"attack": 0.0, "defence": 5.0, "n_raw": 5, "weight": 5.0}
        lh, la = xg_model.expected_goals(strong, weak, base)
        self.assertLessEqual(lh, 4.5)
        self.assertGreaterEqual(la, 0.15)


class PriceMatchTest(unittest.TestCase):
    def test_missing_baseline_returns_none(self):
        # team appears 3 times but league has only 3 matches (<10 baseline)
        rows = [
            ev("L", "m1", "2026-01-01T12:00:00Z", "T1", "A", "T2", "B", 1.2, 0.8),
            ev("L", "m2", "2026-01-11T12:00:00Z", "T1", "A", "T3", "C", 1.2, 0.8),
            ev("L", "m3", "2026-01-21T12:00:00Z", "T1", "A", "T4", "D", 1.2, 0.8),
        ]
        result = xg_model.price_match(rows, "L", "T1", "T2", "2026-02-01T00:00:00Z")
        self.assertIsNone(result)

    def test_success_returns_expected_keys(self):
        rows = []
        for i in range(12):
            rows.append(
                ev("L", f"a{i}", "2026-01-01T12:00:00Z", "T1", "A", f"X{i}", "X", 1.6, 0.9)
            )
            rows.append(
                ev("L", f"b{i}", "2026-01-02T12:00:00Z", "T1", "A", f"Y{i}", "Y", 1.4, 1.0)
            )
            rows.append(
                ev("L", f"c{i}", "2026-01-03T12:00:00Z", "T2", "B", f"Z{i}", "Z", 1.1, 1.1)
            )
        result = xg_model.price_match(rows, "L", "T1", "T2", "2026-02-01T00:00:00Z")
        self.assertIsNotNone(result)
        for key in (
            "p_home",
            "p_draw",
            "p_away",
            "lambda_home",
            "lambda_away",
            "home_n",
            "away_n",
        ):
            self.assertIn(key, result)
        self.assertAlmostEqual(result["p_home"] + result["p_draw"] + result["p_away"], 1.0, places=9)


class JoinSettlementsTest(unittest.TestCase):
    def _prediction(self, content_hash, actual_context):
        return {
            "record_type": "prediction",
            "content_hash": content_hash,
            "kickoff_at": "2026-01-10T12:00:00Z",
            "match_context": actual_context,
            "outcomes": [],
        }

    def test_join_by_hash_not_row_order(self):
        # settlement appears BEFORE its prediction in the file
        ledger = [
            {
                "record_type": "settlement",
                "prediction_hash": "H1",
                "actual_outcome": "home_win",
                "content_hash": "s-h1",
            },
            self._prediction("H1", {"home_team": "A", "away_team": "B"}),
            {
                "record_type": "settlement",
                "prediction_hash": "H2",
                "actual_outcome": "away_win",
                "content_hash": "s-h2",
            },
            self._prediction("H2", {"home_team": "C", "away_team": "D"}),
        ]
        joined = xg_model.join_settlements(ledger)
        self.assertEqual(len(joined), 2)
        by_hash = {item["prediction"]["content_hash"]: item for item in joined}
        self.assertEqual(by_hash["H1"]["settlement"]["actual_outcome"], "home_win")
        self.assertEqual(by_hash["H2"]["settlement"]["actual_outcome"], "away_win")

    def test_skips_invalidated_and_orphan(self):
        ledger = [
            {
                "record_type": "settlement",
                "prediction_hash": "H1",
                "actual_outcome": "home_win",
                "content_hash": "s-h1",
            },
            self._prediction("H1", {"home_team": "A", "away_team": "B"}),
            {
                "record_type": "settlement_invalidation",
                "settlement_hash": "s-h1",
                "prediction_hash": "H1",
            },
            {"record_type": "settlement", "prediction_hash": "MISSING", "actual_outcome": "draw"},
        ]
        self.assertEqual(xg_model.join_settlements(ledger), [])


class ImpliedProbabilitiesTest(unittest.TestCase):
    def test_implied_from_prizes_normalises(self):
        probs = xg_model.implied_from_prizes(
            {"home_win": "2.00", "draw": "4.00", "away_win": "4.00"}
        )
        self.assertAlmostEqual(sum(probs.values()), 1.0, places=9)
        self.assertGreater(probs["home_win"], probs["draw"])

    def test_implied_missing_returns_none(self):
        self.assertIsNone(xg_model.implied_from_prizes({"home_win": "2.00", "draw": "3.00"}))


class DescribeResultTest(unittest.TestCase):
    SCORE = {"home": 2, "away": 1}

    def test_close_process(self):
        verdict, sentence = xg_model.describe_result(1.2, 1.0, "draw", self.SCORE)
        self.assertEqual(verdict, "过程胶着")
        self.assertIn("xG", sentence)

    def test_consistent(self):
        verdict, sentence = xg_model.describe_result(2.4, 0.9, "home_win", self.SCORE)
        self.assertEqual(verdict, "结果与过程一致")
        self.assertIn("2:1", sentence)

    def test_dominant_side_did_not_win(self):
        verdict, sentence = xg_model.describe_result(2.1, 0.7, "draw", self.SCORE)
        self.assertEqual(verdict, "过程占优未取胜")
        self.assertIn("主队过程占优未取胜", sentence)

    def test_result_reversed(self):
        verdict, sentence = xg_model.describe_result(0.7, 2.1, "home_win", self.SCORE)
        self.assertEqual(verdict, "结果与过程相反")
        self.assertIn("结果与过程相反", sentence)
        for cause in ("效率", "运气", "实力"):
            self.assertNotIn(cause, sentence)

    def test_sentence_shape_for_all_verdicts(self):
        cases = [
            (1.2, 1.0, "draw"),
            (2.4, 0.9, "home_win"),
            (2.1, 0.7, "draw"),
            (0.7, 2.1, "home_win"),
        ]
        for home_xg, away_xg, outcome in cases:
            _, sentence = xg_model.describe_result(home_xg, away_xg, outcome, self.SCORE)
            self.assertLessEqual(len(sentence), 40, sentence)
            self.assertIn("xG", sentence)
            self.assertIn("2:1", sentence)

    def test_missing_score_is_written_unknown(self):
        verdict, sentence = xg_model.describe_result(2.4, 0.9, "home_win", None)
        self.assertEqual(verdict, "结果与过程一致")
        self.assertIn("未知", sentence)
        self.assertNotIn("2:1", sentence)


def _settled_ledger(competition="欧冠", home="多特蒙德", away="国际米兰", score=True):
    prediction = {
        "record_type": "prediction",
        "content_hash": "P1",
        "match_id": "M1",
        "kickoff_at": "2026-02-01T00:00:00Z",
        "match_context": {"home_team": home, "away_team": away, "competition": competition},
        "outcomes": [],
    }
    settlement = {
        "record_type": "settlement",
        "prediction_hash": "P1",
        "content_hash": "S1",
        "actual_outcome": "home_win",
    }
    if score:
        settlement["final_score"] = {"home": 2, "away": 1}
    return [prediction, settlement]


class AnnotateTest(unittest.TestCase):
    NOW = "2026-02-02T00:00:00Z"

    def _evidence(self, home_id="T1", home_name="Borussia Dortmund", away_id="T2", away_name="Inter"):
        return [
            ev(
                UCL,
                "E1",
                "2026-02-01T00:30:00Z",
                home_id,
                home_name,
                away_id,
                away_name,
                2.4,
                0.9,
            )
        ]

    def test_missing_evidence_counts_unmapped_without_item(self):
        evidence = [
            ev(UCL, "E2", "2026-02-01T00:30:00Z", "T9", "Other FC", "T8", "Another FC", 1.0, 0.8)
        ]
        result = xg_model.annotate(
            _settled_ledger(), evidence, days=14, now=self.NOW
        )
        counts = result["meta"]["counts"]
        self.assertEqual(counts["n_settled"], 1)
        self.assertEqual(counts["unmapped"], 1)
        self.assertEqual(counts["annotated"], 0)
        self.assertEqual(result["matches"], [])

    def test_missing_score_still_annotated_as_unknown(self):
        result = xg_model.annotate(
            _settled_ledger(score=False), self._evidence(), days=14, now=self.NOW
        )
        self.assertEqual(result["meta"]["counts"]["annotated"], 1)
        item = result["matches"][0]
        self.assertIsNone(item["actual_score"])
        self.assertIn("未知", item["sentence"])
        self.assertEqual(item["home_xg"], 2.4)

    def test_annotated_item_shape(self):
        result = xg_model.annotate(
            _settled_ledger(), self._evidence(), days=14, now=self.NOW
        )
        item = result["matches"][0]
        self.assertEqual(item["match_id"], "M1")
        self.assertEqual(item["verdict"], "结果与过程一致")
        self.assertEqual(item["actual_score"], {"home": 2, "away": 1})

    def test_meta_contract(self):
        result = xg_model.annotate(
            _settled_ledger(), self._evidence(), days=14, now=self.NOW
        )
        # generated_at is parseable and timezone-aware, never from the data.
        generated = datetime.fromisoformat(result["meta"]["generated_at"])
        self.assertIsNotNone(generated.tzinfo)
        self.assertEqual(result["meta"]["days"], 14)
        counts = result["meta"]["counts"]
        self.assertEqual(counts["annotated"], len(result["matches"]))
        for item in result["matches"]:
            self.assertTrue(item["match_id"])


class BlendBacktestTest(unittest.TestCase):
    def _evidence(self):
        rows = []
        for i in range(12):
            day = f"2026-01-{i + 1:02d}"
            rows.append(
                ev(UCL, f"a{i}", f"{day}T12:00:00Z", "T1", "Borussia Dortmund", "X2", "X2", 1.6, 0.9)
            )
            rows.append(
                ev(UCL, f"b{i}", f"{day}T15:00:00Z", "Y2", "Y2", "T1", "Borussia Dortmund", 1.2, 1.8)
            )
            rows.append(
                ev(UCL, f"c{i}", f"{day}T18:00:00Z", "T2", "Inter", "Z2", "Z2", 1.4, 1.0)
            )
        return rows

    def _ledger(self):
        prediction = {
            "record_type": "prediction",
            "content_hash": "P1",
            "kickoff_at": "2026-02-01T00:00:00Z",
            "match_context": {
                "home_team": "多特蒙德",
                "away_team": "国际米兰",
                "competition": "欧冠",
            },
            "outcomes": [
                {"label": "home_win", "probability": 0.5},
                {"label": "draw", "probability": 0.3},
                {"label": "away_win", "probability": 0.2},
            ],
        }
        settlement = {
            "record_type": "settlement",
            "prediction_hash": "P1",
            "content_hash": "S1",
            "actual_outcome": "home_win",
            "final_score": {"home": 2, "away": 1},
        }
        return [prediction, settlement]

    def test_blend_prints_seven_weights_and_weight_zero_is_market(self):
        stats = xg_model.backtest(
            self._ledger(), self._evidence(), days=60, now="2026-02-02T00:00:00Z", blend=True
        )
        rendered = xg_model.render_backtest(stats)
        self.assertEqual(len(stats["blend"]), 7)
        self.assertEqual(rendered.count("w="), 7)
        self.assertAlmostEqual(stats["blend"][0]["brier"], stats["brier_market"], places=12)
        self.assertIsNotNone(stats["brier_market"])


class UpcomingTest(unittest.TestCase):
    def _resolved(self, match_id="U1", home_zh="多特蒙德", away_zh="国际米兰"):
        # Must be strictly in the future: build_upcoming skips started fixtures.
        kickoff = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
        return [
            {
                "match_id": match_id,
                "home_zh": home_zh,
                "away_zh": away_zh,
                "league_id": UCL,
                "fixture_id": "f1",
                "kickoff_at": kickoff,
            }
        ]

    def _evidence(self):
        # Both sides get >=5 earlier matches inside the league.
        rows = []
        for i in range(6):
            day = f"2026-01-{i + 1:02d}"
            rows.append(
                ev(UCL, f"a{i}", f"{day}T12:00:00Z", "T1", "Borussia Dortmund", "X2", "X2", 1.6, 0.9)
            )
            rows.append(
                ev(UCL, f"b{i}", f"{day}T15:00:00Z", "Y2", "Y2", "T1", "Borussia Dortmund", 1.2, 1.8)
            )
            rows.append(
                ev(UCL, f"c{i}", f"{day}T18:00:00Z", "T2", "Inter", "Z2", "Z2", 1.4, 1.0)
            )
        return rows

    def test_both_forms_produce_line(self):
        result = xg_model.build_upcoming(self._resolved(), self._evidence())
        self.assertEqual(result["meta"]["counts"]["with_form"], 1)
        self.assertEqual(result["meta"]["counts"]["skipped_form"], 0)
        line = result["matches"][0]["line"]
        self.assertIn("场均 xG", line)
        self.assertIn("（5 场）", line)

    def test_small_sample_is_skipped(self):
        rows = [ev(UCL, f"m{i}", f"2026-01-0{i + 1}T12:00:00Z", "T1", "Borussia Dortmund", "T2", "Inter", 1.2, 0.8) for i in range(2)]
        result = xg_model.build_upcoming(self._resolved(), rows)
        self.assertEqual(result["meta"]["counts"]["with_form"], 0)
        self.assertEqual(result["meta"]["counts"]["skipped_form"], 1)
        self.assertEqual(result["matches"], [])

    def test_line_length_and_no_hedging(self):
        result = xg_model.build_upcoming(self._resolved(), self._evidence())
        line = result["matches"][0]["line"]
        self.assertLessEqual(len(line), 56)
        for banned in ("可能", "或许", "应该", "？", "?"):
            self.assertNotIn(banned, line)

    def test_counts_match_matches_length(self):
        result = xg_model.build_upcoming(self._resolved(), self._evidence())
        counts = result["meta"]["counts"]
        self.assertEqual(counts["resolved"], 1)
        self.assertEqual(len(result["matches"]), counts["with_form"])
        self.assertEqual(
            counts["resolved"], counts["with_form"] + counts["skipped_form"]
        )
        for key in ("generated_at", "counts"):
            self.assertIn(key, result["meta"])


if __name__ == "__main__":
    unittest.main()
