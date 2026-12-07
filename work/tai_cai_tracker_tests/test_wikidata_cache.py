"""Wikidata result cache + english candidate ordering. No network is used.

The cache only wraps the real network path, so these tests mock the network
function ``wikidata._http_get_json`` rather than injecting ``fetch_json``.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import URLError

from outputs.tai_cai_tracker import sync_team_aliases as sync
from outputs.tai_cai_tracker import wikidata


def _resolved(team="国际米兰"):
    return {
        "status": "resolved",
        "official_team": team,
        "qid": "Q631",
        "chinese_name": team,
        "english_name": "Inter Milan",
        "english_names": ["Inter Milan"],
        "match": "exact",
        "search_url": "https://example.test/search",
        "source_url": "https://example.test/entity",
        "captured_at": "2026-01-01T00:00:00+08:00",
    }


def _payloads(team="国际米兰", qid="Q631", en="Inter Milan"):
    return {
        wikidata.search_url(team): {
            "search": [{"id": qid, "label": team, "description": "足球俱乐部"}]
        },
        wikidata.entity_url(qid): {
            "entities": {
                qid: {
                    "labels": {"zh": {"value": team}, "en": {"value": en}},
                    "aliases": {},
                }
            }
        },
    }


class WikidataCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name) / "team_identity_cache.jsonl"
        for patch in (
            mock.patch.object(wikidata, "CACHE_PATH", self.cache),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _write_line(self, line):
        self.cache.write_text(line + "\n", encoding="utf-8")

    def _resolved_line(self, team, result):
        return json.dumps(
            {
                "query": wikidata._normalize_team_name(team),
                "captured_at": "2026-01-01T00:00:00+08:00",
                "result": result,
            },
            ensure_ascii=False,
        )

    def test_cache_hit_skips_network(self):
        cached = _resolved()
        self._write_line(self._resolved_line("国际米兰", cached))
        network = mock.Mock()

        with mock.patch.object(wikidata, "_http_get_json", network):
            result = wikidata.resolve_team_identity(
                "国际米兰", captured_at="2026-02-02T00:00:00+08:00"
            )

        self.assertEqual(result, cached)
        network.assert_not_called()

    def test_cache_miss_queries_network_and_appends(self):
        payloads = _payloads()
        calls = []

        def fake(url):
            calls.append(url)
            return payloads[url]

        with mock.patch.object(wikidata, "_http_get_json", fake):
            result = wikidata.resolve_team_identity(
                "国际米兰", captured_at="2026-02-02T00:00:00+08:00"
            )
            self.assertEqual(result["status"], "resolved")
            self.assertEqual(len(calls), 2)  # search + entity, one resolution

            lines = [
                ln
                for ln in self.cache.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            self.assertEqual(len(lines), 1)
            entry = json.loads(lines[0])
            self.assertEqual(entry["query"], wikidata._normalize_team_name("国际米兰"))
            self.assertEqual(entry["result"]["status"], "resolved")

            # Second call now hits the cache: no new network requests.
            wikidata.resolve_team_identity(
                "国际米兰", captured_at="2026-02-03T00:00:00+08:00"
            )
            self.assertEqual(len(calls), 2)

    def test_unresolved_result_not_cached(self):
        team = "某队"
        payloads = {wikidata.search_url(team): {"search": []}}

        with mock.patch.object(
            wikidata, "_http_get_json", lambda url: payloads[url]
        ):
            result = wikidata.resolve_team_identity(
                team, captured_at="2026-02-02T00:00:00+08:00"
            )

        self.assertEqual(result["status"], "unresolved")
        self.assertFalse(self.cache.exists())

    def test_network_error_not_cached_and_retried(self):
        calls = []

        def fake(url):
            calls.append(url)
            raise URLError("wikidata down")

        with mock.patch.object(wikidata, "_http_get_json", fake):
            with self.assertRaises(URLError):
                wikidata.resolve_team_identity(
                    "国际米兰", captured_at="2026-02-02T00:00:00+08:00"
                )
            self.assertFalse(self.cache.exists())

            with self.assertRaises(URLError):
                wikidata.resolve_team_identity(
                    "国际米兰", captured_at="2026-02-03T00:00:00+08:00"
                )
        self.assertEqual(len(calls), 2)  # second call retried the network

    def test_corrupt_line_is_skipped_rest_still_hits(self):
        cached = _resolved()
        self.cache.write_text(
            "{ this is not json\n" + self._resolved_line("国际米兰", cached) + "\n",
            encoding="utf-8",
        )
        network = mock.Mock()

        with mock.patch.object(wikidata, "_http_get_json", network):
            result = wikidata.resolve_team_identity(
                "国际米兰", captured_at="2026-02-02T00:00:00+08:00"
            )

        self.assertEqual(result, cached)
        network.assert_not_called()


class CandidateOrderingTests(unittest.TestCase):
    def test_club_prefix_candidate_sorted_last(self):
        ordered = sync._sort_english_candidates(["FK Bodø/Glimt", "Bodø/Glimt"])
        self.assertEqual(ordered[0], "Bodø/Glimt")
        self.assertEqual(set(ordered), {"FK Bodø/Glimt", "Bodø/Glimt"})


if __name__ == "__main__":
    unittest.main()
