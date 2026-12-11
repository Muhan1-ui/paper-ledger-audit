"""只读回测：五玩法里哪个玩法的"价差信号"最强。

用法（在 D:/TaiCaiTracker 下）:
    python scripts/market_edge_audit.py

只读 paper_ledger.jsonl，输出 Markdown 到 work/eval-reports/market-edge-audit.md。
不改台账、不改注单、不改任何策略/门槛/下注逻辑，不写 paper_bets。

为什么必须先剔除"奖金反推概率"
--------------------------------
体彩官方奖金本身隐含一套概率：q_i = (1/奖金_i) / Σ(1/奖金)。若某场某玩法的
模型概率 p_i 与 q_i 在每个选项上都几乎相同（容差 < 0.005），说明这份"概率"
不是独立模型输出，而是直接从奖金反推出来的。用它对同一套奖金算
    EV_i = p_i × 奖金_i − 1
必然恒为负（因为 Σ 1/奖金 = overround > 1，反推概率再乘回奖金等于 1/overround），
回测出来只会是"稳亏"，既测不出任何真实价差，又会把噪声伪装成信号。因此这类
(场次, 玩法) 必须从 EV 回测中整段剔除，只记为"无独立概率场次"，以免污染
哪个玩法有独立价差信号的判断。

结算关联（实测）
----------------
任务描述写的是 all_market_settlement.snapshot_hash -> all_market_snapshot.prediction_hash，
但台账实际是用 snapshot_hash 指向 snapshot 的 content_hash（139/139 全部命中）。
本脚本两种键都建索引，以兼容真实数据与描述。
"""

import json
import os
import random
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

LEDGER_PATH = os.path.join(
    REPO_ROOT, "outputs", "tai_cai_tracker", "data", "paper_ledger.jsonl"
)
OUT_PATH = os.path.join(REPO_ROOT, "work", "eval-reports", "market-edge-audit.md")

MARKETS = ("spf", "hhad", "crs", "ttg", "hafu")
LABELS = {
    "spf": "胜平负",
    "hhad": "让球胜平负",
    "crs": "比分",
    "ttg": "总进球",
    "hafu": "半全场",
}

TOL = 0.005          # 反推概率容差
STAKE = 10.0         # 固定注额（元）
RESAMPLES = 20000    # 自助重抽样次数
SEED = 20261211
MIN_INDEP_MATCHES = 30
MIN_BETS = 20

DISCLAIMER = "纸面回测，非实盘；仅为历史数据统计，不构成任何下注建议。"


def _read_jsonl(path):
    records = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def _devig(prizes):
    """奖金 -> 去水隐含概率 q_i。prizes: {选项: 奖金float}。"""
    inv = {k: 1.0 / v for k, v in prizes.items() if v > 0}
    total = sum(inv.values())
    if total <= 0:
        return {}
    return {k: v / total for k, v in inv.items()}


def is_independent(prizes, probs, tol=TOL):
    """概率是否含独立信息。全部 |p_i - q_i| < tol 视为从奖金反推 → False。"""
    q = _devig(prizes)
    if not q:
        return False
    for k, qk in q.items():
        pk = probs.get(k)
        if pk is None or abs(pk - qk) >= tol:
            return True
    return False


def payoff(prize, hit, stake=STAKE):
    """命中 +stake×(奖金−1)，未中 −stake。"""
    return stake * (prize - 1.0) if hit else -stake


