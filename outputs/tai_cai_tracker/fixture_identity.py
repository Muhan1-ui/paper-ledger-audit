"""Align China Sports Lottery fixtures to PitchAPI fixture ids.

Paper-only identity resolution used to feed later xG lookups. Does not touch
predictions, the ledger, pregame or xg_atomic.

Matching is by league + kickoff window + folded English team names only; the
Chinese names are mapped to English through football_team_names_zh and never
guessed (no pinyin, no invented names).
"""

import argparse
import difflib
import gzip
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from urllib.request import Request, urlopen

from football_team_names_zh import normalize_team

from outputs.tai_cai_tracker.atomicio import _atomic_write_text
from outputs.tai_cai_tracker.pitchapi_xg import BASE_URL, league_matches, load_api_key

LEDGER_PATH = "outputs/tai_cai_tracker/data/paper_ledger.jsonl"


def _reject_ledger_out(out):
    """Hard guard: --out may never be the append-only ledger (whole-file overwrite)."""
    real_out = os.path.realpath(out)
    ledger_real = os.path.realpath(LEDGER_PATH)
    if real_out == ledger_real or os.path.basename(real_out).endswith("paper_ledger.jsonl"):
        print(
            f"错误：--out 不能指向台账 {real_out}；台账只允许追加，绝不整文件替换。"
            "请换一个输出路径。",
            file=sys.stderr,
        )
        raise SystemExit(2)

# Human-confirmed Chinese -> English name mappings for teams absent from or
# misnamed in football_team_names_zh. Checked into the repo, not a runtime
# artifact; add an entry once and it applies to every later run.
OVERRIDES_PATH = os.path.join(os.path.dirname(__file__), "data", "team_alias_overrides.json")

# Each league fetch is retried this many total attempts, 2s apart, so a single
# dropped connection cannot silently blank out a whole league.
MAX_LEAGUE_RETRIES = 3
LEAGUE_RETRY_DELAY = 2.0

# Own pool fetch (pitchapi_xg is left untouched): a slow API read is capped at
# 12s so ten slow leagues cannot stall `match` for minutes, and the whole pool
# build is capped at 180s so total wall-clock is bounded no matter what.
FETCH_TIMEOUT = 12
FETCH_ATTEMPTS = 2          # one try plus one 2s-apart retry
FETCH_RETRY_DELAY = 2.0
POOL_BUDGET_SECONDS = 180
POOL_CACHE_TTL_MINUTES = 30
POOL_CACHE_PATH = "work/pitchapi_pool_cache.json"

# A fixture counts as "not started" only when its kickoff is still this many
# minutes away, so a match already under way (or at the boundary) is excluded.
STARTED_TOLERANCE_MINUTES = 5

# Chinese competition name -> PitchAPI league id. Every alias maps to the same id.
LEAGUE_MAP = {
    "欧冠": "l_0bfbkO",
    "欧洲冠军联赛": "l_0bfbkO",
    "冠军联赛": "l_0bfbkO",
    "欧洲冠军杯": "l_0bfbkO",
    "欧罗巴": "l_38d9HA",
    "欧联杯": "l_38d9HA",
    "欧罗巴联赛": "l_38d9HA",
    "欧洲联赛": "l_38d9HA",
    "欧协联": "l_2WZ2tt",
    "欧洲协会联赛": "l_2WZ2tt",
    "欧会杯": "l_2WZ2tt",
    "欧协杯": "l_2WZ2tt",
    "英超": "l_4WFCIZ",
    "英格兰超级联赛": "l_4WFCIZ",
    "英格兰超级": "l_4WFCIZ",
    "意甲": "l_0ALvwF",
    "意大利甲级联赛": "l_0ALvwF",
    "意大利甲级": "l_0ALvwF",
    "德甲": "l_1Isor4",
    "德国甲级联赛": "l_1Isor4",
    "德国甲级": "l_1Isor4",
    "法甲": "l_3FJFUl",
    "法国甲级联赛": "l_3FJFUl",
    "法国甲级": "l_3FJFUl",
    "英冠": "l_4DWyTT",
    "英格兰冠军联赛": "l_4DWyTT",
    "英格兰冠军": "l_4DWyTT",
    "葡超": "l_4QexZg",
    "葡萄牙超级联赛": "l_4QexZg",
    "葡萄牙超级": "l_4QexZg",
    "土超": "l_0S1uaf",
    "土耳其超级联赛": "l_0S1uaf",
    "土耳其超级": "l_0S1uaf",
}

