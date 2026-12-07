import unittest
from unittest.mock import patch

from outputs.tai_cai_tracker.pregame import collect_pregame_bundle

MATCH = {
    "match_id": 20990101001,
    "competition": "Test League",
    "home_team": "Home FC",
    "away_team": "Away FC",
    "kickoff_at": "2099-01-01T20:00:00+08:00",
    "official_source_url": "https://official.example.test/matches/20990101001",
}
OFFICIAL = {
    "official_source_url": MATCH["official_source_url"],
    "official_markets": {"spf": {
        "status": "frozen",
        "published_at": "2099-01-01T10:00:00+08:00",
        "fixed_prizes": {"home_win": "2.00", "draw": "3.00", "away_win": "4.00"},
    }},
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


def _cascade_entry(cascade, provider, reason):
    return next(
        item for item in cascade
        if item["provider"] == provider and item["reason"] == reason
    )


class PregameXgDiagnosticsTests(unittest.TestCase):
    def test_fotmob_exception_is_appended_without_changing_reason(self):
        with patch("outputs.tai_cai_tracker.pregame.collect_fixed_bonus", return_value=OFFICIAL), \
             patch("outputs.tai_cai_tracker.pregame.collect_433", return_value=ODDS), \
             patch("outputs.tai_cai_tracker.pregame.resolve_context_event", return_value={"status": "skipped", "reason": "test"}), \
             patch("outputs.tai_cai_tracker.pregame.collect_match_xg_evidence", side_effect=OSError("boom")), \
             patch("outputs.tai_cai_tracker.pregame.collect_understat_xg", side_effect=ValueError("no understat")):
            bundle = collect_pregame_bundle(
                20990101001, ODDS["source_url"],
                "https://fotmob.example.test/home", "https://fotmob.example.test/away",
                schedule_match=MATCH,
            )

        entry = _cascade_entry(bundle["xg_source_cascade"], "FotMob", "fotmob_collection_unavailable")
        self.assertTrue(entry["error"].startswith("OSError: boom"), entry["error"])

    def test_understat_exception_is_appended_without_changing_reason(self):
        with patch("outputs.tai_cai_tracker.pregame.collect_fixed_bonus", return_value=OFFICIAL), \
             patch("outputs.tai_cai_tracker.pregame.collect_433", return_value=ODDS), \
             patch("outputs.tai_cai_tracker.pregame.resolve_context_event", return_value={"status": "skipped", "reason": "test"}), \
             patch("outputs.tai_cai_tracker.pregame.collect_match_xg_evidence", side_effect=ValueError("no fotmob")), \
             patch("outputs.tai_cai_tracker.pregame.collect_understat_xg", side_effect=ValueError("understat exploded")):
            bundle = collect_pregame_bundle(
                20990101001, ODDS["source_url"],
                "https://fotmob.example.test/home", "https://fotmob.example.test/away",
                schedule_match=MATCH,
            )

        entry = _cascade_entry(bundle["xg_source_cascade"], "Understat", "understat_collection_unavailable")
        self.assertEqual(entry["reason"], "understat_collection_unavailable")
        self.assertTrue(entry["error"].startswith("ValueError: understat exploded"), entry["error"])

    def test_sofascore_failure_carries_raw_split_xg_state(self):
        context = {
            "event": {"status": "matched", "provider": "SofaScore", "source_url": "https://www.sofascore.com/event/1"},
            "split_xg": {"status": "unavailable", "reason": "venue_or_team_statistics_unavailable"},
            "weather": {"status": "unavailable", "reason": "venue_coordinates_unavailable"},
            "lineup": {"status": "unavailable", "reason": "complete_lineup_unavailable"},
            "risk_summary": {"confidence_ceiling": "medium", "split_xg_status": "unavailable", "lineup_status": "unavailable"},
        }

        with patch("outputs.tai_cai_tracker.pregame.collect_fixed_bonus", return_value=OFFICIAL), \
             patch("outputs.tai_cai_tracker.pregame.collect_433", return_value=ODDS), \
             patch("outputs.tai_cai_tracker.pregame.resolve_context_event", return_value={"status": "adopted", "event_url": context["event"]["source_url"]}), \
             patch("outputs.tai_cai_tracker.pregame.collect_pregame_context", return_value=context), \
             patch("outputs.tai_cai_tracker.pregame.collect_match_xg_evidence", side_effect=OSError("no fotmob")), \
             patch("outputs.tai_cai_tracker.pregame.collect_understat_xg", side_effect=OSError("no understat")):
            bundle = collect_pregame_bundle(
                20990101001, ODDS["source_url"],
                "https://fotmob.example.test/home", "https://fotmob.example.test/away",
                schedule_match=MATCH,
            )

        entry = _cascade_entry(bundle["xg_source_cascade"], "SofaScore", "context_split_xg_unavailable")
        self.assertEqual(entry["split_xg_status"], "unavailable")
        self.assertEqual(entry["split_xg_reason"], "venue_or_team_statistics_unavailable")


if __name__ == "__main__":
    unittest.main()
