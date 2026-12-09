"""Per-team xG strength table from PitchAPI.

Collects finished-match expected goals per team for one or more leagues and
aggregates them into a JSON strength table. Paper data only; this module does
not touch predictions, the ledger, pregame or the CLI.

The PitchAPI returns intermittently empty bodies (HTTP 200, 0 bytes) and the
same xG item twice (in "Expected goals (xG)" and "Top stats" groups), so calls
retry on empty payloads and stats parsing de-duplicates by item key.
"""

import argparse
import gzip
import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, build_opener

from outputs.tai_cai_tracker.atomicio import _atomic_write_text

BASE_URL = "https://api.pitchapi.dev"
ENV_FILE = "C:/Users/User/taicai-daily/.env.local"
MAX_RETRIES = 5
LEDGER_PATH = "outputs/tai_cai_tracker/data/paper_ledger.jsonl"
STATS_CACHE_PATH = "work/pitchapi_stats_cache.json"
LEAGUE_CACHE_PATH = "work/xg_league_cache.json"
CACHE_STATES = ("ok", "no_xg", "invalid")

# Process-local counters so a build can report real request count and quota.
_REQUEST_COUNT = 0
_LAST_QUOTA = {}
_STATS_FETCH_COUNT = 0
_STATS_CACHE_HIT_COUNT = 0
_LEAGUE_FETCH_COUNT = 0
_LEAGUE_CACHE_HIT_COUNT = 0


class _EmptyPayload(Exception):
    """Raised when the API answers with an empty body or empty data."""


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


def load_api_key(env_path=ENV_FILE):
    """Environment PITCHAPI_KEY first, then ENV_FILE; SystemExit when missing."""
    key = os.environ.get("PITCHAPI_KEY")
    if key and key.strip():
        return key.strip()
    try:
        with open(env_path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, _, value = line.partition("=")
                if name.strip() == "PITCHAPI_KEY":
                    value = value.strip().strip('"').strip("'")
                    if value:
                        return value
    except FileNotFoundError:
        raise SystemExit("PITCHAPI_KEY not set and env file missing: " + env_path)
    raise SystemExit("PITCHAPI_KEY missing from " + env_path)


def _quota_from_headers(headers):
    quota = {}
    for header, name in (
        ("X-Quota-Limit", "quota_limit"),
        ("X-Quota-Remaining", "quota_remaining"),
        ("X-Quota-Reset", "quota_reset"),
    ):
        value = headers.get(header) if headers is not None else None
        if value is None:
            continue
        try:
            value = int(value)
        except (TypeError, ValueError):
            pass
        quota[name] = value
    return quota


def _retry_after_seconds(headers, default):
    value = headers.get("Retry-After") if headers is not None else None
    if value is None:
        return default
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return default


def _http_error_message(error):
    try:
        raw = error.read()
        body = json.loads(raw.decode("utf-8"))
        for key in ("message", "detail", "error"):
            if isinstance(body, dict) and body.get(key):
                return str(body[key])
    except Exception:
        pass
    reason = getattr(error, "reason", "")
    return str(reason or "")


def _get_json(path, api_key, opener=None):
    """GET BASE_URL+path, retrying empty/429/5xx; return (payload, quota_dict)."""
    global _REQUEST_COUNT, _LAST_QUOTA
    url = BASE_URL + path
    opener = opener or build_opener()
    attempts = 0
    while True:
        attempts += 1
        request = Request(
            url,
            headers={"X-API-KEY": api_key, "Accept": "application/json"},
            method="GET",
        )
        try:
            _REQUEST_COUNT += 1
            with opener.open(request, timeout=30) as response:
                raw = response.read()
                quota = _quota_from_headers(getattr(response, "headers", None))
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            if not raw.strip():
                raise _EmptyPayload("empty body")
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise _EmptyPayload("unparseable body")
            data = payload.get("data") if isinstance(payload, dict) else None
            if data is None or (hasattr(data, "__len__") and len(data) == 0):
                raise _EmptyPayload("empty data")
            _LAST_QUOTA = quota
            return payload, quota
        except _EmptyPayload:
            if attempts > MAX_RETRIES:
                raise ValueError(
                    f"PitchAPI {path}: empty response after {MAX_RETRIES} retries"
                )
            time.sleep(2)
        except HTTPError as error:
            if error.code == 429:
                if attempts > MAX_RETRIES:
                    raise ValueError(
                        f"PitchAPI {path}: 429 after {MAX_RETRIES} retries"
                    )
                time.sleep(_retry_after_seconds(error.headers, 2))
            elif 500 <= error.code < 600:
                if attempts > MAX_RETRIES:
                    raise ValueError(
                        f"PitchAPI {path}: {error.code} after {MAX_RETRIES} retries"
                    )
                time.sleep(min(2 ** attempts, 30))
            else:
                raise ValueError(
                    f"PitchAPI {path}: HTTP {error.code} {_http_error_message(error)}"
                )
        except (URLError, TimeoutError) as error:
            # Transient TLS/handshake timeouts hit this endpoint intermittently.
            if attempts > MAX_RETRIES:
                raise ValueError(
                    f"PitchAPI {path}: network error after {MAX_RETRIES} retries: {error}"
                )
            time.sleep(min(2 ** attempts, 30))


def _league_payload(league_id, season, status, api_key, opener):
    path = f"/v1/leagues/{league_id}/matches?season={quote(season, safe='')}&status={status}"
    payload, _ = _get_json(path, api_key, opener)
    return payload.get("data") or {}


def league_matches(league_id, season, status="all", api_key=None, opener=None):
    """Return matches[] for a league/season."""
    return _league_payload(league_id, season, status, api_key, opener).get("matches") or []


def _to_float(value):
    """Parse a positive finite float; None for missing/NaN/Infinity/negative."""
    if value is None:
        return None
    try:
        result = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result) or result < 0:
        return None
    return result


