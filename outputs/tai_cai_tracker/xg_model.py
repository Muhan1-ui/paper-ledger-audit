"""Independent xG-derived 1X2 probabilities, a paper backtest, and annotation.

Paper-only research module. It reads a fixed xG evidence file (no network),
turns per-team weighted xG form plus a league baseline into Poisson goal
expectations, and scores the resulting 1X2 probabilities against the frozen
ledger. It never writes the ledger, never alters a prediction, and is not wired
into pregame/cli.

Measured result (2026-12-09, ``backtest --days 60``): 113 in-league settled
fixtures, 87 priced. Brier — xG model 0.6524 / ledger market de-vig 0.6096 /
official-prize implied 0.6249; model hit rate 51.7%. Sweeping the model weight
0 -> 1 over the market blend gave 0.6096 -> 0.6149 -> 0.6198 -> 0.6238 ->
0.6524, i.e. strictly monotone worse. Conclusion: this model carries **no
incremental information**; it may only be used to annotate (describe and
review) settled matches. It must NOT feed EV, selection, or any prediction.

The model functions are pure: input is a list of evidence dicts, output is
plain data, and no file or network IO happens inside them.
"""

import argparse
import json
import math
import sys
from datetime import datetime, timezone

from outputs.tai_cai_tracker.atomicio import _atomic_write_text

EVIDENCE_PATH = "work/xg_match_evidence.jsonl"
LEDGER_PATH = "outputs/tai_cai_tracker/data/paper_ledger.jsonl"
ANNOTATION_PATH = "work/xg_annotations.json"

LABELS = ("home_win", "draw", "away_win")

# Model weights for the optional ``backtest --blend`` sweep.
BLEND_WEIGHTS = (0.0, 0.25, 0.4, 0.5, 0.6, 0.75, 1.0)

# Two evidence rows are the same fixture only within this kickoff tolerance.
EVIDENCE_TOLERANCE_HOURS = 2

# Below this xG gap the process is called level.
CLOSE_XG_GAP = 0.35

RESULT_ZH = {"home_win": "主胜", "draw": "平", "away_win": "客胜"}

# Mapping to a league evidence team is accepted only at this similarity and
# only when no second team is within MARGIN of the best score (mirrors the
# strict identity resolver thresholds used elsewhere in the tracker).
ACCEPT_SCORE = 0.85
UNIQUE_MARGIN = 0.15


# --------------------------------------------------------------------------- #
# small time helpers
# --------------------------------------------------------------------------- #
def _parse_dt(value):
    """Aware UTC datetime from an ISO string or datetime; naive is taken as UTC."""
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _league_id(competition_zh):
    """Chinese competition name -> PitchAPI league id, via fixture_identity.

    Imported lazily so the pure maths below never hard-depends on the optional
    football_team_names_zh package.
    """
    from outputs.tai_cai_tracker.fixture_identity import LEAGUE_MAP

    return LEAGUE_MAP.get((competition_zh or "").strip())


# --------------------------------------------------------------------------- #
# 1. team form
# --------------------------------------------------------------------------- #
def team_form(evidence, league_id, team_id, before_utc, last_n=10, half_life_days=150,
              exclude_match_id=None):
    """Exponentially weighted per-match xG for/against before a kickoff.

    Only strictly earlier matches in the same league count; the most recent
    ``last_n`` are kept, then weighted by ``exp(-ln2 * days / half_life_days)``.
    Fewer than 3 matches returns None (one or two games cannot be extrapolated).

    Two leak guards beyond ``kickoff < before_utc``:
    * ``exclude_match_id`` drops the target fixture's own evidence row, so a
      settled match's result can never feed the form that prices it.
    * A row missing ``fetched_at`` or ``kickoff_utc`` is skipped: without a
      capture time and a kickoff we cannot prove it predates the match, so it
      is unverifiable future information and must not be trusted.
    """
    if not team_id:
        return None
    cutoff = _parse_dt(before_utc)

    sample = []
    for row in evidence:
        if row.get("league_id") != league_id:
            continue
        if exclude_match_id is not None and row.get("match_id") == exclude_match_id:
            continue
        kickoff_raw = row.get("kickoff_utc")
        # No kickoff or no capture time => cannot verify it is prior information.
        if not kickoff_raw or not row.get("fetched_at"):
            continue
        kickoff = _parse_dt(kickoff_raw)
        if kickoff >= cutoff:
            continue
        if row.get("home_id") == team_id:
            xg_for, xg_against = row.get("home_xg"), row.get("away_xg")
        elif row.get("away_id") == team_id:
            xg_for, xg_against = row.get("away_xg"), row.get("home_xg")
        else:
            continue
        if xg_for is None or xg_against is None:
            continue
        sample.append((kickoff, float(xg_for), float(xg_against)))

    if len(sample) < 3:
        return None

    sample.sort(key=lambda item: item[0], reverse=True)
    sample = sample[:last_n]

    weight_sum = 0.0
    w_for = 0.0
    w_against = 0.0
    for kickoff, xg_for, xg_against in sample:
        days = (cutoff - kickoff).total_seconds() / 86400.0
        weight = math.exp(-math.log(2) * days / half_life_days)
        weight_sum += weight
        w_for += weight * xg_for
        w_against += weight * xg_against

    if weight_sum <= 0:
        return None
    return {
        "attack": w_for / weight_sum,
        "defence": w_against / weight_sum,
        "n_raw": len(sample),
        "weight": weight_sum,
    }


