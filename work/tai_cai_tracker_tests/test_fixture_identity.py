"""Offline tests for fixture_identity (no network)."""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from outputs.tai_cai_tracker import fixture_identity as fi

T0 = datetime(2026, 12, 9, 4, 0, tzinfo=timezone.utc)
LEAGUE = "l_0bfbkO"  # 欧冠


def pool_entry(fixture_id, home_en, away_en, kickoff=T0, league_id=LEAGUE):
    return {
        "id": fixture_id,
        "league_id": league_id,
        "kickoff": kickoff,
        "home_en": home_en,
        "away_en": away_en,
    }


def our_fixture(match_id, home_zh, away_zh, kickoff=T0, competition_zh="欧冠"):
    return {
        "match_id": match_id,
        "home_zh": home_zh,
        "away_zh": away_zh,
        "kickoff_at": kickoff,
        "competition_zh": competition_zh,
    }


class FoldNameTests(unittest.TestCase):
    def test_fold_strips_as_prefix(self):
        self.assertEqual(fi.fold_name("AS Roma"), "roma")
        self.assertEqual(fi.fold_name("Roma"), "roma")

    def test_fold_club_brugge_variants_match(self):
        self.assertEqual(fi.fold_name("Club Brugge KV"), "clubbrugge")
        self.assertEqual(fi.fold_name("Club Brugge"), "clubbrugge")

    def test_fold_special_letters(self):
        self.assertEqual(fi.fold_name("Bodø/Glimt"), "bodoglimt")
        self.assertEqual(fi.fold_name("Bodo/Glimt"), "bodoglimt")


class PairScoreTests(unittest.TestCase):
    def test_exact_is_one(self):
        self.assertEqual(fi.pair_score("朗斯", "Lens"), 1.0)

    def test_containment_is_zero_nine(self):
        self.assertEqual(fi.pair_score("国际米兰", "Inter Milan"), 0.9)

    def test_unrelated_is_low(self):
        self.assertLess(fi.pair_score("朗斯", "Feyenoord"), 0.5)


class MatchFixturesTests(unittest.TestCase):
    def test_reversed_home_away_is_conflict(self):
        # PitchAPI home/away is opposite ours: never auto-resolve, flag it.
        ours = [our_fixture("x1", "朗斯", "博德闪耀")]
        pool = [pool_entry("m1", "Bodø/Glimt", "Lens")]  # opposite order
        resolved, pending = fi.match_fixtures(ours, pool)
        self.assertEqual(resolved, [])
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["reason"], "home_away_conflict")

    def test_picks_only_name_match_among_three_same_time(self):
        ours = [our_fixture("x2", "朗斯", "博德闪耀")]
        pool = [
            pool_entry("m1", "Roma", "Sporting CP"),
            pool_entry("m2", "Lens", "Bodø/Glimt"),
            pool_entry("m3", "Barcelona", "Manchester City"),
        ]
        resolved, pending = fi.match_fixtures(ours, pool)
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["fixture_id"], "m2")
        self.assertGreaterEqual(resolved[0]["confidence"], 0.99)

    def test_margin_too_close_is_ambiguous(self):
        ours = [our_fixture("x3", "国际米兰", "朗斯")]
        pool = [
            pool_entry("m1", "Inter", "Lens"),
            pool_entry("m2", "Inter Milan", "Lens"),
        ]
        resolved, pending = fi.match_fixtures(ours, pool)
        self.assertEqual(resolved, [])
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["reason"], "ambiguous")

    def test_unknown_team_is_team_name_missing(self):
        ours = [our_fixture("x4", "谢里夫", "费内巴切")]
        pool = [pool_entry("m1", "LASK", "Fenerbahçe")]
        resolved, pending = fi.match_fixtures(ours, pool)
        self.assertEqual(resolved, [])
        self.assertEqual(pending[0]["reason"], "team_name_missing")

    def test_outside_window_is_no_time_candidates(self):
        ours = [our_fixture("x5", "朗斯", "博德闪耀", kickoff=T0)]
        pool = [pool_entry("m1", "Lens", "Bodø/Glimt", kickoff=T0 + timedelta(minutes=60))]
        resolved, pending = fi.match_fixtures(ours, pool, tolerance_min=30)
        self.assertEqual(resolved, [])
        self.assertEqual(pending[0]["reason"], "no_time_candidates")

    def test_pending_carries_kickoff_and_nearest_candidates(self):
        ours = [our_fixture("x6", "朗斯", "博德闪耀", kickoff=T0)]
        pool = [pool_entry("m1", "Roma", "Sporting CP", kickoff=T0)]
        resolved, pending = fi.match_fixtures(ours, pool, tolerance_min=30)
        self.assertEqual(resolved, [])
        self.assertEqual(pending[0]["reason"], "low_score")
        self.assertEqual(pending[0]["kickoff_at"], T0.isoformat())
        nearest = pending[0]["nearest_candidates"]
        self.assertTrue(nearest)
        self.assertEqual(nearest[0]["home_en"], "Roma")
        self.assertEqual(nearest[0]["away_en"], "Sporting CP")
        self.assertEqual(nearest[0]["kickoff"], T0.isoformat())


