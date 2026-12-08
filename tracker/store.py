"""Database-backed usage store.

`usage_events` is the append-only ledger. Reconciliation spans the whole ledger, so it runs
lazily on read whenever the ledger version changed, writing each call's resolved user and
duplicate link back to the ledger and rematerializing `daily_usage`.
"""
import os
import threading
from collections import defaultdict
from datetime import date, datetime, timezone
from itertools import islice
from zoneinfo import ZoneInfo

from sqlalchemy import (
    bindparam, case, delete, false, func, insert, or_, select, update,
)
from sqlalchemy.engine import Connection, Engine

from tracker.db import (
    create_db_engine, daily_usage, span_contexts, store_state, usage_events,
)
from tracker.parser import span_contexts as parse_span_contexts
from tracker.reconcile import reconcile
from tracker.teams import TeamDirectory
from tracker.user_mapping import FILE_EXTENSION_PATTERN, normalize_user

DAILY_TZ = ZoneInfo(os.getenv("DAILY_TZ", "Asia/Kolkata"))
_CHUNK = 500


def _chunks(values, size=_CHUNK):
    iterator = iter(values)
    while chunk := list(islice(iterator, size)):
        yield chunk


def _as_date(value: str | date | None) -> date | None:
    if value is None or isinstance(value, date):
        return value
    return date.fromisoformat(value)


def _evidence(context: dict) -> set[tuple]:
    facts = set()
    for tier, field in ((2, "span_user"), (1, "resource_user")):
        user = normalize_user(context.get(field))
        if user:
            facts.update((link, tier, user) for link in context.get("identity_links", []))
    return facts


def _display_user(raw_user) -> str:
    normalized = normalize_user(raw_user)
    if normalized:
        return normalized
    if raw_user and not FILE_EXTENSION_PATTERN.search(str(raw_user)):
        return str(raw_user).strip() or "unknown"
    return "unknown"


def _context_record(context: dict) -> dict:
    return {
        "key": context["key"],
        "parent_key": context.get("parent_key"),
        "span_user": context.get("span_user"),
        "span_agent": context.get("span_agent"),
        "resource_user": context.get("resource_user"),
        "identity_links": list(context.get("identity_links") or []),
        "call_links": list(context.get("call_links") or []),
    }


def _context_from_row(row) -> dict:
    return {
        "key": row.span_key,
        "parent_key": row.parent_key,
        "span_user": row.span_user,
        "span_agent": row.span_agent,
        "resource_user": row.resource_user,
        "identity_links": list(row.identity_links or []),
        "call_links": list(row.call_links or []),
    }


def _ledger_event(row) -> dict:
    """Raw ledger row in the parser's event shape, as consumed by reconciliation."""
    event = {
        "key": row.event_key,
        "date": row.usage_date.isoformat(),
        "user": row.reported_user,
        "agent": row.agent,
        "request_model": row.request_model,
        "response_model": row.response_model,
        "model": row.model,
        "priced_as": row.priced_as,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "total_tokens": row.total_tokens,
        "latency_ms": row.latency_ms,
        "cost": row.cost,
        "priced": row.priced,
    }
    if row.occurred_at is not None:
        event["timestamp"] = row.occurred_at.isoformat()
    for field in ("correlation", "span_attributes", "resource_attributes"):
        if getattr(row, field) is not None:
            event[field] = getattr(row, field)
    return event


