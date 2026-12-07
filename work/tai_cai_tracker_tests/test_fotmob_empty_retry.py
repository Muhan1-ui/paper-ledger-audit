import json
import unittest
from unittest.mock import patch

from outputs.tai_cai_tracker.fotmob import (
    FotMobSearchResolutionError,
    discover_team_stats_url,
)


def _team_payload(*names):
    return json.dumps({
        "suggestions": [
            {"type": "team", "entity": {"id": index + 1, "name": name}}
            for index, name in enumerate(names)
        ]
    })


def _empty_payload():
    return json.dumps({"suggestions": []})


class FotMobEmptySearchRetryTests(unittest.TestCase):
    """An empty suggestion list is re-polled once; other outcomes are not."""

    def _discover(self, side_effect):
        with patch(
            "outputs.tai_cai_tracker.fotmob._registry_team_entry",
            return_value=None,
        ), patch(
            "outputs.tai_cai_tracker.fotmob._http_get",
            side_effect=side_effect,
        ) as fetch, patch(
            "outputs.tai_cai_tracker.fotmob.time.sleep"
        ) as sleep:
            try:
                result = discover_team_stats_url("Salford City FC")
            except FotMobSearchResolutionError as error:
                return error, fetch.call_count, sleep.call_count
            except Exception as error:  # pragma: no cover - unexpected
                return error, fetch.call_count, sleep.call_count
            return result, fetch.call_count, sleep.call_count

    def test_first_empty_second_hit_succeeds_after_two_requests(self):
        result, calls, sleeps = self._discover(
            [(_empty_payload(), {}), (_team_payload("Salford City FC"), {})]
        )

        self.assertIsInstance(result, dict)
        self.assertEqual(result["team_name"], "Salford City FC")
        self.assertEqual(calls, 2)
        self.assertEqual(sleeps, 1)

    def test_both_empty_raises_no_public_candidates_after_two_requests(self):
        error, calls, sleeps = self._discover(
            [(_empty_payload(), {}), (_empty_payload(), {})]
        )

        self.assertIsInstance(error, FotMobSearchResolutionError)
        self.assertEqual(error.failure_code, "no_public_candidates")
        self.assertEqual(calls, 2)
        self.assertEqual(sleeps, 1)

    def test_ambiguous_identity_is_not_retried(self):
        error, calls, sleeps = self._discover(
            [(_team_payload("Seoul FC", "Seoul Fc"), {})]
        )

        self.assertIsInstance(error, FotMobSearchResolutionError)
        # failure_code 由真实裁决逻辑决定，本用例只验证"非空候选不触发重试"
        self.assertIsInstance(error.failure_code, str)
        self.assertTrue(error.failure_code)
        self.assertEqual(calls, 1)
        self.assertEqual(sleeps, 0)

    def test_score_below_threshold_is_not_retried(self):
        # A candidate below minimum_score lands on the identity_mismatch branch
        # (fotmob has no separate score_below_threshold code) and must not retry.
        error, calls, sleeps = self._discover(
            [(_team_payload("Real Madrid"), {})]
        )

        self.assertIsInstance(error, FotMobSearchResolutionError)
        # failure_code 由真实裁决逻辑决定，本用例只验证"非空候选不触发重试"
        self.assertIsInstance(error.failure_code, str)
        self.assertTrue(error.failure_code)
        self.assertEqual(calls, 1)
        self.assertEqual(sleeps, 0)


if __name__ == "__main__":
    unittest.main()
