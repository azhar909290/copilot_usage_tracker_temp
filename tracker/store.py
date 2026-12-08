"""File-based storage: events.jsonl (ledger) + daily_usage.csv / daily_totals.csv."""
import csv
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from tracker.user_mapping import normalize_user, FILE_EXTENSION_PATTERN
from tracker.teams import DemoTeams
from tracker.reconcile import reconcile
from tracker.parser import span_contexts

DAILY_TZ = ZoneInfo(os.getenv("DAILY_TZ", "Asia/Kolkata"))

DAILY_FIELDS = [
    "date", "user", "agent", "model",
    "requests", "input_tokens", "output_tokens", "total_tokens", "cost", "unpriced_requests",
    "latency_ms_total", "latency_requests",
    "first_seen", "last_seen",
]
TOTAL_FIELDS = ["date", "requests", "input_tokens", "output_tokens", "total_tokens", "cost"]


def _evidence(context: dict) -> set[tuple]:
    facts = set()
    for tier, field in ((2, "span_user"), (1, "resource_user")):
        user = normalize_user(context.get(field))
        if user:
            facts.update((link, tier, user) for link in context.get("identity_links", []))
    return facts


class UsageStore:
    def __init__(self, data_dir: str):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.dir / "events.jsonl"
        self.daily_path = self.dir / "daily_usage.csv"
        self.totals_path = self.dir / "daily_totals.csv"
        self.contexts_path = self.dir / "span_contexts.jsonl"
        self._lock = threading.Lock()
        self._seen: set[str] = set()
        self._daily: dict[tuple, dict] = {}
        self._events: list[dict] = []
        self._ledger: list[dict] = []
        self._contexts: dict[str, dict] = {}
        self._evidence: set[tuple] = set()
        self._dirty = False
        self._teams = DemoTeams()
        self._replay()

    def _accumulate(self, e: dict) -> None:
        raw_user = e.get("user")
        normalized = normalize_user(raw_user)
        if normalized:
            user = normalized
        elif raw_user and not FILE_EXTENSION_PATTERN.search(str(raw_user)):
            user = str(raw_user).strip()
        else:
            user = "unknown"
        e["user"] = user

        if e.get("timestamp"):
            timestamp = datetime.fromisoformat(e["timestamp"])
            if timestamp.tzinfo is None:
                raise ValueError("Usage event timestamp must include a timezone")
            e["date"] = timestamp.astimezone(DAILY_TZ).date().isoformat()
            ts_utc = timestamp.astimezone(timezone.utc).isoformat()
        else:
            ts_utc = None

        k = (e["date"], user, e["agent"], e["model"])
        r = self._daily.setdefault(
            k,
            dict(requests=0, input_tokens=0, output_tokens=0, total_tokens=0,
                 cost=0.0, unpriced_requests=0, latency_ms_total=0.0, latency_requests=0,
                 first_seen=None, last_seen=None),
        )
        if ts_utc:
            r["first_seen"] = min(r["first_seen"] or ts_utc, ts_utc)
            r["last_seen"] = max(r["last_seen"] or ts_utc, ts_utc)
        r["requests"] += 1
        r["input_tokens"] += e["input_tokens"]
        r["output_tokens"] += e["output_tokens"]
        r["total_tokens"] += e["input_tokens"] + e["output_tokens"]
        latency_ms = e.get("latency_ms")
        if latency_ms is not None:
            r["latency_ms_total"] += latency_ms
            r["latency_requests"] += 1
        r["cost"] += e["cost"]
        if not e["priced"]:
            r["unpriced_requests"] += 1

    def _replay(self) -> None:
        if self.contexts_path.exists():
            with open(self.contexts_path, encoding="utf-8") as source:
                for line in source:
                    context = json.loads(line)
                    self._contexts[context["key"]] = context
                    self._evidence.update(_evidence(context))
        if not self.events_path.exists():
            return
        with open(self.events_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                e = json.loads(line)
                if e["key"] in self._seen:
                    continue
                self._seen.add(e["key"])
                self._ledger.append(e)
        self._rebuild()
        self._flush_csv()

    def _refresh(self) -> None:
        # Reconciliation spans the whole ledger, so it runs on read rather than per upload.
        if self._dirty:
            self._rebuild()
            self._flush_csv()
            self._dirty = False

    def _rebuild(self) -> None:
        contexts = dict(self._contexts)
        for event in self._ledger:
            if event.get("correlation"):
                contexts.setdefault(event["key"], event["correlation"])
            else:
                legacy = self._legacy_context(event)
                if legacy:
                    contexts.setdefault(event["key"], legacy)
        self._daily.clear()
        self._events = reconcile(self._ledger, list(contexts.values()))
        for event in self._events:
            self._accumulate(event)

    @staticmethod
    def _legacy_context(event: dict) -> dict | None:
        # Older unknown events kept raw attributes instead of a correlation record.
        if not (event.get("span_attributes") or event.get("resource_attributes")):
            return None
        trace, _, span = event["key"].partition(":")

        def attributes(values):
            return [{"key": k, "value": {"stringValue": str(v)}} for k, v in values.items()]

        return span_contexts({"resourceSpans": [{
            "resource": {"attributes": attributes(event.get("resource_attributes", {}))},
            "scopeSpans": [{"spans": [{
                "traceId": trace, "spanId": span,
                "attributes": attributes(event.get("span_attributes", {})),
            }]}],
        }]})[0]

    def _write_csv(self, path: Path, fields: list[str], rows: list[dict]) -> None:
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)
        os.replace(tmp, path)

    def add_events(self, events: list[dict], contexts: list[dict] | None = None) -> int:
        with self._lock:
            new = []
            keys = set()
            for event in events:
                if event["key"] not in self._seen and event["key"] not in keys:
                    new.append(dict(event))
                    keys.add(event["key"])
            changed_contexts = [c for c in (contexts or [])
                                if self._contexts.get(c["key"]) != c]
            if not new and not changed_contexts:
                return 0
            if changed_contexts:
                with open(self.contexts_path, "a", encoding="utf-8") as target:
                    for context in changed_contexts:
                        target.write(json.dumps(context) + "\n")
                        self._contexts[context["key"]] = context
                        self._evidence.update(_evidence(context))
            with open(self.events_path, "a", encoding="utf-8") as f:
                for e in new:
                    norm = normalize_user(e.get("user"))
                    if norm:
                        e["user"] = norm
                    f.write(json.dumps(e) + "\n")
                    self._seen.add(e["key"])
                    self._ledger.append(e)
            self._dirty = True
            return len(new)

    def novel_contexts(self, contexts: list[dict]) -> list[dict]:
        """Keep only span contexts that contribute identity evidence not yet retained."""
        with self._lock:
            seen = set(self._evidence)
            novel = []
            for context in contexts:
                facts = _evidence(context) - seen
                if facts:
                    novel.append(context)
                    seen |= facts
            return novel

    def assign_users(self, assignments: dict[str, str]) -> int:
        """Attach externally verified users to stored calls; also covers their sessions."""
        with self._lock:
            ledger = {e["key"]: e for e in self._ledger}
            contexts = []
            for key, user in assignments.items():
                event = ledger.get(key)
                user = normalize_user(user)
                if not event or not user:
                    continue
                context = dict(self._contexts.get(key) or event.get("correlation")
                               or self._legacy_context(event) or {"key": key})
                if context.get("span_user") == user:
                    continue
                context["span_user"] = user
                contexts.append(context)
        if contexts:
            self.add_events([], contexts)
        return len(contexts)

    def event_keys(self) -> set[str]:
        with self._lock:
            return set(self._seen)

    def delete_user(self, username: str) -> int:
        with self._lock:
            self._refresh()
            if not self.events_path.exists():
                self._teams.remove_user(username)
                return 0

            retained_lines = []
            deleted = 0
            resolved_keys = {
                e["key"] for e in self._events if e.get("user") == username
            }
            duplicate_keys = {
                key for e in self._events if e.get("user") == username
                for key in e.get("duplicate_keys", [])
            }
            removed_keys = resolved_keys | duplicate_keys
            with open(self.events_path, "r", encoding="utf-8") as source:
                for line in source:
                    event = json.loads(line)
                    if event["key"] in removed_keys:
                        deleted += 1
                    else:
                        retained_lines.append(line)

            if not deleted:
                self._teams.remove_user(username)
                return 0

            temp_path = self.events_path.with_suffix(".tmp")
            with open(temp_path, "w", encoding="utf-8") as target:
                target.writelines(retained_lines)
            os.replace(temp_path, self.events_path)

            self._seen.clear()
            self._daily.clear()
            self._events.clear()
            self._ledger.clear()
            retained_contexts = [
                c for c in self._contexts.values()
                if c["key"] not in removed_keys
                and normalize_user(c.get("span_user")) != username
                and normalize_user(c.get("resource_user")) != username
            ]
            with open(self.contexts_path, "w", encoding="utf-8") as target:
                for context in retained_contexts:
                    target.write(json.dumps(context) + "\n")
            self._contexts.clear()
            self._evidence.clear()
            self._replay()
            self._flush_csv()
            self._teams.remove_user(username)
            return deleted

    def _flush_csv(self) -> None:
        rows, totals = [], {}
        for (date, user, agent, model), r in sorted(self._daily.items()):
            rows.append(
                dict(date=date, user=user, agent=agent, model=model,
                     **{**r, "cost": round(r["cost"], 9)})
            )
            t = totals.setdefault(date, dict(requests=0, input_tokens=0, output_tokens=0,
                                             total_tokens=0, cost=0.0))
            for k in t:
                t[k] += r[k]
        self._write_csv(self.daily_path, DAILY_FIELDS, rows)
        self._write_csv(
            self.totals_path, TOTAL_FIELDS,
            [dict(date=d, **{**t, "cost": round(t["cost"], 9)}) for d, t in sorted(totals.items())],
        )

    def summary(self, since: str | None = None) -> list[dict]:
        with self._lock:
            self._refresh()
            return [
                 dict(date=d, user=u, agent=a, model=m,
                     **{**r, "cost": round(r["cost"], 9)},
                     latency_ms_avg=(r["latency_ms_total"] / r["latency_requests"]
                                  if r["latency_requests"] else None))
                for (d, u, a, m), r in sorted(self._daily.items())
                if since is None or d >= since
            ]

    def get_events(self, limit: int | None = None, offset: int = 0, since: str | None = None) -> list[dict]:
        with self._lock:
            self._refresh()
            events = [{k: v for k, v in e.items() if k != "correlation"} for e in self._events]
            if since:
                events = [e for e in events if e.get("date", "") >= since]
            if offset > 0:
                events = events[offset:]
                if limit and limit > 0:
                    return list(events[:limit])
                return list(events)
            if limit and limit > 0:
                return list(events[-limit:])
            return list(events)

    def event_count(self, since: str | None = None) -> int:
        with self._lock:
            self._refresh()
            if since:
                return sum(1 for e in self._events if e.get("date", "") >= since)
            return len(self._events)

    def get_teams(self) -> dict:
        with self._lock:
            self._refresh()
            users = sorted({user for _, user, _, _ in self._daily})
            return self._teams.for_users(users)
