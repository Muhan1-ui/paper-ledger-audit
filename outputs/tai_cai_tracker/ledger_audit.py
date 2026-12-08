"""Read-only health checks for the append-only paper ledger.

Three routine audits: prematch scheduler coverage gaps, duplicate primary
predictions for one match, and predictions left pending past a rolling window.
Never writes the ledger.
"""

import json
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .ledger import verify_prediction_void

DEFAULT_AUDIT_LOG_PATH = (
    Path(__file__).resolve().parents[2] / "work" / "logs" / "ledger-audit.jsonl"
)

# Primary predictions before this date predate the one-primary-per-match guard.
# kickoff_at is ISO, so date strings compare lexically.
HISTORICAL_PRIMARY_CUTOFF = "2026-09-20"
CN_TZ = timezone(timedelta(hours=8))


def _read_jsonl(path):
    """Read a JSONL file, skipping blank or malformed lines without raising."""
    records = []
    file_path = Path(path)
    if not file_path.exists():
        return records
    for line in file_path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _parse_dt(value):
    """Parse an ISO timestamp, tolerating >6 fractional digits and a Z suffix."""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    # Trim over-long fractional seconds (e.g. 7 digits) to microseconds.
    if "." in text:
        head, rest = text.split(".", 1)
        zone = ""
        for index, char in enumerate(rest):
            if char in "+-":
                zone = rest[index:]
                rest = rest[:index]
                break
        digits = "".join(ch for ch in rest if ch.isdigit())[:6]
        try:
            return datetime.fromisoformat(f"{head}.{digits}{zone}")
        except ValueError:
            return None
    return None


def _is_primary(prediction):
    return prediction.get("prediction_role", "primary") == "primary"


def _run_counts(entry):
    """Eligible/frozen counts, from the line itself or its JSON output payload."""
    if "eligible_count" in entry or "frozen_count" in entry:
        eligible = entry.get("eligible_count")
        frozen = entry.get("frozen_count")
        if eligible is not None or frozen is not None:
            return eligible or 0, frozen or 0
    output = entry.get("output")
    if isinstance(output, (str, dict)):
        output = [output]
    eligible = frozen = 0
    for item in output or []:
        if isinstance(item, str):
            try:
                item = json.loads(item)
            except json.JSONDecodeError:
                continue
        if isinstance(item, dict):
            eligible += item.get("eligible_count") or 0
            frozen += item.get("frozen_count") or 0
    return eligible, frozen


def _window_gaps(predictions, scheduler_path, today=None, window_days=30):
    if scheduler_path is None:
        return {"dates": [], "gaps": [], "count": 0}
    runs = [
        entry
        for entry in _read_jsonl(scheduler_path)
        if entry.get("mode") == "prematch"
        and entry.get("status") == "completed"
        and isinstance(entry.get("timestamp"), str)
        and len(entry["timestamp"]) >= 10
    ]
    scheduler_dates = {entry["timestamp"][:10] for entry in runs}
    prediction_dates = {
        prediction["captured_at"][:10]
        for prediction in predictions
        if isinstance(prediction.get("captured_at"), str)
        and len(prediction["captured_at"]) >= 10
    }
    dates = sorted(scheduler_dates - prediction_dates)
    # Today's run is still in progress, so it is not a gap yet.
    if today is not None:
        dates = [date for date in dates if date < today]
        cutoff = (
            date.fromisoformat(today) - timedelta(days=window_days)
        ).isoformat()
        # Only the report window counts; older gaps stay out of this report.
        dates = [date for date in dates if date >= cutoff]
    gaps = []
    for gap_date in dates:
        day_runs = [entry for entry in runs if entry["timestamp"][:10] == gap_date]
        counts = [_run_counts(entry) for entry in day_runs]
        gap = {
            "date": gap_date,
            "prematch_runs": len(day_runs),
            "eligible_total": sum(item[0] for item in counts),
            "frozen_total": sum(item[1] for item in counts),
        }
        top_reason = _top_block_reason(day_runs)
        if top_reason is not None:
            gap["top_reason"] = top_reason
        gaps.append(gap)
    return {"dates": dates, "gaps": gaps, "count": len(dates)}