def _load_stats_cache(path):
    """Read the per-match stats cache; a missing/corrupt file starts empty."""
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except (FileNotFoundError, ValueError, OSError):
        return {"entries": {}}
    entries = document.get("entries") if isinstance(document, dict) else None
    if not isinstance(entries, dict):
        return {"entries": {}}
    return {"entries": entries}


def _save_stats_cache(path, document):
    """Atomically persist the whole cache; called after every fetched match."""
    _atomic_write_text(
        path, json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    )


def _load_league_cache(path):
    """Read the league schedule cache; a missing/corrupt file starts empty."""
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except (FileNotFoundError, ValueError, OSError):
        return {"entries": {}}
    entries = document.get("entries") if isinstance(document, dict) else None
    if not isinstance(entries, dict):
        return {"entries": {}}
    return {"entries": entries}


def _save_league_cache(path, document):
    """Atomically persist the league schedule cache."""
    _atomic_write_text(
        path, json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    )


def _cached_league(entry, max_age_minutes):
    """Return (name, matches) for a fresh cache entry, else None."""
    if not isinstance(entry, dict):
        return None
    fetched_at = _parse_kickoff(entry.get("fetched_at"))
    if fetched_at is None:
        return None
    if datetime.now(timezone.utc) - fetched_at > timedelta(minutes=max_age_minutes):
        return None
    matches = entry.get("matches")
    if not isinstance(matches, list):
        return None
    return entry.get("name"), matches


def _cached_xg(entry):
    """Return (status, home_xg, away_xg) for a usable cache entry, else None."""
    if not isinstance(entry, dict):
        return None
    status = entry.get("status")
    if status not in CACHE_STATES:
        return None
    if status == "ok":
        home_xg = _to_float(entry.get("home_xg"))
        away_xg = _to_float(entry.get("away_xg"))
        if home_xg is None or away_xg is None:
            return None
        return status, home_xg, away_xg
    return status, None, None


