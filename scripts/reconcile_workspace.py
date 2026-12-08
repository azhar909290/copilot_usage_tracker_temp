"""Preview or apply reconciliation from an Application Insights query/export."""
import argparse
import csv
import io
import json
import os
import subprocess
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import requests

from tracker.db import database_url, sqlite_url
from tracker.store import UsageStore
from tracker.user_mapping import normalize_user


def query_records(app_id: str, start: datetime, end: datetime) -> list[dict]:
    try:
        token = subprocess.run(
            ["az", "account", "get-access-token", "--resource",
             "https://api.applicationinsights.io", "--query", "accessToken", "-o", "tsv"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
    except subprocess.CalledProcessError as error:
        raise RuntimeError("Azure authentication unavailable; run az login first") from error
    if not token:
        raise RuntimeError("Azure CLI returned no access token; run az login first")

    def fetch(left, right):
        query = (
            "union traces, dependencies, requests "
            f"| where timestamp >= datetime({left.isoformat()}) "
            f"and timestamp < datetime({right.isoformat()}) "
            "| order by timestamp asc"
        )
        response = requests.post(
            f"https://api.applicationinsights.io/v1/apps/{app_id}/query",
            headers={"Authorization": f"Bearer {token}"},
            json={"query": query}, timeout=120,
        )
        response.raise_for_status()
        result = response.json()
        if result.get("error") and result["error"].get("code") != "PartialError":
            raise RuntimeError(f"Azure query failed: {result['error'].get('code')}")
        tables = result.get("tables", [])
        if not tables and not result.get("error"):
            raise RuntimeError("Azure query returned no result table")
        rows = [
            dict(zip((c["name"] for c in table["columns"]), row))
            for table in tables for row in table["rows"]
        ]
        if result.get("error") or len(rows) >= 10_000:
            if right - left <= timedelta(seconds=1):
                raise RuntimeError("Azure query is partial; cannot safely reconcile this interval")
            middle = left + (right - left) / 2
            return fetch(left, middle) + fetch(middle, right)
        return rows

    rows = []
    cursor = start
    while cursor < end:
        next_cursor = min(cursor + timedelta(hours=1), end)
        rows.extend(fetch(cursor, next_cursor))
        cursor = next_cursor
    return rows


def replay_records(store: UsageStore, rows: list[dict]) -> dict:
    events, contexts = {}, {}
    legacy = 0
    for row in sorted(rows, key=lambda r: r.get("timestamp") or r.get("TimeGenerated", "")):
        dimensions = row.get("customDimensions") or row.get("Properties") or {}
        if isinstance(dimensions, str):
            dimensions = json.loads(dimensions)
        message = row.get("message") or row.get("Message") or ""
        if message not in ("gen_ai_usage_record", "gen_ai_span_context"):
            if message == "gen_ai_agent_call" or message.startswith("unresolved_user_span"):
                legacy += 1
            continue
        record = dimensions.get("record")
        if record is None:
            raise ValueError(f"{message} is missing its replay record")
        if isinstance(record, str):
            record = json.loads(record)
        if message == "gen_ai_usage_record":
            events.setdefault(record["key"], record)
        else:
            contexts[record["key"]] = record
    before = store.event_count()
    added = store.add_events(list(events.values()), list(contexts.values()))
    return {
        "workspace_rows": len(rows),
        "replayable_usage_records": len(events),
        "identity_contexts": len(contexts),
        "legacy_rows_without_replay_record": legacy,
        "raw_events_added": added,
        "calls_before": before,
        "calls_after": store.event_count(),
        "duplicate_spans_excluded": sum(len(e.get("duplicate_keys", []))
                                        for e in store.get_events()),
        "unknown_calls_remaining": store.unknown_event_count(),
    }


def _as_list(value) -> list[str]:
    if value in (None, ""):
        return []
    if isinstance(value, str):
        value = json.loads(value) if value.startswith("[") else [value]
    return [str(v) for v in value if str(v).strip()]


def attributions_from_export(rows: list[dict]) -> tuple[dict[str, str], list[dict]]:
    """Map unknown call keys to a user only when their upload batch or client IP names one."""
    assignments, ambiguous = {}, []
    for row in rows:
        keys = _as_list(row.get("keys"))
        users = {normalize_user(u) for u in _as_list(row.get("batch_users"))} - {None}
        if not users and row.get("ClientIP") not in (None, "", "0.0.0.0"):
            users = {normalize_user(u) for u in _as_list(row.get("ip_users"))} - {None}
        if len(users) == 1:
            user = users.pop()
            assignments.update({key: user for key in keys})
        else:
            ambiguous.append({"keys": len(keys), "candidates": sorted(users)})
    return assignments, ambiguous


def load_rows(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".csv":
        return list(csv.DictReader(io.StringIO(text)))
    return json.loads(text)


def aware_datetime(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise argparse.ArgumentTypeError("Time must include a UTC offset")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--app-id", help="Application Insights AppId; uses existing az login")
    source.add_argument("--export", type=Path, help="JSON array of complete Azure query rows")
    source.add_argument("--attributions", type=Path,
                        help="CSV/JSON result of the unknown-call attribution KQL (docs/TELEMETRY.md)")
    parser.add_argument("--api-url", help="With --attributions --apply, repair this deployed API; "
                        "reads USER_DATA_DELETE_TOKEN")
    parser.add_argument("--start", type=aware_datetime)
    parser.add_argument("--end", type=aware_datetime)
    parser.add_argument("--database-url", default=None,
                        help="Defaults to DATABASE_URL, else sqlite in DATA_DIR")
    parser.add_argument("--save-export", type=Path, help="Save all fetched rows for inspection")
    parser.add_argument("--apply", action="store_true", help="Write repairs; stop the receiver first")
    args = parser.parse_args()
    url = args.database_url or database_url()
    if args.attributions:
        assignments, ambiguous = attributions_from_export(load_rows(args.attributions))
        result = {"assignable_calls": len(assignments), "ambiguous_groups": ambiguous}
        if args.apply and args.api_url:
            response = requests.post(
                f"{args.api_url.rstrip('/')}/api/v1/usage/attributions",
                headers={"Authorization": f"Bearer {os.environ['USER_DATA_DELETE_TOKEN']}"},
                json=assignments, timeout=300,
            )
            response.raise_for_status()
            result.update(response.json())
        elif args.apply:
            store = UsageStore(url)
            result["assigned"] = store.assign_users(assignments)
        print(json.dumps({"applied": args.apply, **result}, indent=2))
        return
    if args.app_id:
        if not args.start or not args.end or args.start >= args.end:
            parser.error("--app-id requires --start < --end, both with UTC offsets")
        rows = query_records(args.app_id, args.start, args.end)
    else:
        rows = json.loads(args.export.read_text(encoding="utf-8"))
    if args.save_export:
        args.save_export.write_text(json.dumps(rows), encoding="utf-8")
    if args.apply:
        result = replay_records(UsageStore(url), rows)
    else:
        # Preview against a throwaway copy of the ledger.
        events, contexts = UsageStore(url).ledger()
        with tempfile.TemporaryDirectory() as directory:
            preview = UsageStore(sqlite_url(directory))
            preview.add_events(events, contexts)
            result = replay_records(preview, rows)
            preview.engine.dispose()
    print(json.dumps({"applied": args.apply, **result}, indent=2))


if __name__ == "__main__":
    main()
