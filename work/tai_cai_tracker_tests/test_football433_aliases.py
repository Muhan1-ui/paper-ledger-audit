import unittest
from datetime import datetime, timezone

from outputs.tai_cai_tracker.football433 import _team_score, find_match_detail_url


class Football433AliasTests(unittest.TestCase):
    # 依据：同一开赛时刻唯一行，体彩官名对 433 粤语式译名
    def test_queens_park_rangers_alias(self):
        self.assertEqual(_team_score("女王巡游", "昆士柏流浪"), 1.0)

    def test_wolverhampton_alias(self):
        self.assertEqual(_team_score("伍尔弗汉普顿", "狼队"), 1.0)

    def test_sabah_alias(self):
        self.assertEqual(_team_score("萨巴赫", "沙巴巴库"), 1.0)

    def test_reims_alias(self):
        self.assertEqual(_team_score("兰斯", "威姆斯"), 1.0)

    def test_two_equal_scoring_rows_still_raise_for_uniqueness(self):
        kickoff_at = "2026-12-09T03:45:00+08:00"
        timestamp_ms = int(datetime.fromisoformat(kickoff_at).astimezone(timezone.utc).timestamp() * 1000)
        row_a = [2000001, timestamp_ms, 0, 0, False, False, False, False, "", 33, 636, 0, 0,
                 200, "昆士柏流浪", "昆士柏流浪", 0, 0, 0, 11,
                 1091, "狼队", "狼队", 0, 0, 0, 2, False, False, False, False]
        row_b = [2000002, timestamp_ms, 0, 0, False, False, False, False, "", 33, 636, 0, 0,
                 200, "昆士柏流浪", "昆士柏流浪", 0, 0, 0, 11,
                 1091, "狼队", "狼队", 0, 0, 0, 2, False, False, False, False]

        with self.assertRaises(ValueError):
            find_match_detail_url(
                [row_a, row_b],
                "女王巡游",
                "伍尔弗汉普顿",
                kickoff_at,
            )


if __name__ == "__main__":
    unittest.main()