def _top_block_reason(day_runs):
    """Most frequent blocked reason in one day's scheduler output, if any."""
    reasons = Counter()
    for entry in day_runs:
        outputs = entry.get("output")
        if isinstance(outputs, (str, dict)):
            outputs = [outputs]
        if not isinstance(outputs, list):
            continue
        for raw_output in outputs:
            if isinstance(raw_output, str):
                try:
                    raw_output = json.loads(raw_output)
                except json.JSONDecodeError:
                    continue
            if not isinstance(raw_output, dict):
                continue
            items = raw_output.get("items")
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict) or item.get("status") != "blocked":
                    continue
                for reason in item.get("reasons") or []:
                    if isinstance(reason, str):
                        reasons[reason] += 1
    return reasons.most_common(1)[0][0] if reasons else None


def _first_seen_at(items):
    """Earliest match time: kickoff_at, with captured_at only as a fallback.

    A duplicate group is keyed on kickoff_at, so it is the match time that
    decides whether the group predates the one-primary-per-match guard.
    captured_at is only used when a record has no usable kickoff_at.
    """
    values = []
    for item in items:
        value = item.get("kickoff_at")
        if not isinstance(value, str) or len(value) < 10:
            value = item.get("captured_at")
        if isinstance(value, str) and len(value) >= 10:
            values.append(value)
    return min(values) if values else None


def _duplicate_primary(predictions):
    groups = defaultdict(list)
    for prediction in predictions:
        if not _is_primary(prediction):
            continue
        key = (prediction.get("match_id"), prediction.get("kickoff_at"))
        groups[key].append(prediction)
    duplicates = []
    for (match_id, kickoff_at), items in groups.items():
        if len(items) < 2:
            continue
        first_seen = _first_seen_at(items)
        duplicates.append(
            {
                "match_id": match_id,
                "kickoff_at": kickoff_at,
                "first_seen_at": first_seen,
                "is_historical": isinstance(first_seen, str)
                and first_seen[:10] < HISTORICAL_PRIMARY_CUTOFF,
                "count": len(items),
                "content_hashes": [
                    str(item.get("content_hash", ""))[:8] for item in items
                ],
            }
        )
    duplicates.sort(key=lambda item: (-item["count"], str(item["match_id"]), str(item["kickoff_at"])))
    return {"groups": duplicates, "count": len(duplicates)}


def _voided_hashes(records):
    """Voided prediction hashes from records that verify and match their prediction."""
    predictions = {
        record.get("content_hash"): record
        for record in records
        if record.get("record_type") == "prediction" and record.get("content_hash")
    }
    voided = set()
    invalid = 0
    for record in records:
        if record.get("record_type") != "prediction_void":
            continue
        try:
            verify_prediction_void(record)
        except ValueError:
            invalid += 1
            continue
        prediction = predictions.get(record["prediction_hash"])
        if (
            prediction is None
            or prediction.get("match_id") != record["match_id"]
            or prediction.get("kickoff_at") != record["kickoff_at"]
        ):
            invalid += 1
            continue
        voided.add(record["prediction_hash"])
    return voided, invalid


def _stale_pending(predictions, settled_hashes, now, days, voided_hashes=frozenset(), invalid_void=0):
    cutoff = now - timedelta(days=days)
    items = []
    voided_skipped = 0
    invalid_time = 0
    for prediction in predictions:
        content_hash = prediction.get("content_hash")
        if not content_hash:
            continue
        if content_hash in voided_hashes:
            voided_skipped += 1
            continue
        if content_hash in settled_hashes:
            continue
        kickoff = _parse_dt(prediction.get("kickoff_at"))
        if kickoff is None:
            invalid_time += 1
            continue
        if kickoff.tzinfo is None:
            kickoff = kickoff.replace(tzinfo=CN_TZ)
        if kickoff >= cutoff:
            continue
        item = {
            "match_id": prediction.get("match_id"),
            "kickoff_at": prediction.get("kickoff_at"),
            "days_overdue": (now - kickoff).days,
        }
        context = prediction.get("match_context")
        if isinstance(context, dict):
            if context.get("home_team") is not None:
                item["home_team"] = context["home_team"]
            if context.get("away_team") is not None:
                item["away_team"] = context["away_team"]
        items.append(item)
    items.sort(key=lambda item: (-item["days_overdue"], str(item["match_id"])))
    return {
        "items": items,
        "count": len(items),
        "voided_skipped": voided_skipped,
        "invalid_time": invalid_time,
        "invalid_void": invalid_void,
    }


