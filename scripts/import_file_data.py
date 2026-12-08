"""Import the legacy file-backed data/ directory into the database (idempotent).

Imports events.jsonl and span_contexts.jsonl (the raw ledger), marketplace_cache.json and
team_assignments.json. daily_usage.csv / daily_totals.csv are derived and are recomputed.

    venv/bin/python -m scripts.import_file_data [--data-dir data] [--database-url URL]
"""
import argparse
import json
from datetime import datetime
from pathlib import Path

from tracker.db import create_db_engine, database_url
from tracker.marketplace import CACHE_VERSION, DEFAULT_MARKETPLACE_URL, MarketplaceCatalog
from tracker.store import UsageStore


def _jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


def import_directory(data_dir: Path, url: str) -> dict:
    engine = create_db_engine(url)
    store = UsageStore(engine)
    events = _jsonl(data_dir / "events.jsonl")
    # Later context lines supersede earlier ones for the same span.
    contexts = list({c["key"]: c for c in _jsonl(data_dir / "span_contexts.jsonl")}.values())
    result = {
        "events_read": len(events),
        "events_added": store.add_events(events, contexts),
        "span_contexts_read": len(contexts),
    }

    cache_path = data_dir / "marketplace_cache.json"
    if cache_path.exists():
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        if (cache.get("source") == DEFAULT_MARKETPLACE_URL
                and cache.get("version") == CACHE_VERSION):
            MarketplaceCatalog(engine).save(
                cache["agents"], datetime.fromisoformat(cache["loaded_at"]))
            result["catalog_agents"] = len(cache["agents"])

    teams_path = data_dir / "team_assignments.json"
    if teams_path.exists():
        assignments = json.loads(teams_path.read_text(encoding="utf-8"))
        result["team_members"] = store.teams.assign(assignments)

    result["calls"] = store.event_count()
    result["daily_rows"] = len(store.summary())
    engine.dispose()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--database-url", default=None,
                        help="Defaults to DATABASE_URL, else sqlite in DATA_DIR")
    args = parser.parse_args()
    print(json.dumps(import_directory(args.data_dir, args.database_url or database_url()),
                     indent=2))


if __name__ == "__main__":
    main()
