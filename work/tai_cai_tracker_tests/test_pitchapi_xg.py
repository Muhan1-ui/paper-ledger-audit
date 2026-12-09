import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

from outputs.tai_cai_tracker import pitchapi_xg


class FakeResponse:
    def __init__(self, body, headers=None):
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, results):
        self._results = list(results)
        self.calls = 0

    def open(self, request, timeout=None):
        self.calls += 1
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def _stats_payload(periods):
    return {"data": {"match_id": "m1", "periods": periods}}


class MatchTeamXgTests(unittest.TestCase):
    def test_all_period_duplicate_expected_goals_taken_once(self):
        payload = _stats_payload([{
            "period": "All",
            "groups": [
                {"group_name": "Expected goals (xG)",
                 "items": [{"key": "expected_goals", "home": "2.11", "away": "0.50"}]},
                {"group_name": "Top stats",
                 "items": [{"key": "expected_goals", "home": "9.99", "away": "9.99"}]},
            ],
        }])
        with patch.object(pitchapi_xg, "_get_json", return_value=(payload, {})):
            result = pitchapi_xg.match_team_xg("m1", "key")
        self.assertEqual(result, {"home_xg": 2.11, "away_xg": 0.5})

    def test_first_half_only_returns_none(self):
        payload = _stats_payload([
            {"period": "All", "groups": [
                {"group_name": "Top stats", "items": [{"key": "shots", "home": "3", "away": "1"}]},
            ]},
            {"period": "FirstHalf", "groups": [
                {"group_name": "Expected goals (xG)",
                 "items": [{"key": "expected_goals", "home": "0.87", "away": "0.27"}]},
            ]},
        ])
        with patch.object(pitchapi_xg, "_get_json", return_value=(payload, {})):
            result = pitchapi_xg.match_team_xg("m1", "key")
        self.assertEqual(result, {"home_xg": None, "away_xg": None})

    def _xg_from(self, item):
        payload = _stats_payload([{
            "period": "All",
            "groups": [{"group_name": "Expected goals (xG)", "items": [item]}],
        }])
        with patch.object(pitchapi_xg, "_get_json", return_value=(payload, {})):
            return pitchapi_xg.match_team_xg("m1", "key")

    def test_nan_infinity_and_negative_xg_are_invalid(self):
        for home, away in (("NaN", "0.5"), ("-0.5", "0.5"), ("0.5", "Infinity")):
            result = self._xg_from({"key": "expected_goals", "home": home, "away": away})
            self.assertEqual(result, {"home_xg": None, "away_xg": None}, (home, away))

    def test_one_sided_missing_is_invalid(self):
        result = self._xg_from({"key": "expected_goals", "home": "0.5"})
        self.assertEqual(result, {"home_xg": None, "away_xg": None})

    def test_legal_zero_xg_is_kept(self):
        result = self._xg_from({"key": "expected_goals", "home": "0", "away": "0"})
        self.assertEqual(result, {"home_xg": 0.0, "away_xg": 0.0})

    def test_duplicate_takes_fully_parsed_item(self):
        payload = _stats_payload([{
            "period": "All",
            "groups": [
                {"group_name": "Expected goals (xG)",
                 "items": [{"key": "expected_goals", "home": "1.00"}]},
                {"group_name": "Top stats",
                 "items": [{"key": "expected_goals", "home": "2.00", "away": "0.50"}]},
            ],
        }])
        with patch.object(pitchapi_xg, "_get_json", return_value=(payload, {})):
            result = pitchapi_xg.match_team_xg("m1", "key")
        self.assertEqual(result, {"home_xg": 2.0, "away_xg": 0.5})


