"""Daily per-match xG atomic table from API-Football.

Pulls the previous day's fixtures, matches them to frozen primary ledger
predictions by exact normalized team name, then stores each fixture's
expected_goals as one immutable JSONL row. Paper data only.
"""

import argparse
import gzip
import json
import re
import sys
import unicodedata
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

API_HOST = "https://v3.football.api-sports.io"
PROXY = {"http": "http://127.0.0.1:7892", "https": "http://127.0.0.1:7892"}
ENV_FILE = "C:/Users/User/taicai-daily/.env.local"
SOURCE_ALIASES = "outputs/tai_cai_tracker/data/source_aliases.json"
CANONICAL = "work/team_alias_canonical.jsonl"
DEFAULT_LEDGER = "outputs/tai_cai_tracker/data/paper_ledger.jsonl"
DEFAULT_OUT = "work/xg_atomic.jsonl"
CN_TZ = timezone(timedelta(hours=8))

# Club-type tokens dropped from names before comparison. Not a fuzzy match:
# both sides still have to be equal after this fixed normalization.
_CLUB_TOKENS = {"fc", "cf", "ac", "afc", "sc", "bk", "fk", "if", "ff", "cd", "ca", "club", "the"}


def normalize_team(name):
    """Lowercase, strip accents and punctuation, drop club suffixes and spaces."""
    if not name:
        return ""
    text = unicodedata.normalize("NFKD", str(name))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    text = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", text)
    return "".join(tok for tok in text.split() if tok and tok not in _CLUB_TOKENS)


def _normalize_zh(name):
    return re.sub(r"\s+", "", str(name or "")).casefold()


def load_api_key(env_path=ENV_FILE):
    with open(env_path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            if key.strip() == "APIFOOTBALL_KEY":
                value = value.strip().strip('"').strip("'")
                if value:
                    return value
    raise SystemExit("APIFOOTBALL_KEY missing from " + env_path)


def read_jsonl(path):
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    yield json.loads(line)
    except FileNotFoundError:
        return


def build_team_map(source_aliases_path=SOURCE_ALIASES, canonical_path=CANONICAL):
    """Return {zh_name: {english names}} from source_aliases and the canonical table."""
    mapping = {}

    def add(zh, en):
        if zh and en:
            mapping.setdefault(str(zh), set()).add(str(en))

    for row in read_jsonl(canonical_path):
        zh = row.get("zh_official")
        add(zh, row.get("en"))
        for en in (row.get("source_names") or {}).values():
            add(zh, en)

    try:
        data = json.loads(open(source_aliases_path, encoding="utf-8").read())
    except FileNotFoundError:
        data = {}
    for zh, info in (data.get("aliases") or {}).items():
        add(zh, (info or {}).get("source_name"))

    return mapping


def lookup_english(team_map, zh_name):
    candidates = team_map.get(zh_name)
    if candidates:
        return set(candidates)
    target = _normalize_zh(zh_name)
    for zh, names in team_map.items():
        if _normalize_zh(zh) == target:
            return set(names)
    return set()


def build_fixture_index(payload):
    """Index fetched fixtures by (normalized home, normalized away)."""
    index = {}
    for item in (payload.get("response") or []):
        fixture = item.get("fixture") or {}
        teams = item.get("teams") or {}
        home_en = (teams.get("home") or {}).get("name")
        away_en = (teams.get("away") or {}).get("name")
        key = (normalize_team(home_en), normalize_team(away_en))
        if not key[0] or not key[1]:
            continue
        index.setdefault(key, []).append({
            "fixture_id": fixture.get("id"),
            "league": (item.get("league") or {}).get("name"),
            "date": str(fixture.get("date") or "")[:10],
            "home_en": home_en,
            "away_en": away_en,
        })
    return index


def _utc_day(kickoff_at):
    """API-Football's date param buckets fixtures by UTC date; use the same day."""
    try:
        moment = datetime.fromisoformat(str(kickoff_at))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=CN_TZ)
    return moment.astimezone(timezone.utc).date().isoformat()