def _pct(sorted_vals, p):
    if not sorted_vals:
        return None
    idx = p / 100.0 * (len(sorted_vals) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = idx - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


def bootstrap_roi(placed_payoffs, resamples=RESAMPLES, seed=SEED, stake=STAKE):
    """按场（注）有放回重抽样，返回 ROI 的 95% 区间 (low, high)。"""
    n = len(placed_payoffs)
    if n == 0:
        return (None, None)
    rng = random.Random(seed)
    rois = []
    for _ in range(resamples):
        s = 0.0
        for _ in range(n):
            s += placed_payoffs[rng.randrange(n)]
        rois.append(s / (stake * n))
    rois.sort()
    return _pct(rois, 2.5), _pct(rois, 97.5)


def _observe(prizes_raw, probs_raw, actual_option):
    """把单个 (场次, 玩法) 的观测压成一条 dict；无法评估则返回 None。"""
    prizes = {}
    for k, v in (prizes_raw or {}).items():
        try:
            pv = float(v)
        except (TypeError, ValueError):
            continue
        if pv > 0:
            prizes[k] = pv
    probs = {}
    for k, v in (probs_raw or {}).items():
        try:
            probs[k] = float(v)
        except (TypeError, ValueError):
            continue

    common = [k for k in prizes if k in probs]
    if not common:
        return None

    prizes = {k: prizes[k] for k in common}
    probs = {k: probs[k] for k in common}

    independent = is_independent(prizes, probs)
    n_options = len(common)
    overround = sum(1.0 / v for v in prizes.values())

    obs = {
        "independent": independent,
        "n_options": n_options,
        "overround": overround,
        "placed": False,
        "hit": False,
        "payoff": 0.0,
        "stake": 0.0,
    }

    if independent:
        evs = {k: probs[k] * prizes[k] - 1.0 for k in common}
        best = max(evs, key=evs.get)
        if evs[best] > 0:
            hit = str(actual_option) == best
            obs.update(
                placed=True,
                hit=hit,
                payoff=payoff(prizes[best], hit),
                stake=STAKE,
            )
    return obs


def collect(records):
    """台账 -> {玩法: [观测, ...]}。"""
    snap_by = {}
    for r in records:
        if r.get("record_type") == "all_market_snapshot":
            if r.get("content_hash"):
                snap_by[r["content_hash"]] = r
            if r.get("prediction_hash"):
                snap_by.setdefault(r["prediction_hash"], r)

    per_market = {mk: [] for mk in MARKETS}
    for r in records:
        if r.get("record_type") != "all_market_settlement":
            continue
        snap = snap_by.get(r.get("snapshot_hash"))
        if not snap:
            continue
        for mk in MARKETS:
            sm = (snap.get("markets") or {}).get(mk)
            st = (r.get("markets") or {}).get(mk)
            if not sm or not st or "actual_option" not in st:
                continue
            obs = _observe(
                sm.get("official_fixed_prizes"),
                sm.get("probabilities"),
                st.get("actual_option"),
            )
            if obs is not None:
                per_market[mk].append(obs)
    return per_market


def summarize(observations):
    """单个玩法的汇总指标。"""
    n = len(observations)
    independent = [o for o in observations if o["independent"]]
    placed = [o for o in observations if o["placed"]]
    n_indep = len(independent)
    n_bets = len(placed)
    hits = sum(1 for o in placed if o["hit"])
    total_payoff = sum(o["payoff"] for o in placed)
    total_stake = sum(o["stake"] for o in placed)

    hit_rate = hits / n_bets if n_bets else None
    roi = total_payoff / total_stake if total_stake else None
    low, high = bootstrap_roi([o["payoff"] for o in placed])
    random_baseline = (
        sum(1.0 / o["n_options"] for o in placed) / n_bets if n_bets else None
    )
    ratio = hit_rate / random_baseline if (hit_rate and random_baseline) else None

    return {
        "n": n,
        "n_indep": n_indep,
        "n_nonindep": n - n_indep,
        "avg_options": (sum(o["n_options"] for o in observations) / n) if n else 0.0,
        "avg_overround": (sum(o["overround"] for o in observations) / n) if n else 0.0,
        "n_bets": n_bets,
        "hits": hits,
        "hit_rate": hit_rate,
        "roi": roi,
        "roi_low": low,
        "roi_high": high,
        "random_baseline": random_baseline,
        "ratio": ratio,
        "sufficient": n_indep >= MIN_INDEP_MATCHES and n_bets >= MIN_BETS,
    }


def _pct_text(value):
    return "—" if value is None else f"{value * 100:.1f}%"


def _ratio_text(value):
    return "—" if value is None else f"{value:.2f}×"


def _summary_line(mk, stats):
    flag = "" if stats["sufficient"] else "  ← 样本不足，不下结论"
    return (
        f"| {LABELS[mk]} ({mk}) | {stats['n']} | {stats['n_indep']} | "
        f"{stats['n_nonindep']} | {stats['avg_options']:.1f} | "
        f"{stats['avg_overround']:.3f} | {stats['n_bets']} | "
        f"{_pct_text(stats['hit_rate'])} | {_pct_text(stats['roi'])} | "
        f"[{_pct_text(stats['roi_low'])}, {_pct_text(stats['roi_high'])}] | "
        f"{_pct_text(stats['random_baseline'])} | {_ratio_text(stats['ratio'])}{flag} |"
    )


def build_conclusion(results):
    sufficient = [(mk, s) for mk, s in results.items() if s["sufficient"]]
    insufficient = [(mk, s) for mk, s in results.items() if not s["sufficient"]]

    lines = [DISCLAIMER, ""]

    if not sufficient:
        lines.append(
            f"所有玩法均未达到样本门槛（independent 场次 < {MIN_INDEP_MATCHES} 或注数 < {MIN_BETS}），"
            "本批数据无法对任何玩法的价差信号下结论。"
        )
    else:
        ranked = sorted(sufficient, key=lambda kv: (kv[1]["roi"] or 0.0), reverse=True)
        pos = [mk for mk, s in sufficient if s["roi"] is not None and s["roi"] > 0 and s["roi_low"] is not None and s["roi_low"] > 0]
        straddle = [mk for mk, s in sufficient if s["roi_low"] is not None and s["roi_low"] <= 0 <= (s["roi_high"] or 0.0)]
        neg = [mk for mk, s in sufficient if s["roi"] is not None and s["roi"] < 0 and s["roi_high"] is not None and s["roi_high"] < 0]

        lines.append("样本充足（independent 场次 ≥ 30 且注数 ≥ 20）的玩法按 ROI 点估计排序：")
        lines.append("")
        for mk, s in ranked:
            lines.append(
                f"- {LABELS[mk]}: ROI {_pct_text(s['roi'])}，"
                f"95% 区间 [{_pct_text(s['roi_low'])}, {_pct_text(s['roi_high'])}]，"
                f"命中率 {_pct_text(s['hit_rate'])}（随机基线 {_pct_text(s['random_baseline'])}，"
                f"{_ratio_text(s['ratio'])}），注数 {s['n_bets']}。"
            )
        lines.append("")
        if pos:
            lines.append(
                "ROI 为正且 95% 区间整体在 0 以上的玩法："
                + "、".join(LABELS[mk] for mk in pos)
                + "。"
            )
        else:
            lines.append("没有玩法在 95% 区间整体为正，即没有统计上站得住的价差信号。")
        if neg:
            lines.append(
                "ROI 为负且 95% 区间整体在 0 以下的玩法："
                + "、".join(LABELS[mk] for mk in neg)
                + "。"
            )
        if straddle:
            lines.append(
                "95% 区间跨 0（方向不明确）的玩法："
                + "、".join(LABELS[mk] for mk in straddle)
                + "。"
            )

    if insufficient:
        lines.append("")
        lines.append(
            "样本不足、不下结论的玩法："
            + "、".join(
                f"{LABELS[mk]}（independent {s['n_indep']} 场 / 注数 {s['n_bets']}）"
                for mk, s in insufficient
            )
            + "。"
        )

    nonindep = [(mk, s) for mk, s in results.items() if s["n_nonindep"] > 0]
    if nonindep:
        lines.append("")
        lines.append(
            "被判定为'奖金反推、无独立概率'并从 EV 回测剔除的场次："
            + "、".join(f"{LABELS[mk]} {s['n_nonindep']} 场" for mk, s in nonindep)
            + "。这些场次不计入注数与 ROI。"
        )
    return "\n".join(lines)


def build_markdown(results):
    lines = [
        "# 五玩法价差信号回测（只读）",
        "",
        f"> {DISCLAIMER}",
        "",
        "- 数据源: `outputs/tai_cai_tracker/data/paper_ledger.jsonl`（all_market_snapshot × all_market_settlement）",
        f"- 自助区间: 按场有放回重抽样 {RESAMPLES} 次，seed={SEED}",
        f"- 下注门槛: 每（场次, 玩法）最多 1 注，选 EV = p×奖金−1 最大的选项，EV>0 才下，stake {int(STAKE)} 元",
        f"- 独立概率判定: 全部选项 |p_i − q_i| < {TOL}（q 为奖金去水隐含概率）→ 视为奖金反推、剔除",
        f"- 样本门槛: independent 场次 ≥ {MIN_INDEP_MATCHES} 且注数 ≥ {MIN_BETS}，否则不下结论",
        "",
        "## 汇总（一行一个玩法）",
        "",
        "| 玩法 | 总场次 | 有独立概率 | 无独立概率 | 平均选项数 | 平均overround | 注数 | 命中率 | ROI | ROI 95%区间 | 随机基线 | 命中÷随机 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for mk in MARKETS:
        lines.append(_summary_line(mk, results[mk]))
    lines.extend(["", "## 结论", "", build_conclusion(results), ""])
    return "\n".join(lines)


def main():
    records = _read_jsonl(LEDGER_PATH)
    per_market = collect(records)
    results = {mk: summarize(per_market[mk]) for mk in MARKETS}

    header = (
        f"{'玩法':<16}{'总场次':>6}{'独立':>6}{'无独立':>7}{'注数':>6}"
        f"{'命中率':>9}{'ROI':>9}{'95%区间':>20}{'随机':>8}{'命中/随机':>10}"
    )
    print(header)
    print("-" * len(header))
    for mk in MARKETS:
        s = results[mk]
        flag = "" if s["sufficient"] else "  !样本不足"
        print(
            f"{LABELS[mk] + '(' + mk + ')':<16}{s['n']:>6}{s['n_indep']:>6}{s['n_nonindep']:>7}"
            f"{s['n_bets']:>6}{_pct_text(s['hit_rate']):>9}{_pct_text(s['roi']):>9}"
            f"{'[' + _pct_text(s['roi_low']) + ',' + _pct_text(s['roi_high']) + ']':>20}"
            f"{_pct_text(s['random_baseline']):>8}{_ratio_text(s['ratio']):>10}{flag}"
        )

    markdown = build_markdown(results)
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(markdown)
    print(f"\n已写入: {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
