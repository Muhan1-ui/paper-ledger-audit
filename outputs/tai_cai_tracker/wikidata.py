"""Public, read-only Wikidata team-identity lookup.

Wikidata is an identity anchor only. It never supplies match evidence, odds,
xG, kickoff time, or settlement data.
"""

import gzip
import hashlib
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from .transport import coordinated_public_request, proxy_mapping


API_URL = "https://www.wikidata.org/w/api.php"
HTTP_TIMEOUT_SECONDS = 5
MIN_REQUEST_INTERVAL_SECONDS = 5
MIN_PREFIX_LENGTH = 2
MAX_PREFIX_FALLBACKS = 2  # retries after the first truncated query
RATE_LIMIT_BACKOFF_SECONDS = (0.5, 1.0)
_QID = re.compile(r"Q[1-9][0-9]*")

# Traditional/variant -> simplified folding for team-name comparison only. It
# never rewrites the official name kept in the ledger.
_TRADITIONAL_TO_SIMPLIFIED = str.maketrans({
    "爾": "尔", "漢": "汉", "頓": "顿", "會": "会", "隊": "队",
    "聯": "联", "團": "团", "競": "竞", "維": "维", "薩": "萨",
    "羅": "罗", "馬": "马", "蘭": "兰", "貝": "贝", "聖": "圣",
    "亞": "亚", "歐": "欧", "華": "华", "納": "纳", "圖": "图",
    "庫": "库", "門": "门", "賽": "赛", "場": "场", "體": "体",
    "級": "级", "開": "开", "發": "发", "倫": "伦", "佈": "布",
    "烏": "乌", "紐": "纽", "萊": "莱", "賈": "贾", "費": "费",
    "鐵": "铁", "錫": "锡", "賓": "宾", "騰": "腾", "魯": "鲁",
    "齊": "齐", "龐": "庞", "鶴": "鹤", "麥": "麦", "島": "岛",
    "嶺": "岭", "陽": "阳", "岡": "冈", "廣": "广", "東": "东",
    "寧": "宁", "樂": "乐",
})
_GENERIC_CHINESE_FOOTBALL_SUFFIXES = (
    "足球俱乐部", "足球俱樂部", "足球會", "足球会", "足球隊", "足球队", "fc",
)
_REQUEST_INTERVAL_LOCK = Lock()
_last_request_started_at = None

# Append-only cache of successful resolutions. Network failures are never
# cached so a recovered network can retry the same name.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
CACHE_PATH = PROJECT_ROOT / "work" / "team_identity_cache.jsonl"


class _WikidataLookupError(Exception):
    """A classified HTTP failure that resolve_team_identity reports verbatim."""

    def __init__(self, reason, url):
        super().__init__(reason)
        self.reason = reason
        self.url = url


def _wait_for_request_slot():
    """Keep public Wikidata requests below a conservative sustained rate."""
    global _last_request_started_at
    with _REQUEST_INTERVAL_LOCK:
        now = time.monotonic()
        if _last_request_started_at is not None:
            delay = MIN_REQUEST_INTERVAL_SECONDS - (now - _last_request_started_at)
            if delay > 0:
                time.sleep(delay)
        _last_request_started_at = time.monotonic()


def _compact_name(value):
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", "", value).casefold()


def _normalize_team_name(value):
    """Unified comparison key: fold traditional->simplified, drop spaces and a
    generic football-club suffix, then casefold. Used for every name comparison
    in search matching and entity verification."""
    if not isinstance(value, str):
        return ""
    text = re.sub(r"\s+", "", value.translate(_TRADITIONAL_TO_SIMPLIFIED)).casefold()
    for suffix in _GENERIC_CHINESE_FOOTBALL_SUFFIXES:
        if text.endswith(suffix):
            return text[: -len(suffix)]
    return text


def _normalized_names(values):
    names = []
    for value in values:
        if isinstance(value, str):
            normalized = _normalize_team_name(value)
            if normalized:
                names.append((value, normalized))
    return names


def _cache_query_key(official_team):
    """Cache key: the same unified comparison key used for name matching."""
    return _normalize_team_name(official_team)


def _load_cached_result(query_key):
    """Return the newest cached resolved result for query_key, or None.

    The cache is best-effort: a missing file, a corrupt line, or a malformed
    JSON object is skipped so it can never break the main resolution path."""
    try:
        lines = CACHE_PATH.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    result = None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("query") != query_key:
            continue
        cached = entry.get("result")
        if isinstance(cached, dict) and cached.get("status") == "resolved":
            result = cached
    return result