def ledger_primary_on(ledger_path, day):
    """Primary (or role-less) predictions whose kickoff UTC date is `day`, deduped."""
    seen = set()
    rows = []
    for row in read_jsonl(ledger_path):
        if row.get("record_type") != "prediction":
            continue
        if row.get("prediction_role", "primary") != "primary":
            continue
        kickoff = str(row.get("kickoff_at") or "")
        if _utc_day(kickoff) != day:
            continue
        key = (row.get("match_id"), kickoff)
        if key in seen:
            continue
        seen.add(key)
        rows.append(row)
    return rows


def match_ledger_to_fixtures(ledger_rows, team_map, fixture_index):
    matched = []
    unmatched = []
    for row in ledger_rows:
        ctx = row.get("match_context") or {}
        home_zh = ctx.get("home_team")
        away_zh = ctx.get("away_team")
        base = {
            "match_id": row.get("match_id"),
            "kickoff_at": row.get("kickoff_at"),
            "home_zh": home_zh,
            "away_zh": away_zh,
        }
        if not home_zh or not away_zh:
            unmatched.append({**base, "reason": "no_match_context", "home_en_candidates": [], "away_en_candidates": []})
            continue
        home_en = lookup_english(team_map, home_zh)
        away_en = lookup_english(team_map, away_zh)
        found = {}
        for he in home_en:
            for ae in away_en:
                for fx in fixture_index.get((normalize_team(he), normalize_team(ae)), []):
                    found[fx["fixture_id"]] = fx
        if len(found) == 1:
            fx = next(iter(found.values()))
            matched.append({
                **base,
                "fixture_id": fx["fixture_id"],
                "competition": fx["league"] or ctx.get("competition"),
                "home_en": fx["home_en"],
                "away_en": fx["away_en"],
            })
        else:
            unmatched.append({
                **base,
                "reason": "ambiguous_fixture" if found else "no_fixture",
                "home_en_candidates": sorted(home_en),
                "away_en_candidates": sorted(away_en),
            })
    return matched, unmatched


def _http_get_json(url, api_key, opener=None):
    request = Request(url, headers={"x-apisports-key": api_key, "Accept": "application/json"}, method="GET")
    opener = opener or build_opener(ProxyHandler(PROXY))
    with opener.open(request, timeout=25) as response:
        raw = response.read()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def _xvalue(value):
    if value is None:
        return None
    text = str(value).strip()
    if text == "" or text.lower() == "none":
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def parse_expected_goals(payload, home_en, away_en):
    """Find each side's expected_goals string by type label, not position."""
    home_xg = None
    away_xg = None
    target_home = normalize_team(home_en)
    target_away = normalize_team(away_en)
    for block in (payload.get("response") or []):
        name = normalize_team((block.get("team") or {}).get("name"))
        val = None
        for stat in (block.get("statistics") or []):
            if stat.get("type") == "expected_goals":
                val = _xvalue(stat.get("value"))
                break
        if name == target_home:
            home_xg = val
        elif name == target_away:
            away_xg = val
    missing = home_xg is None or away_xg is None
    return {"home_xg": home_xg, "away_xg": away_xg, "missing": missing}


def _now_iso():
    return datetime.now(CN_TZ).isoformat()


def _load_existing_keys(out_path):
    return {(row.get("match_id"), row.get("kickoff_at")) for row in read_jsonl(out_path)}


