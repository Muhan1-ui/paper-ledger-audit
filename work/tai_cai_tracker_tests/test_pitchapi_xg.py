import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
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
                document = pitchapi_xg.build_strength(["L"], "2026/2027", str(out), "key")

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
                return pitchapi_xg.build_strength(["L"], "2026/2027", str(out), "key")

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
                    pitchapi_xg.build_strength(["L1", "L2"], "2026/2027", str(out), "key")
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


if __name__ == "__main__":
    unittest.main()