# --------------------------------------------------------------------------- #
# 2. league baseline
# --------------------------------------------------------------------------- #
def league_baseline(evidence, league_id, before_utc, exclude_match_id=None):
    """Mean home/away xG across all earlier matches in the league (n>=10).

    Same leak guards as ``team_form``: the target fixture's own row
    (``exclude_match_id``) and any row without a verifiable ``fetched_at`` or
    ``kickoff_utc`` are skipped.
    """
    cutoff = _parse_dt(before_utc)
    home_vals = []
    away_vals = []
    for row in evidence:
        if row.get("league_id") != league_id:
            continue
        if exclude_match_id is not None and row.get("match_id") == exclude_match_id:
            continue
        kickoff_raw = row.get("kickoff_utc")
        # No kickoff or no capture time => cannot verify it is prior information.
        if not kickoff_raw or not row.get("fetched_at"):
            continue
        if _parse_dt(kickoff_raw) >= cutoff:
            continue
        if row.get("home_xg") is None or row.get("away_xg") is None:
            continue
        home_vals.append(float(row["home_xg"]))
        away_vals.append(float(row["away_xg"]))

    n = len(home_vals)
    if n < 10:
        return None
    return {
        "home": sum(home_vals) / n,
        "away": sum(away_vals) / n,
        "n": n,
    }


# --------------------------------------------------------------------------- #
# 3. expected goals
# --------------------------------------------------------------------------- #
def expected_goals(home_form, away_form, baseline):
    """Poisson lambdas, clamped to [0.15, 4.5].

    Simplification: the league's average attack and average defence are both
    approximated by (baseline.home + baseline.away) / 2, since the evidence
    gives only per-league home/away scoring means, not a separate conceded mean.
    """
    avg = (baseline["home"] + baseline["away"]) / 2.0
    if avg <= 0:
        attack_h = defence_h = attack_a = defence_a = 1.0
    else:
        attack_h = home_form["attack"] / avg
        defence_h = home_form["defence"] / avg
        attack_a = away_form["attack"] / avg
        defence_a = away_form["defence"] / avg

    lambda_home = baseline["home"] * attack_h * defence_a
    lambda_away = baseline["away"] * attack_a * defence_h

    lambda_home = min(max(lambda_home, 0.15), 4.5)
    lambda_away = min(max(lambda_away, 0.15), 4.5)
    return lambda_home, lambda_away


# --------------------------------------------------------------------------- #
# 4. independent Poisson 1X2
# --------------------------------------------------------------------------- #
def _poisson_pmf(lam, max_goals):
    pmf = [0.0] * (max_goals + 1)
    pmf[0] = math.exp(-lam)
    for k in range(1, max_goals + 1):
        pmf[k] = pmf[k - 1] * lam / k
    return pmf


