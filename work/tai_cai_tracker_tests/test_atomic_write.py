import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from outputs.tai_cai_tracker.atomicio import _atomic_write_text
from outputs.tai_cai_tracker.pregame import build_xg_unavailable_bundle


MATCH = {
    "match_id": 20990101001,
    "competition": "Test League",
    "home_team": "Home FC",
    "away_team": "Away FC",
    "kickoff_at": "2099-01-01T20:00:00+08:00",
    "official_source_url": "https://official.example.test/matches/20990101001",
}
ODDS = {
    "provider": "433足球网",
    "source_url": "https://odds.example.test/1",
    "captured_at": "2099-01-01T10:01:00+08:00",
    "market": {"market_name": "1X2", "rows": [{
        "bookmaker": "ExampleBook",
        "prices": {"home_win": "2.00", "draw": "3.00", "away_win": "4.00"},
    }]},
}


class AtomicWriteTextTests(unittest.TestCase):
    def test_writes_exact_utf8_and_leaves_no_tmp(self):
        text = "主队 vs 客队\nfixed_prizes 2.00/3.00/4.00\n— done\n"
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "out.txt"
            _atomic_write_text(target, text)

            # read_text normalizes newlines, so this round-trips exactly.
            self.assertEqual(target.read_text(encoding="utf-8"), text)
            # Prove the bytes are UTF-8 (non-ASCII payload survives verbatim).
            self.assertIn("主队 vs 客队".encode("utf-8"), target.read_bytes())
            # Sibling temp file must be gone; only the target remains.
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["out.txt"])

    def test_retries_after_two_permission_errors_then_succeeds(self):
        calls = {"n": 0}

        def flaky_replace(src, dst):
            calls["n"] += 1
            if calls["n"] < 3:
                raise PermissionError("destination briefly locked")
            # third attempt: behave like a real replace
            Path(dst).write_text(Path(src).read_text(encoding="utf-8"), encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "retry.txt"
            with patch("outputs.tai_cai_tracker.atomicio.os.replace", side_effect=flaky_replace), \
                 patch("outputs.tai_cai_tracker.atomicio.time.sleep"):
                _atomic_write_text(target, "hello retry")

            self.assertEqual(calls["n"], 3)
            self.assertEqual(target.read_text(encoding="utf-8"), "hello retry")
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["retry.txt"])

    def test_all_attempts_fail_raises_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "locked.txt"
            with patch("outputs.tai_cai_tracker.atomicio.os.replace",
                       side_effect=PermissionError("still locked")), \
                 patch("outputs.tai_cai_tracker.atomicio.time.sleep"):
                with self.assertRaises(PermissionError):
                    _atomic_write_text(target, "never lands")

            self.assertFalse(target.exists())
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_temp_names_differ_between_consecutive_writes(self):
        seen_src = []

        def record_replace(src, dst):
            seen_src.append(str(src))
            # keep the temp file in place; the finally block removes it

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "names.txt"
            with patch("outputs.tai_cai_tracker.atomicio.os.replace", side_effect=record_replace):
                _atomic_write_text(target, "first")
                _atomic_write_text(target, "second")

            self.assertEqual(len(seen_src), 2)
            self.assertNotEqual(seen_src[0], seen_src[1])
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_missing_fixed_prizes_is_not_an_uncaught_keyerror(self):
        official = {
            "official_source_url": MATCH["official_source_url"],
            "official_markets": {"spf": {
                "status": "frozen",
                "published_at": "2099-01-01T10:00:00+08:00",
                # deliberately no "fixed_prizes" key
            }},
        }

        try:
            build_xg_unavailable_bundle(MATCH, official, ODDS, None, None)
        except KeyError as exc:
            self.fail(f"uncaught KeyError for missing fixed_prizes: {exc}")
        except ValueError as exc:
            self.assertIn("fixed_prizes", str(exc))
        else:
            self.fail("expected ValueError (or None) for missing fixed_prizes")


if __name__ == "__main__":
    unittest.main()