class GetJsonRetryTests(unittest.TestCase):
    def test_empty_body_retried_then_succeeds(self):
        good = FakeResponse(json.dumps({"data": {"leagues": [{"id": "l_1"}]}}))
        opener = FakeOpener([FakeResponse(""), good])
        with patch.object(pitchapi_xg.time, "sleep") as sleep:
            payload, _ = pitchapi_xg._get_json("/v1/leagues/", "key", opener=opener)
        self.assertEqual(payload["data"]["leagues"][0]["id"], "l_1")
        self.assertEqual(opener.calls, 2)
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(sleep.call_args[0][0], 2)

    def test_429_waits_retry_after_then_succeeds(self):
        error = HTTPError(
            "https://api.pitchapi.dev/x", 429, "Too Many Requests",
            {"Retry-After": "3"}, io.BytesIO(b'{"message": "slow down"}'),
        )
        good = FakeResponse(json.dumps({"data": {"leagues": [{"id": "l_2"}]}}))
        opener = FakeOpener([error, good])
        with patch.object(pitchapi_xg.time, "sleep") as sleep:
            payload, _ = pitchapi_xg._get_json("/v1/leagues/", "key", opener=opener)
        self.assertEqual(payload["data"]["leagues"][0]["id"], "l_2")
        self.assertEqual(opener.calls, 2)
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(sleep.call_args[0][0], 3)


def _match(match_id, home_id, home_name, away_id, away_name):
    return {
        "id": match_id,
        "status": "finished",
        "date": "2026-09-01",
        "time_utc": "2026-09-01T18:00:00Z",
        "home_team": {"id": home_id, "name": home_name},
        "away_team": {"id": away_id, "name": away_name},
    }


class BuildStrengthTests(unittest.TestCase):
    def test_aggregate_and_missing_xg(self):
        matches = [
            _match("m1", "A", "Alpha", "B", "Bravo"),
            _match("m2", "A", "Alpha", "C", "Charlie"),
            _match("m3", "B", "Bravo", "C", "Charlie"),
            _match("m4", "D", "Delta", "E", "Echo"),  # no xG
        ]
        xg_by_match = {
            "m1": {"home_xg": 2.0, "away_xg": 1.0},
            "m2": {"home_xg": 1.0, "away_xg": 0.5},
            "m3": {"home_xg": 0.0, "away_xg": 3.0},
            "m4": {"home_xg": None, "away_xg": None},
        }

        def fake_payload(*args, **kwargs):
            return {"league": {"id": "L", "name": "League L"}, "matches": matches}

        def fake_xg(match_id, *args, **kwargs):
            return xg_by_match[match_id]

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "strength.json"
            with patch.object(pitchapi_xg, "_league_payload", side_effect=fake_payload), \
                 patch.object(pitchapi_xg, "match_team_xg", side_effect=fake_xg):
                document = pitchapi_xg.build_strength(
                    ["L"], "2026/2027", str(out), "key",
                    cache_path=str(Path(tmp) / "cache.json"),
                )

            teams = {row["name"]: row for row in document["teams"]}
            self.assertEqual(teams["Alpha"]["n_matches"], 2)
            self.assertAlmostEqual(teams["Alpha"]["xg_for"], 3.0, places=4)
            self.assertAlmostEqual(teams["Alpha"]["xg_against"], 1.5, places=4)
            self.assertEqual(teams["Alpha"]["home_matches"], 2)
            self.assertAlmostEqual(teams["Bravo"]["xg_for"], 1.0, places=4)
            self.assertAlmostEqual(teams["Bravo"]["xg_against"], 5.0, places=4)
            self.assertNotIn("Delta", teams)  # missing-xG match contributes nothing

            meta = document["meta"]["leagues"]["L"]
            self.assertEqual(meta["name"], "League L")
            self.assertEqual(meta["finished"], 4)
            self.assertEqual(meta["with_xg"], 3)
            self.assertEqual(meta["missing_xg"], 1)

            on_disk = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(on_disk["meta"]["leagues"]["L"]["missing_xg"], 1)

    def _build(self, matches, xg_by_match):
        def fake_payload(*args, **kwargs):
            return {"league": {"id": "L", "name": "League L"}, "matches": matches}

        def fake_xg(match_id, *args, **kwargs):
            return xg_by_match[match_id]

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "strength.json"
            with patch.object(pitchapi_xg, "_league_payload", side_effect=fake_payload), \
                 patch.object(pitchapi_xg, "match_team_xg", side_effect=fake_xg):
                return pitchapi_xg.build_strength(
                    ["L"], "2026/2027", str(out), "key",
                    cache_path=str(Path(tmp) / "cache.json"),
                )

    def test_per_match_average_and_sort_order(self):
        matches = [
            _match("m1", "A", "Alpha", "B", "Bravo"),
            _match("m2", "A", "Alpha", "C", "Charlie"),
            _match("m3", "D", "Delta", "E", "Echo"),
        ]
        xg_by_match = {
            "m1": {"home_xg": 1.5, "away_xg": 0.1},
            "m2": {"home_xg": 1.5, "away_xg": 0.2},
            "m3": {"home_xg": 2.0, "away_xg": 0.3},
        }
        document = self._build(matches, xg_by_match)
        teams = {row["name"]: row for row in document["teams"]}
        # Alpha: 2 matches totalling 3.0 -> 1.5 per match; Delta: 1 match -> 2.0.
        self.assertAlmostEqual(teams["Alpha"]["xg_for"], 3.0, places=4)
        self.assertAlmostEqual(teams["Alpha"]["xg_for_per_match"], 1.5, places=4)
        self.assertAlmostEqual(teams["Delta"]["xg_for_per_match"], 2.0, places=4)
        # Home/away averaged on their own sample counts.
        self.assertAlmostEqual(teams["Alpha"]["home_xg_for_per_match"], 1.5, places=4)
        self.assertIsNone(teams["Alpha"]["away_xg_for_per_match"])
        # Sorted by xg_for_per_match descending.
        self.assertEqual([row["name"] for row in document["teams"]][:2], ["Delta", "Alpha"])

    def test_missing_team_id_skipped_not_merged(self):
        matches = [
            _match("m1", None, "Alpha", "B", "Bravo"),
            _match("m2", None, "Alpha", "C", "Charlie"),
        ]
        xg_by_match = {
            "m1": {"home_xg": 1.0, "away_xg": 0.5},
            "m2": {"home_xg": 1.0, "away_xg": 0.5},
        }
        document = self._build(matches, xg_by_match)
        self.assertEqual(document["teams"], [])
        self.assertEqual(document["meta"]["leagues"]["L"]["invalid_rows"], 2)

    def test_all_leagues_failed_keeps_old_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "strength.json"
            out.write_text('{"old": true}', encoding="utf-8")
            with patch.object(
                pitchapi_xg, "_league_payload", side_effect=ValueError("HTTP 401 Unauthorized")
            ):
                with self.assertRaises(SystemExit) as context:
                    pitchapi_xg.build_strength(
                        ["L1", "L2"], "2026/2027", str(out), "key",
                        cache_path=str(Path(tmp) / "cache.json"),
                    )
            self.assertNotEqual(context.exception.code, 0)
            self.assertEqual(out.read_text(encoding="utf-8"), '{"old": true}')

    def test_out_rejects_ledger_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "paper_ledger.jsonl"
            with self.assertRaises(SystemExit) as context:
                pitchapi_xg.build_strength(["L"], "2026/2027", str(ledger), "key")
            self.assertEqual(context.exception.code, 2)
            self.assertFalse(ledger.exists())