def poisson_1x2(lambda_home, lambda_away, max_goals=12):
    """(p_home, p_draw, p_away) from independent Poisson goal counts.

    The truncated score matrix is renormalised so the three outcomes sum to 1.
    """
    home = _poisson_pmf(lambda_home, max_goals)
    away = _poisson_pmf(lambda_away, max_goals)

    p_home = p_draw = p_away = 0.0
    total = 0.0
    for i, pi in enumerate(home):
        for j, pj in enumerate(away):
            joint = pi * pj
            total += joint
            if i > j:
                p_home += joint
            elif i == j:
                p_draw += joint
            else:
                p_away += joint

    p_home /= total
    p_draw /= total
    p_away /= total
    assert abs((p_home + p_draw + p_away) - 1.0) < 1e-9
    return p_home, p_draw, p_away


# --------------------------------------------------------------------------- #
# 5. price one match
# --------------------------------------------------------------------------- #
def price_match(evidence, league_id, home_team_id, away_team_id, kickoff_utc,
                match_id=None):
    """Model probabilities for one fixture, or None when any input is missing.

    ``match_id`` is forwarded as ``exclude_match_id`` so the target fixture's own
    evidence row never feeds its own form or the league baseline.
    """
    home_form = team_form(
        evidence, league_id, home_team_id, kickoff_utc, exclude_match_id=match_id
    )
    away_form = team_form(
        evidence, league_id, away_team_id, kickoff_utc, exclude_match_id=match_id
    )
    baseline = league_baseline(
        evidence, league_id, kickoff_utc, exclude_match_id=match_id
    )
    if home_form is None or away_form is None or baseline is None:
        return None

    lambda_home, lambda_away = expected_goals(home_form, away_form, baseline)
    p_home, p_draw, p_away = poisson_1x2(lambda_home, lambda_away)
    return {
        "p_home": p_home,
        "p_draw": p_draw,
        "p_away": p_away,
        "lambda_home": lambda_home,
        "lambda_away": lambda_away,
        "home_n": home_form["n_raw"],
        "away_n": away_form["n_raw"],
    }


# --------------------------------------------------------------------------- #
# ledger join (hash based, never line order)
# --------------------------------------------------------------------------- #
def join_settlements(ledger_rows):
    """Pair each active settlement with its prediction via hash, not row order.

    Settlement ``prediction_hash`` equals the prediction's ``content_hash``.
    Settlements already invalidated (a later ``settlement_invalidation`` points
    at their ``content_hash``) are dropped; if one prediction still has several
    active settlements the last one wins.
    """
    predictions = {}
    for row in ledger_rows:
        if row.get("record_type") == "prediction":
            predictions[row.get("content_hash")] = row

    invalidated = {
        row.get("settlement_hash")
        for row in ledger_rows
        if row.get("record_type") == "settlement_invalidation"
    }

    joined = {}
    for row in ledger_rows:
        if row.get("record_type") != "settlement":
            continue
        if row.get("content_hash") in invalidated:
            continue
        prediction = predictions.get(row.get("prediction_hash"))
        if prediction is None:
            continue
        joined[row["prediction_hash"]] = {"prediction": prediction, "settlement": row}
    return list(joined.values())


# --------------------------------------------------------------------------- #
# name -> team_id mapping inside one league's evidence
# --------------------------------------------------------------------------- #
def _league_team_pool(evidence, league_id):
    """Deduplicated [(team_id, team_name)] for a league's evidence teams."""
    seen = {}
    for row in evidence:
        if row.get("league_id") != league_id:
            continue
        if row.get("home_id") and row.get("home_name"):
            seen.setdefault(row["home_id"], row["home_name"])
        if row.get("away_id") and row.get("away_name"):
            seen.setdefault(row["away_id"], row["away_name"])
    return list(seen.items())


def map_team_name(team_zh, pool, accept=ACCEPT_SCORE, margin=UNIQUE_MARGIN):
    """Unique team_id for a Chinese name among pool [(id, name)], else None."""
    if not team_zh or not pool:
        return None
    from outputs.tai_cai_tracker.fixture_identity import pair_score

    scored = sorted(
        ((pair_score(team_zh, name), team_id) for team_id, name in pool),
        key=lambda item: item[0],
        reverse=True,
    )
    best_score, best_id = scored[0]
    if best_score < accept:
        return None
    if len(scored) > 1 and scored[1][0] > best_score - margin:
        return None
    return best_id


# --------------------------------------------------------------------------- #
# annotation: describe a settled match through its xG
# --------------------------------------------------------------------------- #
def _score_text(actual_score):
    if not isinstance(actual_score, dict):
        return "未知"
    try:
        return f"{int(actual_score['home'])}:{int(actual_score['away'])}"
    except (KeyError, TypeError, ValueError):
        return "未知"


