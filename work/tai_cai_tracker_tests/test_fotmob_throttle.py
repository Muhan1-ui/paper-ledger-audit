import json
import unittest
from urllib.error import URLError
from unittest.mock import patch

from outputs.tai_cai_tracker.fotmob import (
    FotMobSearchResolutionError,
    discover_team_stats_url,
)
from outputs.tai_cai_tracker.transport import _PUBLIC_REQUESTS


def _success_payload(name="Salford City FC", team_id=12345):
    return json.dumps({
        "suggestions": [{"type": "team", "entity": {"id": team_id, "name": name}}]
    })


class FotMobRetryTests(unittest.TestCase):
    def test_retries_once_then_returns_when_a_network_error_recovers(self):
        with patch(
            "outputs.tai_cai_tracker.fotmob._http_get",
            side_effect=[URLError("connection dropped"), (_success_payload(), {})],
        ) as fetch, patch("outputs.tai_cai_tracker.fotmob.time.sleep") as sleep:
            result = discover_team_stats_url("Salford City FC")

        self.assertEqual(result["team_name"], "Salford City FC")
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(sleep.call_count, 1)

    def test_raises_the_last_error_after_three_attempts_not_nine(self):
        with patch(
            "outputs.tai_cai_tracker.fotmob._http_get",
            side_effect=URLError("connection dropped"),
        ) as fetch, patch("outputs.tai_cai_tracker.fotmob.time.sleep") as sleep:
            with self.assertRaises(URLError):
                discover_team_stats_url("Salford City FC")

        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_no_public_candidates_is_retried_once(self):
        with patch(
            "outputs.tai_cai_tracker.fotmob._http_get",
            return_value=(json.dumps({"suggestions": []}), {}),
        ) as fetch, patch("outputs.tai_cai_tracker.fotmob.time.sleep") as sleep:
            with self.assertRaises(FotMobSearchResolutionError) as raised:
                discover_team_stats_url("Unknown FC")

        self.assertEqual(raised.exception.failure_code, "no_public_candidates")
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(sleep.call_count, 1)

    def test_ambiguous_identity_is_not_retried(self):
        payload = json.dumps({
            "suggestions": [
                {"type": "team", "entity": {"id": 1, "name": "Seoul FC"}},
                {"type": "team", "entity": {"id": 2, "name": "Seoul Fc"}},
            ]
        })
        with patch(
            "outputs.tai_cai_tracker.fotmob._http_get",
            return_value=(payload, {}),
        ) as fetch, patch("outputs.tai_cai_tracker.fotmob.time.sleep") as sleep:
            with self.assertRaises(FotMobSearchResolutionError) as raised:
                discover_team_stats_url("Seoul FC")

        self.assertEqual(raised.exception.failure_code, "ambiguous_identity")
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(sleep.call_count, 0)


class FotMobTransportConfigTests(unittest.TestCase):
    def test_fotmob_domain_concurrency_is_capped_at_two(self):
        self.assertEqual(_PUBLIC_REQUESTS._domain_limits["www.fotmob.com"], 2)

    def test_fotmob_and_433_minimum_intervals_are_independent(self):
        self.assertEqual(_PUBLIC_REQUESTS._min_intervals["www.fotmob.com"], 0.5)
        self.assertEqual(_PUBLIC_REQUESTS._min_intervals["www.433.cool"], 0.2)


if __name__ == "__main__":
    unittest.main()
