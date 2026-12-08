import unittest
from unittest.mock import MagicMock, patch

from outputs.tai_cai_tracker.cli import _resolve_433_source_links


def _match(match_id):
    return {
        "match_id": match_id,
        "home_team": "Home FC",
        "away_team": "Away FC",
        "kickoff_at": "2099-01-01T20:00:00+08:00",
    }


BATCH_UNAVAILABLE = {"status": "unavailable", "reason": "ValueError: identity_mismatch"}
SINGLE_URL = "https://www.433.cool/zqzhishu/data/123.html"


class BatchFallbackTests(unittest.TestCase):
    def _run(self, matches, batch_result, single_outcome):
        # single_outcome is either an exception instance (raised) or a URL (returned).
        single_kwargs = (
            {"side_effect": single_outcome}
            if isinstance(single_outcome, BaseException)
            else {"return_value": single_outcome}
        )
        with patch("outputs.tai_cai_tracker.cli.cached_source_links", return_value={}), \
             patch("outputs.tai_cai_tracker.cli.discover_433_detail_urls", return_value=batch_result), \
             patch(
                 "outputs.tai_cai_tracker.cli.discover_433_detail_url",
                 **single_kwargs,
             ) as single, \
             patch("outputs.tai_cai_tracker.cli.record_source_links") as record, \
             patch("outputs.tai_cai_tracker.cli.time.sleep") as sleep:
            resolved, summary = _resolve_433_source_links(matches, "registry.json")
        return resolved, summary, single, record, sleep

    def test_single_fallback_resolves_after_batch_failure(self):
        match = _match("m1")
        resolved, summary, single, record, _ = self._run(
            [match],
            {"m1": dict(BATCH_UNAVAILABLE)},
            SINGLE_URL,
        )
        self.assertEqual(resolved["m1"]["status"], "resolved")
        self.assertEqual(resolved["m1"]["source_link_origin"], "single_fallback")
        record.assert_called_once_with(
            "registry.json", match, {"european_433_url": SINGLE_URL}
        )
        self.assertEqual(summary["source_link_single_fallback_count"], 1)
        self.assertEqual(summary["source_link_unresolved_count"], 0)

    def test_single_fallback_mismatch_recorded_without_raising(self):
        resolved, _summary, _single, record, _ = self._run(
            [_match("m1")],
            {"m1": dict(BATCH_UNAVAILABLE)},
            ValueError("identity_mismatch"),
        )
        self.assertEqual(resolved["m1"]["status"], "unavailable")
        self.assertIn("identity_mismatch", resolved["m1"]["reason"])
        record.assert_not_called()

    def test_fallback_stops_at_eight_matches(self):
        matches = [_match(f"m{i}") for i in range(9)]
        batch_result = {f"m{i}": dict(BATCH_UNAVAILABLE) for i in range(9)}
        _resolved, _summary, single, _record, sleep = self._run(
            matches, batch_result, SINGLE_URL
        )
        self.assertEqual(single.call_count, 8)
        self.assertEqual(sleep.call_count, 7)

    def test_arbitrary_exception_is_captured(self):
        resolved, _summary, _single, _record, _ = self._run(
            [_match("m1")],
            {"m1": dict(BATCH_UNAVAILABLE)},
            OSError("boom"),
        )
        self.assertEqual(resolved["m1"]["status"], "unavailable")
        self.assertIn("OSError", resolved["m1"]["reason"])


class PregameReasonTests(unittest.TestCase):
    def test_error_message_carries_real_reason(self):
        from outputs.tai_cai_tracker.pregame import collect_auto_pregame_bundle

        match = _match("m1")
        match["competition"] = "Test League"
        with patch("outputs.tai_cai_tracker.pregame.cached_source_links", return_value={}), \
             patch("outputs.tai_cai_tracker.pregame.context_source_aliases", return_value={}), \
             patch("outputs.tai_cai_tracker.pregame.cached_fotmob_team_identity", return_value=None), \
             patch("outputs.tai_cai_tracker.pregame.cached_wikidata_team_identity", return_value=None):
            with self.assertRaises(ValueError) as ctx:
                collect_auto_pregame_bundle(
                    "m1",
                    european_odds_url=None,
                    schedule_match=match,
                    allow_433_discovery=False,
                    european_odds_reason="X: y",
                )
        message = str(ctx.exception)
        self.assertIn("X: y", message)
        self.assertNotIn("batch discovery", message)


if __name__ == "__main__":
    unittest.main()