def describe_result(home_xg, away_xg, actual_outcome, actual_score=None):
    """(verdict, sentence) comparing the xG process with the actual result.

    The fixed sentence form is ``实际 {score}（{result}），xG {h}:{a}——{tail}``
    and never uses uncertain language. The verdict is classified on the xG gap a
    reader can recompute from the printed figures (each rounded to 1 decimal),
    so the label never contradicts the numbers shown. Verdicts:

    * ``过程胶着`` — |displayed xG gap| < 0.35.
    * ``结果与过程一致`` — the xG-dominant side is the actual winner.
    * ``过程占优未取胜`` — the actual result is a draw while one side leads xG
      by >= 0.35. The sentence names which side led the process.
    * ``结果与过程相反`` — the actual winner is the xG-inferior side, i.e. the
      result runs opposite to the xG advantage direction. No cause (finishing,
      luck, efficiency, strength) is inferred.
    * ``xG 缺失`` — evidence has no xG for the match; no verdict is inferred.

    A missing actual score is written as ``未知``, never invented.
    """
    score = _score_text(actual_score)
    result_zh = RESULT_ZH.get(actual_outcome, "结果未知")
    prefix = f"实际 {score}（{result_zh}），"

    if home_xg is None or away_xg is None:
        return "xG 缺失", f"{prefix}xG 数据缺失——无法判断过程"

    # Classify on the same 1-decimal figures the sentence prints.
    home_shown = round(home_xg, 1)
    away_shown = round(away_xg, 1)
    xg_text = f"xG {home_shown:.1f} : {away_shown:.1f}"
    diff = home_shown - away_shown
    if abs(diff) < CLOSE_XG_GAP:
        return "过程胶着", f"{prefix}{xg_text}——过程胶着"

    leader = "主队" if diff > 0 else "客队"
    if actual_outcome not in RESULT_ZH:
        return "结果未知", f"{prefix}{xg_text}——结果未知"
    if actual_outcome == "draw":
        return "过程占优未取胜", f"{prefix}{xg_text}——{leader}过程占优未取胜"
    actual_leader = "主队" if actual_outcome == "home_win" else "客队"
    if actual_leader == leader:
        return "结果与过程一致", f"{prefix}{xg_text}——过程与结果一致"
    return "结果与过程相反", f"{prefix}{xg_text}——结果与过程相反"


def _match_evidence(evidence, league_id, home_id, away_id, kickoff_utc):
    """The evidence row for this exact fixture, or None. Closest kickoff wins."""
    target = _parse_dt(kickoff_utc)
    best = None
    for row in evidence:
        if row.get("league_id") != league_id:
            continue
        if row.get("home_id") != home_id or row.get("away_id") != away_id:
            continue
        gap = abs((_parse_dt(row["kickoff_utc"]) - target).total_seconds())
        if gap > EVIDENCE_TOLERANCE_HOURS * 3600:
            continue
        if best is None or gap < best[0]:
            best = (gap, row)
    return None if best is None else best[1]