def match_team_xg(match_id, api_key=None, opener=None):
    """Home/away xG from the All period only; missing values stay None.

    An item only counts when BOTH sides parse as positive finite floats, so a
    duplicate whose first copy has a missing side cannot shadow a later full one.
    """
    payload, _ = _get_json(f"/v1/matches/{match_id}/stats", api_key, opener)
    periods = (payload.get("data") or {}).get("periods") or []
    for period in periods:
        if period.get("period") != "All":
            continue
        for group in period.get("groups") or []:
            for item in group.get("items") or []:
                if item.get("key") != "expected_goals":
                    continue
                home_xg = _to_float(item.get("home"))
                away_xg = _to_float(item.get("away"))
                if home_xg is not None and away_xg is not None:
                    return {"home_xg": home_xg, "away_xg": away_xg}
    return {"home_xg": None, "away_xg": None}


def _new_team(league_id, team_id, name):
    return {
        "league_id": league_id,
        "team_id": team_id,
        "name": name,
        "n_matches": 0,
        "xg_for": 0.0,
        "xg_against": 0.0,
        "home_matches": 0,
        "home_xg_for": 0.0,
        "home_xg_against": 0.0,
        "away_matches": 0,
        "away_xg_for": 0.0,
        "away_xg_against": 0.0,
    }


def _ratio(total, count):
    """Per-match average; None when the sample count is zero (never 0)."""
    if not count:
        return None
    return total / count


def _round_row(row):
    """Add per-match averages from totals, then round every float to 4 places."""
    result = dict(row)
    result["xg_for_per_match"] = _ratio(row["xg_for"], row["n_matches"])
    result["xg_against_per_match"] = _ratio(row["xg_against"], row["n_matches"])
    result["home_xg_for_per_match"] = _ratio(row["home_xg_for"], row["home_matches"])
    result["home_xg_against_per_match"] = _ratio(row["home_xg_against"], row["home_matches"])
    result["away_xg_for_per_match"] = _ratio(row["away_xg_for"], row["away_matches"])
    result["away_xg_against_per_match"] = _ratio(row["away_xg_against"], row["away_matches"])
    for key, value in list(result.items()):
        if isinstance(value, float):
            result[key] = round(value, 4)
    return result


def _load_evidence(path):
    """Read an existing evidence JSONL into {match_id: row}; bad lines are skipped."""
    rows = {}
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                match_id = row.get("match_id") if isinstance(row, dict) else None
                if match_id:
                    rows[str(match_id)] = row
    except FileNotFoundError:
        pass
    return rows


def _evidence_sort_key(row):
    """Ascending by kickoff_utc; unparseable kickoffs sort first."""
    return _parse_kickoff(row.get("kickoff_utc")) or datetime(1970, 1, 1, tzinfo=timezone.utc)


