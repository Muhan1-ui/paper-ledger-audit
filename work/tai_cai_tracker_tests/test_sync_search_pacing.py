"""Per-candidate search pacing in sync_team_aliases._resolve_names. No network."""

import unittest
from unittest import mock

from outputs.tai_cai_tracker import sync_team_aliases as sync


def _result(team_name="Jeju SK", team_id=1, score=0.99):
    return {
        "team_id": team_id,
        "score": score,
        "team_name": team_name,
        "search_url": "https://www.fotmob.com/search?q=x",
        "source_url": "https://www.fotmob.com/teams/1",
    }


class CandidateSearchPacingTests(unittest.TestCase):
    def _run(self, candidates, try_candidate):
        unresolved = {"status": "unresolved", "reason": "wikidata_exact_name_not_found"}
        with mock.patch.object(
            sync.wikidata, "resolve_team_identity", return_value=unresolved
        ), mock.patch.object(
            sync, "_translate_batch", return_value={"济州SK": candidates}
        ), mock.patch.object(
            sync, "_try_candidate", side_effect=try_candidate
        ), mock.patch.object(sync.time, "sleep") as sleep:
            results = sync._resolve_names(["济州SK"], {"llm_calls": 0})
        return results, sleep

    def test_two_candidates_sleep_once(self):
        _results, sleep = self._run(
            ["Jeju SK", "Jeju United"], lambda _c: (None, "no_match")
        )
        sleep.assert_called_once_with(sync.CANDIDATE_SEARCH_PACING_SECONDS)

    def test_one_candidate_no_sleep(self):
        fake = _result()
        _results, sleep = self._run(["Jeju SK"], lambda _c: (fake, None))
        sleep.assert_not_called()

    def test_first_candidate_wins_stops_without_sleep(self):
        fake = _result()
        tried = []

        def try_candidate(candidate):
            tried.append(candidate)
            return fake, None

        _results, sleep = self._run(["Jeju SK", "Jeju United"], try_candidate)
        self.assertEqual(tried, ["Jeju SK"])
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
