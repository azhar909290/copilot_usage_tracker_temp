"""Relational schema and engine setup.

PostgreSQL (e.g. Azure Database for PostgreSQL) is the production target; SQLite is the
zero-configuration default for local development and tests. Both use the same schema.
"""
import os
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import (
    JSON, BigInteger, Boolean, Column, Date, DateTime, Float, ForeignKey, Integer, MetaData,
    Numeric, String, Table, Text, TypeDecorator, create_engine, event, insert, select,
)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError


class UTCDateTime(TypeDecorator):
    """Timezone-aware timestamp stored in UTC on every dialect."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if value.tzinfo is None:
            raise ValueError("Timestamps must include a timezone")
        value = value.astimezone(timezone.utc)
        return value if dialect.name == "postgresql" else value.replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


Money = Numeric(20, 10, asdecimal=False)
# SQLite only auto-increments INTEGER PRIMARY KEY columns.
Identifier = BigInteger().with_variant(Integer, "sqlite")

metadata = MetaData()

# Raw usage ledger: one row per priced LLM call span. Rows are never rewritten except for
# the reconciliation outputs (`username`, `duplicate_of`).
usage_events = Table(
    "usage_events", metadata,
    Column("id", Identifier, primary_key=True, autoincrement=True),
    Column("event_key", String, nullable=False, unique=True,
           comment="traceId:spanId of the call span"),
    Column("occurred_at", UTCDateTime, comment="Span start; null for legacy events"),
    Column("usage_date", Date, nullable=False, index=True,
           comment="Reporting day in DAILY_TZ"),
    Column("reported_user", String, nullable=False,
           comment="User attributed by the parser at ingest"),
    Column("username", String, nullable=False, index=True,
           comment="User after workspace-wide reconciliation"),
    Column("agent", String, nullable=False),
    Column("model", String, nullable=False),
    Column("request_model", String),
    Column("response_model", String),
    Column("priced_as", String),
    Column("input_tokens", BigInteger, nullable=False),
    Column("output_tokens", BigInteger, nullable=False),
    Column("total_tokens", BigInteger, nullable=False),
    Column("latency_ms", Float),
    Column("cost", Money, nullable=False),
    Column("priced", Boolean, nullable=False),
    Column("duplicate_of", String,
           ForeignKey("usage_events.event_key", ondelete="SET NULL"), index=True,
           comment="Set when this call is a duplicate wrapper span of another call"),
    Column("correlation", JSON, comment="Content-free span context used for reconciliation"),
    Column("span_attributes", JSON, comment="Raw attributes kept only for unresolved users"),
    Column("resource_attributes", JSON),
    Column("ingested_at", UTCDateTime, nullable=False),
)

# Content-free identity evidence from any span (including non-usage spans).
span_contexts = Table(
    "span_contexts", metadata,
    Column("span_key", String, primary_key=True),
    Column("parent_key", String),
    Column("span_user", String),
    Column("resource_user", String),
    Column("span_agent", String),
    Column("identity_links", JSON, nullable=False),
    Column("call_links", JSON, nullable=False),
    Column("recorded_at", UTCDateTime, nullable=False),
)

# Materialized from usage_events after each reconciliation; duplicates excluded.
daily_usage = Table(
    "daily_usage", metadata,
    Column("usage_date", Date, primary_key=True),
    Column("username", String, primary_key=True),
    Column("agent", String, primary_key=True),
    Column("model", String, primary_key=True),
    Column("requests", BigInteger, nullable=False),
    Column("input_tokens", BigInteger, nullable=False),
    Column("output_tokens", BigInteger, nullable=False),
    Column("total_tokens", BigInteger, nullable=False),
    Column("cost", Money, nullable=False),
    Column("unpriced_requests", BigInteger, nullable=False),
    Column("latency_ms_total", Float, nullable=False),
    Column("latency_requests", BigInteger, nullable=False),
    Column("first_seen", UTCDateTime),
    Column("last_seen", UTCDateTime),
)

# Single row tracking whether daily_usage/username reflect the current ledger.
store_state = Table(
    "store_state", metadata,
    Column("id", Integer, primary_key=True),
    Column("ledger_version", BigInteger, nullable=False),
    Column("reconciled_version", BigInteger, nullable=False),
)

teams = Table(
    "teams", metadata,
    Column("name", String(64), primary_key=True),
    Column("position", Integer, nullable=False),
)

team_members = Table(
    "team_members", metadata,
    Column("username", String, primary_key=True),
    Column("team", String(64), ForeignKey("teams.name"), nullable=False),
    Column("source", String(16), nullable=False, comment="seed or auto"),
)

# Cached AgentVerse catalogue loaded from GitHub.
catalog_agents = Table(
    "catalog_agents", metadata,
    Column("agent_id", String, primary_key=True),
    Column("position", Integer, nullable=False, comment="Order returned by the catalogue"),
    Column("name", String, nullable=False),
    Column("display_name", String, nullable=False),
    Column("description", Text, nullable=False),
    Column("argument_hint", Text, nullable=False),
    Column("plugin_id", String, nullable=False),
    Column("plugin_name", String, nullable=False),
    Column("version", String(64), nullable=False),
    Column("status", String(64), nullable=False),
    Column("path", String(512), nullable=False),
    Column("url", String(1024), nullable=False),
    Column("kind", String(32), nullable=False),
    Column("has_definition", Boolean, nullable=False),
    Column("skills", JSON, nullable=False),
    Column("catalogue", String),
)

catalog_state = Table(
    "catalog_state", metadata,
    Column("id", Integer, primary_key=True),
    Column("source", String(1024), nullable=False),
    Column("schema_version", Integer, nullable=False),
    Column("loaded_at", UTCDateTime, nullable=False),
)


def database_url() -> str:
    """DATABASE_URL, or a SQLite file in DATA_DIR for local development."""
    url = os.getenv("DATABASE_URL", "").strip()
    if url:
        # Accept provider-style URLs and use the psycopg 3 driver.
        if url.startswith("postgres://"):
            url = "postgresql://" + url.removeprefix("postgres://")
        if url.startswith("postgresql://"):
            url = "postgresql+psycopg://" + url.removeprefix("postgresql://")
        return url
    return sqlite_url(os.getenv("DATA_DIR", "data"))


def sqlite_url(directory: str | Path) -> str:
    path = Path(directory)
    path.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{(path / 'usage.db').resolve()}"


def create_db_engine(url: str) -> Engine:
    if url.startswith("sqlite"):
        engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()
    else:
        engine = create_engine(url, pool_pre_ping=True, pool_recycle=1800)
    init_schema(engine)
    return engine


def init_schema(engine: Engine) -> None:
    metadata.create_all(engine)
    try:
        with engine.begin() as connection:
            if connection.execute(select(store_state.c.id)).first() is None:
                connection.execute(insert(store_state).values(
                    id=1, ledger_version=1, reconciled_version=0))
    except IntegrityError:
        pass  # Another instance created the row concurrently.