def build_strength(league_ids, season, out_path, api_key=None, limit=None, opener=None,
                   cache_path=STATS_CACHE_PATH, refresh_stats=False, evidence_out=None,
                   league_cache_path=None, max_age_minutes=360, refresh_leagues=False,
                   offline=False):
    """Aggregate finished-match xG per team and write the strength JSON.

    Per-match xG is memoised in ``cache_path``: a usable entry (ok/no_xg/invalid)
    skips the stats request entirely, and each fetched match is written back at
    once so an interrupted long run resumes from where it stopped. The league
    schedule list is memoised in ``league_cache_path`` for ``max_age_minutes``.
    ``offline`` sends no stats requests at all and leaves cache-missing matches
    uncounted (reported as ``stats_missing_offline``).
    """
    global _STATS_FETCH_COUNT, _STATS_CACHE_HIT_COUNT
    global _LEAGUE_FETCH_COUNT, _LEAGUE_CACHE_HIT_COUNT
    _reject_ledger_out(out_path)
    if league_cache_path is None:
        league_cache_path = os.path.join(
            os.path.dirname(cache_path) or ".", os.path.basename(LEAGUE_CACHE_PATH)
        )
    cache = _load_stats_cache(cache_path)
    league_cache = _load_league_cache(league_cache_path)
    teams = {}
    leagues_meta = {}
    stats_missing_offline = 0
    # Pre-read evidence so appended rows are deduped by match_id across runs.
    if evidence_out:
        merged_evidence = _load_evidence(evidence_out)
        evidence_seen = set(merged_evidence)
    else:
        merged_evidence = {}
        evidence_seen = set()
    for league_id in league_ids:
        request_start = _REQUEST_COUNT
        cache_key = f"{league_id}|{season}"
        cached_league = None if refresh_leagues else _cached_league(
            league_cache["entries"].get(cache_key), max_age_minutes
        )
        if cached_league is not None:
            _LEAGUE_CACHE_HIT_COUNT += 1
            league_name, matches = cached_league
            league_name = league_name or league_id
        else:
            _LEAGUE_FETCH_COUNT += 1
            try:
                data = _league_payload(league_id, season, "all", api_key, opener)
            except (ValueError, OSError) as error:
                print(f"league {league_id} failed: {error}", file=sys.stderr)
                leagues_meta[league_id] = {
                    "name": league_id, "status": "failed", "error": str(error),
                    "finished": 0, "with_xg": 0, "missing_xg": 0,
                    "invalid_rows": 0, "requests": _REQUEST_COUNT - request_start,
                }
                continue
            matches = data.get("matches") or []
            league_name = (data.get("league") or {}).get("name") or league_id
            league_cache["entries"][cache_key] = {
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "name": league_name,
                "matches": matches,
            }
            _save_league_cache(league_cache_path, league_cache)
        finished = [m for m in matches if str(m.get("status")).lower() == "finished"]
        if limit is not None:
            finished = finished[:limit]

        with_xg = 0
        missing_xg = 0
        invalid_rows = 0
        for match in finished:
            match_id = match.get("id")
            home = match.get("home_team") or {}
            away = match.get("away_team") or {}
            home_id = home.get("id")
            away_id = away.get("id")
            # Missing/equal team ids make a match unusable; never merge it away.
            if not match_id or not home_id or not away_id or home_id == away_id:
                invalid_rows += 1
                continue
            entry = None if refresh_stats else _cached_xg(cache["entries"].get(str(match_id)))
            if entry is not None:
                _STATS_CACHE_HIT_COUNT += 1
                status, home_xg, away_xg = entry
            elif offline:
                # Offline: never hit the stats endpoint; a cache miss is just missing.
                stats_missing_offline += 1
                missing_xg += 1
                continue
            else:
                _STATS_FETCH_COUNT += 1
                try:
                    xg = match_team_xg(match_id, api_key, opener)
                    home_xg = xg.get("home_xg")
                    away_xg = xg.get("away_xg")
                    status = "ok" if home_xg is not None and away_xg is not None else "no_xg"
                except (ValueError, OSError):
                    home_xg = away_xg = None
                    status = "invalid"
                # Persist each match immediately so a later crash keeps this row.
                cache["entries"][str(match_id)] = {
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "home_xg": home_xg,
                    "away_xg": away_xg,
                    "status": status,
                }
                _save_stats_cache(cache_path, cache)
            if home_xg is None or away_xg is None:
                missing_xg += 1
                continue
            with_xg += 1
            # Both xG values are finite/non-negative and both team ids are
            # present and distinct (checked above), so this is a valid record.
            row = {
                "league_id": league_id,
                "match_id": str(match_id),
                "kickoff_utc": match.get("time_utc"),
                "home_id": home_id,
                "home_name": home.get("name"),
                "away_id": away_id,
                "away_name": away.get("name"),
                "home_xg": home_xg,
                "away_xg": away_xg,
                "fetched_at": cache["entries"].get(str(match_id), {}).get("fetched_at"),
            }
            if evidence_out:
                # Append as we go so a kill mid-run keeps finished matches; the
                # final pass below rewrites the whole file in kickoff order.
                row_id = str(match_id)
                merged_evidence[row_id] = row
                if row_id not in evidence_seen:
                    with open(evidence_out, "a", encoding="utf-8") as handle:
                        handle.write(
                            json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n"
                        )
                    evidence_seen.add(row_id)
            home_team = teams.setdefault(
                (league_id, home_id), _new_team(league_id, home_id, home.get("name"))
            )
            away_team = teams.setdefault(
                (league_id, away_id), _new_team(league_id, away_id, away.get("name"))
            )
            home_team["n_matches"] += 1
            home_team["xg_for"] += home_xg
            home_team["xg_against"] += away_xg
            home_team["home_matches"] += 1
            home_team["home_xg_for"] += home_xg
            home_team["home_xg_against"] += away_xg
            away_team["n_matches"] += 1
            away_team["xg_for"] += away_xg
            away_team["xg_against"] += home_xg
            away_team["away_matches"] += 1
            away_team["away_xg_for"] += away_xg
            away_team["away_xg_against"] += home_xg

        if invalid_rows:
            print(f"league {league_id}: invalid_rows={invalid_rows} (skipped)", file=sys.stderr)
        leagues_meta[league_id] = {
            "name": league_name, "status": "ok", "error": None,
            "finished": len(finished), "with_xg": with_xg,
            "missing_xg": missing_xg, "invalid_rows": invalid_rows,
            "requests": _REQUEST_COUNT - request_start,
        }

    # No league succeeded -> keep the previous output untouched, fail loudly.
    if not any(meta.get("status") == "ok" for meta in leagues_meta.values()):
        print(
            "错误：所有联赛均抓取失败，未写入输出文件（保留上一版）。",
            file=sys.stderr,
        )
        raise SystemExit(3)

    evidence_total = 0
    if evidence_out:
        ordered = sorted(merged_evidence.values(), key=_evidence_sort_key)
        _atomic_write_text(
            evidence_out,
            "".join(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n"
                    for row in ordered),
        )
        evidence_total = len(ordered)

    team_rows = [_round_row(row) for row in teams.values()]
    team_rows.sort(
        key=lambda row: (-(row["xg_for_per_match"] or 0.0), row["league_id"], row["name"])
    )
    document = {
        "meta": {
            "season": season,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "leagues": leagues_meta,
            "evidence_rows": evidence_total,
            "stats_missing_offline": stats_missing_offline,
        },
        "teams": team_rows,
    }
    _atomic_write_text(
        out_path,
        json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
    )
    return document