def ledger_audit(ledger_path, scheduler_path=None, days=30, now=None, window_days=None):
    """Run the three ledger health checks and return a JSON-ready summary."""
    if not isinstance(days, int) or isinstance(days, bool) or days <= 0:
        raise ValueError("days must be a positive integer")
    if window_days is not None and (
        not isinstance(window_days, int) or isinstance(window_days, bool) or window_days <= 0
    ):
        raise ValueError("window_days must be a positive integer")
    now = now or datetime.now(timezone.utc).astimezone()
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime")

    records = _read_jsonl(ledger_path)
    predictions = [
        record for record in records if record.get("record_type") == "prediction"
    ]
    settled_hashes = {
        record.get("prediction_hash")
        for record in records
        if record.get("record_type") == "settlement"
    }
    voided_hashes, invalid_void = _voided_hashes(records)

    gaps = _window_gaps(
        predictions,
        scheduler_path,
        now.astimezone().date().isoformat(),
        window_days if window_days is not None else days,
    )
    duplicates = _duplicate_primary(predictions)
    stale = _stale_pending(predictions, settled_hashes, now, days, voided_hashes, invalid_void)

    return {
        "generated_at": now.isoformat(),
        "checked_days": days,
        "window_gaps": gaps,
        "duplicate_primary": duplicates,
        "stale_pending": stale,
        "counts": {
            "window_gaps": gaps["count"],
            "duplicate_primary": duplicates["count"],
            "duplicate_primary_historical": sum(
                1 for group in duplicates["groups"] if group["is_historical"]
            ),
            "duplicate_primary_recent": sum(
                1 for group in duplicates["groups"] if not group["is_historical"]
            ),
            "stale_pending": stale["count"],
        },
    }


def format_ledger_audit(summary):
    """Render the summary as three titled sections."""
    lines = [f"空窗日期 ({summary['window_gaps']['count']} 天)"]
    gaps = summary["window_gaps"]["gaps"]
    if gaps:
        rendered = []
        for gap in gaps:
            line = (
                f"  {gap['date']}  prematch {gap['prematch_runs']} 轮  "
                f"可采 {gap['eligible_total']} 场  冻结 {gap['frozen_total']} 场"
            )
            if gap.get("top_reason"):
                line += f"  主因 {gap['top_reason']}"
            rendered.append(line)
        lines += rendered
    else:
        lines.append("  (无)")
    counts = summary.get("counts") or {}
    lines.append(
        f"重复 primary {summary['duplicate_primary']['count']} 组"
        f"（历史遗留 {counts.get('duplicate_primary_historical', 0)}、"
        f"近期新增 {counts.get('duplicate_primary_recent', 0)}）"
    )
    groups = summary["duplicate_primary"]["groups"]
    if groups:
        for group in groups:
            historical = "  (历史)" if group.get("is_historical", False) else ""
            lines.append(
                f"  {group['match_id']} @ {group['kickoff_at']} ×{group['count']}  "
                + ", ".join(group["content_hashes"])
                + historical
            )
    else:
        lines.append("  (无)")
    lines.append(f"超期未结算 ({summary['stale_pending']['count']} 条)")
    stale = summary.get("stale_pending") or {}
    if stale.get("invalid_time"):
        lines.append(f"  时间无效 {stale['invalid_time']} 条（kickoff_at 无法解析，未参与判断）")
    items = summary["stale_pending"]["items"]
    if items:
        for item in items:
            teams = " vs ".join(
                part for part in (item.get("home_team"), item.get("away_team")) if part
            )
            suffix = f"  {teams}" if teams else ""
            lines.append(
                f"  {item['match_id']} @ {item['kickoff_at']}  超{item['days_overdue']}天{suffix}"
            )
    else:
        lines.append("  (无)")
    return "\n".join(lines)


def append_audit_log(summary, path=None):
    """Append one JSON summary line to the audit log."""
    log_path = Path(path or DEFAULT_AUDIT_LOG_PATH)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as log_file:
        log_file.write(json.dumps(summary, ensure_ascii=False, sort_keys=True) + "\n")