class StatusFilterTests(unittest.TestCase):
    def test_status_lists_only_future_kickoffs(self):
        now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)

        def row(match_id, status, time_utc):
            return {
                "id": match_id, "date": "2026-12-09", "status": status,
                "time_utc": time_utc,
                "home_team": {"name": "H"}, "away_team": {"name": "A"},
            }

        matches = [
            row("m1", "not_started", "2026-12-09T18:00:00Z"),  # future, kept
            row("m2", "not_started", "2026-12-09T10:00:00Z"),  # past, dropped
            row("m3", "not_started", "not-a-time"),            # unparseable, skipped
            row("m4", "finished", "2026-12-09T20:00:00Z"),     # not not_started
        ]
        rows, skipped = pitchapi_xg._upcoming_rows(matches, "2026-12-09", now)
        self.assertEqual([item["id"] for item in rows], ["m1"])
        self.assertEqual(skipped, 1)


class StatsCacheTests(unittest.TestCase):
    _XG = {
        "m1": {"home_xg": 2.0, "away_xg": 1.0},
        "m2": {"home_xg": 1.0, "away_xg": 0.5},
        "m3": {"home_xg": 0.0, "away_xg": 3.0},
    }

    def _matches(self):
        return [
            _match("m1", "A", "Alpha", "B", "Bravo"),
            _match("m2", "A", "Alpha", "C", "Charlie"),
            _match("m3", "B", "Bravo", "C", "Charlie"),
        ]

    def _run(self, cache_path, calls, refresh_stats=False):
        def fake_payload(*args, **kwargs):
            return {"league": {"id": "L", "name": "League L"}, "matches": self._matches()}

        def fake_xg(match_id, *args, **kwargs):
            calls.append(match_id)
            return self._XG[match_id]

        out = Path(cache_path).with_name("strength.json")
        with patch.object(pitchapi_xg, "_league_payload", side_effect=fake_payload), \
             patch.object(pitchapi_xg, "match_team_xg", side_effect=fake_xg):
            return pitchapi_xg.build_strength(
                ["L"], "2026/2027", str(out), "key",
                cache_path=str(cache_path), refresh_stats=refresh_stats,
            )

    def test_second_build_hits_cache_without_stats_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache.json"
            first_calls = []
            self._run(cache, first_calls)
            self.assertEqual(sorted(first_calls), ["m1", "m2", "m3"])
            entries = json.loads(cache.read_text(encoding="utf-8"))["entries"]
            self.assertEqual(len(entries), 3)

            second_calls = []
            document = self._run(cache, second_calls)
            self.assertEqual(second_calls, [])  # all hits -> zero stats requests
            self.assertEqual(document["meta"]["leagues"]["L"]["with_xg"], 3)

    def test_interrupted_build_keeps_prior_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache.json"
            calls = []

            def fake_payload(*args, **kwargs):
                return {"league": {"id": "L", "name": "League L"}, "matches": self._matches()}

            def fake_xg(match_id, *args, **kwargs):
                calls.append(match_id)
                if len(calls) == 3:
                    raise RuntimeError("boom")
                return self._XG[match_id]

            out = Path(tmp) / "strength.json"
            with patch.object(pitchapi_xg, "_league_payload", side_effect=fake_payload), \
                 patch.object(pitchapi_xg, "match_team_xg", side_effect=fake_xg):
                with self.assertRaises(RuntimeError):
                    pitchapi_xg.build_strength(
                        ["L"], "2026/2027", str(out), "key",
                        cache_path=str(cache),
                    )
            # First two matches were flushed to disk before the third crashed.
            entries = json.loads(cache.read_text(encoding="utf-8"))["entries"]
            self.assertEqual(sorted(entries), ["m1", "m2"])

    def test_refresh_stats_refetches_cached_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache.json"
            first_calls = []
            self._run(cache, first_calls)
            self.assertEqual(len(first_calls), 3)

            refresh_calls = []
            self._run(cache, refresh_calls, refresh_stats=True)
            self.assertEqual(sorted(refresh_calls), ["m1", "m2", "m3"])