class UpcomingFilterTests(unittest.TestCase):
    def test_started_fixture_hidden_until_include_started(self):
        started = datetime(2026, 12, 9, 1, 45, tzinfo=timezone(timedelta(hours=8)))
        upcoming = datetime(2026, 12, 9, 20, 0, tzinfo=timezone(timedelta(hours=8)))
        now = datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc)  # 14:00 Beijing
        records = [
            {"record_type": "prediction", "match_id": "old", "kickoff_at": started.isoformat(),
             "match_context": {"home_team": "维京", "away_team": "费耶诺德", "competition": "欧冠"}},
            {"record_type": "prediction", "match_id": "new", "kickoff_at": upcoming.isoformat(),
             "match_context": {"home_team": "朗斯", "away_team": "博德闪耀", "competition": "欧冠"}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.jsonl")
            with open(path, "w", encoding="utf-8") as handle:
                for record in records:
                    handle.write(json.dumps(record) + "\n")
            with mock.patch.object(fi, "LEDGER_PATH", path):
                default_ids = [row["match_id"] for row in fi._load_ours(
                    datetime(2026, 12, 9).date(), now=now)]
                started_ids = [row["match_id"] for row in fi._load_ours(
                    datetime(2026, 12, 9).date(), include_started=True, now=now)]
        self.assertEqual(default_ids, ["new"])
        self.assertEqual(sorted(started_ids), ["new", "old"])


class AliasResolutionTests(unittest.TestCase):
    def test_initials_acronym_matches(self):
        # Isolate the initials rule from the override table.
        with mock.patch.object(fi, "english_candidates", return_value=["QPR"]):
            self.assertGreaterEqual(
                fi.pair_score("女王巡游", "Queens Park Rangers"), 0.9
            )

    def test_override_reaches_lask(self):
        self.assertEqual(fi.english_candidates("LASK林茨"), ["LASK"])
        self.assertGreaterEqual(fi.pair_score("LASK林茨", "LASK"), 0.9)

    def test_override_wins_over_wrong_dict(self):
        wrong = {"name": "Somebody Else", "aliases": ["Wrong Name"]}
        with mock.patch.object(fi, "normalize_team", return_value=wrong):
            candidates = fi.english_candidates("女王巡游")
            self.assertIn("Queens Park Rangers", candidates)
            self.assertGreaterEqual(
                fi.pair_score("女王巡游", "Queens Park Rangers"), 0.9
            )


class LeagueRetryTests(unittest.TestCase):
    def test_retry_then_success(self):
        calls = {"n": 0}

        def flaky(league_id, season, status, api_key):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("boom")
            return [{"id": "m1"}]

        with mock.patch.object(fi, "league_matches", side_effect=flaky), \
                mock.patch.object(fi.time, "sleep"):
            result = fi._fetch_league_matches("L", "2026/2027", "k")
        self.assertEqual(result, [{"id": "m1"}])
        self.assertEqual(calls["n"], 2)

    def test_all_failures_recorded(self):
        with mock.patch.object(fi, "league_matches", side_effect=ValueError("down")), \
                mock.patch.object(fi.time, "sleep"):
            pool, failed = fi._load_pool("2026/2027", "k")
        self.assertEqual(pool, [])
        self.assertIn(LEAGUE, failed)


def raw_match(fixture_id, home="Lens", away="Bodø/Glimt"):
    return {
        "id": fixture_id,
        "time_utc": "2026-12-09T04:00:00Z",
        "home_team": {"name": home},
        "away_team": {"name": away},
    }


class PoolCacheAndBudgetTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cache_path = os.path.join(self._tmp.name, "pool_cache.json")

    def tearDown(self):
        self._tmp.cleanup()

    def test_second_run_hits_cache_without_refetch(self):
        loader = mock.Mock(return_value=[raw_match("m1")])
        with mock.patch.object(fi, "LEAGUE_MAP", {"欧冠": LEAGUE}):
            first = fi._load_pool_cached(
                "2026/2027", "k", loader=loader, cache_path=self.cache_path
            )
            second = fi._load_pool_cached(
                "2026/2027", "k", loader=loader, cache_path=self.cache_path
            )
        self.assertEqual(loader.call_count, 1)  # one league fetched once; second run cached
        self.assertEqual(len(first["pool"]), 1)
        self.assertEqual(len(second["pool"]), 1)

    def test_expired_ttl_refetches(self):
        loader = mock.Mock(return_value=[raw_match("m1")])
        with mock.patch.object(fi, "LEAGUE_MAP", {"欧冠": LEAGUE}):
            fi._load_pool_cached(
                "2026/2027", "k", loader=loader, cache_path=self.cache_path
            )
            fi._load_pool_cached(
                "2026/2027", "k", loader=loader, max_age_minutes=0, cache_path=self.cache_path
            )
        self.assertEqual(loader.call_count, 2)  # max_age=0 forces a refetch

    def test_failure_falls_back_to_stale_cache(self):
        with mock.patch.object(fi, "LEAGUE_MAP", {"欧冠": LEAGUE}):
            fi._load_pool_cached(
                "2026/2027", "k",
                loader=mock.Mock(return_value=[raw_match("m1")]),
                cache_path=self.cache_path,
            )
            result = fi._load_pool_cached(
                "2026/2027", "k",
                loader=mock.Mock(side_effect=ValueError("down")),
                max_age_minutes=0,
                cache_path=self.cache_path,
            )
        self.assertIn(LEAGUE, result["leagues_stale"])
        self.assertNotIn(LEAGUE, result["leagues_failed"])
        self.assertEqual(len(result["pool"]), 1)  # stale cache reused

    def test_failure_without_cache_records_and_continues(self):
        leagues = {"甲": "L1", "乙": "L2", "丙": "L3"}
        with mock.patch.object(fi, "LEAGUE_MAP", leagues):
            result = fi._load_pool_cached(
                "2026/2027", "k",
                loader=mock.Mock(side_effect=RuntimeError("boom")),
                use_cache=False,
                cache_path=self.cache_path,
            )
        self.assertEqual(result["pool"], [])
        self.assertEqual(set(result["leagues_failed"]), {"L1", "L2", "L3"})  # all tried

    def test_budget_exhausted_marks_later_leagues(self):
        leagues = {"甲": "L1", "乙": "L2", "丙": "L3"}
        clock_value = [0.0]

        def clock():
            return clock_value[0]

        def loader(league_id, season, api_key):
            clock_value[0] += 100  # each fetch burns 100s of the 150s budget
            return [raw_match(f"m-{league_id}")]

        with mock.patch.object(fi, "LEAGUE_MAP", leagues):
            result = fi._load_pool_cached(
                "2026/2027", "k",
                loader=loader,
                use_cache=False,
                budget_seconds=150,
                clock=clock,
                cache_path=self.cache_path,
            )
        self.assertIn("L3", result["leagues_budget_exhausted"])
        self.assertEqual(sorted(row["league_id"] for row in result["pool"]), ["L1", "L2"])


class OverridePriorityTests(unittest.TestCase):
    def test_override_returns_only_override_names(self):
        wrong = {"name": "Somebody Else", "aliases": ["Wrong Name"]}
        with mock.patch.object(fi, "normalize_team", return_value=wrong):
            candidates = fi.english_candidates("女王巡游")
        self.assertEqual(candidates, ["Queens Park Rangers", "QPR"])
        self.assertNotIn("Somebody Else", candidates)
        self.assertNotIn("Wrong Name", candidates)


class PerSideMatchTests(unittest.TestCase):
    def test_one_side_below_accept_is_low_score(self):
        # 1.00 + 0.72 averaged to 0.86 before; per-side min must reject it.
        ours = [our_fixture("x", "A队", "B队")]
        pool = [pool_entry("m1", "Alpha", "Beta")]
        scores = {
            ("A队", "Alpha"): 1.0, ("B队", "Beta"): 0.72,
            ("A队", "Beta"): 0.0, ("B队", "Alpha"): 0.0,
        }

        def fake(zh, en):
            return scores[(zh, en)]

        with mock.patch.object(fi, "english_candidates", return_value=["x"]), \
                mock.patch.object(fi, "pair_score", side_effect=fake):
            resolved, pending = fi.match_fixtures(ours, pool)
        self.assertEqual(resolved, [])
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["reason"], "low_score")

    def test_both_directions_usable_is_ambiguous(self):
        # Same names score under both assignments -> cannot tell direction.
        ours = [our_fixture("x", "朗斯", "博德闪耀")]
        pool = [pool_entry("m1", "Lens", "Bodø/Glimt")]
        scores = {
            ("朗斯", "Lens"): 1.0, ("博德闪耀", "Bodø/Glimt"): 1.0,
            ("朗斯", "Bodø/Glimt"): 1.0, ("博德闪耀", "Lens"): 1.0,
        }

        def fake(zh, en):
            return scores[(zh, en)]

        with mock.patch.object(fi, "pair_score", side_effect=fake):
            resolved, pending = fi.match_fixtures(ours, pool)
        self.assertEqual(resolved, [])
        self.assertEqual(pending[0]["reason"], "ambiguous")

    def test_stale_league_forces_pending(self):
        # A perfect name match in a stale-cache league is still only a lead.
        ours = [our_fixture("x", "朗斯", "博德闪耀")]
        pool = [pool_entry("m1", "Lens", "Bodø/Glimt")]
        resolved, pending = fi.match_fixtures(ours, pool, stale_leagues={LEAGUE})
        self.assertEqual(resolved, [])
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["reason"], "cache_stale_league")

    def test_candidate_missing_id_is_never_matched(self):
        ours = [our_fixture("x", "朗斯", "博德闪耀")]
        pool = [pool_entry(None, "Lens", "Bodø/Glimt")]
        resolved, pending = fi.match_fixtures(ours, pool)
        self.assertEqual(resolved, [])
        self.assertEqual(len(pending), 1)

    def test_forward_assignment_is_not_swapped(self):
        ours = [our_fixture("x", "朗斯", "博德闪耀")]
        pool = [pool_entry("m1", "Lens", "Bodø/Glimt")]
        resolved, _ = fi.match_fixtures(ours, pool)
        self.assertFalse(resolved[0]["home_away_swapped"])