def _cmd_build(args):
    league_ids = [item.strip() for item in args.leagues.split(",") if item.strip()]
    api_key = load_api_key()
    start = _REQUEST_COUNT
    cache_hit_start = _STATS_CACHE_HIT_COUNT
    fetched_start = _STATS_FETCH_COUNT
    league_hit_start = _LEAGUE_CACHE_HIT_COUNT
    league_fetched_start = _LEAGUE_FETCH_COUNT
    document = build_strength(
        league_ids, args.season, args.out, api_key,
        limit=args.limit, opener=None, refresh_stats=args.refresh_stats,
        evidence_out=args.evidence_out, max_age_minutes=args.max_age_minutes,
        refresh_leagues=args.refresh_leagues, offline=args.offline,
    )
    total_requests = _REQUEST_COUNT - start
    cache_hits = _STATS_CACHE_HIT_COUNT - cache_hit_start
    fetched = _STATS_FETCH_COUNT - fetched_start
    league_hits = _LEAGUE_CACHE_HIT_COUNT - league_hit_start
    league_fetched = _LEAGUE_FETCH_COUNT - league_fetched_start
    quota = _LAST_QUOTA
    print(f"season={args.season} leagues={len(league_ids)} out={args.out} "
          f"requests={total_requests} teams={len(document['teams'])} "
          f"league_cache_hit={league_hits} league_fetched={league_fetched} "
          f"stats_cache_hit={cache_hits} stats_fetched={fetched} "
          f"stats_missing_offline={document['meta'].get('stats_missing_offline', 0)} "
          f"evidence_rows={document['meta'].get('evidence_rows', 0)} "
          f"quota_remaining={quota.get('quota_remaining')} "
          f"quota_limit={quota.get('quota_limit')}")
    for league_id, meta in document["meta"]["leagues"].items():
        print(f"  {league_id} {meta['name']}: finished={meta['finished']} "
              f"with_xg={meta['with_xg']} missing_xg={meta['missing_xg']} "
              f"requests={meta['requests']}")