def _xm(match_id, home_id, home_name, away_id, away_name, kickoff):
    return {
        "id": match_id,
        "status": "finished",
        "date": kickoff[:10],
        "time_utc": kickoff,
        "home_team": {"id": home_id, "name": home_name},
        "away_team": {"id": away_id, "name": away_name},
    }


class MatchEvidenceTests(unittest.TestCase):
    def _run(self, matches, xg_by_match, evidence_path):
        def fake_payload(*args, **kwargs):
            return {"league": {"id": "L", "name": "League L"}, "matches": matches}

        def fake_xg(match_id, *args, **kwargs):
            return xg_by_match[match_id]

        out = Path(evidence_path).with_name("strength.json")
        with patch.object(pitchapi_xg, "_league_payload", side_effect=fake_payload), \
             patch.object(pitchapi_xg, "match_team_xg", side_effect=fake_xg):
            document = pitchapi_xg.build_strength(
                ["L"], "2026/2027", str(out), "key",
                cache_path=str(Path(evidence_path).with_name("cache.json")),
                evidence_out=str(evidence_path),
            )
        return document, out

    def _read(self, path):
        text = Path(path).read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def test_two_valid_plus_missing_id_sorted_by_kickoff(self):
        matches = [
            _xm("m1", "A", "Alpha", "B", "Bravo", "2026-09-02T18:00:00Z"),
            _xm("m2", None, "NoHome", "C", "Charlie", "2026-09-03T18:00:00Z"),  # missing id
            _xm("m3", "D", "Delta", "E", "Echo", "2026-09-01T18:00:00Z"),
        ]
        xg = {
            "m1": {"home_xg": 2.11, "away_xg": 1.18},
            "m2": {"home_xg": 1.0, "away_xg": 1.0},
            "m3": {"home_xg": 0.5, "away_xg": 0.4},
        }
        with tempfile.TemporaryDirectory() as tmp:
            evidence = Path(tmp) / "evidence.jsonl"
            document, _ = self._run(matches, xg, evidence)
            self.assertEqual(document["meta"]["evidence_rows"], 2)
            rows = self._read(evidence)
            self.assertEqual([row["match_id"] for row in rows], ["m3", "m1"])
            self.assertEqual(rows[0]["home_name"], "Delta")
            self.assertEqual(rows[0]["kickoff_utc"], "2026-09-01T18:00:00Z")
            self.assertEqual(rows[1]["away_xg"], 1.18)

    def test_rerun_dedupes_by_match_id(self):
        matches = [
            _xm("m1", "A", "Alpha", "B", "Bravo", "2026-09-01T18:00:00Z"),
            _xm("m2", "C", "Charlie", "D", "Delta", "2026-09-02T18:00:00Z"),
        ]
        xg = {
            "m1": {"home_xg": 1.0, "away_xg": 0.5},
            "m2": {"home_xg": 2.0, "away_xg": 1.0},
        }
        with tempfile.TemporaryDirectory() as tmp:
            evidence = Path(tmp) / "evidence.jsonl"
            self._run(matches, xg, evidence)
            first = len(self._read(evidence))
            self._run(matches, xg, evidence)
            second = len(self._read(evidence))
            self.assertEqual(first, 2)
            self.assertEqual(second, 2)  # no duplicate rows appended

    def test_missing_xg_not_written(self):
        matches = [
            _xm("m1", "A", "Alpha", "B", "Bravo", "2026-09-01T18:00:00Z"),
            _xm("m2", "C", "Charlie", "D", "Delta", "2026-09-02T18:00:00Z"),
        ]
        xg = {
            "m1": {"home_xg": 1.0, "away_xg": 0.5},
            "m2": {"home_xg": None, "away_xg": None},
        }
        with tempfile.TemporaryDirectory() as tmp:
            evidence = Path(tmp) / "evidence.jsonl"
            self._run(matches, xg, evidence)
            rows = self._read(evidence)
            self.assertEqual([row["match_id"] for row in rows], ["m1"])