class InvalidRowTests(unittest.TestCase):
    def test_parse_matches_skips_and_counts_invalid_rows(self):
        bad_id = {"id": "", "time_utc": "2026-12-09T04:00:00Z",
                  "home_team": {"name": "A"}, "away_team": {"name": "B"}}
        naive = {"id": "n1", "time_utc": "2026-12-09T04:00:00",
                 "home_team": {"name": "A"}, "away_team": {"name": "B"}}
        bad_time = {"id": "n2", "time_utc": "not-a-time",
                    "home_team": {"name": "A"}, "away_team": {"name": "B"}}
        rows, valid_raw, invalid = fi._parse_matches(
            [raw_match("ok"), bad_id, naive, bad_time], LEAGUE
        )
        self.assertEqual([row["id"] for row in rows], ["ok"])
        self.assertEqual(len(valid_raw), 1)  # only the valid row is cached
        self.assertEqual(invalid, 3)

    def test_invalid_cache_rows_do_not_enter_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, "pool_cache.json")
            loader = mock.Mock(return_value=[
                raw_match("ok"),
                {"id": "n1", "time_utc": "2026-12-09T04:00:00",
                 "home_team": {"name": "A"}, "away_team": {"name": "B"}},
            ])
            with mock.patch.object(fi, "LEAGUE_MAP", {"欧冠": LEAGUE}):
                fi._load_pool_cached("2026/2027", "k", loader=loader, cache_path=cache_path)
            cache = fi._load_cache(cache_path)
            stored = cache[f"{LEAGUE}|2026/2027"]["matches"]
        self.assertEqual([row["id"] for row in stored], ["ok"])

    def test_invalid_kickoff_is_pending_not_crash(self):
        ours = [our_fixture("x", "朗斯", "博德闪耀", kickoff=datetime(2026, 12, 9, 4, 0))]
        pool = [pool_entry("m1", "Lens", "Bodø/Glimt")]
        resolved, pending = fi.match_fixtures(ours, pool)
        self.assertEqual(resolved, [])
        self.assertEqual(pending[0]["reason"], "invalid_kickoff")