def _parse_kickoff(raw):
    """Parse an ISO kickoff to an aware UTC datetime; None when unparseable."""
    if not raw:
        return None
    try:
        kickoff = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if kickoff.tzinfo is None:
        kickoff = kickoff.replace(tzinfo=timezone.utc)
    return kickoff


def _upcoming_rows(matches, date, now):
    """Not-started rows on `date` with kickoff strictly after `now`.

    Returns (rows, skipped) where skipped counts unparseable kickoff times.
    """
    rows = []
    skipped = 0
    for match in matches:
        if match.get("date") != date:
            continue
        if str(match.get("status")).lower() != "not_started":
            continue
        kickoff = _parse_kickoff(match.get("time_utc"))
        if kickoff is None:
            skipped += 1
            continue
        if kickoff <= now:
            continue
        rows.append(match)
    return rows, skipped


def _cmd_status(args):
    league_ids = [item.strip() for item in args.leagues.split(",") if item.strip()]
    api_key = load_api_key()
    now = datetime.now(timezone.utc)
    for league_id in league_ids:
        matches = league_matches(league_id, args.season, "all", api_key)
        rows, skipped = _upcoming_rows(matches, args.date, now)
        print(f"league {league_id} date={args.date} not_started:")
        for match in rows:
            home = (match.get("home_team") or {}).get("name")
            away = (match.get("away_team") or {}).get("name")
            print(f"  {match.get('id')} {match.get('time_utc')} {home} vs {away}")
        if skipped:
            print(f"  skipped {skipped} unparseable time")
    quota = _LAST_QUOTA
    print(f"quota_remaining={quota.get('quota_remaining')} quota_limit={quota.get('quota_limit')}")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="PitchAPI per-team xG strength table (paper only).")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build", help="aggregate finished-match xG per team")
    build.add_argument("--season", default="2026/2027")
    build.add_argument("--leagues", required=True, help="comma separated league ids")
    build.add_argument("--out", default="work/xg_team_strength.json")
    build.add_argument("--evidence-out", default="work/xg_match_evidence.jsonl",
                       help="per-match xG evidence JSONL (deduped by match_id)")
    build.add_argument("--limit", type=int, default=None,
                       help="cap finished matches per league (smoke tests)")
    build.add_argument("--refresh-stats", action="store_true",
                       help="ignore the per-match stats cache and refetch every match")
    build.add_argument("--max-age-minutes", type=int, default=360,
                       help="reuse a cached league schedule list within this age")
    build.add_argument("--refresh-leagues", action="store_true",
                       help="ignore the league schedule cache and refetch every league")
    build.add_argument("--offline", action="store_true",
                       help="send no stats requests; use only cached per-match xG")
    build.set_defaults(func=_cmd_build)

    status = subparsers.add_parser("status", help="print a day's not_started matches per league")
    status.add_argument("--date", required=True, help="YYYY-MM-DD")
    status.add_argument("--season", default="2026/2027")
    status.add_argument("--leagues", required=True, help="comma separated league ids")
    status.set_defaults(func=_cmd_status)

    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
