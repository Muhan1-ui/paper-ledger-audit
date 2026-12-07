import json
import os
import tempfile
import unittest
from unittest.mock import patch

from outputs.tai_cai_tracker.fotmob import _registry_team_entry


class FotMobRegistryProviderTest(unittest.TestCase):
    def _lookup(self, entry):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "source_aliases.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"aliases": {"罗马": entry}}, handle, ensure_ascii=False)
            with patch("outputs.tai_cai_tracker.fotmob.FOTMOB_TEAM_REGISTRY_PATHS", (path,)):
                return _registry_team_entry("罗马")

    def test_understat_entry_is_skipped(self):
        entry = {
            "source_provider": "Understat",
            "source_url": "https://understat.com/getLeagueData/Serie%20A/2026",
        }
        self.assertIsNone(self._lookup(entry))

    def test_fotmob_entry_is_returned(self):
        entry = {
            "source_provider": "FotMob",
            "source_url": "https://www.fotmob.com/teams/8456/overview/manchester-city",
        }
        self.assertEqual(self._lookup(entry), entry)

    def test_legacy_entry_without_provider_is_returned(self):
        entry = {"source_url": "https://www.fotmob.com/teams/8456/overview/manchester-city"}
        self.assertEqual(self._lookup(entry), entry)

    def test_fotmob_provider_with_foreign_url_is_skipped(self):
        entry = {
            "source_provider": "FotMob",
            "source_url": "https://understat.com/team/Roma/2026",
        }
        self.assertIsNone(self._lookup(entry))


if __name__ == "__main__":
    unittest.main()
