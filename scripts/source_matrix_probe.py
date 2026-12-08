"""逐源单独实测：把 xG 链路拆开，每场每源各测一次，回答「到底哪个源在失败、为什么」。

用法（在 D:/TaiCaiTracker 下，用项目 venv）：
    .venv/Scripts/python.exe <此脚本> probe 18 out.jsonl
    .venv/Scripts/python.exe <此脚本> summary out.jsonl

为什么需要它：scheduler.jsonl 只在「全源失败」时写 xg_source_cascade，成功那次不留痕，
所以各源成功率长期只能估。只有拆开单测才能得到分母。

只读：不写台账、不冻结、不改任何状态。
"""
import collections
import json
import sys

sys.path.insert(0, r"D:/TaiCaiTracker")

from outputs.tai_cai_tracker.football433 import discover_433_detail_url
from outputs.tai_cai_tracker.fotmob import (
    collect_match_xg_evidence,
    discover_match_team_stats_urls,
)
from outputs.tai_cai_tracker.pregame import collect_understat_xg  # 在 pregame，不在 understat
from outputs.tai_cai_tracker.sporttery import collect_schedule
from outputs.tai_cai_tracker.xgscore import collect_xgscore, discover_xgscore_event_url

SOURCES = ("433", "FotMob", "Understat", "xGscore")


def _attempt(source, fn):
    try:
        value = fn()
        if value is None or value is False:
            return {"source": source, "ok": False, "error": "返回空值"}
        return {"source": source, "ok": True, "error": None}
    except Exception as error:  # noqa: BLE001 - 探针要吞掉所有异常继续跑
        return {
            "source": source,
            "ok": False,
            "error": f"{type(error).__name__}: {error}"[:120],
        }


def _probe_one(match):
    def s433():
        discover_433_detail_url(match["home_team"], match["away_team"], match["kickoff_at"])
        return True

    def fotmob():
        urls = discover_match_team_stats_urls(match["home_team"], match["away_team"])
        return collect_match_xg_evidence(urls["home"]["source_url"], urls["away"]["source_url"])

    def understat():
        return collect_understat_xg(match)

    def xgscore():
        url = discover_xgscore_event_url(match["home_team"], match["away_team"])
        return collect_xgscore(
            url, match["home_team"], match["away_team"], match["kickoff_at"],
            match.get("competition", ""),
        )

    handlers = {"433": s433, "FotMob": fotmob, "Understat": understat, "xGscore": xgscore}
    return [_attempt(name, handlers[name]) for name in SOURCES]


def probe(limit, out_path):
    schedule = collect_schedule()
    matches = schedule["matches"] if isinstance(schedule, dict) else schedule
    limit = min(limit, len(matches))
    with open(out_path, "a", encoding="utf-8") as sink:
        for index, match in enumerate(matches[:limit], 1):
            row = {
                "match_id": match["match_id"],
                "competition": match.get("competition"),
                "home": match.get("home_team"),
                "away": match.get("away_team"),
                "kickoff_at": match.get("kickoff_at"),
                "results": _probe_one(match),
            }
            sink.write(json.dumps(row, ensure_ascii=False) + "\n")
            sink.flush()
            ok = [r["source"] for r in row["results"] if r["ok"]]
            print(f"[{index}/{limit}] {match['match_id']} {match.get('competition')} 成功源={ok}")


def _bucket(source, text):
    if "same competition" in text:
        return f"{source}：两队不在同一赛事（物理限制）"
    if "does not cover competition" in text:
        return f"{source}：不覆盖该赛事"
    if "identity mismatch" in text or "no uniquely verified" in text:
        return f"{source}：身份不匹配"
    if "url_unavailable" in text or "URL" in text:
        return f"{source}：拿不到源链接"
    if "__NEXT_DATA__" in text:
        return f"{source}：页面结构/被拦"
    if "JSONDecode" in text:
        return f"{source}：拿到非 JSON（接口已改渲染或封禁）"
    return f"{source}：{text[:40]}"


def summary(path):
    rows = [json.loads(line) for line in open(path, encoding="utf-8") if line.strip()]
    print(f"样本场次 {len(rows)}")
    print("按源：")
    for source in SOURCES:
        ok = sum(1 for row in rows for item in row["results"] if item["source"] == source and item["ok"])
        print(f"  {source:10s} {ok:2d}/{len(rows)}  {ok / len(rows):5.0%}")
    print("按赛事 × 源（成功/场次）：")
    by_competition = collections.defaultdict(list)
    for row in rows:
        by_competition[row["competition"]].append(row)
    print("赛事".ljust(10) + "".join(s.ljust(10) for s in SOURCES) + "场次")
    for competition, group in sorted(by_competition.items(), key=lambda kv: -len(kv[1])):
        line = str(competition).ljust(10)
        for source in SOURCES:
            ok = sum(1 for row in group for item in row["results"] if item["source"] == source and item["ok"])
            line += f"{ok}/{len(group)}".ljust(10)
        print(line + str(len(group)))
    reasons = collections.Counter(
        _bucket(item["source"], item["error"] or "")
        for row in rows for item in row["results"] if not item["ok"]
    )
    print("失败原因：")
    for reason, count in reasons.most_common():
        print(f"  {count:2d}  {reason}")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "probe"
    if command == "summary":
        summary(sys.argv[2])
    else:
        probe(int(sys.argv[2]) if len(sys.argv) > 2 else 18,
              sys.argv[3] if len(sys.argv) > 3 else "source_matrix.jsonl")
