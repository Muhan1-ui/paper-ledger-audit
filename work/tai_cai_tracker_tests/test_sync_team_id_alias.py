"""_try_candidate accepts FotMob's source_team_id, not just team_id. Mocked."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from outputs.tai_cai_tracker import sync_team_aliases as sync


def _result(**overrides):
    base = {
        "score": 0.99,
        "team_name": "Hammarby",
        "search_url": "https://www.fotmob.com/search?q=Hammarby",
        "source_url": "https://www.fotmob.com/teams/8248",
    }
    base.update(overrides)
    return base


class TryCandidateTeamIdTests(unittest.TestCase):
    def test_source_team_id_only_is_accepted(self):
        result = _result(source_team_id="8248")  # no team_id key
        with mock.patch.object(
            sync, "discover_team_stats_url", return_value=result
        ):
            adopted, reason = sync._try_candidate("Hammarby")
        self.assertIs(adopted, result)
        self.assertIsNone(reason)

    def test_team_id_key_is_still_accepted(self):
        result = _result(team_id=8248)
        with mock.patch.object(
            sync, "discover_team_stats_url", return_value=result
        ):
            adopted, reason = sync._try_candidate("Hammarby")
        self.assertIs(adopted, result)
        self.assertIsNone(reason)

    def test_missing_both_returns_missing_team_id(self):
        result = _result()  # neither team_id nor source_team_id
        with mock.patch.object(
            sync, "discover_team_stats_url", return_value=result
        ):
            adopted, reason = sync._try_candidate("Hammarby")
        self.assertIsNone(adopted)
        self.assertEqual(reason, "missing_team_id")


class SourceTeamIdWriteTests(unittest.TestCase):
    def test_written_source_team_id_uses_compat_value(self):
        result = _result(source_team_id="8248")  # no team_id key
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
            with mock.patch.object(sync, "ALIAS_PATH", alias_path), mock.patch.object(
                sync, "REGISTRY_PATH", registry_path
            ), mock.patch.object(sync, "PENDING_PATH", pending_path), mock.patch.object(
                sync, "CANONICAL_PATH", canonical_path
            ), mock.patch.object(
                sync, "collect_schedule_names", return_value=(0, {"Hammarby": "Hammarby"})
            ), mock.patch.object(
                sync, "_read_pending_names", return_value={}
            ), mock.patch.object(
                sync, "discover_team_stats_url", return_value=result
            ):
                code = sync.main([])

            self.assertEqual(code, 0)
            written = json.loads(alias_path.read_text(encoding="utf-8"))
            entry = written["aliases"]["hammarby"]
            self.assertEqual(entry["source_team_id"], "8248")


if __name__ == "__main__":
    unittest.main()