def _append_cached_result(query_key, result, captured_at):
    """Append one resolved result. Never rewrites existing lines; write failure
    is swallowed so caching stays non-fatal."""
    entry = {"query": query_key, "captured_at": captured_at, "result": result}
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with CACHE_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _contains_within(left, right, limit):
    if not left or not right or left == right:
        return False
    if left in right or right in left:
        return abs(len(left) - len(right)) <= limit
    return False


def _alias_matches(left, right):
    if not left or not right:
        return False
    return left == right or left in right or right in left


def _match_against(official_norm, primary_names, alias_names):
    """Return (rule, matched_alias) for the first rule that accepts, else None.

    a) normalized exact equality      -> "exact"
    b) containment with length gap<=2 -> "containment"
    c) search-result alias equal/contains -> "alias"
    """
    primary = _normalized_names(primary_names)
    for _raw, normalized in primary:
        if normalized == official_norm:
            return "exact", None
    for _raw, normalized in primary:
        if _contains_within(official_norm, normalized, 2):
            return "containment", None
    for raw, normalized in _normalized_names(alias_names):
        if _alias_matches(official_norm, normalized):
            return "alias", raw
    return None, None


def _result_primary_names(result):
    names = []
    label = result.get("label")
    if isinstance(label, str):
        names.append(label)
    match = result.get("match")
    if isinstance(match, dict) and isinstance(match.get("text"), str):
        names.append(match["text"])
    return names


def _is_football(result):
    description = result.get("description")
    return isinstance(description, str) and bool(
        re.search(r"足球|football\s+club|association\s+football", description, re.IGNORECASE)
    )


def _match_search_candidates(payload, official_team):
    """Return matched candidates [(qid, result, rule, alias)] for one query key."""
    results = payload.get("search")
    if not isinstance(results, list):
        raise ValueError("Wikidata search response has no search list")
    official_norm = _normalize_team_name(official_team)
    matched = []
    seen = set()
    for result in results:
        if not isinstance(result, dict) or not _QID.fullmatch(str(result.get("id", ""))):
            continue
        aliases = result.get("aliases")
        rule, alias = _match_against(
            official_norm,
            _result_primary_names(result),
            aliases if isinstance(aliases, list) else [],
        )
        if rule is None:
            continue
        qid = result["id"]
        if qid in seen:
            continue
        seen.add(qid)
        matched.append((qid, result, rule, alias))
    return matched


def _select_candidate(matched):
    """Pick one qid by rule priority (exact > containment > alias), preferring a
    sole football-described entity within the winning tier."""
    for rule in ("exact", "containment", "alias"):
        group = [candidate for candidate in matched if candidate[2] == rule]
        if not group:
            continue
        football = [candidate for candidate in group if _is_football(candidate[1])]
        pool = football or group
        if len(pool) == 1:
            return [pool[0][0]], pool[0][2], pool[0][3]
        return [candidate[0] for candidate in pool], rule, None
    return [], None, None


def search_url(team_name):
    return API_URL + "?" + urlencode([
        ("action", "wbsearchentities"),
        ("search", team_name),
        ("language", "zh"),
        ("format", "json"),
        ("limit", "10"),
    ])


def entity_url(qid):
    return API_URL + "?" + urlencode([
        ("action", "wbgetentities"),
        ("ids", qid),
        ("props", "labels|aliases"),
        ("languages", "zh|en"),
        ("format", "json"),
    ])


def _http_get_json(url):
    def load():
        _wait_for_request_slot()
        request = Request(url, headers={
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": "TaiCaiTracker/1.0 (paper-only identity resolver)",
        })
        opener = build_opener(ProxyHandler(proxy_mapping(__import__("os").environ)))
        with opener.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            raw = response.read()
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Wikidata response is not an object")
        return payload, hashlib.sha256(raw).hexdigest()

    return coordinated_public_request(url, load)