class LeagueCacheTests(unittest.TestCase):
    def test_second_build_reuses_league_cache(self):
        matches = [_match("m1", "A", "Alpha", "B", "Bravo")]
        xg = {"m1": {"home_xg": 1.0, "away_xg": 0.5}}
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache.json"
            out = Path(tmp) / "strength.json"
            with patch.object(
                pitchapi_xg, "_league_payload",
                return_value={"league": {"id": "L", "name": "League L"}, "matches": matches},
            ) as loader, patch.object(
                pitchapi_xg, "match_team_xg", side_effect=lambda mid, *a, **k: xg[mid]
            ):
                pitchapi_xg.build_strength(
                    ["L"], "2026/2027", str(out), "key", cache_path=str(cache)
                )
                self.assertEqual(loader.call_count, 1)
                pitchapi_xg.build_strength(
                    ["L"], "2026/2027", str(out), "key", cache_path=str(cache)
                )
                # Second build is served from the league cache -> no new request.
                self.assertEqual(loader.call_count, 1)
            league_cache = json.loads(
                (Path(tmp) / "xg_league_cache.json").read_text(encoding="utf-8")
            )
            self.assertEqual(list(league_cache["entries"]), ["L|2026/2027"])


class OfflineTests(unittest.TestCase):
    def _matches(self):
        return [
            _match("m1", "A", "Alpha", "B", "Bravo"),
            _match("m2", "A", "Alpha", "C", "Charlie"),
            _match("m3", "B", "Bravo", "C", "Charlie"),
            _match("m4", "D", "Delta", "E", "Echo"),
            _match("m5", "F", "Foxtrot", "G", "Golf"),
        ]

    def _write_stats_cache(self, path):
        entries = {}
        for mid, home, away in (("m1", 2.0, 1.0), ("m2", 1.0, 0.5), ("m3", 0.0, 3.0)):
            entries[mid] = {
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "home_xg": home, "away_xg": away, "status": "ok",
            }
        Path(path).write_text(json.dumps({"entries": entries}), encoding="utf-8")

    def test_offline_uses_cache_without_stats_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache.json"
            out = Path(tmp) / "strength.json"
            self._write_stats_cache(cache)
            calls = []
            with patch.object(
                pitchapi_xg, "_league_payload",
                return_value={"league": {"id": "L", "name": "League L"},
                              "matches": self._matches()},
            ), patch.object(
                pitchapi_xg, "match_team_xg",
                side_effect=lambda mid, *a, **k: calls.append(mid) or {"home_xg": 1.0, "away_xg": 1.0},
            ):
                document = pitchapi_xg.build_strength(
                    ["L"], "2026/2027", str(out), "key",
                    cache_path=str(cache), offline=True,
                )
            self.assertEqual(calls, [])  # no stats request in offline mode
            self.assertEqual(document["meta"]["stats_missing_offline"], 2)
            self.assertEqual(document["meta"]["leagues"]["L"]["with_xg"], 3)

            # The summary line surfaces the offline miss count.
            args = SimpleNamespace(
                season="2026/2027", leagues="L", out=str(out), limit=None,
                refresh_stats=False, evidence_out=None, max_age_minutes=360,
                refresh_leagues=False, offline=True,
            )
            buf = io.StringIO()
            with patch.object(pitchapi_xg, "load_api_key", return_value="key"), \
                 patch.object(pitchapi_xg, "build_strength", return_value=document):
                with contextlib.redirect_stdout(buf):
                    pitchapi_xg._cmd_build(args)
            self.assertIn("stats_missing_offline=2", buf.getvalue())
            self.assertIn("stats_fetched=0", buf.getvalue())


