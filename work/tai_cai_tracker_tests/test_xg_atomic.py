import argparse
import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from datetime import date, timedelta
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

    def _run_mocked(self, opener, **kwargs):
        """No opener argument: mock urllib's build_opener, i.e. every network call."""
        with patch.object(xg_atomic, "build_team_map", return_value=self.team_map), \
                patch.object(xg_atomic, "build_opener", return_value=opener):
            return xg_atomic.run(_args(self.ledger, self.out, **kwargs), "KEY")

    def _lines(self):
        if not os.path.exists(self.out):
            return []
        with open(self.out, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def _write_out(self, rows):
        with open(self.out, "w", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _raw_lines(self):
        with open(self.out, "rb") as handle:
            return handle.read().splitlines(keepends=True)

    def _null_row(self, match_id, kickoff):
        return {
            "match_id": match_id,
            "kickoff_at": kickoff,
            "home_xg": None,
            "away_xg": None,
            "source": "api-football",
            "fetched_at": "2026-12-07T12:00:00+08:00",
        }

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

    def test_null_xg_row_is_refetched_and_updated_in_place(self):
        kickoff = "2026-12-07T20:00:00+08:00"
        _write_ledger(self.ledger, [_prediction("m1", kickoff, "甲", "乙")])
        self._write_out([
            self._null_row("m1", kickoff),
            {"match_id": "m9", "kickoff_at": "2026-12-07T19:00:00+08:00",
             "home_xg": 1.0, "away_xg": 0.5, "source": "api-football"},
        ])
        before = self._raw_lines()
        opener = FakeOpener({
            _fixtures_url(): {"response": [_fixture(1001, "Alpha", "Beta")]},
            _stats_url(1001): _stats("Alpha", "2.1", "Beta", "0.8"),
        })

        result = self._run_mocked(opener)

        rows = self._lines()
        after = self._raw_lines()
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["written"], 0)
        self.assertEqual(result["skipped_dup"], 0)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["home_xg"], 2.1)
        self.assertEqual(rows[0]["away_xg"], 0.8)
        # the untouched row keeps its exact original bytes
        self.assertEqual(after[1], before[1])
        self.assertTrue(os.path.exists(self.out + ".bak"))

    def test_null_xg_still_empty_marks_skipped_null_and_leaves_file(self):
        kickoff = "2026-12-07T20:00:00+08:00"
        _write_ledger(self.ledger, [_prediction("m1", kickoff, "甲", "乙")])
        self._write_out([self._null_row("m1", kickoff)])
        before = self._raw_lines()
        opener = FakeOpener({
            _fixtures_url(): {"response": [_fixture(1001, "Alpha", "Beta")]},
            _stats_url(1001): _stats("Alpha", "0", "Beta", "0", drop_home=True, drop_away=True),
        })

        result = self._run_mocked(opener)

        self.assertEqual(result["updated"], 0)
        self.assertEqual(result["skipped_null"], 1)
        self.assertEqual(self._raw_lines(), before)
        self.assertFalse(os.path.exists(self.out + ".bak"))

    def test_existing_xg_row_skips_statistics_request(self):
        kickoff = "2026-12-07T20:00:00+08:00"
        _write_ledger(self.ledger, [_prediction("m1", kickoff, "甲", "乙")])
        row = self._null_row("m1", kickoff)
        row["home_xg"] = 2.42
        row["away_xg"] = 1.10
        self._write_out([row])
        opener = FakeOpener({
            _fixtures_url(): {"response": [_fixture(1001, "Alpha", "Beta")]},
        })

        result = self._run_mocked(opener)

        self.assertEqual(result["skipped_dup"], 1)
        self.assertEqual(result["updated"], 0)
        self.assertEqual(opener.calls, [_fixtures_url()])

    def test_normalize_team_strips_accents_suffixes_and_punctuation(self):
        self.assertEqual(xg_atomic.normalize_team("Grêmio"), "gremio")
        self.assertEqual(xg_atomic.normalize_team("Alpha FC"), "alpha")
        self.assertEqual(xg_atomic.normalize_team("AC Milan"), "milan")
        self.assertEqual(xg_atomic.normalize_team("Atlético Madrid"), "atleticomadrid")
        self.assertEqual(xg_atomic.normalize_team("Real-Betis"), "realbetis")

    def _backfill_row(self, match_id, kickoff, fixture_id, home_en, away_en):
        row = self._null_row(match_id, kickoff)
        row.update({"fixture_id": fixture_id, "home_en": home_en, "away_en": away_en})
        return row

    def test_backfill_failure_mid_run_keeps_earlier_and_later_commits(self):
        """A5: each successful backfill lands immediately; one exception does not roll it back."""
        kickoffs = [
            ("m1", "2026-12-07T20:00:00+08:00", 1001, "Alpha", "Beta"),
            ("m2", "2026-12-07T21:00:00+08:00", 1002, "Gamma", "Delta"),
            ("m3", "2026-12-07T22:00:00+08:00", 1003, "Epsilon", "Zeta"),
        ]
        _write_ledger(self.ledger, [
            _prediction(mid, kickoff, "甲" if i == 0 else ("丙" if i == 1 else "戊"),
                        "乙" if i == 0 else ("丁" if i == 1 else "己"))
            for i, (mid, kickoff, *_rest) in enumerate(kickoffs)
        ])
        self.team_map.update({"戊": {"Epsilon"}, "己": {"Zeta"}})
        self._write_out([
            self._backfill_row(mid, kickoff, fid, home_en, away_en)
            for mid, kickoff, fid, home_en, away_en in kickoffs
        ])
        opener = FakeOpener({
            _fixtures_url(): {"response": [
                _fixture(1001, "Alpha", "Beta"),
                _fixture(1002, "Gamma", "Delta"),
                _fixture(1003, "Epsilon", "Zeta"),
            ]},
            _stats_url(1001): _stats("Alpha", "2.0", "Beta", "1.0"),
            # 1002 is intentionally absent: the request raises mid-run.
            _stats_url(1003): _stats("Epsilon", "0.4", "Zeta", "0.9"),
        })

        result = self._run_mocked(opener)

        rows = {row["match_id"]: row for row in self._lines()}
        self.assertEqual(rows["m1"]["home_xg"], 2.0)
        self.assertIsNone(rows["m2"]["home_xg"])
        self.assertEqual(rows["m3"]["away_xg"], 0.9)
        self.assertEqual(result["committed"], 2)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(len(result["reasons"]), 1)

    def test_old_empty_row_inside_window_is_retried_outside_is_kept(self):
        """A6: retry null rows from earlier dates only while inside today-1..today+1."""
        today = date.today()
        day = today.isoformat()
        old_kickoff = (today - timedelta(days=3)).isoformat() + "T20:00:00+00:00"
        yesterday_kickoff = (today - timedelta(days=1)).isoformat() + "T20:00:00+00:00"
        _write_ledger(self.ledger, [])
        self._write_out([
            self._backfill_row("old", old_kickoff, 2001, "Alpha", "Beta"),
            self._backfill_row("yday", yesterday_kickoff, 2002, "Gamma", "Delta"),
        ])
        before = self._raw_lines()
        opener = FakeOpener({
            _fixtures_url(day): {"response": []},
            _stats_url(2002): _stats("Gamma", "1.4", "Delta", "1.1"),
            # 2001 must never be requested: it is outside the window.
        })

        result = self._run_mocked(opener, day=day)

        rows = {row["match_id"]: row for row in self._lines()}
        self.assertEqual(rows["yday"]["home_xg"], 1.4)
        self.assertIsNone(rows["old"]["home_xg"])
        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["skipped_out_of_window"], 1)
        self.assertEqual(self._raw_lines()[0], before[0])
        self.assertEqual(opener.calls, [_fixtures_url(day), _stats_url(2002)])


if __name__ == "__main__":
    unittest.main()