def _payload_and_hash(value):
    if isinstance(value, tuple) and len(value) == 2:
        payload, raw_hash = value
        if not isinstance(payload, dict):
            raise ValueError("Wikidata response is not an object")
        if not isinstance(raw_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", raw_hash):
            raise ValueError("Wikidata response hash is invalid")
        return payload, raw_hash
    if not isinstance(value, dict):
        raise ValueError("Wikidata response is not an object")
    return value, None


def _fetch_classified(url, fetch_json):
    """Fetch one JSON payload, retrying 429 twice with 0.5s/1s backoff.

    Every HTTP status is mapped to a stable reason so upper layers can audit
    rate limiting apart from a missing entity. Transport errors (URLError et
    al.) are left to propagate and stay classified as network errors."""
    attempt = 0
    while True:
        try:
            return fetch_json(url)
        except HTTPError as error:
            code = error.code
            if code == 429 and attempt < len(RATE_LIMIT_BACKOFF_SECONDS):
                time.sleep(RATE_LIMIT_BACKOFF_SECONDS[attempt])
                attempt += 1
                continue
            if code == 429:
                raise _WikidataLookupError("wikidata_rate_limited", url) from error
            if code == 404:
                raise _WikidataLookupError("wikidata_entity_not_found", url) from error
            raise _WikidataLookupError(f"wikidata_http_{code}", url) from error


def _prefix_fallback(official_team, fetch_json):
    """When the full search returns nothing, retry progressively shorter prefixes
    (1 char shorter each step, floor 2 chars, the first truncation plus at most
    two retries). A hit must be a single football entity matched by the
    containment/alias rules against the full name or the prefix, so a same-prefix
    municipality cannot be mistaken for the club."""
    length = len(official_team)
    for step in range(1, MAX_PREFIX_FALLBACKS + 2):
        keep = length - step
        if keep < MIN_PREFIX_LENGTH:
            break
        prefix = official_team[:keep]
        url = search_url(prefix)
        payload, raw_hash = _payload_and_hash(_fetch_classified(url, fetch_json))
        # Prefer matching the full official name (more precise); fall back to the
        # truncated query only when the full name cannot be matched.
        matched = _match_search_candidates(payload, official_team)
        match_key = official_team
        if not matched:
            matched = _match_search_candidates(payload, prefix)
            match_key = prefix
        football = [candidate for candidate in matched if _is_football(candidate[1])]
        if football:
            return {
                "url": url,
                "payload": payload,
                "hash": raw_hash,
                "match": football,
                "key": match_key,
            }
    return None


def _entity_names(entity):
    labels = entity.get("labels") if isinstance(entity, dict) else None
    aliases = entity.get("aliases") if isinstance(entity, dict) else None
    if not isinstance(labels, dict):
        return [], None, None
    chinese_names = []
    zh_label = labels.get("zh")
    if isinstance(zh_label, dict) and isinstance(zh_label.get("value"), str):
        chinese_names.append(zh_label["value"])
    zh_aliases = aliases.get("zh") if isinstance(aliases, dict) else None
    if isinstance(zh_aliases, list):
        chinese_names.extend(
            entry["value"] for entry in zh_aliases
            if isinstance(entry, dict) and isinstance(entry.get("value"), str)
        )
    en_label = labels.get("en")
    english_name = en_label.get("value") if isinstance(en_label, dict) else None
    return chinese_names, zh_label.get("value") if isinstance(zh_label, dict) else None, english_name


def _match_entity(key, entity):
    """Verify a resolved qid against the entity's zh label/aliases with the same
    tolerant rules used for search matching."""
    labels = entity.get("labels") if isinstance(entity, dict) else {}
    zh_label = labels.get("zh") if isinstance(labels, dict) else None
    primary = [zh_label.get("value")] if isinstance(zh_label, dict) else []
    aliases = entity.get("aliases") if isinstance(entity, dict) else {}
    zh_aliases = aliases.get("zh") if isinstance(aliases, dict) else None
    zh_aliases = zh_aliases if isinstance(zh_aliases, list) else []
    alias_values = [
        entry.get("value") for entry in zh_aliases
        if isinstance(entry, dict) and isinstance(entry.get("value"), str)
    ]
    return _match_against(_normalize_team_name(key), primary, alias_values)


def _english_entity_names(entity, english_name):
    aliases = entity.get("aliases") if isinstance(entity, dict) else None
    english_aliases = aliases.get("en") if isinstance(aliases, dict) else None
    values = [english_name]
    if isinstance(english_aliases, list):
        values.extend(
            entry.get("value") for entry in english_aliases
            if isinstance(entry, dict)
        )
    names = []
    seen = set()
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        normalized = _compact_name(value)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        names.append(value.strip())
    return names


def resolve_team_identity(official_team, fetch_json=None, captured_at=None):
    """Resolve one official Chinese team name to a reusable Wikidata QID.

    Search matching and entity verification both use the unified tolerant
    comparison (exact, containment<=2, or search-result alias). When the full
    search returns nothing, two progressively shorter prefixes are tried and a
    hit is reported with ``match="prefix_fallback"`` for auditing.
    """
    if not isinstance(official_team, str) or not official_team.strip():
        raise ValueError("Wikidata identity requires an official team name")
    official_team = official_team.strip()
    # The cache wraps the real network fetch only. An injected fetch_json (used
    # by callers/tests to supply their own source) bypasses it untouched.
    use_cache = fetch_json is None
    fetch_json = _http_get_json if fetch_json is None else fetch_json
    if captured_at is None:
        captured_at = datetime.now(timezone.utc).astimezone().isoformat()
    try:
        captured = datetime.fromisoformat(captured_at)
    except (TypeError, ValueError) as error:
        raise ValueError("Wikidata identity captured_at must be ISO-8601") from error
    if captured.tzinfo is None:
        raise ValueError("Wikidata identity captured_at must include a timezone")

    query_key = _cache_query_key(official_team)
    if use_cache:
        cached = _load_cached_result(query_key)
        if cached is not None:
            return cached

    try:
        result = _resolve(official_team, fetch_json, captured)
    except _WikidataLookupError as error:
        return {
            "status": "unresolved",
            "reason": error.reason,
            "search_url": error.url,
        }
    if use_cache and isinstance(result, dict) and result.get("status") == "resolved":
        _append_cached_result(query_key, result, captured.isoformat())
    return result


def _resolve(official_team, fetch_json, captured):
    searched_url = search_url(official_team)
    payload, search_hash = _payload_and_hash(
        _fetch_classified(searched_url, fetch_json)
    )
    results = payload.get("search")
    used_fallback = False
    match_key = official_team
    if isinstance(results, list) and results:
        matched = _match_search_candidates(payload, official_team)
    else:
        matched = []
        fallback = _prefix_fallback(official_team, fetch_json)
        if fallback is not None:
            searched_url = fallback["url"]
            search_hash = fallback["hash"]
            matched = fallback["match"]
            match_key = fallback["key"]
            used_fallback = True

    if not matched:
        return {
            "status": "unresolved",
            "reason": "wikidata_exact_name_not_found",
            "search_url": searched_url,
        }

    qids, rule, matched_alias = _select_candidate(matched)
    if not qids:
        return {
            "status": "unresolved",
            "reason": "wikidata_exact_name_not_found",
            "search_url": searched_url,
        }
    if len(qids) != 1:
        return {
            "status": "unresolved",
            "reason": "wikidata_ambiguous_exact_name",
            "candidate_qids": qids,
            "search_url": searched_url,
        }

    qid = qids[0]
    source_url = entity_url(qid)
    entity_payload, entity_hash = _payload_and_hash(
        _fetch_classified(source_url, fetch_json)
    )
    entity = entity_payload.get("entities", {}).get(qid)
    chinese_names, chinese_name, english_name = _entity_names(entity)
    entity_rule, entity_alias = _match_entity(match_key, entity)
    if entity_rule is None:
        return {
            "status": "unresolved",
            "reason": "wikidata_entity_name_mismatch",
            "qid": qid,
            "search_url": searched_url,
            "source_url": source_url,
        }
    if not isinstance(english_name, str) or not english_name.strip():
        return {
            "status": "unresolved",
            "reason": "wikidata_english_label_unavailable",
            "qid": qid,
            "search_url": searched_url,
            "source_url": source_url,
        }
    english_names = _english_entity_names(entity, english_name)
    final_match = "prefix_fallback" if used_fallback else rule
    result = {
        "status": "resolved",
        "official_team": official_team,
        "qid": qid,
        "chinese_name": chinese_name or official_team,
        "english_name": english_name.strip(),
        "english_names": english_names,
        "match": final_match,
        "search_url": searched_url,
        "source_url": source_url,
        "captured_at": captured.isoformat(),
    }
    if final_match == "alias":
        alias = matched_alias or entity_alias
        if isinstance(alias, str) and alias:
            result["matched_alias"] = alias
    if search_hash is not None:
        result["search_raw_content_sha256"] = search_hash
    if entity_hash is not None:
        result["raw_content_sha256"] = entity_hash
    return result
