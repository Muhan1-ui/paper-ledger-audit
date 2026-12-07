"""Deterministic-first alias candidate resolution. All external calls are mocked."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import URLError

from outputs.tai_cai_tracker import sync_team_aliases as sync


def _result(team_name="Bodø/Glimt", team_id=1, score=0.99):
    return {
        "team_id": team_id,
        "score": score,
        "team_name": team_name,
        "search_url": "https://www.fotmob.com/search?q=x",
        "source_url": "https://www.fotmob.com/teams/1",
    }


class DeterministicResolveTests(unittest.TestCase):
    def test_wikidata_resolved_and_fotmob_passes_is_adopted(self):
        identity = {
            "status": "resolved",
            "chinese_name": "博德闪耀",
            "english_name": "FK Bodø/Glimt",
            "english_names": ["FK Bodø/Glimt", "Bodø/Glimt"],
        }
        fake = _result()
        with mock.patch.object(
            sync.wikidata, "resolve_team_identity", return_value=identity
        ), mock.patch.object(sync, "_try_candidate", return_value=(fake, None)):
            results = sync._resolve_names(["博德闪耀"], {"llm_calls": 0})

        result, candidates, reason, meta = results["博德闪耀"]
        self.assertEqual(result, fake)
        self.assertIsNone(reason)
        self.assertEqual(candidates, ["FK Bodø/Glimt", "Bodø/Glimt"])
        self.assertEqual(meta["evidence"], "wikidata_search")

    def test_wikidata_network_error_keeps_network_reason(self):
        with mock.patch.object(
            sync.wikidata, "resolve_team_identity", side_effect=URLError("boom")
        ), mock.patch.object(sync, "_translate_batch", return_value={}) as translate:
            results = sync._resolve_names(["济州SK"], {"llm_calls": 0})

        _result_value, candidates, reason, _meta = results["济州SK"]
        self.assertIsNone(_result_value)
        self.assertEqual(candidates, [])
        self.assertTrue(reason.startswith("wikidata_network_error"), reason)
        self.assertNotIn("llm_translation_failed", reason)
        translate.assert_not_called()

    def test_wikidata_unresolved_falls_back_and_keeps_original_reason(self):
        identity = {"status": "unresolved", "reason": "wikidata_entity_name_mismatch"}
        with mock.patch.object(
            sync.wikidata, "resolve_team_identity", return_value=identity
        ), mock.patch.object(sync, "_translate_batch", return_value={}) as translate:
            results = sync._resolve_names(["伍尔弗汉普顿"], {"llm_calls": 0})

        _value, _candidates, reason, _meta = results["伍尔弗汉普顿"]
        self.assertIn("llm_translation_failed", reason)
        self.assertIn("wikidata_entity_name_mismatch", reason)
        self.assertTrue(translate.called)

    def test_traditional_name_is_normalized_before_wikidata_query(self):
        captured = []

        def fake_resolve(team):
            captured.append(team)
            if team == "伍尔弗汉普顿":
                return {
                    "status": "resolved",
                    "chinese_name": "伍尔弗汉普顿",
                    "english_name": "Wolverhampton Wanderers",
                    "english_names": ["Wolverhampton Wanderers", "Wolves"],
                }
            return {"status": "unresolved", "reason": "wikidata_exact_name_not_found"}

        fake = _result(team_name="Wolverhampton Wanderers")
        with mock.patch.object(
            sync.wikidata, "resolve_team_identity", side_effect=fake_resolve
        ), mock.patch.object(sync, "_try_candidate", return_value=(fake, None)):
            results = sync._resolve_names(["伍爾弗漢普頓"], {"llm_calls": 0})

        self.assertEqual(captured, ["伍尔弗汉普顿"])
        result, candidates, reason, meta = results["伍爾弗漢普頓"]
        self.assertEqual(result, fake)
        self.assertIsNone(reason)
        self.assertEqual(candidates, ["Wolverhampton Wanderers", "Wolves"])
        self.assertEqual(meta["evidence"], "wikidata_search")


class CanonicalWriteTests(unittest.TestCase):
    def test_all_failed_names_write_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            alias_path = tmp_path / "source_aliases.json"
            registry_path = tmp_path / "source_link_registry.json"
            pending_path = tmp_path / "pending_team_aliases.json"
            canonical_path = tmp_path / "team_alias_canonical.jsonl"
            alias_path.write_text(
                json.dumps({"aliases": {}}, ensure_ascii=False), encoding="utf-8"
            )
            registry_path.write_text(
                json.dumps({"fotmob_teams": {}}, ensure_ascii=False), encoding="utf-8"
            )

            identity = {"status": "unresolved", "reason": "wikidata_exact_name_not_found"}
            with mock.patch.object(sync, "ALIAS_PATH", alias_path), mock.patch.object(
                sync, "REGISTRY_PATH", registry_path
            ), mock.patch.object(sync, "PENDING_PATH", pending_path), mock.patch.object(
                sync, "CANONICAL_PATH", canonical_path
            ), mock.patch.object(
                sync, "collect_schedule_names", return_value=(0, {"伍尔弗": "伍尔弗"})
            ), mock.patch.object(
                sync, "_read_pending_names", return_value={}
            ), mock.patch.object(
                sync.wikidata, "resolve_team_identity", return_value=identity
            ), mock.patch.object(
                sync, "_translate_batch", return_value={}
            ):
                code = sync.main([])

            self.assertEqual(code, 0)
            self.assertFalse(canonical_path.exists())
            if canonical_path.exists():
                self.assertEqual(canonical_path.read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main()