def annotate(ledger_rows, evidence, days=14, now=None):
    """Describe every in-league settled fixture in the window through its xG.

    Only leagues present in the evidence mapping are considered (same basis as
    ``backtest``). ``n_settled = annotated + unmapped``; ``missing_xg`` is the
    subset of annotated entries whose evidence row has no xG. A fixture without
    a matching evidence row is counted as unmapped and never guessed.
    """
    now = _parse_dt(now) if now is not None else datetime.now(timezone.utc)

    n_settled = 0
    unmapped = 0
    missing_xg = 0
    items = []

    for item in join_settlements(ledger_rows):
        prediction = item["prediction"]
        settlement = item["settlement"]
        context = prediction.get("match_context") or {}
        league_id = _league_id(context.get("competition"))
        if not league_id:
            continue
        kickoff = _parse_dt(prediction["kickoff_at"])
        age_days = (now - kickoff).total_seconds() / 86400.0
        if not (0.0 <= age_days <= days):
            continue

        n_settled += 1
        pool = _league_team_pool(evidence, league_id)
        home_id = map_team_name(context.get("home_team"), pool)
        away_id = map_team_name(context.get("away_team"), pool)
        row = None
        if home_id is not None and away_id is not None:
            row = _match_evidence(evidence, league_id, home_id, away_id, kickoff)
        if row is None:
            unmapped += 1
            continue

        home_xg = row.get("home_xg")
        away_xg = row.get("away_xg")
        if home_xg is None or away_xg is None:
            missing_xg += 1
            home_xg = away_xg = None

        score = settlement.get("final_score")
        if not isinstance(score, dict):
            score = settlement.get("actual_score")
        if not isinstance(score, dict):
            score = None

        verdict, sentence = describe_result(
            home_xg, away_xg, settlement.get("actual_outcome"), score
        )
        items.append(
            {
                "match_id": prediction.get("match_id"),
                "kickoff_at": prediction.get("kickoff_at"),
                "home_zh": context.get("home_team"),
                "away_zh": context.get("away_team"),
                "actual_score": score,
                "home_xg": home_xg,
                "away_xg": away_xg,
                "verdict": verdict,
                "sentence": sentence,
            }
        )

    items.sort(key=lambda entry: _parse_dt(entry["kickoff_at"]), reverse=True)
    return {
        "meta": {
            # Wall-clock at generation, never taken from the data.
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "days": days,
            "counts": {
                "n_settled": n_settled,
                "annotated": len(items),
                "unmapped": unmapped,
                "missing_xg": missing_xg,
            },
        },
        "matches": items,
    }


# --------------------------------------------------------------------------- #
# upcoming: a factual xG-form line for a fixture that has not kicked off
# --------------------------------------------------------------------------- #
UPCOMING_LAST_N = 5


def build_upcoming_line(home_form, away_form):
    """One Chinese sentence stating each side's own recent xG form.

    Each side's sample size is written separately (never the smaller value
    forced onto both), so a reader sees exactly how many matches each average
    is built on. Facts only: no question words, no hedging, no advice.
    """
    home_n = home_form["n_raw"]
    away_n = away_form["n_raw"]
    return (
        f"主队近{home_n}场场均 xG {home_form['attack']:.1f} / 失 {home_form['defence']:.1f}（{home_n} 场）；"
        f"客队场均 xG {away_form['attack']:.1f} / 失 {away_form['defence']:.1f}（{away_n} 场）"
    )


def build_upcoming(resolved, evidence, now=None):
    """Describe each resolved-but-unplayed fixture via its teams' xG form.

    Reads the ``resolved`` list from fixture_identity (match_id, home_zh/away_zh,
    league_id, kickoff_at) and computes ``team_form`` for both sides with the
    kickoff as the cutoff. A fixture whose kickoff is not strictly in the future
    (``kickoff <= now``, or a missing kickoff) is skipped and counted in
    ``skipped_started`` — an already-started match is never described as
    upcoming. A fixture whose either side maps to fewer than 3 prior matches is
    skipped and counted in ``skipped_form``.
    """
    now = _parse_dt(now) if now is not None else datetime.now(timezone.utc)
    matches = []
    skipped_form = 0
    skipped_started = 0
    for item in resolved:
        league_id = item.get("league_id")
        kickoff = item.get("kickoff_at")
        if not kickoff or _parse_dt(kickoff) <= now:
            skipped_started += 1
            continue
        pool = _league_team_pool(evidence, league_id)
        home_id = map_team_name(item.get("home_zh"), pool)
        away_id = map_team_name(item.get("away_zh"), pool)
        home_form = (
            team_form(
                evidence, league_id, home_id, kickoff,
                last_n=UPCOMING_LAST_N, exclude_match_id=item.get("match_id"),
            )
            if home_id else None
        )
        away_form = (
            team_form(
                evidence, league_id, away_id, kickoff,
                last_n=UPCOMING_LAST_N, exclude_match_id=item.get("match_id"),
            )
            if away_id else None
        )
        if home_form is None or away_form is None:
            skipped_form += 1
            continue
        matches.append(
            {
                "match_id": item.get("match_id"),
                "kickoff_at": kickoff,
                "home_zh": item.get("home_zh"),
                "away_zh": item.get("away_zh"),
                "league_id": league_id,
                "home_form": {
                    "n": home_form["n_raw"],
                    "xg_for": round(home_form["attack"], 1),
                    "xg_against": round(home_form["defence"], 1),
                },
                "away_form": {
                    "n": away_form["n_raw"],
                    "xg_for": round(away_form["attack"], 1),
                    "xg_against": round(away_form["defence"], 1),
                },
                "line": build_upcoming_line(home_form, away_form),
            }
        )
    return {
        "meta": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "counts": {
                "resolved": len(resolved),
                "with_form": len(matches),
                "skipped_form": skipped_form,
                "skipped_started": skipped_started,
            },
        },
        "matches": matches,
    }


