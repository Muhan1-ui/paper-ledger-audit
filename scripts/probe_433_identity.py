"""只读诊断：列出一场在 433 列表里开赛前后 ±窗口分钟内的每一行。

用法: probe_433_identity.py <主队> <客队> <kickoff ISO> [窗口分钟=20]
只读，不改 data/，不改别名。用来区分「433 叫法不同」还是「433 未发布该场」。
"""
import sys
from datetime import datetime, timezone

sys.path.insert(0, r"D:/TaiCaiTracker")

from outputs.tai_cai_tracker.football433 import (
    _433_event_days,
    _collect_match_list_pages,
    _team_score,
)


def main(argv):
    if len(argv) < 4:
        print("用法: probe_433_identity.py <主队> <客队> <kickoff ISO> [窗口分钟=20]")
        return 2
    home, away, kickoff_at = argv[1], argv[2], argv[3]
    window = float(argv[4]) if len(argv) > 4 else 20.0
    kickoff = datetime.fromisoformat(kickoff_at)

    rows = []
    for day in _433_event_days(kickoff_at):
        try:
            page = _collect_match_list_pages(day, 2)
        except Exception as error:  # noqa: BLE001
            print(f"  列表拉取失败 {day}: {type(error).__name__}: {str(error)[:120]}")
            continue
        rows.extend(page or [])

    print(f"# {home} vs {away}  kickoff={kickoff_at}  窗口=±{window:g}min  列表行数={len(rows)}")

    hits = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 23:
            continue
        try:
            source_time = datetime.fromtimestamp(int(row[1]) / 1000, timezone.utc).astimezone(kickoff.tzinfo)
        except (TypeError, ValueError, OSError, OverflowError):
            continue
        delta_min = (source_time - kickoff).total_seconds() / 60.0
        if abs(delta_min) > window:
            continue
        hs = _team_score(home, str(row[14]))
        as_ = _team_score(away, str(row[21]))
        hits.append((abs(delta_min), delta_min, source_time, row[0], str(row[14]), str(row[21]), hs, as_))

    hits.sort()
    if not hits:
        print("窗口内无行（433 未发布该场或在别的时刻）")
        return 0
    for _, delta_min, source_time, eid, h, a, hs, as_ in hits:
        print(
            f"  {delta_min:+6.1f}min  {source_time:%Y-%m-%d %H:%M}  id={eid}  "
            f"{h} vs {a}  主分{hs:.2f}/客分{as_:.2f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
