import argparse
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from outputs.tai_cai_tracker import xg_atomic


class _FakeResponse:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """Replaces urllib urlopen: returns canned JSON per URL, records every call."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def open(self, request, timeout=None):
        url = request.full_url
        self.calls.append(url)
        if url not in self.responses:
            raise AssertionError("unexpected request: " + url)
        return _FakeResponse(self.responses[url])


def _fixture(fid, home, away, league="L1"):
    return {
        "fixture": {"id": fid, "date": "2026-12-07T20:00:00+00:00"},
        "teams": {"home": {"name": home}, "away": {"name": away}},
        "league": {"name": league},
    }


def _stats(home, home_xg, away, away_xg, drop_home=False, drop_away=False):
    def block(name, value, drop):
        stats = [{"type": "total_shots", "value": "10"}]
        if not drop:
            stats.append({"type": "expected_goals", "value": value})
        return {"team": {"name": name}, "statistics": stats}
    return {"response": [block(home, home_xg, drop_home), block(away, away_xg, drop_away)]}


def _stats_url(fid):
    return f"{xg_atomic.API_HOST}/fixtures/statistics?fixture={fid}"


def _fixtures_url(day="2026-12-07"):
    return f"{xg_atomic.API_HOST}/fixtures?date={day}"


def _write_ledger(path, rows):
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _prediction(match_id, kickoff, home_zh, away_zh):
    return {
        "record_type": "prediction",
        "prediction_role": "primary",
        "match_id": match_id,
        "kickoff_at": kickoff,
        "match_context": {"home_team": home_zh, "away_team": away_zh, "competition": "联赛"},
    }


def _args(ledger, out, dry_run=False, max_calls=80, day="2026-12-07"):
    return argparse.Namespace(date=day, ledger=ledger, out=out, dry_run=dry_run, max_calls=max_calls)


class XgAtomicTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.ledger = os.path.join(self.dir, "ledger.jsonl")
        self.out = os.path.join(self.dir, "xg_atomic.jsonl")
        self.team_map = {
            "甲": {"Alpha FC"},
            "乙": {"Beta"},
            "丙": {"Gamma"},
            "丁": {"Delta"},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, opener, **kwargs):
        with patch.object(xg_atomic, "build_team_map", return_value=self.team_map):
            return xg_atomic.run(_args(self.ledger, self.out, **kwargs), "KEY", opener=opener)

    def _lines(self):
        if not os.path.exists(self.out):
            return []
        with open(self.out, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_normal_two_matches_write_two_float_rows(self):
        _write_ledger(self.ledger, [
            _prediction("m1", "2026-12-07T20:00:00+08:00", "甲", "乙"),
            _prediction("m2", "2026-12-07T21:00:00+08:00", "丙", "丁"),
        ])
        opener = FakeOpener({
            _fixtures_url(): {"response": [
                _fixture(1001, "Alpha", "Beta"),
                _fixture(1002, "Gamma", "Delta"),
            ]},
            _stats_url(1001): _stats("Alpha", "2.42", "Beta", "1.10"),
            _stats_url(1002): _stats("Gamma", "0.85", "Delta", "1.95"),
        })

        result = self._run(opener)

        rows = self._lines()
        self.assertEqual(result["written"], 2)
        self.assertEqual(len(rows), 2)
        self.assertIsInstance(rows[0]["home_xg"], float)
        self.assertEqual(rows[0]["home_xg"], 2.42)
        self.assertEqual(rows[1]["away_xg"], 1.95)
        self.assertEqual(result["missing_xg"], 0)

    def test_team_name_mismatch_goes_to_unmatched_and_writes_nothing(self):
        _write_ledger(self.ledger, [
            _prediction("m1", "2026-12-07T20:00:00+08:00", "未知", "乙"),
        ])
        opener = FakeOpener({
            _fixtures_url(): {"response": [_fixture(1001, "Alpha", "Beta")]},
            _stats_url(1001): _stats("Alpha", "2.0", "Beta", "1.0"),
        })

        result = self._run(opener)

        self.assertEqual(result["matched"], 0)
        self.assertEqual(result["unmatched"][0]["match_id"], "m1")
        self.assertEqual(result["unmatched"][0]["reason"], "no_fixture")
        self.assertEqual(result["written"], 0)
        self.assertEqual(self._lines(), [])

    def test_duplicate_run_does_not_append_a_second_row(self):
        _write_ledger(self.ledger, [
            _prediction("m1", "2026-12-07T20:00:00+08:00", "甲", "乙"),
        ])
        responses = {
            _fixtures_url(): {"response": [_fixture(1001, "Alpha", "Beta")]},
            _stats_url(1001): _stats("Alpha", "2.42", "Beta", "1.10"),
        }

        first = self._run(FakeOpener(responses))
        second_opener = FakeOpener(responses)
        second = self._run(second_opener)

        self.assertEqual(first["written"], 1)
        self.assertEqual(second["written"], 0)
        self.assertEqual(second["skipped_dup"], 1)
        self.assertEqual(len(self._lines()), 1)
        # second run must not spend a statistics call
        self.assertEqual(second_opener.calls, [_fixtures_url()])

    def test_missing_expected_goals_writes_row_with_null_xg(self):
        _write_ledger(self.ledger, [
            _prediction("m1", "2026-12-07T20:00:00+08:00", "甲", "乙"),
        ])
        opener = FakeOpener({
            _fixtures_url(): {"response": [_fixture(1001, "Alpha", "Beta")]},
            _stats_url(1001): _stats("Alpha", "2.42", "Beta", "1.10", drop_home=True),
        })

        result = self._run(opener)

        rows = self._lines()
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["home_xg"])
        self.assertEqual(rows[0]["away_xg"], 1.10)
        self.assertEqual(result["missing_xg"], 1)

    def test_max_calls_stops_remaining_statistics_requests(self):
        _write_ledger(self.ledger, [
            _prediction("m1", "2026-12-07T20:00:00+08:00", "甲", "乙"),
            _prediction("m2", "2026-12-07T21:00:00+08:00", "丙", "丁"),
        ])
        opener = FakeOpener({
            _fixtures_url(): {"response": [
                _fixture(1001, "Alpha", "Beta"),
                _fixture(1002, "Gamma", "Delta"),
            ]},
            _stats_url(1001): _stats("Alpha", "2.0", "Beta", "1.0"),
            _stats_url(1002): _stats("Gamma", "0.5", "Delta", "0.7"),
        })

        # fixtures call counts as 1, so max_calls=2 leaves room for one statistics call
        result = self._run(opener, max_calls=2)

        self.assertEqual(result["written"], 1)
        self.assertEqual(result["quota_stopped"], 1)
        stats_calls = [url for url in opener.calls if "statistics" in url]
        self.assertEqual(len(stats_calls), 1)
        self.assertNotIn(_stats_url(1002), opener.calls)

    def test_normalize_team_strips_accents_suffixes_and_punctuation(self):
        self.assertEqual(xg_atomic.normalize_team("Grêmio"), "gremio")
        self.assertEqual(xg_atomic.normalize_team("Alpha FC"), "alpha")
        self.assertEqual(xg_atomic.normalize_team("AC Milan"), "milan")
        self.assertEqual(xg_atomic.normalize_team("Atlético Madrid"), "atleticomadrid")
        self.assertEqual(xg_atomic.normalize_team("Real-Betis"), "realbetis")


if __name__ == "__main__":
    unittest.main()