class IncrementalEvidenceTests(unittest.TestCase):
    def test_second_run_appends_only_new_match(self):
        xg = {
            "m1": {"home_xg": 1.0, "away_xg": 0.5},
            "m2": {"home_xg": 2.0, "away_xg": 1.0},
            "m3": {"home_xg": 0.5, "away_xg": 0.5},
            "m4": {"home_xg": 1.5, "away_xg": 0.2},
        }
        holder = {"matches": [
            _xm("m1", "A", "Alpha", "B", "Bravo", "2026-09-01T18:00:00Z"),
            _xm("m2", "A", "Alpha", "C", "Charlie", "2026-09-02T18:00:00Z"),
            _xm("m3", "B", "Bravo", "C", "Charlie", "2026-09-03T18:00:00Z"),
        ]}

        def fake_payload(*args, **kwargs):
            return {"league": {"id": "L", "name": "League L"}, "matches": holder["matches"]}

        def fake_xg(match_id, *args, **kwargs):
            return xg[match_id]

        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache.json"
            out = Path(tmp) / "strength.json"
            evidence = Path(tmp) / "evidence.jsonl"
            with patch.object(pitchapi_xg, "_league_payload", side_effect=fake_payload), \
                 patch.object(pitchapi_xg, "match_team_xg", side_effect=fake_xg):
                pitchapi_xg.build_strength(
                    ["L"], "2026/2027", str(out), "key",
                    cache_path=str(cache), evidence_out=str(evidence),
                )
                first = [json.loads(line) for line in
                         evidence.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertEqual(len(first), 3)

                # Second run: same league now has one extra finished match.
                holder["matches"] = holder["matches"] + [
                    _xm("m4", "D", "Delta", "E", "Echo", "2026-09-04T18:00:00Z")
                ]
                pitchapi_xg.build_strength(
                    ["L"], "2026/2027", str(out), "key",
                    cache_path=str(cache), evidence_out=str(evidence),
                    refresh_leagues=True,
                )
            rows = [json.loads(line) for line in
                    evidence.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(rows), 4)
            self.assertEqual(len({row["match_id"] for row in rows}), 4)


if __name__ == "__main__":
    unittest.main()
