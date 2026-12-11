"""Paper-only betting ledger and verifiable P&L report.

This module reads the immutable paper ledger (``paper_ledger.jsonl``) and never
writes it. Paper bets are stored in a separate mutable file
(``data/paper_bets.jsonl``), so the audit trail of frozen predictions and
settlements stays untouched.

INFORMATION BOUNDARY (must be preserved by any future change):

1. Bet selection (``generate_bets``) may read only frozen ``prediction``
   records and only the fields ``match_id``, ``content_hash``, ``kickoff_at``,
   ``match_context``, ``outcomes``, ``fixed_prizes`` and ``model``. ``model`` is
   read solely to tag a bet's ``probability_source`` provenance; it never
   affects which outcome is selected. It may also read the frozen
   ``all_market_snapshot`` ``markets`` tables (pre-kickoff price/probability
   data, which carry no result) to build the parallel HHAD bet. It must never
   look at ``settlement`` / ``settlement_invalidation`` / ``all_market_settlement``
   records, otherwise the choice of bet would be contaminated by the known
   result.
2. Settlement records (``settlement`` and ``all_market_settlement``) are read
   only in the P&L stage (``settle_bets`` / ``report``) to decide whether an
   already frozen paper bet won or lost. They never influence which bet was
   generated.
3. ``odds_capture`` records are read only by ``_attach_clv`` to measure how the
   market moved after a bet was frozen. They never influence selection, stake,
   threshold, or settlement.

Everything here is paper accounting. It is not a purchase instruction, a
funding recommendation, or a claim that any outcome is guaranteed.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import tempfile
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

DEFAULT_LEDGER = Path("outputs/tai_cai_tracker/data/paper_ledger.jsonl")
DEFAULT_OUT = Path("outputs/tai_cai_tracker/data/paper_bets.jsonl")
# The selection criterion is expected value (EV) at the official fixed prize,
# not the de-vigged probability gap: settlement pays stake * (odds - 1) at the
# raw price, while the de-vig removes the bookmaker margin. With a measured mean
# three-way overround of 1.1305 across 231 fixtures, a positive EV needs an edge
# above p_i*0.1305, so a uniform edge threshold is too loose on favourites and
# too strict on longshots. DEFAULT_THRESHOLD is therefore the minimum expected
# return per unit staked; 0.0 means only bets with positive EV are taken.
DEFAULT_THRESHOLD = 0.0
DEFAULT_OUTCOMES = ("home_win", "draw", "away_win")
PROBABILITY_PLACES = Decimal("0.0000000001")  # 10 decimal places
MONEY_PLACES = Decimal("0.01")

# Markets proven negative by the 139-fixture backtest are banned outright: no
# paper bet is ever generated for them, even on a fixture that happens to show a
# positive EV by chance. Keyed by the snapshot market code; the value is the
# reason printed on every skip so the ban stays visible in the run log.
BANNED_MARKETS = {
    "ttg": "回测 ROI −59.1%，95%区间 [−91.3%,−19.9%] 全负（2026-12-11 market_edge_audit）"
}

# The extra market run in parallel with SPF. A fixture may hold at most one SPF
# bet and one HHAD bet; the report aggregates them back to one observation per
# match so they are never counted as independent samples.
PARALLEL_MARKET = "hhad"

# Master switch for the parallel HHAD market. Off by default: the Codex review
# found that backfilling HHAD onto already-played fixtures pollutes the
# historical sample, and the snapshot→prediction hash chain still needs fixing.
# Re-enable only after both are fixed.
ENABLE_PARALLEL_MARKET = False

# The same paper bet is re-recorded once per threshold strategy, so the raw
# bet file lists many bet_id values 2-3 times. ROI computed on raw records
# therefore overstates the edge; the by-bet and by-match views are the honest
# ones. This line is printed first in every report.
CALIBER_WARNING = (
    "口径提示：同一注单可能被多策略重复计入；"
    "按记录口径会高估 ROI，请以「按注单」与「按场」为准。"
)
ROI_BOOTSTRAP_RESAMPLES = 20000
ROI_BOOTSTRAP_SEED = 20261211

# Prediction fields read during bet generation. ``model`` is provenance only:
# it is used to label ``probability_source`` and never enters bet selection.
SELECTION_FIELDS = (
    "match_id",
    "content_hash",
    "kickoff_at",
    "match_context",
    "outcomes",
    "fixed_prizes",
    "model",
)

# A bet's probability is either a 0.7*European + 0.3*xG-Poisson blend or the
# de-vigged European price itself (cross-book spread, no model involved).
PROBABILITY_SOURCES = ("xg_blend", "market_spread")
UNKNOWN_SOURCE = "unknown"

# Closing-line value prefers the sharpest book in the capture set. The Chinese
# label is the bookmaker string as recorded in ``odds_capture``; other labels
# are compared verbatim.
CROWN_BOOKMAKER = "皇冠"

# Fields backfilled by ``_attach_clv``. Every field is written for every bet so
# "no usable closing capture" stays an explicit null in the audit trail.
CLV_FIELDS = (
    "closing_odds",
    "closing_captured_at",
    "closing_bookmaker",
    "closing_implied_prob",
    "edge_at_close",
    "clv_raw_pct",
)

# Bump when the CLV definition changes so previously written values are redone.
# 1 = keyed on match_id alone, which mixed fixtures because sporttery reuses ids
# weekly; 2 = keyed on (match_id, kickoff_at).
CLV_VERSION = 2


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _read_jsonl(path: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """Read a JSONL file into a list of mappings; missing file means empty."""
    records: list[dict[str, Any]] = []
    if not Path(path).exists():
        return records
    with open(path, "r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            value = json.loads(line)
            if not isinstance(value, Mapping):
                raise ValueError(f"{path}:{line_no}: record must be a JSON object")
            records.append(dict(value))
    return records


def _write_jsonl_atomic(path: str | os.PathLike[str], records: Iterable[Mapping[str, Any]]) -> None:
    """Replace ``path`` atomically with serialized records."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".paper_bets-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def _append_jsonl(path: str | os.PathLike[str], records: Sequence[Mapping[str, Any]]) -> None:
    if not records:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _prob_text(value: Decimal) -> str:
    """10-decimal fixed-point text, never scientific notation."""
    return format(_decimal(value).quantize(PROBABILITY_PLACES, rounding=ROUND_HALF_UP), "f")


def _money_text(value: Decimal) -> str:
    return format(_decimal(value).quantize(MONEY_PLACES, rounding=ROUND_HALF_UP), "f")


def _amount4_text(value: Decimal) -> str:
    """Four decimal places for sd/se, where cents would hide small values."""
    return format(_decimal(value).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), "f")


def _threshold_label(threshold: float | str | Decimal) -> str:
    value = _decimal(threshold).normalize()
    text = format(value, "f")
    return text if "." in text else text + ".0"


def _strategy_name(threshold: float | str | Decimal) -> str:
    return f"ev_gt_{_threshold_label(threshold)}"