class UsageStore:
    def __init__(self, database: Engine | str):
        self.engine = create_db_engine(database) if isinstance(database, str) else database
        self._lock = threading.RLock()
        self._reconciled_once = False
        self.teams = TeamDirectory(self.engine)

    # ---- ingest -------------------------------------------------------------------------

    @staticmethod
    def _event_row(event: dict, ingested_at: datetime) -> dict:
        occurred_at = None
        if event.get("timestamp"):
            occurred_at = datetime.fromisoformat(event["timestamp"])
            if occurred_at.tzinfo is None:
                raise ValueError("Usage event timestamp must include a timezone")
            usage_date = occurred_at.astimezone(DAILY_TZ).date()
        else:
            usage_date = date.fromisoformat(event["date"])
        reported = normalize_user(event.get("user")) or str(event.get("user") or "unknown")
        input_tokens = int(event["input_tokens"])
        output_tokens = int(event["output_tokens"])
        return {
            "event_key": event["key"],
            "occurred_at": occurred_at,
            "usage_date": usage_date,
            "reported_user": reported,
            "username": _display_user(reported),
            "agent": event["agent"],
            "model": event["model"],
            "request_model": event.get("request_model"),
            "response_model": event.get("response_model"),
            "priced_as": event.get("priced_as"),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "latency_ms": event.get("latency_ms"),
            "cost": float(event["cost"]),
            "priced": bool(event["priced"]),
            "correlation": event.get("correlation"),
            "span_attributes": event.get("span_attributes"),
            "resource_attributes": event.get("resource_attributes"),
            "ingested_at": ingested_at,
        }

    @staticmethod
    def _existing_keys(connection: Connection, keys: list[str]) -> set[str]:
        found = set()
        for chunk in _chunks(keys):
            found.update(connection.scalars(
                select(usage_events.c.event_key).where(usage_events.c.event_key.in_(chunk))))
        return found

    @staticmethod
    def _stored_contexts(connection: Connection, keys: list[str] | None = None) -> dict[str, dict]:
        query = select(span_contexts)
        if keys is None:
            return {row.span_key: _context_from_row(row) for row in connection.execute(query)}
        stored = {}
        for chunk in _chunks(keys):
            for row in connection.execute(query.where(span_contexts.c.span_key.in_(chunk))):
                stored[row.span_key] = _context_from_row(row)
        return stored

    @staticmethod
    def _bump_ledger(connection: Connection) -> None:
        connection.execute(update(store_state).where(store_state.c.id == 1).values(
            ledger_version=store_state.c.ledger_version + 1))

    def known_keys(self, keys: list[str]) -> set[str]:
        """Return which of the given call keys are already in the ledger."""
        with self.engine.connect() as connection:
            return self._existing_keys(connection, list(dict.fromkeys(keys)))

    def add_events(self, events: list[dict], contexts: list[dict] | None = None) -> int:
        """Append unseen calls and new/changed span contexts; returns calls added."""
        with self._lock, self.engine.begin() as connection:
            batch = {}
            for event in events:
                batch.setdefault(event["key"], event)
            existing = self._existing_keys(connection, list(batch))
            now = datetime.now(timezone.utc)
            new = [self._event_row(e, now) for key, e in batch.items() if key not in existing]

            incoming = {c["key"]: _context_record(c) for c in contexts or []}
            stored = self._stored_contexts(connection, list(incoming))
            changed = [c for key, c in incoming.items() if stored.get(key) != c]
            if not new and not changed:
                return 0

            if changed:
                connection.execute(delete(span_contexts).where(
                    span_contexts.c.span_key.in_([c["key"] for c in changed if c["key"] in stored])))
                connection.execute(insert(span_contexts), [{
                    "span_key": c["key"], "parent_key": c["parent_key"],
                    "span_user": c["span_user"], "resource_user": c["resource_user"],
                    "span_agent": c["span_agent"], "identity_links": c["identity_links"],
                    "call_links": c["call_links"], "recorded_at": now,
                } for c in changed])
            if new:
                connection.execute(insert(usage_events), new)
            self._bump_ledger(connection)
            return len(new)

    def novel_contexts(self, contexts: list[dict]) -> list[dict]:
        """Keep only span contexts that contribute identity evidence not yet retained."""
        with self.engine.connect() as connection:
            rows = connection.execute(select(span_contexts).where(or_(
                span_contexts.c.span_user.is_not(None),
                span_contexts.c.resource_user.is_not(None),
            )))
            seen = set()
            for row in rows:
                seen |= _evidence(_context_from_row(row))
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
            with self.engine.connect() as connection:
                ledger = {}
                for chunk in _chunks(list(assignments)):
                    for row in connection.execute(
                            select(usage_events).where(usage_events.c.event_key.in_(chunk))):
                        ledger[row.event_key] = _ledger_event(row)
                stored = self._stored_contexts(connection, list(ledger))
            contexts = []
            for key, user in assignments.items():
                event = ledger.get(key)
                user = normalize_user(user)
                if not event or not user:
                    continue
                context = dict(stored.get(key) or event.get("correlation")
                               or self._legacy_context(event) or {"key": key})
                if context.get("span_user") == user:
                    continue
                context["span_user"] = user
                contexts.append(context)
            if contexts:
                self.add_events([], contexts)
            return len(contexts)

    # ---- reconciliation -----------------------------------------------------------------

    @staticmethod
    def _legacy_context(event: dict) -> dict | None:
        # Older unknown events kept raw attributes instead of a correlation record.
        if not (event.get("span_attributes") or event.get("resource_attributes")):
            return None
        trace, _, span = event["key"].partition(":")

        def attributes(values):
            return [{"key": k, "value": {"stringValue": str(v)}} for k, v in values.items()]

        return parse_span_contexts({"resourceSpans": [{
            "resource": {"attributes": attributes(event.get("resource_attributes") or {})},
            "scopeSpans": [{"spans": [{
                "traceId": trace, "spanId": span,
                "attributes": attributes(event.get("span_attributes") or {}),
            }]}],
        }]})[0]

    def _is_current(self, connection: Connection, lock: bool = False) -> tuple[bool, int]:
        query = select(store_state).where(store_state.c.id == 1)
        state = connection.execute(query.with_for_update() if lock else query).one()
        # Reconcile once per process too: user mappings may have changed since last run.
        current = self._reconciled_once and state.reconciled_version == state.ledger_version
        return current, state.ledger_version

    def _refresh(self) -> None:
        with self.engine.connect() as connection:
            if self._is_current(connection)[0]:
                return
        with self._lock, self.engine.begin() as connection:
            current, ledger_version = self._is_current(connection, lock=True)
            if current:
                return

            ledger = [_ledger_event(row) for row in
                      connection.execute(select(usage_events).order_by(usage_events.c.id))]
            contexts = self._stored_contexts(connection)
            for event in ledger:
                context = event.get("correlation") or self._legacy_context(event)
                if context:
                    contexts.setdefault(event["key"], context)

            target = {}
            for event in reconcile(ledger, list(contexts.values())):
                user = _display_user(event["user"])
                target[event["key"]] = (user, None)
                for duplicate in event.get("duplicate_keys", []):
                    target[duplicate] = (user, event["key"])
            current = {row.event_key: (row.username, row.duplicate_of) for row in connection.execute(
                select(usage_events.c.event_key, usage_events.c.username,
                       usage_events.c.duplicate_of))}
            changes = [{"b_key": key, "b_user": user, "b_duplicate": duplicate}
                       for key, (user, duplicate) in target.items()
                       if current.get(key) != (user, duplicate)]
            if changes:
                connection.execute(
                    update(usage_events)
                    .where(usage_events.c.event_key == bindparam("b_key"))
                    .values(username=bindparam("b_user"), duplicate_of=bindparam("b_duplicate")),
                    changes,
                )
            self._materialize_daily_usage(connection)
            connection.execute(update(store_state).where(store_state.c.id == 1).values(
                reconciled_version=ledger_version))
            self._reconciled_once = True

    @staticmethod
    def _materialize_daily_usage(connection: Connection) -> None:
        e = usage_events.c
        keys = (e.usage_date, e.username, e.agent, e.model)
        aggregate = (
            select(
                *keys,
                func.count().label("requests"),
                func.sum(e.input_tokens),
                func.sum(e.output_tokens),
                func.sum(e.total_tokens),
                func.sum(e.cost),
                func.sum(case((e.priced == false(), 1), else_=0)),
                func.coalesce(func.sum(e.latency_ms), 0.0),
                func.count(e.latency_ms),
                func.min(e.occurred_at),
                func.max(e.occurred_at),
            )
            .where(e.duplicate_of.is_(None))
            .group_by(*keys)
        )
        connection.execute(delete(daily_usage))
        connection.execute(insert(daily_usage).from_select([
            "usage_date", "username", "agent", "model", "requests", "input_tokens",
            "output_tokens", "total_tokens", "cost", "unpriced_requests", "latency_ms_total",
            "latency_requests", "first_seen", "last_seen",
        ], aggregate))

    # ---- reads --------------------------------------------------------------------------

    def summary(self, since: str | date | None = None) -> list[dict]:
        """Daily usage per (date, user, agent, model)."""
        self._refresh()
        d = daily_usage.c
        query = select(daily_usage).order_by(d.usage_date, d.username, d.agent, d.model)
        if since is not None:
            query = query.where(d.usage_date >= _as_date(since))
        with self.engine.connect() as connection:
            return [{
                "date": row.usage_date.isoformat(),
                "user": row.username,
                "agent": row.agent,
                "model": row.model,
                "requests": row.requests,
                "input_tokens": row.input_tokens,
                "output_tokens": row.output_tokens,
                "total_tokens": row.total_tokens,
                "cost": round(row.cost, 9),
                "unpriced_requests": row.unpriced_requests,
                "latency_ms_total": row.latency_ms_total,
                "latency_requests": row.latency_requests,
                "first_seen": row.first_seen.isoformat() if row.first_seen else None,
                "last_seen": row.last_seen.isoformat() if row.last_seen else None,
                "latency_ms_avg": (row.latency_ms_total / row.latency_requests
                                   if row.latency_requests else None),
            } for row in connection.execute(query)]

    def daily_totals(self, since: str | date | None = None) -> list[dict]:
        """Usage per day across all users, agents and models."""
        self._refresh()
        d = daily_usage.c
        query = (
            select(d.usage_date, func.sum(d.requests).label("requests"),
                   func.sum(d.input_tokens).label("input_tokens"),
                   func.sum(d.output_tokens).label("output_tokens"),
                   func.sum(d.total_tokens).label("total_tokens"),
                   func.sum(d.cost).label("cost"))
            .group_by(d.usage_date).order_by(d.usage_date)
        )
        if since is not None:
            query = query.where(d.usage_date >= _as_date(since))
        with self.engine.connect() as connection:
            return [{
                "date": row.usage_date.isoformat(),
                "requests": int(row.requests),
                "input_tokens": int(row.input_tokens),
                "output_tokens": int(row.output_tokens),
                "total_tokens": int(row.total_tokens),
                "cost": round(float(row.cost), 9),
            } for row in connection.execute(query)]

    @staticmethod
    def _calls_filter(since):
        conditions = [usage_events.c.duplicate_of.is_(None)]
        if since is not None:
            conditions.append(usage_events.c.usage_date >= _as_date(since))
        return conditions

    def get_events(self, limit: int | None = None, offset: int = 0,
                   since: str | date | None = None) -> list[dict]:
        """Reconciled calls in ingest order. Without an offset, `limit` keeps the newest."""
        self._refresh()
        e = usage_events.c
        query = select(usage_events).where(*self._calls_filter(since))
        newest_first = offset <= 0 and bool(limit and limit > 0)
        query = query.order_by(e.id.desc() if newest_first else e.id)
        if offset > 0:
            query = query.offset(offset)
        if limit and limit > 0:
            query = query.limit(limit)
        with self.engine.connect() as connection:
            rows = list(connection.execute(query))
            if newest_first:
                rows.reverse()
            duplicates = defaultdict(list)
            for chunk in _chunks([row.event_key for row in rows]):
                for key, original in connection.execute(
                        select(e.event_key, e.duplicate_of)
                        .where(e.duplicate_of.in_(chunk)).order_by(e.event_key)):
                    duplicates[original].append(key)
        return [{
            "key": row.event_key,
            "timestamp": row.occurred_at.isoformat() if row.occurred_at else None,
            "date": row.usage_date.isoformat(),
            "user": row.username,
            "agent": row.agent,
            "model": row.model,
            "request_model": row.request_model,
            "response_model": row.response_model,
            "priced_as": row.priced_as,
            "input_tokens": row.input_tokens,
            "output_tokens": row.output_tokens,
            "total_tokens": row.total_tokens,
            "latency_ms": row.latency_ms,
            "cost": row.cost,
            "priced": row.priced,
            "duplicate_keys": duplicates.get(row.event_key, []),
        } for row in rows]

    def event_count(self, since: str | date | None = None) -> int:
        self._refresh()
        with self.engine.connect() as connection:
            return connection.scalar(
                select(func.count()).select_from(usage_events).where(*self._calls_filter(since)))

    def unknown_event_count(self) -> int:
        self._refresh()
        with self.engine.connect() as connection:
            return connection.scalar(select(func.count()).select_from(usage_events).where(
                *self._calls_filter(None), usage_events.c.username == "unknown"))

    def get_teams(self) -> dict:
        self._refresh()
        with self.engine.connect() as connection:
            users = list(connection.scalars(select(daily_usage.c.username).distinct()))
        return self.teams.for_users(users)

    def ledger(self) -> tuple[list[dict], list[dict]]:
        """Raw calls and span contexts, e.g. to replay into another store."""
        with self.engine.connect() as connection:
            events = [_ledger_event(row) for row in
                      connection.execute(select(usage_events).order_by(usage_events.c.id))]
            contexts = list(self._stored_contexts(connection).values())
        return events, contexts

    # ---- administration -----------------------------------------------------------------

    def delete_user(self, username: str) -> int:
        """Delete a user's calls (and their duplicate spans) plus identity evidence."""
        with self._lock:
            self._refresh()
            with self.engine.begin() as connection:
                removed = set(connection.scalars(select(usage_events.c.event_key).where(
                    usage_events.c.username == username)))
                if removed:
                    contexts = connection.execute(select(
                        span_contexts.c.span_key, span_contexts.c.span_user,
                        span_contexts.c.resource_user))
                    stale_contexts = [
                        row.span_key for row in contexts
                        if row.span_key in removed
                        or normalize_user(row.span_user) == username
                        or normalize_user(row.resource_user) == username
                    ]
                    for chunk in _chunks(stale_contexts):
                        connection.execute(delete(span_contexts).where(
                            span_contexts.c.span_key.in_(chunk)))
                    connection.execute(delete(usage_events).where(
                        usage_events.c.username == username))
                    self._bump_ledger(connection)
            self.teams.remove_user(username)
            return len(removed)