# --------------------------------------------------------------------------- #
# scoring helpers
# --------------------------------------------------------------------------- #
def _one_hot(actual):
    return {label: (1.0 if label == actual else 0.0) for label in LABELS}


def multiclass_brier(scored_rows):
    """Mean over rows of sum-of-squared-error across the three outcomes."""
    if not scored_rows:
        return None
    total = 0.0
    for probs, actual in scored_rows:
        target = _one_hot(actual)
        total += sum((probs[label] - target[label]) ** 2 for label in LABELS)
    return total / len(scored_rows)


def _argmax(probs):
    return max(LABELS, key=lambda label: probs[label])


def implied_from_prizes(prizes):
    """Normalised reciprocal implied probabilities from fixed decimal prizes."""
    if not isinstance(prizes, dict):
        return None
    try:
        decimals = [float(prizes[label]) for label in LABELS]
    except (KeyError, TypeError, ValueError):
        return None
    if any(value <= 0 for value in decimals):
        return None
    reciprocal = [1.0 / value for value in decimals]
    total = sum(reciprocal)
    return {label: reciprocal[i] / total for i, label in enumerate(LABELS)}


def _outcome_probs(prediction):
    """Ledger (market de-vig) probabilities as {label: float}, else None."""
    outcomes = prediction.get("outcomes")
    if not outcomes:
        return None
    try:
        return {item["label"]: float(item["probability"]) for item in outcomes}
    except (KeyError, TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# backtest
# --------------------------------------------------------------------------- #
def backtest(ledger_rows, evidence, days=60, now=None, blend=False):
    """Price every in-league settled fixture in the window and score it.

    Brier for the model and the market is computed on the *same* paired rows:
    fixtures that have both a model probability and a ledger market probability.
    The model's full-sample Brier is reported separately as ``brier_model_all``.
    A fixture whose ``actual_outcome`` is missing or not one of the three labels
    cannot be scored; it is counted in ``invalid_outcome`` and excluded.

    ``blend=True`` also sweeps BLEND_WEIGHTS: each weight mixes the model and
    market probabilities over the same paired rows and reports Brier + hit rate.
    """
    now = _parse_dt(now) if now is not None else datetime.now(timezone.utc)

    n_total = 0
    unmapped = 0
    unpriced = 0
    invalid_outcome = 0
    model_rows = []       # (probs, actual) scorable, full sample
    official_rows = []    # (probs, actual) where prizes are complete
    paired_rows = []      # (model_probs, market_probs, actual)
    hits = 0

    for item in join_settlements(ledger_rows):
        prediction = item["prediction"]
        settlement = item["settlement"]
        context = prediction.get("match_context") or {}
        league_id = _league_id(context.get("competition"))
        if not league_id:
            continue
        kickoff = _parse_dt(prediction["kickoff_at"])
        age_days = (now - kickoff).total_seconds() / 86400.0
        if not (0.0 <= age_days <= days):
            continue

        n_total += 1
        pool = _league_team_pool(evidence, league_id)
        home_id = map_team_name(context.get("home_team"), pool)
        away_id = map_team_name(context.get("away_team"), pool)
        if home_id is None or away_id is None:
            unmapped += 1
            continue

        priced = price_match(
            evidence, league_id, home_id, away_id, kickoff,
            match_id=prediction.get("match_id"),
        )
        if priced is None:
            unpriced += 1
            continue

        actual = settlement.get("actual_outcome")
        if actual not in LABELS:
            invalid_outcome += 1
            continue

        model_probs = {
            "home_win": priced["p_home"],
            "draw": priced["p_draw"],
            "away_win": priced["p_away"],
        }
        model_rows.append((model_probs, actual))
        if _argmax(model_probs) == actual:
            hits += 1

        market_probs = _outcome_probs(prediction)
        if market_probs is not None:
            paired_rows.append((model_probs, market_probs, actual))

        official_probs = implied_from_prizes(prediction.get("fixed_prizes"))
        if official_probs is not None:
            official_rows.append((official_probs, actual))

    n_priced = len(model_rows)
    paired_model_rows = [(model_probs, actual) for model_probs, _m, actual in paired_rows]
    paired_market_rows = [(market_probs, actual) for _mp, market_probs, actual in paired_rows]
    stats = {
        "days": days,
        "n_total": n_total,
        "n_priced": n_priced,
        "unmapped": unmapped,
        "unpriced": unpriced,
        "invalid_outcome": invalid_outcome,
        # Model vs market Brier on the identical paired sample.
        "brier_model": multiclass_brier(paired_model_rows),
        "brier_market": multiclass_brier(paired_market_rows),
        # Model full-sample Brier, reported separately.
        "brier_model_all": multiclass_brier(model_rows),
        "brier_official": multiclass_brier(official_rows),
        "n_market": len(paired_rows),
        "n_official": len(official_rows),
        "hit_rate": (hits / n_priced) if n_priced else None,
        "hit_n": n_priced,
        "n_paired": len(paired_rows),
        "blend": _blend_sweep(paired_rows) if blend else None,
    }
    return stats


def _blend_sweep(paired_rows):
    """Brier and hit rate for every model weight over the paired rows."""
    sweep = []
    for weight in BLEND_WEIGHTS:
        rows = [
            (
                {
                    label: (1.0 - weight) * market[label] + weight * model[label]
                    for label in LABELS
                },
                actual,
            )
            for model, market, actual in paired_rows
        ]
        n = len(rows)
        hits = sum(1 for probs, actual in rows if _argmax(probs) == actual)
        sweep.append(
            {
                "weight": weight,
                "n": n,
                "brier": multiclass_brier(rows),
                "hit_rate": (hits / n) if n else None,
            }
        )
    return sweep


# --------------------------------------------------------------------------- #
# IO helpers (CLI only)
# --------------------------------------------------------------------------- #
def load_evidence(path=EVIDENCE_PATH):
    return _load_jsonl(path)


def load_ledger(path=LEDGER_PATH):
    return _load_jsonl(path)


def _load_jsonl(path):
    rows = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _fmt(value):
    return "N/A" if value is None else f"{value:.4f}"


def _denominator(label, n):
    note = "（样本不足，仅供参考）" if n < 30 else ""
    return f"  {label} 分母 n={n}{note}"


def render_backtest(stats):
    lines = [
        f"独立 xG 回测（最近 {stats['days']} 天，仅 10 个联赛的已结算场次）",
        _denominator("联赛内已结算", stats["n_total"]),
        _denominator("成功定价", stats["n_priced"]),
        f"  unmapped（中文队名无法唯一映射到证据队伍）={stats['unmapped']}",
        f"  unpriced（映射成功但 form/baseline 不足）={stats['unpriced']}",
        f"  invalid_outcome（赛果缺失或非法，未计分）={stats['invalid_outcome']}",
        "",
        "Brier（越小越好，三分类平方和；模型与市场按同一批配对场次）",
        _denominator("xG 模型（配对）", stats["n_paired"]) + f"  Brier={_fmt(stats['brier_model'])}",
        _denominator("台账 outcomes（市场去水，配对）", stats["n_paired"]) + f"  Brier={_fmt(stats['brier_market'])}",
        _denominator("xG 模型（全样本）", stats["n_priced"]) + f"  Brier={_fmt(stats['brier_model_all'])}",
        _denominator("官方固定奖金反推", stats["n_official"]) + f"  Brier={_fmt(stats['brier_official'])}",
        f"  n_paired（模型与市场都有概率的场次）={stats['n_paired']}",
        "",
        _denominator("命中率（argmax==实际）", stats["hit_n"])
        + "  "
        + ("N/A" if stats["hit_rate"] is None else f"{stats['hit_rate'] * 100:.1f}%"),
    ]
    if stats.get("blend") is not None:
        lines.append("")
        lines.append(
            f"模型权重扫描（按模型与市场都有值的 {stats['n_paired']} 场，权重 0=纯市场）"
        )
        for item in stats["blend"]:
            hit = "N/A" if item["hit_rate"] is None else f"{item['hit_rate'] * 100:.1f}%"
            lines.append(
                f"  w={item['weight']:.2f}  Brier={_fmt(item['brier'])}  命中率={hit}"
            )
    return "\n".join(lines)


def _score_cell(actual_score):
    return _score_text(actual_score)


def _xg_cell(home_xg, away_xg):
    if home_xg is None or away_xg is None:
        return "N/A"
    return f"{home_xg:.1f}:{away_xg:.1f}"


def render_annotations(result):
    lines = [
        f"xG 过程复盘（最近 {result['meta']['days']} 天，仅 10 个联赛的已结算场次）",
        f"{'开赛时间':<26}{'主队':<12}{'客队':<12}{'比分':<8}{'xG':<14}判定",
    ]
    for item in result["matches"]:
        lines.append(
            f"{item['kickoff_at']:<26}"
            f"{(item['home_zh'] or '?'):<12}"
            f"{(item['away_zh'] or '?'):<12}"
            f"{_score_cell(item['actual_score']):<8}"
            f"{_xg_cell(item['home_xg'], item['away_xg']):<14}"
            f"{item['verdict']}"
        )
        lines.append(f"  {item['sentence']}")
    return "\n".join(lines)


def render_annotation_stats(result):
    counts = result["meta"]["counts"]
    return (
        f"n_settled={counts['n_settled']} annotated={counts['annotated']} "
        f"unmapped={counts['unmapped']} missing_xg={counts['missing_xg']}"
    )


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _cmd_backtest(args):
    ledger = load_ledger(args.ledger)
    evidence = load_evidence(args.evidence)
    stats = backtest(ledger, evidence, days=args.days, blend=args.blend)
    print(render_backtest(stats))
    return 0


def _cmd_annotate(args):
    ledger = load_ledger(args.ledger)
    evidence = load_evidence(args.evidence)
    result = annotate(ledger, evidence, days=args.days)
    _atomic_write_text(
        args.out, json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    )
    print(render_annotations(result))
    print(render_annotation_stats(result))
    return 0


def _cmd_upcoming(args):
    with open(args.source, encoding="utf-8") as handle:
        document = json.load(handle)
    resolved = document.get("resolved") or []
    evidence = load_evidence(args.evidence)
    result = build_upcoming(resolved, evidence)
    _atomic_write_text(
        args.out, json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    )
    counts = result["meta"]["counts"]
    print(
        f"resolved={counts['resolved']} with_form={counts['with_form']} "
        f"skipped_form={counts['skipped_form']} skipped_started={counts['skipped_started']}"
    )
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="xg_model", description="独立 xG 概率与回测（纸面研究）")
    parser.add_argument("--evidence", default=EVIDENCE_PATH, help="xG 证据 JSONL")
    sub = parser.add_subparsers(dest="command", required=True)

    backtest_parser = sub.add_parser("backtest", help="回测已结算场次")
    backtest_parser.add_argument("--days", type=int, default=60)
    backtest_parser.add_argument("--ledger", default=LEDGER_PATH)
    backtest_parser.add_argument("--evidence", default=EVIDENCE_PATH)
    backtest_parser.add_argument(
        "--blend", action="store_true", help="打印模型权重 0/0.25/0.4/0.5/0.6/0.75/1.0 的 Brier 与命中率"
    )
    backtest_parser.set_defaults(func=_cmd_backtest)

    annotate_parser = sub.add_parser("annotate", help="用 xG 复盘已结算场次（描述用途，不接入预测）")
    annotate_parser.add_argument("--days", type=int, default=14)
    annotate_parser.add_argument("--out", default=ANNOTATION_PATH)
    annotate_parser.add_argument("--ledger", default=LEDGER_PATH)
    annotate_parser.add_argument("--evidence", default=EVIDENCE_PATH)
    annotate_parser.set_defaults(func=_cmd_annotate)

    upcoming_parser = sub.add_parser("upcoming", help="为未开赛场次生成过程描述（描述用途，不接入预测）")
    upcoming_parser.add_argument("--from", dest="source", default="work/pitchapi_identity.json")
    upcoming_parser.add_argument("--out", default="work/xg_upcoming.json")
    upcoming_parser.add_argument("--evidence", default=EVIDENCE_PATH)
    upcoming_parser.set_defaults(func=_cmd_upcoming)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
