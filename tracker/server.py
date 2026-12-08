"""OTLP/HTTP receiver that prices GenAI spans from VS Code / Copilot / custom agents."""
import gzip
import hmac
from datetime import datetime, timedelta
import json
import logging
import os
import threading
import time
import uuid
from typing import Annotated

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from google.protobuf.json_format import MessageToDict
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from tracker import schemas
from tracker.db import create_db_engine, database_url
from tracker.parser import parse_spans, span_contexts
from tracker.github_metrics import GitHubMetrics, GitHubMetricsError
from tracker.marketplace import MarketplaceCatalog
from tracker.pricing import PriceBook
from starlette.middleware.gzip import GZipMiddleware
from tracker.store import DAILY_TZ, UsageStore
from azure.monitor.opentelemetry import configure_azure_monitor


load_dotenv()

log = logging.getLogger("usage_api")
logging.basicConfig(level=logging.INFO)

applicationinsights_connection_string = os.getenv(
    "APPLICATIONINSIGHTS_CONNECTION_STRING", ""
).strip()
if applicationinsights_connection_string:
    configure_azure_monitor(
        connection_string=applicationinsights_connection_string,
        logger_name="usage_api",
    )
    log.info("Azure Monitor enabled for Application Insights")

app = FastAPI(
    title="Copilot Usage API",
    version="1.0.0",
    openapi_tags=[
        {"name": "Usage", "description": "Aggregated usage and cost reports."},
        {"name": "Agents", "description": "AgentVerse repository catalogue and agent usage."},
        {"name": "GitHub", "description": "Organization Copilot metrics."},
        {"name": "System", "description": "Service health checks."},
        {"name": "OpenTelemetry", "description": "OpenTelemetry ingestion endpoints."},
    ],
)
frontend_origins = [
    origin.strip()
    for origin in os.getenv(
        "FRONTEND_ORIGINS",
        "http://localhost:3000,http://127.0.0.1:3000",
    ).split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=frontend_origins,
    allow_methods=["GET", "DELETE"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)
prices = PriceBook()
engine = create_db_engine(database_url())
log.info("database_connected dialect=%s", engine.dialect.name)
store = UsageStore(engine)
marketplace = MarketplaceCatalog(engine)
github_metrics = GitHubMetrics()
ingest_lock = threading.Lock()

@app.middleware("http")
async def log_http_request(request: Request, call_next):
    request_id = uuid.uuid4().hex
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        duration_ms = (time.perf_counter() - started) * 1000
        log.exception(
            "http_request request_id=%s method=%s path=%s status=500 duration_ms=%.2f",
            request_id,
            request.method,
            request.url.path,
            duration_ms,
        )
        raise

    duration_ms = (time.perf_counter() - started) * 1000
    response.headers["X-Request-ID"] = request_id
    if request.url.path == "/api/v1/github/metrics":
        response.headers["Cache-Control"] = "private, no-store"
    log.info(
        "http_request request_id=%s method=%s path=%s status=%d duration_ms=%.2f",
        request_id,
        request.method,
        request.url.path,
        response.status_code,
        duration_ms,
    )
    return response


async def _body(request: Request) -> bytes:
    body = await request.body()
    if request.headers.get("content-encoding", "").lower() == "gzip":
        body = gzip.decompress(body)
    return body


@app.post(
    "/v1/traces",
    name="ingest_trace_batch",
    operation_id="ingest_trace_batch",
    tags=["OpenTelemetry"],
)
async def traces(request: Request):
    body = await _body(request)
    ctype = request.headers.get("content-type", "")
    if "json" in ctype:
        payload = json.loads(body)
    else:  # application/x-protobuf
        msg = ExportTraceServiceRequest()
        msg.ParseFromString(body)
        payload = MessageToDict(msg)

    with ingest_lock:
        events = parse_spans(payload, prices)
        contexts = store.novel_contexts(span_contexts(payload))
        known_keys = store.known_keys([e["key"] for e in events])
        added = store.add_events(events, contexts)
        # Raw, content-free records allow workspace-wide replay independently of arrival order.
        for context in contexts:
            log.info("gen_ai_span_context", extra={"record": json.dumps(context)})
        unique_events = {e["key"]: e for e in events if e["key"] not in known_keys}
        for event in unique_events.values():
            record = {k: v for k, v in event.items()
                      if k not in ("span_attributes", "resource_attributes")}
            log.info("gen_ai_usage_record", extra={"record": json.dumps(record)})
    if added:
        cost = sum(e["cost"] for e in unique_events.values())
        log.info("accepted %d usage spans, raw batch cost %.6f %s", added, cost, prices.currency)
        for ev in unique_events.values():
            dim = {
                "key": ev["key"],
                "timestamp": ev["timestamp"],
                "session_ids": ",".join(
                    link.removeprefix("session:")
                    for link in ev.get("correlation", {}).get("identity_links", [])
                    if link.startswith("session:")
                ),
                "user": ev["user"],
                "agent": ev["agent"],
                "model": ev["model"],
                "input_tokens": ev["input_tokens"],
                "output_tokens": ev["output_tokens"],
                "total_tokens": ev["total_tokens"],
                "cost": ev["cost"],
                "latency_ms": ev["latency_ms"] or 0,
            }
            log.info(
                "gen_ai_agent_call",
                extra={
                    **dim,
                    "custom_dimensions": dim,
                },
            )
            if ev["user"] == "unknown":
                span_attrs_summary = {
                    k: str(v)[:200] for k, v in ev.get("span_attributes", {}).items()
                } if "span_attributes" in ev else {}
                res_attrs_summary = {
                    k: str(v)[:200] for k, v in ev.get("resource_attributes", {}).items()
                } if "resource_attributes" in ev else {}
                extra_dim = {
                    **dim,
                    "span_keys": tuple(ev.get("span_attributes", {}).keys()),
                    "res_keys": tuple(ev.get("resource_attributes", {}).keys()),
                    "span_attrs": json.dumps(span_attrs_summary),
                    "resource_attrs": json.dumps(res_attrs_summary),
                }
                log.warning(
                    "unresolved_user_span key=%s model=%s tokens=%d agent=%s span_keys=%s res_keys=%s",
                    ev["key"],
                    ev["model"],
                    ev["total_tokens"],
                    ev["agent"],
                    list(ev.get("span_attributes", {}).keys())[:10],
                    list(ev.get("resource_attributes", {}).keys()),
                    extra={"custom_dimensions": extra_dim},
                )
    # OTLP success response (empty ExportTraceServiceResponse)
    if "json" in ctype:
        return Response(content="{}", media_type="application/json")
    return Response(content=b"", media_type="application/x-protobuf")


# VS Code may also push metrics/logs to the same endpoint; accept and ignore them.
@app.post("/v1/metrics")
@app.post("/v1/logs")
async def ignore(request: Request):
    await request.body()
    return Response(content="{}", media_type="application/json")


Days = Annotated[int | None, Query(
    ge=1, le=3660, description="Only include the last N days (in DAILY_TZ), today included",
)]


def _since(days: int | None):
    if days is None:
        return None
    return datetime.now(DAILY_TZ).date() - timedelta(days=days - 1)


@app.get("/usage", include_in_schema=False)
@app.get(
    "/api/v1/usage",
    name="get_usage_summary",
    operation_id="get_usage_summary",
    tags=["Usage"],
    response_model=schemas.UsageSummary,
    summary="Daily usage per user, agent and model",
)
def usage(days: Days = None):
    return {
        "currency": prices.currency,
        "rows": store.summary(since=_since(days)),
        "teams": store.get_teams(),
    }


@app.get(
    "/api/v1/usage/daily-totals",
    name="get_daily_totals",
    operation_id="get_daily_totals",
    tags=["Usage"],
    response_model=schemas.DailyTotals,
    summary="Daily usage across all users, agents and models",
)
def daily_totals(days: Days = None):
    return {"currency": prices.currency, "rows": store.daily_totals(since=_since(days))}


@app.get(
    "/api/v1/teams",
    name="get_teams",
    operation_id="get_teams",
    tags=["Usage"],
    response_model=schemas.Teams,
    summary="Team membership of observed users",
)
def get_teams():
    return store.get_teams()


@app.get("/activity", include_in_schema=False)
@app.get("/events", include_in_schema=False)
@app.get(
    "/api/v1/activity",
    name="get_activity_events",
    operation_id="get_activity_events",
    tags=["Usage"],
    response_model=schemas.CallEvents,
    include_in_schema=False,
)
@app.get(
    "/api/v1/events",
    name="get_events",
    operation_id="get_events",
    tags=["Usage"],
    response_model=schemas.CallEvents,
    summary="Individual reconciled LLM calls",
)
def activity_events(
    limit: Annotated[int | None, Query(
        ge=1, description="Page size; without an offset, returns the newest calls")] = None,
    offset: Annotated[int, Query(ge=0, description="Calls to skip, oldest first")] = 0,
    days: Days = None,
):
    since = _since(days)
    return {
        "currency": prices.currency,
        "total": store.event_count(since=since),
        "events": store.get_events(limit=limit, offset=offset, since=since),
    }


def _require_admin(authorization: str | None) -> None:
    expected_token = os.getenv("USER_DATA_DELETE_TOKEN")
    if not expected_token:
        raise HTTPException(status_code=503, detail="User data administration is not configured")

    scheme, separator, supplied_token = (authorization or "").partition(" ")
    if (not separator or scheme.lower() != "bearer"
            or not hmac.compare_digest(supplied_token.encode(), expected_token.encode())):
        raise HTTPException(
            status_code=401,
            detail="A valid bearer token is required",
            headers={"WWW-Authenticate": "Bearer"},
        )


@app.delete(
    "/api/v1/usage/users/{username}",
    name="delete_user_usage",
    operation_id="delete_user_usage",
    tags=["Usage"],
    response_model=schemas.DeletedUser,
    summary="Delete all usage and identity evidence for a user (admin)",
)
def delete_user_usage(username: str, authorization: str | None = Header(default=None)):
    _require_admin(authorization)
    deleted = store.delete_user(username)
    return {"user": username, "deleted_events": deleted}


@app.post(
    "/api/v1/usage/attributions",
    name="assign_call_users",
    operation_id="assign_call_users",
    tags=["Usage"],
    response_model=schemas.AttributionResult,
    summary="Attribute unknown calls to verified users (admin)",
)
def assign_call_users(assignments: dict[str, str],
                      authorization: str | None = Header(default=None)):
    """Attach verified users (call key -> user) to unknown calls and their sessions."""
    _require_admin(authorization)
    with ingest_lock:
        assigned = store.assign_users(assignments)
    return {"assigned": assigned, "unknown_calls_remaining": store.unknown_event_count()}


@app.get("/agents", include_in_schema=False)
@app.get(
    "/api/v1/agents",
    name="get_marketplace_agents",
    operation_id="get_marketplace_agents",
    tags=["Agents"],
    response_model=schemas.Catalog,
    summary="AgentVerse agent catalogue",
)
def agents():
    return marketplace.get()


@app.get(
    "/api/v1/github/metrics",
    name="get_github_metrics",
    operation_id="get_github_metrics",
    tags=["GitHub"],
)
def get_github_metrics():
    try:
        return github_metrics.get()
    except GitHubMetricsError as error:
        log.warning("github_metrics_unavailable error=%s", error)
        raise HTTPException(status_code=503, detail=str(error)) from error


def _warm_marketplace() -> None:
    try:
        marketplace.get()
    except Exception:
        log.warning("marketplace_warmup_failed", exc_info=True)


@app.on_event("startup")
async def warm_caches():
    """Pre-fetch the agent marketplace in the background so startup isn't blocked on GitHub."""
    threading.Thread(target=_warm_marketplace, name="marketplace-warmup", daemon=True).start()


@app.get("/health", include_in_schema=False)
@app.get(
    "/api/v1/health",
    name="get_service_health",
    operation_id="get_service_health",
    tags=["System"],
    response_model=schemas.Health,
    responses={503: {"description": "Database unavailable"}},
)
def health():
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as error:
        log.warning("health_database_unavailable error=%s", error)
        raise HTTPException(status_code=503, detail="Database unavailable") from error
    return {"ok": True, "database": engine.dialect.name}