def _account_key(bet: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """One accounting unit: a match's market/label may be booked only once.

    Keyed on ``(match_id, kickoff_at, market, label)`` so the same bet offered
    by two threshold strategies collapses to the earliest written record. Bets
    without a ``market`` field are SPF (historical records predate the field).
    """
    return (
        str(bet.get("match_id", "")),
        str(bet.get("kickoff_at", "")),
        str(bet.get("market") or "spf"),
        str(bet.get("label", "")),
    )


def _parse_kickoff(value: Any) -> tuple[int, str]:
    """Sort key for ISO timestamps; unparsable values sort last, then as text."""
    text = "" if value is None else str(value)
    try:
        return (0, datetime.fromisoformat(text).isoformat())
    except ValueError:
        return (1, text)


def _probability_source(record: Mapping[str, Any]) -> str:
    """``xg_blend`` when the prediction carries blended model outcomes.

    Otherwise the frozen probabilities came from the de-vigged European
    prices, i.e. a cross-book spread with no model input.
    """
    model = record.get("model")
    if isinstance(model, Mapping) and model.get("blended_outcomes"):
        return "xg_blend"
    return "market_spread"


def _prediction_sources(ledger_path: str | os.PathLike[str]) -> dict[str, str]:
    """Map prediction ``content_hash`` -> probability source.

    Used to backfill historical bets and as a fallback when a bet record
    predates the ``probability_source`` field.
    """
    sources: dict[str, str] = {}
    for record in _read_jsonl(ledger_path):
        if record.get("record_type") != "prediction":
            continue
        content_hash = record.get("content_hash")
        if not content_hash:
            continue
        source = _probability_source(record)
        # One hash backed by an xG blend must never be downgraded.
        if sources.get(str(content_hash)) != "xg_blend":
            sources[str(content_hash)] = source
    return sources


# ---------------------------------------------------------------------------
# 1. Bet selection -- prediction records only (information boundary)
# ---------------------------------------------------------------------------


def _selection_records(ledger_path: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """Return *only* frozen SPF predictions, projected onto SELECTION_FIELDS.

    Settlement records are deliberately filtered out here. Do not add any
    settlement-derived field to this projection.
    """
    selected: list[dict[str, Any]] = []
    for record in _read_jsonl(ledger_path):
        # Structural filters only; no settlement record is ever read below.
        if record.get("record_type") != "prediction":
            continue
        if record.get("status") != "frozen":
            continue
        if record.get("market") != "SPF":
            continue
        selected.append({field: record.get(field) for field in SELECTION_FIELDS})
    return selected


def _match_identity(record: Mapping[str, Any]) -> tuple[str, str] | None:
    """(match_id, kickoff_at) for one prediction, or ``None`` when unusable.

    The ledger legitimately contains two frozen ``primary`` rows for the same
    fixture (same ``match_id`` and ``kickoff_at``) whose ``content_hash``
    differs only because ``captured_at`` and the European odds capture were
    re-taken. A paper bet must not place the same match twice, so bet
    generation collapses them by this identity.
    """
    match_id = record.get("match_id")
    kickoff_at = record.get("kickoff_at")
    if not match_id or not kickoff_at:
        return None
    return (str(match_id), str(kickoff_at))


def _dedupe_by_match(
    records: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Keep one prediction per ``(match_id, kickoff_at)``, lowest hash first.

    Ordering by ``content_hash`` makes the survivor deterministic and
    reproducible. Records without a usable match identity are passed through
    unchanged rather than being collapsed together.
    """
    ordered = sorted(records, key=lambda record: str(record.get("content_hash") or ""))
    seen: set[tuple[str, str]] = set()
    kept: list[dict[str, Any]] = []
    for record in ordered:
        identity = _match_identity(record)
        if identity is None:
            kept.append(dict(record))
            continue
        if identity in seen:
            continue
        seen.add(identity)
        kept.append(dict(record))
    return kept


def _devig_probabilities(prices: Mapping[str, Any]) -> dict[str, Decimal] | None:
    """Remove the bookmaker margin from a complete three-way price set.

    Normalizes raw ``1/odds`` across the three outcomes. This is the same
    additive de-vig bet selection uses to compare the model against the market,
    so the closing-line figures share one implementation. Returns ``None``
    unless all three prices are present, parseable, and positive.
    """
    inverses: dict[str, Decimal] = {}
    for label in DEFAULT_OUTCOMES:
        try:
            price = _decimal(prices.get(label))
        except Exception:
            return None
        if price <= 0:
            return None
        inverses[label] = Decimal(1) / price
    total = sum(inverses.values(), Decimal(0))
    if total <= 0:
        return None
    return {label: inverses[label] / total for label in DEFAULT_OUTCOMES}


def _select_bet(
    record: Mapping[str, Any], threshold: Decimal, stake: float
) -> tuple[dict[str, Any] | None, str | None]:
    """Pick at most one outcome for one prediction; return (bet, skip_reason)."""
    content_hash = record.get("content_hash")
    if not content_hash:
        return None, "missing_content_hash"

    outcomes = record.get("outcomes")
    prizes = record.get("fixed_prizes")
    if not isinstance(outcomes, list) or not isinstance(prizes, Mapping):
        return None, "missing_fixed_prizes"

    probabilities: dict[str, Decimal] = {}
    for outcome in outcomes:
        if not isinstance(outcome, Mapping):
            return None, "malformed_outcomes"
        label = outcome.get("label")
        if label not in DEFAULT_OUTCOMES:
            continue
        try:
            probabilities[str(label)] = _decimal(outcome.get("probability"))
        except Exception:
            return None, "malformed_probability"
    if set(probabilities) != set(DEFAULT_OUTCOMES):
        return None, "incomplete_outcomes"

    odds: dict[str, str] = {}
    for label in DEFAULT_OUTCOMES:
        raw = prizes.get(label)
        try:
            price = _decimal(raw)
        except Exception:
            return None, "malformed_prize"
        if price <= 0:
            return None, "non_positive_prize"
        odds[label] = str(raw)

    implied_prob = _devig_probabilities(prizes)
    psum = sum(probabilities.values(), Decimal(0))
    if psum <= 0 or implied_prob is None:
        return None, "non_positive_probability_sum"

    model_prob = {label: probabilities[label] / psum for label in DEFAULT_OUTCOMES}
    edge = {label: model_prob[label] - implied_prob[label] for label in DEFAULT_OUTCOMES}

    # Expected value per unit staked at the official fixed prize:
    # p * odds - 1. ``odds`` holds the raw prize text, so parse before multiplying.
    ev = {
        label: model_prob[label] * _decimal(odds[label]) - Decimal(1)
        for label in DEFAULT_OUTCOMES
    }

    best_label = max(DEFAULT_OUTCOMES, key=lambda label: ev[label])
    if ev[best_label] <= threshold:
        return None, "ev_not_above_threshold"

    context = record.get("match_context") or {}
    if not isinstance(context, Mapping):
        context = {}
    strategy = _strategy_name(threshold)
    bet = {
        "bet_id": f"{str(content_hash)[:16]}_{best_label}",
        "content_hash": content_hash,
        "match_id": record.get("match_id"),
        "kickoff_at": record.get("kickoff_at"),
        "home_team": context.get("home_team"),
        "away_team": context.get("away_team"),
        "competition": context.get("competition"),
        "label": best_label,
        "odds": odds[best_label],
        "stake": stake,
        "model_probability": _prob_text(model_prob[best_label]),
        "implied_probability": _prob_text(implied_prob[best_label]),
        "edge": _prob_text(edge[best_label]),
        "ev": _amount4_text(ev[best_label]),
        "threshold": float(threshold),
        "strategy": strategy,
        "probability_source": _probability_source(record),
    }
    return bet, None


def _snapshot_index(ledger_path: str | os.PathLike[str]) -> dict[tuple[str, str], dict[str, Any]]:
    """Map ``(match_id, kickoff_at)`` -> one frozen ``all_market_snapshot``.

    Only frozen snapshots are used (pre-kickoff price/probability evidence, no
    result). Several snapshots can share a fixture, so the lowest ``content_hash``
    wins to keep generation deterministic and reproducible.
    """
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for record in _read_jsonl(ledger_path):
        if record.get("record_type") != "all_market_snapshot":
            continue
        if record.get("status") != "frozen":
            continue
        identity = _match_identity(record)
        if identity is None:
            continue
        current = index.get(identity)
        if current is None or str(record.get("content_hash") or "") < str(
            current.get("content_hash") or ""
        ):
            index[identity] = record
    return index


def _select_market_bet(
    market: str,
    snapshot: Mapping[str, Any],
    threshold: Decimal,
    stake: float,
    *,
    content_hash: str | None = None,
    context: Mapping[str, Any] | None = None,
    probability_source: str = UNKNOWN_SOURCE,
) -> tuple[dict[str, Any] | None, str | None]:
    """Pick at most one outcome for one snapshot market; return (bet, reason).

    EV = p * official_fixed_prize - 1 per option is maximised and taken only when
    it exceeds ``threshold``. A banned market (``BANNED_MARKETS``) is rejected
    before any EV work, so a negative-edge market can never place a paper bet
    even when a fixture shows a positive EV by chance.

    ``content_hash``/``context``/``probability_source`` describe the originating
    proposal and are supplied by the caller so the bet keeps the same provenance
    as the SPF bet of the same fixture.
    """
    if market in BANNED_MARKETS:
        print(f"跳过玩法 {market}: {BANNED_MARKETS[market]}")
        return None, "banned_market"

    markets = snapshot.get("markets")
    if not isinstance(markets, Mapping):
        return None, "missing_markets"
    market_data = markets.get(market)
    if not isinstance(market_data, Mapping):
        return None, "missing_market"
    probs_raw = market_data.get("probabilities")
    prizes_raw = market_data.get("official_fixed_prizes")
    if not isinstance(probs_raw, Mapping) or not isinstance(prizes_raw, Mapping):
        return None, "missing_probabilities_or_prizes"

    probabilities: dict[str, Decimal] = {}
    odds: dict[str, str] = {}
    for label in DEFAULT_OUTCOMES:
        try:
            probability = _decimal(probs_raw.get(label))
            price = _decimal(prizes_raw.get(label))
        except Exception:
            return None, "malformed_probability_or_prize"
        if probability < 0:
            return None, "negative_probability"
        if price <= 0:
            return None, "non_positive_prize"
        probabilities[label] = probability
        odds[label] = str(prizes_raw.get(label))

    ev = {
        label: probabilities[label] * _decimal(odds[label]) - Decimal(1)
        for label in DEFAULT_OUTCOMES
    }
    best_label = max(DEFAULT_OUTCOMES, key=lambda label: ev[label])
    if ev[best_label] <= threshold:
        return None, "ev_not_above_threshold"

    prediction_hash = content_hash or snapshot.get("prediction_hash")
    if not prediction_hash:
        return None, "missing_prediction_hash"
    context = context if isinstance(context, Mapping) else {}

    bet = {
        "bet_id": f"{str(prediction_hash)[:16]}_{market}_{best_label}",
        "content_hash": str(prediction_hash),
        "snapshot_hash": snapshot.get("content_hash"),
        "market": market,
        "match_id": snapshot.get("match_id"),
        "kickoff_at": snapshot.get("kickoff_at"),
        "home_team": context.get("home_team"),
        "away_team": context.get("away_team"),
        "competition": context.get("competition"),
        "label": best_label,
        "odds": odds[best_label],
        "stake": stake,
        "model_probability": _prob_text(probabilities[best_label]),
        "ev": _amount4_text(ev[best_label]),
        "threshold": float(threshold),
        "strategy": f"{_strategy_name(threshold)}_{market}",
        "probability_source": probability_source,
    }
    return bet, None


def generate_bets(
    ledger_path: str | os.PathLike[str] = DEFAULT_LEDGER,
    out_path: str | os.PathLike[str] = DEFAULT_OUT,
    threshold: float = DEFAULT_THRESHOLD,
    stake: float = 10.0,
    stats: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Append new paper bets whose best expected value exceeds ``threshold``.

    Two independent de-duplication layers apply:

    1. Match level: only the lowest-``content_hash`` prediction per
       ``(match_id, kickoff_at)`` may produce a bet, so one fixture never
       yields two paper bets of the same market.
    2. Write-layer accounting: a bet whose ``(match_id, kickoff_at, market,
       label)`` is already present in ``out_path`` is skipped and counted in
       ``stats['skipped_cross_strategy']``. This collapses the same bet offered
       by several threshold strategies to the earliest written record, so one
       match cannot be booked twice under different strategies. (The report
       layer keeps its own ``bet_id`` de-duplication on top of this.)

    HHAD runs in parallel with SPF, but only for the fixtures whose SPF bet is
    created in *this same call*. That is exactly the "newly frozen, not yet
    bet" set: a historical fixture never re-yields an SPF bet (selection is
    deterministic on its frozen data), so it can never pick up a late HHAD bet.
    This is what keeps past samples intact -- backfilling HHAD onto an already
    settled fixture would silently rewrite the historical record.

    HHAD generation is additionally gated twice: the master switch
    ``ENABLE_PARALLEL_MARKET`` (off by default) and a kickoff check -- a fixture
    whose kickoff is not strictly in the future is skipped and counted in
    ``stats['skipped_started']``. ``stats`` is an optional output dict; when
    supplied, ``skipped_started`` is written into it.

    Returns only the records appended by this call.
    """
    if stake <= 0:
        raise ValueError("stake must be positive")
    threshold_dec = _decimal(threshold)

    existing = {_account_key(record) for record in _read_jsonl(out_path)}
    skipped_cross_strategy = 0
    new_bets: list[dict[str, Any]] = []
    new_spf_bets: list[dict[str, Any]] = []
    # boundary: frozen predictions only, then one record per match.
    for record in _dedupe_by_match(_selection_records(ledger_path)):
        bet, _reason = _select_bet(record, threshold_dec, stake)
        if bet is None:
            continue
        key = _account_key(bet)
        if key in existing:
            # Same match/market/label already booked (possibly by another
            # threshold strategy): keep the earliest, skip this one.
            skipped_cross_strategy += 1
            continue
        existing.add(key)
        new_bets.append(bet)
        new_spf_bets.append(bet)

    # HHAD piggybacks on this run's freshly created SPF bets (see docstring).
    skipped_started = 0
    if not ENABLE_PARALLEL_MARKET:
        print("跳过让球(hhad)：策略默认关闭（ENABLE_PARALLEL_MARKET=False）")
    else:
        now = datetime.now(timezone.utc)
        snapshots = _snapshot_index(ledger_path)
        for spf_bet in new_spf_bets:
            # 只允许对尚未开赛的场次生成 hhad；已开赛/已结算一律跳过。
            kickoff = _parse_captured_at(spf_bet.get("kickoff_at"))
            if kickoff is None or kickoff <= now:
                skipped_started += 1
                continue
            identity = (str(spf_bet.get("match_id")), str(spf_bet.get("kickoff_at")))
            snapshot = snapshots.get(identity)
            if snapshot is None:
                continue
            market_bet, _reason = _select_market_bet(
                PARALLEL_MARKET,
                snapshot,
                threshold_dec,
                stake,
                content_hash=spf_bet.get("content_hash"),
                context=spf_bet,
                probability_source=str(spf_bet.get("probability_source") or UNKNOWN_SOURCE),
            )
            if market_bet is None:
                continue
            key = _account_key(market_bet)
            if key in existing:
                skipped_cross_strategy += 1
                continue
            existing.add(key)
            new_bets.append(market_bet)

    if stats is not None:
        stats["skipped_started"] = skipped_started
        stats["skipped_cross_strategy"] = skipped_cross_strategy
    if skipped_cross_strategy:
        print(
            f"跳过重复入账: {skipped_cross_strategy} 条"
            "（同场次×玩法×选项已存在，保留最早一条）"
        )
    _append_jsonl(out_path, new_bets)
    return new_bets


# ---------------------------------------------------------------------------
# 2. Settlement -- settlement records are first read here (P&L boundary)
# ---------------------------------------------------------------------------


def _settlement_map(ledger_path: str | os.PathLike[str]) -> dict[str, str]:
    """Map prediction_hash -> actual_outcome, ignoring invalidated settlements.

    This is the first place settlement information is read. It must not be
    called from ``generate_bets``. An invalidated settlement no longer affects
    the tracker's reports, so it must not produce a paper P&L either.
    """
    settlements: dict[str, dict[str, Any]] = {}
    invalidated: set[str] = set()
    for record in _read_jsonl(ledger_path):
        record_type = record.get("record_type")
        if record_type == "settlement":
            settlement_hash = record.get("content_hash")
            if settlement_hash:
                settlements[str(settlement_hash)] = record
        elif record_type == "settlement_invalidation":
            settlement_hash = record.get("settlement_hash")
            if settlement_hash:
                invalidated.add(str(settlement_hash))

    outcome_by_prediction: dict[str, str] = {}
    for settlement_hash, record in settlements.items():
        if settlement_hash in invalidated:
            continue
        prediction_hash = record.get("prediction_hash")
        outcome = record.get("actual_outcome")
        if not prediction_hash or outcome is None:
            continue
        outcome_by_prediction[str(prediction_hash)] = str(outcome)
    return outcome_by_prediction


def _market_settlement_map(
    ledger_path: str | os.PathLike[str], market: str
) -> dict[str, str]:
    """Map snapshot_hash -> actual_option for one non-SPF market (e.g. HHAD).

    Non-SPF results live in ``all_market_settlement.markets[market]`` and link
    to the frozen snapshot by ``snapshot_hash`` (not by prediction hash). Read
    only in the P&L stage, exactly like ``_settlement_map``. Only ``settled``
    records count.
    """
    result: dict[str, str] = {}
    for record in _read_jsonl(ledger_path):
        if record.get("record_type") != "all_market_settlement":
            continue
        if record.get("status") not in (None, "settled"):
            continue
        snapshot_hash = record.get("snapshot_hash")
        markets = record.get("markets")
        if not snapshot_hash or not isinstance(markets, Mapping):
            continue
        data = markets.get(market)
        if not isinstance(data, Mapping):
            continue
        actual = data.get("actual_option")
        if actual is None:
            continue
        result[str(snapshot_hash)] = str(actual)
    return result


def _snapshot_by_hash(ledger_path: str | os.PathLike[str]) -> dict[str, dict[str, Any]]:
    """Map ``all_market_snapshot.content_hash`` -> snapshot, only when unique.

    A hash carried by more than one snapshot is ambiguous and dropped, so the
    caller treats it as "no unique snapshot" rather than guessing one. Read
    only in the P&L stage.
    """
    buckets: dict[str, list[dict[str, Any]]] = {}
    for record in _read_jsonl(ledger_path):
        if record.get("record_type") != "all_market_snapshot":
            continue
        content_hash = record.get("content_hash")
        if not content_hash:
            continue
        buckets.setdefault(str(content_hash), []).append(record)
    return {key: rows[0] for key, rows in buckets.items() if len(rows) == 1}


def settle_bets(
    ledger_path: str | os.PathLike[str] = DEFAULT_LEDGER,
    out_path: str | os.PathLike[str] = DEFAULT_OUT,
    stats: dict[str, int] | None = None,
) -> int:
    """Fill P&L for settled paper bets; leave unsettled bets pending.

    Returns the number of bets updated. Existing records are never rewritten
    with a different settlement; a bet that already has ``settled_at`` is
    skipped.

    Non-SPF (e.g. HHAD) bets settle through the full evidence chain:
    ``all_market_settlement.snapshot_hash`` -> ``all_market_snapshot`` ->
    ``snapshot.prediction_hash`` -> the bet's ``content_hash``. If the bet's
    ``snapshot_hash`` does not resolve to a unique snapshot, or that snapshot's
    ``prediction_hash`` differs from the bet's ``content_hash``, the bet is
    skipped and counted in ``stats['unresolved_snapshot']`` -- never guessed,
    never settled.
    """
    bets = _read_jsonl(out_path)
    if not bets:
        return 0
    outcomes = _settlement_map(ledger_path)  # boundary: settlement stage only
    snapshots = _snapshot_by_hash(ledger_path)
    market_outcomes: dict[str, dict[str, str]] = {}  # lazy per non-SPF market
    unresolved_snapshot = 0

    settled_at = datetime.now(timezone.utc).isoformat()
    updated = 0
    for bet in bets:
        if bet.get("settled_at"):
            continue
        market = bet.get("market")
        if market and market != "spf":
            snapshot_hash = bet.get("snapshot_hash")
            snapshot = (
                snapshots.get(str(snapshot_hash)) if snapshot_hash is not None else None
            )
            prediction_hash = snapshot.get("prediction_hash") if snapshot is not None else None
            if (
                snapshot is None
                or not prediction_hash
                or str(prediction_hash) != str(bet.get("content_hash") or "")
            ):
                unresolved_snapshot += 1
                continue
            if market not in market_outcomes:
                market_outcomes[market] = _market_settlement_map(ledger_path, market)
            actual_outcome = market_outcomes[market].get(str(snapshot_hash))
            if actual_outcome is None:
                continue
        else:
            prediction_hash = bet.get("content_hash")
            if prediction_hash is None or str(prediction_hash) not in outcomes:
                continue
            actual_outcome = outcomes[str(prediction_hash)]

        won = actual_outcome == bet.get("label")
        stake = _decimal(bet["stake"])
        if won:
            pnl = stake * (_decimal(bet["odds"]) - Decimal(1))
        else:
            pnl = -stake

        bet["settled_at"] = settled_at
        bet["actual_outcome"] = actual_outcome
        bet["pnl"] = _money_text(pnl)
        bet["won"] = won
        updated += 1

    if stats is not None:
        stats["unresolved_snapshot"] = unresolved_snapshot
    if updated:
        _write_jsonl_atomic(out_path, bets)
    return updated


# ---------------------------------------------------------------------------
# 3. Closing-line value -- pre-kickoff odds_capture records only
# ---------------------------------------------------------------------------


def _parse_captured_at(value: Any) -> datetime | None:
    """Parse an ISO timestamp for ordering; ``None`` when absent or ambiguous.

    Ledger evidence carries an explicit UTC offset. A naive timestamp cannot be
    ordered against it without guessing a timezone, so it is treated as
    unusable rather than silently assumed.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _match_key(row: Mapping[str, Any]) -> tuple[str, str] | None:
    """Identify one fixture as ``(match_id, kickoff_at)``.

    ``match_id`` alone is not unique: sporttery reuses numbers like 周二002 every
    week, so 65 of 119 ids cover several different fixtures. Pairing the id with
    the kickoff timestamp is what keeps one match's odds from being read as
    another's closing line.
    """
    match_id = row.get("match_id")
    kickoff_at = row.get("kickoff_at")
    if match_id is None or kickoff_at is None:
        return None
    return (str(match_id), str(kickoff_at))


def _closing_capture(
    captures: Sequence[Mapping[str, Any]],
    after: datetime,
    before: datetime | None = None,
) -> Mapping[str, Any] | None:
    """Latest capture strictly after ``after``; 皇冠 preferred when present.

    ``captures`` must already be scoped to one match. When ``before`` is given,
    a capture must also be strictly earlier than it, so a price stamped at
    kickoff is not treated as a closing price. The choice is deterministic:
    among 皇冠 rows the latest timestamp wins, otherwise the latest row from any
    bookmaker. A row without a usable timestamp is ignored.
    """
    later: list[tuple[datetime, Mapping[str, Any]]] = []
    for row in captures:
        captured_at = _parse_captured_at(row.get("captured_at"))
        if captured_at is None or captured_at <= after:
            continue
        if before is not None and captured_at >= before:
            continue
        later.append((captured_at, row))
    if not later:
        return None
    crown = [
        item
        for item in later
        if str(item[1].get("bookmaker") or "").strip() == CROWN_BOOKMAKER
    ]
    pool = crown or later
    return max(pool, key=lambda item: item[0])[1]


def _clv_fields(
    bet: Mapping[str, Any],
    predicted_at: Mapping[str, Any],
    captures_by_match: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, Any]:
    """CLV fields for one bet; every field is ``None`` when not computable."""
    blank: dict[str, Any] = {field: None for field in CLV_FIELDS}

    after = _parse_captured_at(predicted_at.get(str(bet.get("content_hash"))))
    key = _match_key(bet)
    if after is None or key is None:
        return blank
    before = _parse_captured_at(bet.get("kickoff_at"))
    closing = _closing_capture(captures_by_match.get(key, ()), after, before)
    if closing is None:
        return blank

    label = str(bet.get("label") or "")
    closing_odds_map = closing.get("odds")
    if not isinstance(closing_odds_map, Mapping):
        closing_odds_map = {}
    raw_close = closing_odds_map.get(label)
    # Keep the price exactly as captured; never reformat observed evidence.
    closing_odds = None if raw_close is None else str(raw_close)

    implied = _devig_probabilities(closing_odds_map)
    closing_implied = implied.get(label) if implied is not None else None

    try:
        bet_price = _decimal(bet.get("odds"))
    except Exception:
        bet_price = None

    edge_at_close = None
    if closing_implied is not None and bet_price is not None and bet_price > 0:
        edge_at_close = closing_implied * bet_price - Decimal(1)

    clv_raw_pct = None
    try:
        close_price = _decimal(raw_close)
    except Exception:
        close_price = None
    if bet_price is not None and close_price is not None and close_price > 0:
        ratio = (bet_price / close_price - Decimal(1)) * Decimal(100)
        clv_raw_pct = format(ratio.quantize(MONEY_PLACES, rounding=ROUND_HALF_UP), "f")

    return {
        "closing_odds": closing_odds,
        "closing_captured_at": closing.get("captured_at"),
        "closing_bookmaker": closing.get("bookmaker"),
        "closing_implied_prob": None if closing_implied is None else _prob_text(closing_implied),
        "edge_at_close": None if edge_at_close is None else _prob_text(edge_at_close),
        "clv_raw_pct": clv_raw_pct,
    }


def _attach_clv(
    bets: Sequence[dict[str, Any]],
    ledger_rows: Sequence[Mapping[str, Any]],
    out_path: str | os.PathLike[str] = DEFAULT_OUT,
) -> int:
    """Backfill closing-line value fields onto paper bets, idempotently.

    ``odds_capture`` records describe how the market moved after the prediction
    was frozen. They are used here only for measurement; bet selection and
    settlement never read them. A bet whose ``edge_at_close`` is already a
    non-null value is left untouched. Records without a usable closing capture
    get every CLV field written as ``null`` so the gap is explicit rather than
    inferred. Returns the number of bets rewritten; no write happens when
    nothing changed, so repeated runs are safe.
    """
    predicted_at: dict[str, Any] = {}
    captures_by_match: dict[str, list[Mapping[str, Any]]] = {}
    for row in ledger_rows:
        record_type = row.get("record_type")
        if record_type == "prediction":
            digest = row.get("content_hash")
            if digest is not None:
                predicted_at.setdefault(str(digest), row.get("captured_at"))
        elif record_type == "odds_capture":
            key = _match_key(row)
            if key is not None:
                captures_by_match.setdefault(key, []).append(row)

    changed = 0
    for bet in bets:
        # Recomputed on every run: the closing price keeps moving until kickoff,
        # so a frozen value would go stale. Only a real change is persisted, which
        # keeps repeated runs idempotent.
        desired = _clv_fields(bet, predicted_at, captures_by_match)
        desired["clv_version"] = CLV_VERSION
        if all(bet.get(field) == value for field, value in desired.items()):
            continue
        bet.update(desired)
        changed += 1

    if changed:
        _write_jsonl_atomic(out_path, bets)
    return changed


# ---------------------------------------------------------------------------
# 4. Report
# ---------------------------------------------------------------------------


def _is_settled(bet: Mapping[str, Any]) -> bool:
    return bool(bet.get("settled_at")) and bet.get("pnl") is not None


def _ratio(numerator: Decimal, denominator: Decimal) -> Decimal | None:
    if denominator == 0:
        return None
    return numerator / denominator


def _pct(value: Decimal | None) -> str:
    if value is None:
        return "N/A"
    return f"{format(value * 100, '.2f')}%"


def _max_drawdown(bets: Sequence[Mapping[str, Any]]) -> Decimal:
    ordered = sorted(bets, key=lambda bet: _parse_kickoff(bet.get("kickoff_at")))
    equity = Decimal(0)
    peak = Decimal(0)
    worst = Decimal(0)
    for bet in ordered:
        equity += _decimal(bet["pnl"])
        if equity > peak:
            peak = equity
        drop = peak - equity
        if drop > worst:
            worst = drop
    return worst


def _strategy_stake(bets: Sequence[Mapping[str, Any]]) -> float:
    """Per-bet stake for one strategy; bets of a strategy share the same stake."""
    for bet in bets:
        raw = bet.get("stake")
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return 10.0


def _strategy_stats(strategy: str, bets: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    stake = _strategy_stake(bets)
    settled = [bet for bet in bets if _is_settled(bet)]
    wins = [bet for bet in settled if bet.get("won") is True]

    invested = sum((_decimal(bet["stake"]) for bet in settled), Decimal(0))
    returned = sum(
        (_decimal(bet["stake"]) * _decimal(bet["odds"]) for bet in wins), Decimal(0)
    )
    net = returned - invested
    roi = _ratio(net, invested)
    hit_rate = _ratio(Decimal(len(wins)), Decimal(len(settled)))

    per_bet = [_decimal(bet["pnl"]) for bet in settled]
    sample_sd: Decimal | None = None
    standard_error: Decimal | None = None
    t_stat: Decimal | None = None
    n_need: int | None = None
    if len(per_bet) >= 2:
        mean = sum(per_bet, Decimal(0)) / Decimal(len(per_bet))
        variance = sum(((value - mean) ** 2 for value in per_bet), Decimal(0)) / Decimal(
            len(per_bet) - 1
        )
        sample_sd = variance.sqrt()
        standard_error = sample_sd / Decimal(len(per_bet)).sqrt()
        if standard_error > 0:
            t_stat = mean / standard_error
        # sd is in yuan per bet, so a +5% ROI (0.05 of stake) is 0.05*stake yuan.
        n_need = math.ceil((float(sample_sd) / (0.05 * stake)) ** 2 * 4)

    monthly: dict[str, dict[str, Decimal | int]] = {}
    for bet in settled:
        month = str(bet.get("kickoff_at") or "")[:7] or "unknown"
        bucket = monthly.setdefault(
            month,
            {"count": 0, "invested": Decimal(0), "returned": Decimal(0)},
        )
        bucket["count"] = int(bucket["count"]) + 1
        bucket["invested"] = _decimal(bucket["invested"]) + _decimal(bet["stake"])
        if bet.get("won") is True:
            bucket["returned"] = _decimal(bucket["returned"]) + (
                _decimal(bet["stake"]) * _decimal(bet["odds"])
            )

    return {
        "strategy": strategy,
        "total_bets": len(bets),
        "settled_bets": len(settled),
        "pending_bets": len(bets) - len(settled),
        "invested": invested,
        "returned": returned,
        "net": net,
        "roi": roi,
        "hit_rate": hit_rate,
        "sample_sd": sample_sd,
        "standard_error": standard_error,
        "t_stat": t_stat,
        "n_need": n_need,
        "stake": stake,
        "max_drawdown": _max_drawdown(settled),
        "monthly": monthly,
    }


def _ordered_strategies(
    by_strategy: Mapping[str, Sequence[Mapping[str, Any]]], current_strategy: str
) -> list[str]:
    """Current strategy first, then the remaining strategies by name."""
    ordered = [current_strategy] if current_strategy in by_strategy else []
    ordered.extend(sorted(name for name in by_strategy if name != current_strategy))
    return ordered


def _strategy_heading(strategy: str, current_strategy: str) -> str:
    if strategy == current_strategy:
        return f"[当前策略 {strategy}]"
    return f"[历史对照 {strategy} — 已停用，仅作对比]"


def _dedupe_by_bet_id(
    records: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Keep one record per ``bet_id``; earliest ``settled_at`` wins.

    The same bet is written once per threshold strategy, so the raw file can
    list a ``bet_id`` 2-3 times. Collapsing by ``bet_id`` removes only the
    strategy duplicate, not the bet. Records with no ``bet_id`` cannot be
    matched and are kept as separate units. A missing ``settled_at`` sorts
    last, so a record that has one is preferred; when all are missing the
    first in file order survives. Survivors keep their original file order.
    """
    best: dict[str, tuple[tuple[int, str], int, dict[str, Any]]] = {}
    for order, record in enumerate(records):
        raw_id = record.get("bet_id")
        key = str(raw_id) if raw_id is not None else f"\x00no-id-{order}"
        settled = record.get("settled_at")
        rank = (0, str(settled)) if settled else (1, "")
        current = best.get(key)
        if current is None or rank < current[0]:
            best[key] = (rank, order, dict(record))
    return [item[2] for item in sorted(best.values(), key=lambda item: item[1])]


def _roi_text(value: Decimal | None) -> str:
    """Signed ROI, e.g. ``+9.92%``; ``n/a`` when undefined."""
    if value is None:
        return "n/a"
    return format(value * 100, "+.2f") + "%"


def _rate_text(value: Decimal | None) -> str:
    if value is None:
        return "n/a"
    return format(value * 100, ".2f") + "%"


def _bootstrap_roi(
    observations: Sequence[tuple[Decimal, Decimal]],
    resamples: int = ROI_BOOTSTRAP_RESAMPLES,
    seed: int = ROI_BOOTSTRAP_SEED,
) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """ROI = Σpnl/Σstake with a 95% percentile interval.

    ``observations`` are ``(stake, pnl)`` pairs, one per unit of observation
    (a record, a bet_id, or a whole match). The unit is resampled with
    replacement ``resamples`` times under a fixed ``seed`` so two calls on the
    same input return identical numbers. Float math is used inside the loop
    only; the exact Decimal ratio is returned as the point estimate.
    """
    stakes = [float(stake) for stake, _ in observations]
    pnls = [float(pnl) for _, pnl in observations]
    total_stake = sum(stakes)
    if not observations or total_stake == 0:
        return None, None, None
    point = Decimal(str(sum(pnls) / total_stake))

    count = len(observations)
    rng = random.Random(seed)
    samples: list[float] = []
    for _ in range(resamples):
        sample_stake = 0.0
        sample_pnl = 0.0
        for _ in range(count):
            index = rng.randrange(count)
            sample_stake += stakes[index]
            sample_pnl += pnls[index]
        if sample_stake > 0:
            samples.append(sample_pnl / sample_stake)
    if not samples:
        return point, None, None
    samples.sort()
    low = Decimal(str(samples[int(0.025 * len(samples))]))
    high = Decimal(str(samples[min(len(samples) - 1, int(0.975 * len(samples)))]))
    return point, low, high


def _caliber_metrics(bets: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Three ROI calibers over one set of bets (pending bets are ignored).

    Returns ``record``, ``bet`` and ``match`` views plus the shared counts.
    ``record`` uses every settled record (duplicates included, kept only for
    comparison); ``bet`` dedupes by ``bet_id``; ``match`` merges the deduped
    bets of one ``(match_id, kickoff_at)`` into a single Σpnl/Σstake unit.
    """
    settled = [bet for bet in bets if _is_settled(bet)]
    deduped = _dedupe_by_bet_id(settled)

    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for bet in deduped:
        key = (str(bet.get("match_id")), str(bet.get("kickoff_at")))
        groups.setdefault(key, []).append(bet)

    def pairs(rows: Sequence[Mapping[str, Any]]) -> list[tuple[Decimal, Decimal]]:
        return [(_decimal(row["stake"]), _decimal(row["pnl"])) for row in rows]

    def win_rate(rows: Sequence[Mapping[str, Any]]) -> Decimal | None:
        if not rows:
            return None
        wins = sum(1 for row in rows if row.get("won") is True)
        return Decimal(wins) / Decimal(len(rows))

    match_observations = [
        (
            sum((_decimal(row["stake"]) for row in rows), Decimal(0)),
            sum((_decimal(row["pnl"]) for row in rows), Decimal(0)),
        )
        for rows in groups.values()
    ]
    profitable_matches = sum(
        1
        for rows in groups.values()
        if sum((_decimal(row["pnl"]) for row in rows), Decimal(0)) > 0
    )

    def summary(observations, hit_rate):
        point, low, high = _bootstrap_roi(observations)
        return {
            "roi": point,
            "roi_low": low,
            "roi_high": high,
            "n": len(observations),
            "hit_rate": hit_rate,
        }

    match_hit = (
        Decimal(profitable_matches) / Decimal(len(groups)) if groups else None
    )
    return {
        "record": summary(pairs(settled), win_rate(settled)),
        "bet": summary(pairs(deduped), win_rate(deduped)),
        "match": summary(match_observations, match_hit),
        "n_bet_id": len(deduped),
        "n_matches": len(groups),
        "n_record": len(settled),
    }


def _market_breakdown(bets: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """By-market ROI using the by-bet caliber (``bet_id`` dedupe).

    SPF and HHAD bets sit on the same fixtures, so they are shown apart and
    never summed into one independent sample. A bet with no ``market`` field is
    treated as ``spf`` (historical SPF bets predate the field).
    """
    settled = [bet for bet in bets if _is_settled(bet)]
    deduped = _dedupe_by_bet_id(settled)

    groups: dict[str, list[Mapping[str, Any]]] = {}
    for bet in deduped:
        market = str(bet.get("market") or "spf")
        groups.setdefault(market, []).append(bet)

    rows: list[dict[str, Any]] = []
    for market in sorted(groups):
        rows_in = groups[market]
        observations = [(_decimal(row["stake"]), _decimal(row["pnl"])) for row in rows_in]
        point, low, high = _bootstrap_roi(observations)
        wins = sum(1 for row in rows_in if row.get("won") is True)
        hit_rate = Decimal(wins) / Decimal(len(rows_in)) if rows_in else None
        matches = {(str(row.get("match_id")), str(row.get("kickoff_at"))) for row in rows_in}
        rows.append(
            {
                "market": market,
                "n": len(rows_in),
                "hit_rate": hit_rate,
                "roi": point,
                "roi_low": low,
                "roi_high": high,
                "n_matches": len(matches),
            }
        )
    return rows


def _print_by_market(bets: Sequence[Mapping[str, Any]]) -> None:
    print("== 按玩法拆分（spf 与 hhad 同场并存，不可相加当独立样本）==")
    rows = _market_breakdown(bets)
    if not rows:
        print("  无已结算注单")
        return
    print("  玩法       注数   命中率    ROI     95%区间            场数")
    for row in rows:
        interval = f"[{_roi_text(row['roi_low'])},{_roi_text(row['roi_high'])}]"
        note = "  样本不足" if row["n"] < 20 else ""
        print(
            f"  {row['market']:<10}"
            f"{row['n']:>4}   "
            f"{_rate_text(row['hit_rate']):>7}   "
            f"{_roi_text(row['roi']):>8}   "
            f"{interval:<20}"
            f"{row['n_matches']:>4}"
            f"{note}"
        )


def _print_calibers(bets: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Print the three ROI calibers side by side; return the metrics dict."""
    metrics = _caliber_metrics(bets)
    nb = metrics["n_bet_id"]
    nm = metrics["n_matches"]
    print(
        "== 收益口径对照（95% 自助区间·按场重抽样 "
        f"{ROI_BOOTSTRAP_RESAMPLES} 次·seed={ROI_BOOTSTRAP_SEED}）=="
    )
    labels = (
        ("record", "按记录（含重复策略记录，仅供对比）"),
        ("bet", "按注单（bet_id 去重，默认主口径）"),
        ("match", "按场（match_id+kickoff_at 聚合，一场一观测）"),
    )
    for key, label in labels:
        view = metrics[key]
        print(f"  {label}:")
        print(
            f"    ROI 点估计 {_roi_text(view['roi'])} "
            f"95%区间 [{_roi_text(view['roi_low'])}, {_roi_text(view['roi_high'])}] "
            f"n={view['n']} 命中率 {_rate_text(view['hit_rate'])}"
        )
        print(f"    注单数 {nb}  场数 {nm}")
    return metrics


def report(
    ledger_path: str | os.PathLike[str] = DEFAULT_LEDGER,
    out_path: str | os.PathLike[str] = DEFAULT_OUT,
    current_threshold: float = DEFAULT_THRESHOLD,
) -> list[dict[str, Any]]:
    """Print per-strategy paper P&L statistics to stdout and return them.

    ``ledger_path`` is read only through ``_selection_records`` to report how
    many frozen SPF predictions collapse into unique matches. Stored P&L comes
    from ``out_path``; settlements were already applied by ``settle_bets``.

    ``current_threshold`` names the strategy produced by this run. It is
    printed first and labelled as current; every other strategy in the file is
    historical evidence and is printed afterwards as a comparison only.
    """
    bets = _read_jsonl(out_path)
    # boundary: closes come from odds_capture only, never from settlements.
    _attach_clv(bets, _read_jsonl(ledger_path), out_path)
    selection = _selection_records(ledger_path)  # boundary: predictions only
    unique_matches = len(_dedupe_by_match(selection))

    by_strategy: dict[str, list[Mapping[str, Any]]] = {}
    for bet in bets:
        by_strategy.setdefault(str(bet.get("strategy", "unknown")), []).append(bet)

    current_strategy = _strategy_name(current_threshold)
    ordered = _ordered_strategies(by_strategy, current_strategy)

    print(CALIBER_WARNING)
    print("== 纸面注单盈亏报告（paper-only，不构成任何购买建议）==")
    print(f"注单文件: {out_path}")
    print(
        f"预测记录 {len(selection)} 条 → 唯一比赛 {unique_matches} 场"
        f"（去重 {len(selection) - unique_matches} 条同日重复）"
    )
    print(f"注单总数: {len(bets)}")
    source_totals: dict[str, int] = {}
    for bet in bets:
        key = str(bet.get("probability_source") or "unknown")
        source_totals[key] = source_totals.get(key, 0) + 1
    if source_totals:
        parts = " / ".join(f"{name} {count} 注" for name, count in sorted(source_totals.items()))
        print(f"概率来源: {parts}")
    if current_strategy not in by_strategy:
        print(f"当前策略 {current_strategy}: 暂无注单")
    print()

    _print_calibers(bets)
    print()
    _print_by_market(bets)
    print()

    all_stats: list[dict[str, Any]] = []
    for strategy in ordered:
        stats = _strategy_stats(strategy, by_strategy[strategy])
        all_stats.append(stats)
        _print_stats(stats, _strategy_heading(strategy, current_strategy))
        _print_source_breakdown(by_strategy[strategy])
        print()

    _print_comparison(all_stats, current_strategy)
    print()
    _print_clv(bets)
    return all_stats


def _print_comparison(
    all_stats: Sequence[Mapping[str, Any]], current_strategy: str
) -> None:
    """Side-by-side view only: the strategies place separate bets on the same
    matches, so their records must never be summed into one ROI."""
    print("[策略对比（各自独立下注，不可相加）]")
    if not all_stats:
        print("  无注单")
        return
    for stats in all_stats:
        t_text = "N/A" if stats["t_stat"] is None else format(stats["t_stat"], ".4f")
        tag = "当前策略" if stats["strategy"] == current_strategy else "历史对照"
        print(
            f"  {stats['strategy']}（{tag}）: "
            f"注数 {stats['settled_bets']} "
            f"ROI {_pct(stats['roi'])} "
            f"t {t_text} "
            f"最大回撤 {_money_text(stats['max_drawdown'])}"
        )


def _median(values: Sequence[Decimal]) -> Decimal | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / Decimal(2)


def _signed_pct(value: Decimal) -> str:
    """A percentage that already carries its sign, e.g. ``+3.21%``."""
    return format(value * 100, "+.2f") + "%"


def _print_clv(bets: Sequence[Mapping[str, Any]]) -> None:
    """Closing-line value: did the price taken still beat the closing market?

    CLV is judged without waiting for results, so it needs far fewer bets than
    ROI to falsify an edge. It is reported across every strategy in the file so
    the sample stays as large as the record allows; it is never summed into the
    per-strategy ROI figures above.
    """
    total = len(bets)
    edges = [
        _decimal(bet["edge_at_close"])
        for bet in bets
        if bet.get("edge_at_close") is not None
    ]
    raw_pcts = [_decimal(bet["clv_raw_pct"]) for bet in bets if bet.get("clv_raw_pct")]

    print("收盘线价值 CLV（判定 edge 真假的先行指标）")
    share = _ratio(Decimal(len(edges)), Decimal(total)) if total else None
    print(f"  可追踪: {len(edges)}/{total} 注 ({_pct(share)})")

    if len(edges) < 2:
        print("  edge_at_close 均值: N/A  中位数: N/A")
        print("  收盘仍有正 edge: N/A")
    else:
        mean = sum(edges, Decimal(0)) / Decimal(len(edges))
        median = _median(edges)
        median_text = "N/A" if median is None else _signed_pct(median)
        positive = sum(1 for value in edges if value > 0)
        positive_share = _pct(_ratio(Decimal(positive), Decimal(len(edges))))
        print(f"  edge_at_close 均值: {_signed_pct(mean)}  中位数: {median_text}")
        print(f"  收盘仍有正 edge: {positive} 注 ({positive_share})")

    if len(raw_pcts) < 2:
        print("  CLV 原始赔率差 均值: N/A（含跨庄抽水差，仅参考）")
    else:
        raw_mean = sum(raw_pcts, Decimal(0)) / Decimal(len(raw_pcts))
        print(f"  CLV 原始赔率差 均值: {format(raw_mean, '+.2f')}%（含跨庄抽水差，仅参考）")


def _print_stats(stats: Mapping[str, Any], heading: str) -> None:
    print(heading)
    print(f"  注数: 总 {stats['total_bets']} / 已结算 {stats['settled_bets']} / 待结算 {stats['pending_bets']}")
    print(f"  总投入: {_money_text(stats['invested'])}")
    print(f"  总返还: {_money_text(stats['returned'])}")
    print(f"  净收益: {_money_text(stats['net'])}")
    print(f"  ROI: {_pct(stats['roi'])}")
    print(f"  命中率: {_pct(stats['hit_rate'])}")

    if stats["sample_sd"] is None:
        print("  每注收益: 已结算样本不足 2 注，sd/se/t 不可用")
        print("  +5% ROI 所需注数: N/A")
    else:
        t_text = "N/A" if stats["t_stat"] is None else format(stats["t_stat"], ".4f")
        print(
            "  每注收益: "
            f"sd={_amount4_text(stats['sample_sd'])} "
            f"se={_amount4_text(stats['standard_error'])} "
            f"t={t_text} (n={stats['settled_bets']})"
        )
        print(
            f"  +5% ROI 所需注数: ceil((sd/(0.05*stake))^2*4) = {stats['n_need']} 注"
        )
    print(f"  最大回撤: {_money_text(stats['max_drawdown'])}")

    monthly = stats["monthly"]
    if not monthly:
        print("  按月 ROI: 无已结算注单")
        return
    print("  按月 ROI:")
    for month in sorted(monthly):
        bucket = monthly[month]
        invested = _decimal(bucket["invested"])
        returned = _decimal(bucket["returned"])
        roi = _ratio(returned - invested, invested)
        print(
            f"    {month}: 注数 {bucket['count']} 投入 {_money_text(invested)} "
            f"返还 {_money_text(returned)} ROI {_pct(roi)}"
        )


SOURCE_LABELS = {"xg_blend": "xg_blend", "market_spread": "market_spread"}
SOURCE_NOTES = {
    "xg_blend": "0.7×欧赔 + 0.3×xG泊松，真模型参与",
    "market_spread": "纯欧赔去水 vs 体彩，跨庄价差，模型未参与",
}


def _print_source_breakdown(bets: Sequence[Mapping[str, Any]]) -> None:
    """Split one strategy by where its probabilities came from.

    The two sources are not comparable: ``xg_blend`` carries model input while
    ``market_spread`` is a cross-bookmaker price gap with no model involved.
    Mixing them hides which one actually earns, so always show them apart.
    """
    by_source: dict[str, list[Mapping[str, Any]]] = {}
    for bet in bets:
        source = str(bet.get("probability_source") or "unknown")
        by_source.setdefault(source, []).append(bet)

    if len(by_source) < 2:
        return

    print("  按概率来源拆分:")
    for source in sorted(by_source):
        stats = _strategy_stats(source, by_source[source])
        t_text = "N/A" if stats["t_stat"] is None else format(stats["t_stat"], ".2f")
        note = SOURCE_NOTES.get(source, "来源未知")
        print(
            f"    {SOURCE_LABELS.get(source, source):<14}"
            f"n={stats['settled_bets']:<4}"
            f"净{_money_text(stats['net']):>9} "
            f"ROI{_pct(stats['roi']):>9} "
            f"命中{_pct(stats['hit_rate']):>7} "
            f"t={t_text}   {note}"
        )


def _backfill_probability_source(
    out_path: str | os.PathLike[str], ledger_path: str | os.PathLike[str]
) -> int:
    """Stamp ``probability_source`` onto bets written before the field existed.

    Bets are keyed by content_hash, so the frozen prediction behind each bet
    can be looked up directly. Idempotent: only records missing the field are
    rewritten, and the write is skipped entirely when nothing is missing.
    """
    bets = _read_jsonl(out_path)
    if not bets or all(bet.get("probability_source") for bet in bets):
        return 0

    records = _read_jsonl(ledger_path)
    by_hash: dict[str, Mapping[str, Any]] = {}
    for record in records:
        if record.get("record_type") == "prediction":
            digest = record.get("content_hash")
            if isinstance(digest, str):
                by_hash[digest] = record

    filled = 0
    updated: list[dict[str, Any]] = []
    for bet in bets:
        item = dict(bet)
        if not item.get("probability_source"):
            prediction = by_hash.get(str(item.get("content_hash")))
            if prediction is not None:
                item["probability_source"] = _probability_source(prediction)
                filled += 1
        updated.append(item)

    if filled:
        _write_jsonl_atomic(out_path, updated)
    return filled


# ---------------------------------------------------------------------------
# 5. CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m outputs.tai_cai_tracker.paper_bet",
        description="纸面注单记账与盈亏报告（只读台账，不写 paper_ledger.jsonl）",
    )
    parser.add_argument("--ledger", default=str(DEFAULT_LEDGER), help="只读台账路径")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="注单输出路径")
    parser.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_THRESHOLD,
        help="最低期望收益阈值，默认 0.0（只下 EV 为正的注）",
    )
    parser.add_argument("--stake", type=float, default=10.0, help="每注纸面本金")
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="只输出报告，不生成或结算注单",
    )
    parser.add_argument(
        "--no-report",
        action="store_true",
        help="只生成/结算注单，不打印盈亏报告",
    )
    return parser


