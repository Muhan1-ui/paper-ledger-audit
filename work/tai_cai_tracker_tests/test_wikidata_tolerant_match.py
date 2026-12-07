"""Tolerant Wikidata matching: exact / containment / alias / prefix fallback.

All external calls are mocked; no network is used.
"""

import unittest
from unittest import mock
from urllib.error import HTTPError

from outputs.tai_cai_tracker import wikidata


def _search(name, results):
    return {wikidata.search_url(name): {"search": results}}


def _entity(qid, zh_label, en_label, zh_aliases=None):
    aliases = {}
    if zh_aliases:
        aliases["zh"] = [{"language": "zh", "value": v} for v in zh_aliases]
    return {
        wikidata.entity_url(qid): {
            "entities": {
                qid: {
                    "labels": {
                        "zh": {"language": "zh", "value": zh_label},
                        "en": {"language": "en", "value": en_label},
                    },
                    "aliases": aliases,
                }
            }
        }
    }


class TolerantMatchTests(unittest.TestCase):
    def _resolve(self, team, payloads):
        return wikidata.resolve_team_identity(
            team,
            fetch_json=lambda url: payloads[url],
            captured_at="2099-01-01T12:00:00+08:00",
        )

    def test_exact_match(self):
        payloads = {}
        payloads.update(_search("国际米兰", [
            {"id": "Q631", "label": "国际米兰", "description": "足球俱乐部"},
        ]))
        payloads.update(_entity("Q631", "国际米兰", "Inter Milan"))
        result = self._resolve("国际米兰", payloads)
        self.assertEqual(result["status"], "resolved")
        self.assertEqual(result["match"], "exact")

    def test_containment_match_with_length_gap_one(self):
        payloads = {}
        payloads.update(_search("贝西克塔", [
            {"id": "Q459495", "label": "Beşiktaş", "description": "district",
             "match": {"text": "贝西克塔斯"}},
        ]))
        payloads.update(_entity("Q459495", "贝西克塔斯", "Beşiktaş"))
        result = self._resolve("贝西克塔", payloads)
        self.assertEqual(result["status"], "resolved")
        self.assertEqual(result["match"], "containment")

    def test_alias_match(self):
        payloads = {}
        payloads.update(_search("测试队", [
            {"id": "Q2", "label": "Test FC", "description": "football club",
             "match": {"text": "无关名"}, "aliases": ["测试队"]},
        ]))
        payloads.update(_entity("Q2", "测试队", "Test FC"))
        result = self._resolve("测试队", payloads)
        self.assertEqual(result["status"], "resolved")
        self.assertEqual(result["match"], "alias")
        self.assertEqual(result["matched_alias"], "测试队")

    def test_length_gap_three_is_rejected(self):
        # "甲甲甲" vs "甲甲甲甲甲甲" is pure containment with gap 3: not adopted.
        payloads = _search("甲甲甲", [
            {"id": "Q3", "label": "甲甲甲甲甲甲", "description": "club"},
        ])
        result = self._resolve("甲甲甲", payloads)
        self.assertEqual(result["status"], "unresolved")
        self.assertEqual(result["reason"], "wikidata_exact_name_not_found")

    def test_prefix_fallback_match(self):
        payloads = {}
        self.assertEqual(len("札幌冈萨"), 4)
        payloads[wikidata.search_url("札幌冈萨")] = {"search": []}
        payloads[wikidata.search_url("札幌冈")] = {"search": []}
        payloads.update(_search("札幌", [
            {"id": "Q586787", "label": "Hokkaido Consadole Sapporo",
             "description": "Japanese football club",
             "match": {"text": "札幌岡薩多"}},
        ]))
        payloads.update(_entity("Q586787", "札幌岡薩多", "Hokkaido Consadole Sapporo"))
        result = self._resolve("札幌冈萨", payloads)
        self.assertEqual(result["status"], "resolved")
        self.assertEqual(result["match"], "prefix_fallback")


class HttpErrorClassifyTests(unittest.TestCase):
    def _run_with(self, team, fetch):
        with mock.patch.object(wikidata.time, "sleep", return_value=None):
            return wikidata.resolve_team_identity(
                team,
                fetch_json=fetch,
                captured_at="2099-01-01T12:00:00+08:00",
            )

    def test_429_retries_then_succeeds(self):
        search = wikidata.search_url("国际米兰")
        entity = wikidata.entity_url("Q631")
        search_payload = {"search": [
            {"id": "Q631", "label": "国际米兰", "description": "足球俱乐部"},
        ]}
        entity_payload = {
            "entities": {"Q631": {
                "labels": {"zh": {"value": "国际米兰"}, "en": {"value": "Inter Milan"}},
                "aliases": {},
            }}
        }
        calls = {"n": 0}

        def fetch(url):
            if url == search:
                calls["n"] += 1
                if calls["n"] <= 2:
                    raise HTTPError(url, 429, "Too Many Requests", {}, None)
                return search_payload
            if url == entity:
                return entity_payload
            raise AssertionError(url)

        result = self._run_with("国际米兰", fetch)
        self.assertEqual(result["status"], "resolved")
        self.assertEqual(calls["n"], 3)

    def test_persistent_429_reports_rate_limited(self):
        url = wikidata.search_url("国际米兰")

        def fetch(_url):
            raise HTTPError(_url, 429, "Too Many Requests", {}, None)

        result = self._run_with("国际米兰", fetch)
        self.assertEqual(result["status"], "unresolved")
        self.assertTrue(result["reason"].startswith("wikidata_rate_limited"), result["reason"])

    def test_404_reports_entity_not_found(self):
        def fetch(_url):
            raise HTTPError(_url, 404, "Not Found", {}, None)

        result = self._run_with("国际米兰", fetch)
        self.assertEqual(result["status"], "unresolved")
        self.assertTrue(result["reason"].startswith("wikidata_entity_not_found"), result["reason"])


if __name__ == "__main__":
    unittest.main()