# Canonical display name per league id: first Chinese alias wins.
_LEAGUE_NAMES = {}
for _zh, _lid in LEAGUE_MAP.items():
    _LEAGUE_NAMES.setdefault(_lid, _zh)

# Special letters NFKD does not split; map them before normalisation.
_SPECIAL = {"ø": "o", "ß": "ss", "æ": "ae", "ł": "l", "ş": "s", "ğ": "g", "ı": "i"}

# Club words stripped from the start/end of a name. "club" is only stripped at
# the end so "Club Brugge KV" folds to "clubbrugge" rather than "brugge".
_PREFIX_CLUB = {
    "fc", "cf", "afc", "ac", "sc", "ss", "as", "sk", "if", "bk", "fk",
    "calcio", "kv", "sv", "vfl", "vfb", "tsg", "1899", "1900", "1",
}
_SUFFIX_CLUB = _PREFIX_CLUB | {"club"}


def fold_name(name):
    """Lowercase, drop accents/special letters and leading/trailing club words.

    Keeps only a-z0-9 so punctuation (., /, -) never blocks a match.
    """
    text = str(name or "").lower()
    for special, plain in _SPECIAL.items():
        text = text.replace(special, plain)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    tokens = re.findall(r"[a-z0-9]+", text)
    while tokens and tokens[0] in _PREFIX_CLUB:
        tokens.pop(0)
    while tokens and tokens[-1] in _SUFFIX_CLUB:
        tokens.pop()
    return "".join(tokens)


def _initials(name):
    """First letter of each word, lowercased: 'Queens Park Rangers' -> 'qpr'."""
    text = str(name or "").lower()
    for special, plain in _SPECIAL.items():
        text = text.replace(special, plain)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    words = re.findall(r"[a-z0-9]+", text)
    return "".join(word[0] for word in words)