def _summary_line(
    strategy: str,
    out_path: str | os.PathLike[str],
    n_new: int,
    n_settle: int,
) -> str:
    """One-line summary for scheduler logs; counts are recomputed on read."""
    current = [bet for bet in _read_jsonl(out_path) if str(bet.get("strategy")) == strategy]
    n_settled = sum(1 for bet in current if _is_settled(bet))
    return (
        f"纸面投注: 新增 {n_new} 注, 结算 {n_settle} 注, "
        f"当前策略 {strategy} 累计 {len(current)} 注 (已结算 {n_settled})"
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    new_bets: list[dict[str, Any]] = []
    updated = 0
    if not args.report_only:
        filled = _backfill_probability_source(args.out, args.ledger)
        if filled and not args.no_report:
            print(f"补齐概率来源字段: {filled} 条旧注单")
        new_bets = generate_bets(
            args.ledger, args.out, threshold=args.threshold, stake=args.stake
        )
        strategy = _strategy_name(args.threshold)
        if not args.no_report:
            print(f"生成注单[{strategy}]: 新增 {len(new_bets)} 注（幂等，已存在则跳过）")
        updated = settle_bets(args.ledger, args.out, stats=settle_stats)
        if not args.no_report:
            print(f"结算注单: 更新 {updated} 注")
            if settle_stats.get("unresolved_snapshot"):
                print(
                    f"跳过无法核对的快照: {settle_stats['unresolved_snapshot']} 注"
                    "（snapshot_hash 不唯一或 prediction_hash 与 content_hash 不一致）"
                )
            print()

    if args.no_report:
        print(
            _summary_line(
                _strategy_name(args.threshold), args.out, len(new_bets), updated
            )
        )
        return 0

    report(args.ledger, args.out, current_threshold=args.threshold)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