class BadResponseTests(unittest.TestCase):
    class _Resp:
        def __init__(self, body):
            self._body = body

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _fetch(self, payload_text):
        body = payload_text.encode("utf-8")
        with mock.patch.object(fi, "urlopen", return_value=self._Resp(body)), \
                mock.patch.object(fi.time, "sleep"):
            return fi._fetch_league_raw("L", "2026/2027", "k")

    def test_rejects_non_dict_data(self):
        with self.assertRaises(ValueError):
            self._fetch(json.dumps({"data": "oops"}))

    def test_rejects_missing_matches_list(self):
        with self.assertRaises(ValueError):
            self._fetch(json.dumps({"data": {"matches": None}}))

    def test_rejects_api_error(self):
        with self.assertRaises(ValueError):
            self._fetch(json.dumps({"error": "boom", "data": {"matches": []}}))

    def test_accepts_valid_empty_matches(self):
        self.assertEqual(self._fetch(json.dumps({"data": {"matches": []}})), [])


class LedgerSkipTests(unittest.TestCase):
    def test_load_ours_reports_skipped(self):
        good = {"record_type": "prediction", "match_id": "g",
                "kickoff_at": "2026-12-10T04:00:00+08:00",
                "match_context": {"home_team": "朗斯", "away_team": "博德闪耀",
                                  "competition": "欧冠"}}
        bad_kick = {"record_type": "prediction", "match_id": "b",
                    "kickoff_at": "not-a-time",
                    "match_context": {"home_team": "A", "away_team": "B"}}
        missing_team = {"record_type": "prediction", "match_id": "n",
                        "kickoff_at": "2026-12-10T04:00:00+08:00",
                        "match_context": {"home_team": "", "away_team": "B"}}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.jsonl")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(good) + "\n")
                handle.write("{not valid json\n")
                handle.write(json.dumps(bad_kick) + "\n")
                handle.write(json.dumps(missing_team) + "\n")
            skipped = []
            with mock.patch.object(fi, "LEDGER_PATH", path):
                ours = fi._load_ours(
                    datetime(2026, 12, 9).date(),
                    now=datetime(2026, 12, 9, 2, 0, tzinfo=timezone.utc),
                    skipped=skipped,
                )
        self.assertEqual([row["match_id"] for row in ours], ["g"])
        reasons = sorted(reason for _, reason in skipped)
        self.assertEqual(reasons, ["bad_json", "bad_kickoff", "missing_team"])


if __name__ == "__main__":
    unittest.main()
