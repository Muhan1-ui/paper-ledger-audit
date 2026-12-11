"""只读收益口径审计：三个口径 + 按 probability_source 拆分 + 两组重叠场次。

用法（在 D:/TaiCaiTracker 下）:
    python scripts/paper_roi_audit.py

只读 paper_bets.jsonl，输出 Markdown 到 work/eval-reports/paper-roi-audit.md。
不改台账、不改注单、不改任何策略/门槛/注单生成逻辑。
"""

import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from outputs.tai_cai_tracker.paper_bet import (  # noqa: E402
    CALIBER_WARNING,
    DEFAULT_OUT,
    ROI_BOOTSTRAP_RESAMPLES,
    ROI_BOOTSTRAP_SEED,
    _caliber_metrics,
    _is_settled,
    _rate_text,
    _read_jsonl,
    _roi_text,
)

OUT_PATH = os.path.join(REPO_ROOT, "work", "eval-reports", "paper-roi-audit.md")

CALIBER_ROWS = (
    ("record", "按记录（含重复策略记录，仅供对比）"),
    ("bet", "按注单（bet_id 去重，默认主口径）"),
    ("match", "按场（一场一观测）"),
)


def _table(metrics):
    n_bet_id = metrics["n_bet_id"]
    n_matches = metrics["n_matches"]
    lines = [
        "| 口径 | ROI 点估计 | 95% 区间下限 | 区间上限 | n | 注单数 | 场数 | 命中率 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for key, label in CALIBER_ROWS:
        view = metrics[key]
        lines.append(
            f"| {label} | {_roi_text(view['roi'])} | {_roi_text(view['roi_low'])} "
            f"| {_roi_text(view['roi_high'])} | {view['n']} | {n_bet_id} "
            f"| {n_matches} | {_rate_text(view['hit_rate'])} |"
        )
    return lines


def _match_keys(bets):
    return {
        (str(bet.get("match_id")), str(bet.get("kickoff_at")))
        for bet in bets
        if _is_settled(bet)
    }


def build_markdown(bets):
    settled = [bet for bet in bets if _is_settled(bet)]
    overall = _caliber_metrics(bets)

    lines = [
        "# 纸面收益口径审计（只读）",
        "",
        f"> {CALIBER_WARNING}",
        "",
        f"- 数据源: `outputs/tai_cai_tracker/data/paper_bets.jsonl`",
        f"- 自助区间: 按场有放回重抽样 {ROI_BOOTSTRAP_RESAMPLES} 次，seed={ROI_BOOTSTRAP_SEED}",
        f"- 已结算记录 {overall['n_record']} 条 / 唯一 bet_id {overall['n_bet_id']} 个 / 场数 {overall['n_matches']} 场",
        "",
        "## 三口径总览",
        "",
        *_table(overall),
        "",
        "## 按 probability_source 拆分",
        "",
    ]

    by_source = {}
    for bet in bets:
        by_source.setdefault(str(bet.get("probability_source") or "unknown"), []).append(bet)

    for source in sorted(by_source):
        subset = by_source[source]
        metrics = _caliber_metrics(subset)
        lines.append(f"### {source}（已结算 {metrics['n_record']} 条 / bet_id {metrics['n_bet_id']} 个）")
        lines.append("")
        lines.extend(_table(metrics))
        lines.append("")

    spread_matches = _match_keys(by_source.get("market_spread", []))
    blend_matches = _match_keys(by_source.get("xg_blend", []))
    overlap = spread_matches & blend_matches
    lines.extend(
        [
            "## 两组可比性",
            "",
            f"- market_spread 场次: {len(spread_matches)}",
            f"- xg_blend 场次: {len(blend_matches)}",
            f"- 两组场次重叠数: {len(overlap)}（market_spread ∩ xg_blend 的 match_id+kickoff_at 交集）",
            "",
        ]
    )
    if overlap:
        lines.append(
            "两组在同一批比赛上都下过注，样本并非独立；对比两源收益时需考虑重叠，不能当作两组独立实验。"
        )
    else:
        lines.append("两组没有重叠场次，可视为较独立的样本。")
    lines.append("")
    return "\n".join(lines)


def main():
    bets = _read_jsonl(DEFAULT_OUT)
    markdown = build_markdown(bets)
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(markdown)
    print(markdown)
    print(f"已写入: {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