def _load_overrides(path=OVERRIDES_PATH):
    """zh -> [en, ...] from team_alias_overrides.json; {} when absent/unreadable."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    result = {}
    for row in data.get("overrides") or []:
        zh = (row.get("zh") or "").strip()
        if not zh:
            continue
        result.setdefault(zh, [])
        result[zh].extend(name for name in row.get("en") or [] if name)
    return result


_OVERRIDES = _load_overrides()


def english_candidates(zh):
    """English name + aliases for a Chinese team; override table takes priority.

    When the override table has an entry it is authoritative: only the override
    names are returned, never merged with the dictionary name/aliases (a wrong
    dictionary alias could otherwise reach 1.0 and mis-match).
    """
    override_names = _OVERRIDES.get(zh)
    if override_names:
        names = list(override_names)
    else:
        names = []
        info = normalize_team(zh)
        if info:
            names.append(info.get("name"))
            names.extend(info.get("aliases") or [])
    seen = set()
    result = []
    for item in names:
        if not item or not re.search(r"[A-Za-z]", item):
            continue
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result


def pair_score(zh_team, en_team):
    """Similarity between a Chinese team and one English name, in [0, 1].

    Exact fold -> 1.0; full-name initials equal a candidate acronym (QPR) ->
    0.95; one is a word-initial prefix / containment of the other with the
    shorter side >= 4 chars -> 0.9; otherwise the difflib ratio. Best value over
    all candidate names.
    """
    target = fold_name(en_team)
    initials = _initials(en_team)
    best = 0.0
    for candidate in english_candidates(zh_team):
        folded = fold_name(candidate)
        if not folded:
            continue
        if folded == target:
            return 1.0
        if initials and initials == folded:
            best = max(best, 0.95)
        elif min(len(folded), len(target)) >= 4 and (
            target.startswith(folded) or folded.startswith(target)
        ):
            best = max(best, 0.9)
        elif (folded in target or target in folded) and min(len(folded), len(target)) >= 4:
            best = max(best, 0.9)
        else:
            best = max(best, difflib.SequenceMatcher(None, folded, target).ratio())
    return best


def _league_id(competition_zh):
    return LEAGUE_MAP.get((competition_zh or "").strip())


def _pending(item, reason, nearest_candidates=None, **extra):
    kickoff = item.get("kickoff_at")
    row = {
        "match_id": item["match_id"],
        "home_zh": item["home_zh"],
        "away_zh": item["away_zh"],
        "competition_zh": item.get("competition_zh"),
        "reason": reason,
        "kickoff_at": kickoff.isoformat() if hasattr(kickoff, "isoformat") else None,
        "nearest_candidates": nearest_candidates or [],
    }
    row.update(extra)
    return row


def _nearest(entries, kickoff, limit=3):
    """Up to `limit` pool entries closest in time, with English names and time."""
    ranked = sorted(entries, key=lambda entry: abs(entry["kickoff"] - kickoff))
    return [
        {
            "fixture_id": entry.get("id"),
            "home_en": entry["home_en"],
            "away_en": entry["away_en"],
            "kickoff": entry["kickoff"].isoformat(),
        }
        for entry in ranked[:limit]
    ]


def match_fixtures(ours, pool, tolerance_min=30, accept=0.85, margin=0.15,
                   stale_leagues=None):
    """Resolve our fixtures against the PitchAPI pool.

    A candidate must match BOTH sides independently under one home/away
    assignment: each side score must reach `accept` (equivalent to the min of the
    two sides >= accept), so 1.00 on one side and 0.72 on the other cannot pass.

    Home/away direction is never guessed:
      * forward assignment usable -> resolved;
      * only the reverse assignment usable (lottery home/away is opposite
        PitchAPI) -> pending home_away_conflict, never auto-resolved: this is
        most likely another leg or the wrong fixture;
      * both assignments usable -> pending ambiguous.

    Usable candidates are ranked by their usable-direction min score; the best
    must lead the runner-up by >= margin or the fixture is pending ambiguous.

    A league that only served a stale cache this round is a lead, not evidence,
    so all its fixtures are pending cache_stale_league.

    Anything unresolved becomes pending with a concrete reason.
    """
    resolved, pending = [], []
    tolerance = timedelta(minutes=tolerance_min)
    stale_leagues = set(stale_leagues or ())

    for item in ours:
        kickoff = item.get("kickoff_at")
        if not isinstance(kickoff, datetime) or kickoff.tzinfo is None:
            pending.append(_pending(item, "invalid_kickoff"))
            continue

        league_id = _league_id(item.get("competition_zh"))
        league_entries = []
        candidates = []
        if league_id is not None:
            league_entries = [
                entry for entry in pool if entry.get("league_id") == league_id
            ]
            candidates = [
                entry
                for entry in league_entries
                if isinstance(entry.get("kickoff"), datetime)
                and entry["kickoff"].tzinfo is not None
                and abs(entry["kickoff"] - kickoff) <= tolerance
            ]
        if league_id in stale_leagues:
            pending.append(
                _pending(
                    item, "cache_stale_league",
                    nearest_candidates=_nearest(candidates or league_entries, kickoff),
                )
            )
            continue
        if not candidates:
            pending.append(
                _pending(
                    item, "no_time_candidates",
                    nearest_candidates=_nearest(league_entries, kickoff),
                )
            )
            continue
        nearest = _nearest(candidates, kickoff)
        if not english_candidates(item["home_zh"]) or not english_candidates(item["away_zh"]):
            pending.append(
                _pending(item, "team_name_missing", nearest_candidates=nearest)
            )
            continue

        usable = []  # (min_score, kind, entry); kind in {"forward","reverse","both"}
        best_seen = 0.0
        for entry in candidates:
            if not entry.get("id"):
                continue  # a null fixture_id can never be a useful resolution
            forward_sides = (
                pair_score(item["home_zh"], entry["home_en"]),
                pair_score(item["away_zh"], entry["away_en"]),
            )
            reverse_sides = (
                pair_score(item["home_zh"], entry["away_en"]),
                pair_score(item["away_zh"], entry["home_en"]),
            )
            forward_min = min(forward_sides)
            reverse_min = min(reverse_sides)
            best_seen = max(best_seen, forward_min, reverse_min)
            forward_ok = forward_min >= accept
            reverse_ok = reverse_min >= accept
            if forward_ok and reverse_ok:
                usable.append((max(forward_min, reverse_min), "both", entry))
            elif forward_ok:
                usable.append((forward_min, "forward", entry))
            elif reverse_ok:
                usable.append((reverse_min, "reverse", entry))

        if not usable:
            pending.append(
                _pending(item, "low_score", nearest_candidates=nearest,
                         score=round(best_seen, 4))
            )
            continue

        usable.sort(key=lambda row: row[0], reverse=True)
        best_score, best_kind, best_entry = usable[0]
        runner_up = usable[1][0] if len(usable) > 1 else 0.0

        if best_kind == "both":
            pending.append(
                _pending(item, "ambiguous", nearest_candidates=nearest,
                         score=round(best_score, 4), runner_up=round(runner_up, 4))
            )
            continue
        if best_kind == "reverse":
            pending.append(
                _pending(item, "home_away_conflict", nearest_candidates=nearest,
                         score=round(best_score, 4))
            )
            continue
        if best_score - runner_up < margin:
            pending.append(
                _pending(
                    item,
                    "ambiguous",
                    nearest_candidates=nearest,
                    score=round(best_score, 4),
                    runner_up=round(runner_up, 4),
                )
            )
            continue

        resolved.append(
            {
                "match_id": item["match_id"],
                "home_zh": item["home_zh"],
                "away_zh": item["away_zh"],
                "competition_zh": item.get("competition_zh"),
                "league_id": league_id,
                "fixture_id": best_entry.get("id"),
                "kickoff_at": kickoff.isoformat(),
                "matched_home_en": best_entry["home_en"],
                "matched_away_en": best_entry["away_en"],
                "fixture_home_en": best_entry["home_en"],
                "fixture_away_en": best_entry["away_en"],
                "home_away_swapped": False,
                "confidence": round(best_score, 4),
            }
        )

    return resolved, pending


def _load_ours(date, include_started=False, now=None, skipped=None):
    """Ledger predictions with kickoff on/after date and still before kickoff.

    `date` only bounds the earliest day to consider; "not started" is decided
    by comparing kickoff against now + STARTED_TOLERANCE_MINUTES, so matches
    that already kicked off earlier the same day are dropped by default.

    Malformed predictions are never silently dropped: each is appended to
    `skipped` as (line_number, reason) so the caller can report them.
    """
    if skipped is None:
        skipped = []
    now = now or datetime.now(timezone.utc)
    cutoff = now + timedelta(minutes=STARTED_TOLERANCE_MINUTES)
    ours = []
    seen = set()
    with open(LEDGER_PATH, encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                skipped.append((line_no, "bad_json"))
                continue
            if not isinstance(record, dict):
                skipped.append((line_no, "not_object"))
                continue
            if record.get("record_type") != "prediction":
                continue
            raw_kickoff = record.get("kickoff_at")
            if not raw_kickoff:
                skipped.append((line_no, "missing_kickoff"))
                continue
            try:
                kickoff = datetime.fromisoformat(raw_kickoff)
            except (ValueError, TypeError):
                skipped.append((line_no, "bad_kickoff"))
                continue
            if kickoff.tzinfo is None:
                kickoff = kickoff.replace(tzinfo=timezone.utc)
            if kickoff.date() < date:
                continue
            if not include_started and kickoff <= cutoff:
                continue
            key = (record.get("match_id"), raw_kickoff)
            if key in seen:
                continue
            context = record.get("match_context") or {}
            home = context.get("home_team")
            away = context.get("away_team")
            if not home or not away:
                skipped.append((line_no, "missing_team"))
                continue
            seen.add(key)
            ours.append(
                {
                    "match_id": record.get("match_id"),
                    "home_zh": home,
                    "away_zh": away,
                    "kickoff_at": kickoff,
                    "competition_zh": context.get("competition"),
                }
            )
    return ours


def _fetch_league_matches(league_id, season, api_key, retries=MAX_LEAGUE_RETRIES):
    """league_matches with retry; re-raises the last error after `retries` tries."""
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            return league_matches(league_id, season, "upcoming", api_key)
        except (ValueError, OSError) as error:
            last_error = error
            if attempt < retries:
                time.sleep(LEAGUE_RETRY_DELAY)
    raise last_error


def _fetch_league_raw(league_id, season, api_key):
    """One league's upcoming matches via urlopen with a hard 12s read timeout.

    Independent of pitchapi_xg so a slow API cannot inherit its 30s timeout.
    """
    path = f"/v1/leagues/{league_id}/matches?season={quote(season, safe='')}&status=upcoming"
    url = BASE_URL + path
    last_error = None
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            request = Request(
                url,
                headers={"X-API-KEY": api_key, "Accept": "application/json"},
                method="GET",
            )
            with urlopen(request, timeout=FETCH_TIMEOUT) as response:
                raw = response.read()
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("payload is not a JSON object")
            if payload.get("error"):
                raise ValueError(f"api error: {payload['error']}")
            data = payload.get("data")
            if not isinstance(data, dict):
                raise ValueError("data field missing or not an object")
            if data.get("error"):
                raise ValueError(f"api error: {data['error']}")
            matches = data.get("matches")
            if not isinstance(matches, list):
                raise ValueError("matches list missing")
            return matches
        except (OSError, ValueError) as error:
            last_error = error
            if attempt < FETCH_ATTEMPTS:
                time.sleep(FETCH_RETRY_DELAY)
    raise last_error


def _parse_matches(matches, league_id):
    """Validate raw API matches -> (pool entries, valid raw rows, invalid count).

    A row is invalid (skipped and counted, never cached, never pooled) when it
    is not an object, lacks a fixture id, has a missing/unparseable kickoff or
    one without a timezone, or lacks a home/away name. Keeping invalid rows out
    of the pool also stops match_fixtures from ever touching a bad kickoff.
    """
    rows, valid_raw, invalid = [], [], 0
    for match in matches or []:
        if not isinstance(match, dict):
            invalid += 1
            continue
        fixture_id = match.get("id")
        raw_kickoff = match.get("time_utc")
        kickoff = None
        if raw_kickoff:
            try:
                kickoff = datetime.fromisoformat(str(raw_kickoff).replace("Z", "+00:00"))
            except (ValueError, TypeError):
                kickoff = None
        home = (match.get("home_team") or {}).get("name")
        away = (match.get("away_team") or {}).get("name")
        if not fixture_id or kickoff is None or kickoff.tzinfo is None or not home or not away:
            invalid += 1
            continue
        valid_raw.append(match)
        rows.append(
            {
                "id": fixture_id,
                "league_id": league_id,
                "kickoff": kickoff,
                "home_en": home,
                "away_en": away,
            }
        )
    return rows, valid_raw, invalid


def _league_label(league_id):
    return _LEAGUE_NAMES.get(league_id, league_id)


def _utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


def _cache_is_fresh(entry, max_age_minutes):
    try:
        fetched = datetime.fromisoformat(entry["fetched_at"])
    except (KeyError, TypeError, ValueError):
        return False
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - fetched <= timedelta(minutes=max_age_minutes)


def _load_cache(cache_path):
    """{key: {fetched_at, matches}}; {} when the file is absent or unreadable."""
    try:
        with open(cache_path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    entries = data.get("entries") if isinstance(data, dict) else None
    return entries if isinstance(entries, dict) else {}


def _save_cache(cache_path, entries):
    """Best-effort: a cache write failure must never abort a match run."""
    try:
        _atomic_write_text(
            cache_path, json.dumps({"entries": entries}, ensure_ascii=False, indent=2) + "\n"
        )
    except OSError:
        pass


def _load_pool_cached(
    season,
    api_key,
    *,
    loader=None,
    use_cache=True,
    max_age_minutes=POOL_CACHE_TTL_MINUTES,
    budget_seconds=POOL_BUDGET_SECONDS,
    cache_path=POOL_CACHE_PATH,
    clock=None,
):
    """Build the league pool with caching, a total time budget and progress lines.

    Returns a dict with pool / leagues_failed / leagues_stale /
    leagues_budget_exhausted. A failed or over-budget league never aborts the
    run: it falls back to fresh-or-stale cache, else is recorded and skipped.
    """
    loader = loader or _fetch_league_raw
    clock = clock or time.monotonic
    entries = _load_cache(cache_path) if use_cache else {}
    pool, failed, stale, over_budget = [], [], [], []
    deadline = clock() + budget_seconds
    dirty = False

    for league_id in dict.fromkeys(LEAGUE_MAP.values()):
        key = f"{league_id}|{season}"
        label = _league_label(league_id)
        entry = entries.get(key)
        cached_matches = entry.get("matches") if isinstance(entry, dict) else None
        fresh = False
        elapsed = 0.0

        if use_cache and entry and _cache_is_fresh(entry, max_age_minutes):
            matches = cached_matches
            print(f"league {label}: {len(matches or [])} 场 (cache hit)", flush=True)
        elif clock() >= deadline:
            over_budget.append(league_id)
            if cached_matches is not None:
                matches = cached_matches
                stale.append(league_id)
                print(
                    f"league {label}: {len(cached_matches)} 场 "
                    "(budget_exhausted, stale cache used)",
                    flush=True,
                )
            else:
                print(f"league {label}: FAILED BudgetExhausted (budget_exhausted)", flush=True)
                continue
        else:
            started = clock()
            try:
                matches = loader(league_id, season, api_key)
            except Exception as error:  # any single league failure stays local
                if cached_matches is not None:
                    matches = cached_matches
                    stale.append(league_id)
                    print(
                        f"league {label}: FAILED {type(error).__name__} (stale cache used)",
                        flush=True,
                    )
                else:
                    failed.append(league_id)
                    print(f"league {label}: FAILED {type(error).__name__}", flush=True)
                    continue
            else:
                elapsed = clock() - started
                fresh = True

        rows, valid_raw, invalid = _parse_matches(matches, league_id)
        if fresh:
            # Only validated rows reach the cache; a bad row is never persisted.
            entries[key] = {"fetched_at": _utc_now_iso(), "matches": valid_raw}
            dirty = True
            print(
                f"league {label}: {len(valid_raw)} 场 (cache miss, {elapsed:.1f}s)",
                flush=True,
            )
        if invalid:
            print(f"league {label}: invalid_rows={invalid} (skipped)", flush=True)
        pool.extend(rows)

    if dirty:
        _save_cache(cache_path, entries)
    return {
        "pool": pool,
        "leagues_failed": failed,
        "leagues_stale": stale,
        "leagues_budget_exhausted": over_budget,
    }


def _load_pool(season, api_key):
    """Legacy 2-tuple pool loader (retry via pitchapi_xg, no cache); kept for callers."""
    result = _load_pool_cached(
        season, api_key,
        loader=lambda lid, season_, key: _fetch_league_matches(lid, season_, key),
        use_cache=False,
    )
    return result["pool"], result["leagues_failed"]


def _cmd_match(args):
    _reject_ledger_out(args.out)
    date = datetime.strptime(args.date, "%Y-%m-%d").date()
    ledger_skipped = []
    ours = _load_ours(date, include_started=args.include_started, skipped=ledger_skipped)
    api_key = load_api_key()
    pool_result = _load_pool_cached(
        args.season,
        api_key,
        loader=_fetch_league_raw,
        use_cache=not args.no_cache,
        max_age_minutes=args.max_age_minutes,
    )
    pool = pool_result["pool"]
    leagues_failed = pool_result["leagues_failed"]
    leagues_stale = pool_result["leagues_stale"]
    leagues_budget_exhausted = pool_result["leagues_budget_exhausted"]
    resolved, pending = match_fixtures(
        ours, pool, tolerance_min=args.tolerance, stale_leagues=set(leagues_stale)
    )

    by_reason = {}
    for row in pending:
        by_reason[row["reason"]] = by_reason.get(row["reason"], 0) + 1
    print(f"total={len(ours)} resolved={len(resolved)} pending={len(pending)}")
    print(f"ledger_skipped={len(ledger_skipped)}")
    for line_no, reason in ledger_skipped[:5]:
        print(f"  ledger line {line_no}: {reason}")
    print(f"leagues_failed={leagues_failed}")
    print(f"leagues_stale={leagues_stale}")
    if leagues_budget_exhausted:
        print(f"leagues_budget_exhausted={leagues_budget_exhausted}")
    if by_reason:
        print("pending_by_reason=" + ", ".join(f"{k}:{v}" for k, v in sorted(by_reason.items())))
    for row in resolved:
        swapped = " (主客互换)" if row.get("home_away_swapped") else ""
        print(
            f"✔ {row['match_id']} {row['home_zh']} vs {row['away_zh']} -> "
            f"[{row['competition_zh']}] {row['matched_home_en']} vs "
            f"{row['matched_away_en']} ({row['confidence']:.2f}){swapped}"
        )
    for row in pending:
        print(f"… {row['match_id']} {row['home_zh']} vs {row['away_zh']} ({row['reason']})")

    document = {
        "meta": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "date": args.date,
            "tolerance": args.tolerance,
            "counts": {
                "total": len(ours),
                "resolved": len(resolved),
                "pending": len(pending),
                "pending_by_reason": by_reason,
                "ledger_skipped": len(ledger_skipped),
            },
            "leagues_failed": leagues_failed,
            "leagues_stale": leagues_stale,
            "leagues_budget_exhausted": leagues_budget_exhausted,
        },
        "resolved": resolved,
        "pending": pending,
    }
    _atomic_write_text(args.out, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    print(f"wrote {args.out}")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Align lottery fixtures to PitchAPI fixture ids (paper only)."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    match = subparsers.add_parser("match", help="resolve ledger fixtures to PitchAPI ids")
    match.add_argument("--date", required=True, help="YYYY-MM-DD")
    match.add_argument(
        "--include-started", action="store_true",
        help="also list fixtures whose kickoff has already passed (debugging)",
    )
    match.add_argument("--tolerance", type=int, default=30, help="kickoff window in minutes")
    match.add_argument("--season", default="2026/2027")
    match.add_argument("--out", default="work/pitchapi_identity.json")
    match.add_argument(
        "--max-age-minutes", type=int, default=POOL_CACHE_TTL_MINUTES,
        help="reuse a cached league pool younger than this many minutes",
    )
    match.add_argument(
        "--no-cache", action="store_true", help="ignore the league pool cache and refetch"
    )
    match.set_defaults(func=_cmd_match)

    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