def run(args, api_key, opener=None):
    day = args.date
    ledger_rows = ledger_primary_on(args.ledger, day)
    team_map = build_team_map()

    api_calls = 1  # fixtures request
    fixtures_url = f"{API_HOST}/fixtures?date={quote(day)}"
    fixtures_payload = _http_get_json(fixtures_url, api_key, opener)

    fixture_index = build_fixture_index(fixtures_payload)
    matched, unmatched = match_ledger_to_fixtures(ledger_rows, team_map, fixture_index)

    existing = _load_existing_keys(args.out)
    written = 0
    skipped_dup = 0
    missing_xg = 0
    quota_stopped = 0
    written_rows = []

    for item in matched:
        key = (item["match_id"], item["kickoff_at"])
        if key in existing:
            skipped_dup += 1
            continue
        if args.dry_run:
            continue
        if api_calls >= args.max_calls:
            quota_stopped += 1
            continue
        stats_url = f"{API_HOST}/fixtures/statistics?fixture={item['fixture_id']}"
        stats_payload = _http_get_json(stats_url, api_key, opener)
        api_calls += 1
        xg = parse_expected_goals(stats_payload, item["home_en"], item["away_en"])
        if xg["missing"]:
            missing_xg += 1
        row = {
            "match_id": item["match_id"],
            "kickoff_at": item["kickoff_at"],
            "competition": item["competition"],
            "fixture_id": item["fixture_id"],
            "home_zh": item["home_zh"],
            "away_zh": item["away_zh"],
            "home_en": item["home_en"],
            "away_en": item["away_en"],
            "home_xg": xg["home_xg"],
            "away_xg": xg["away_xg"],
            "source": "api-football",
            "source_url": stats_url,
            "fetched_at": _now_iso(),
        }
        if not args.dry_run:
            with open(args.out, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        existing.add(key)
        written += 1
        written_rows.append(row)

    _print_summary(args, len(ledger_rows), len(fixture_index), matched, unmatched,
                   skipped_dup, missing_xg, quota_stopped, api_calls, written, written_rows)
    return {
        "matched": len(matched),
        "open": len(ledger_rows),
        "unmatched": unmatched,
        "skipped_dup": skipped_dup,
        "missing_xg": missing_xg,
        "quota_stopped": quota_stopped,
        "api_calls_used": api_calls,
        "written": written,
    }


def _print_summary(args, open_count, fixture_count, matched, unmatched,
                   skipped_dup, missing_xg, quota_stopped, api_calls, written, written_rows):
    rate = (len(matched) / open_count * 100.0) if open_count else 0.0
    print(f"date={args.date} day_basis=UTC dry_run={args.dry_run}")
    print(f"fixtures_returned={fixture_count} ledger_primary={open_count} "
          f"matched={len(matched)} open={open_count} ({rate:.1f}%) unmatched={len(unmatched)} "
          f"skipped_dup={skipped_dup} quota_stopped={quota_stopped} "
          f"api_calls_used={api_calls} written={written}")
    if quota_stopped:
        print(f"stopped: reached --max-calls {args.max_calls}; {quota_stopped} statistics request(s) not sent")
    if missing_xg:
        print(f"missing_xg={missing_xg}")
    if unmatched:
        print(f"unmatched (up to 10):")
        for item in unmatched[:10]:
            print(f"  - {item['match_id']} {item['kickoff_at']} "
                  f"{item['home_zh']} vs {item['away_zh']} reason={item['reason']} "
                  f"home_en={item['home_en_candidates']} away_en={item['away_en_candidates']}")
    with_xg = [row for row in written_rows if row["home_xg"] is not None and row["away_xg"] is not None]
    if with_xg:
        print("written rows with xG (top 3):")
        for row in with_xg[:3]:
            print("  " + json.dumps(row, ensure_ascii=False))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Daily per-match xG atomic table (paper only).")
    parser.add_argument("--date", default=(date.today() - timedelta(days=1)).isoformat(),
                        help="fixture date YYYY-MM-DD (default: yesterday)")
    parser.add_argument("--ledger", default=DEFAULT_LEDGER)
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument("--dry-run", action="store_true", help="match only, do not fetch statistics or write")
    parser.add_argument("--max-calls", type=int, default=80, help="hard cap on API requests (default 80)")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    api_key = load_api_key()
    run(args, api_key)


if __name__ == "__main__":
    main()
