# Copilot Usage Tracker: HLD and LLD

## 1. Purpose and scope

This document describes the current implementation of the Copilot Usage Tracker: how OpenTelemetry data reaches the Python API, how it is stored and served, and how the dashboard retrieves and displays it.

This is an **as-built** description. It does not assume that Azure storage mounts, database services, or access controls exist unless they are configured outside this repository.

## 2. High-Level Design (HLD)

### 2.1 System context

```text
VS Code Copilot / custom-agent telemetry
                 |
                 | OTLP/HTTP: JSON or protobuf
                 v
       Azure App Service: Python API
       - receives and parses spans
       - normalizes and aggregates usage
       - stores event ledger and CSV projections
                 |
                 | GET /api/v1/usage
                 | GET /api/v1/agents
                 v
       Azure Static Web App: Next.js dashboard
       - fetches API data in the browser
       - filters, groups, and renders dashboard views
```

The Python API is deployed to the Azure Web App named `otel-data` by the backend workflow (`.github/workflows/main_otel-data.yml`). The frontend workflow builds and deploys the static dashboard and sets `NEXT_PUBLIC_USAGE_API_URL` to the API's Azure URL (`.github/workflows/azure-static-web-apps-polite-cliff-03667eb10.yml`).

### 2.2 Main data flow

1. A telemetry client exports trace batches to `POST /v1/traces`.
2. The API accepts OTLP JSON or protobuf (and decompresses gzip request bodies), then parses spans into usage events.
3. The store inserts unseen calls into the `usage_events` ledger table (deduplicated by span key) and bumps the ledger version.
4. On the next read, the store reconciles the whole ledger (user resolution, duplicate wrapper spans), writes the results back to `usage_events`, and rematerializes `daily_usage`.
5. The dashboard fetches usage data and agent catalogue data from the API, which reads them from the database.
6. The frontend stores the responses in page state and applies its filters and grouping calculations to render the views.

### 2.3 Storage and operational boundary

All data lives in a relational database accessed through SQLAlchemy Core ([`tracker/db.py`](../tracker/db.py)):

- **Production:** PostgreSQL (e.g. Azure Database for PostgreSQL – Flexible Server), configured with `DATABASE_URL` (`postgresql://user:pass@host:5432/db?sslmode=require`).
- **Local development and tests:** when `DATABASE_URL` is unset, a SQLite file at `DATA_DIR/usage.db` (default `data/usage.db`).

Tables are created on startup if missing. To migrate the legacy file-backed `data/` directory (`events.jsonl`, `span_contexts.jsonl`, `marketplace_cache.json`, `team_assignments.json`), run `venv/bin/python -m scripts.import_file_data` once with `DATABASE_URL` set; it is idempotent. The old CSV files are derived data and are not needed.

#### Data model

| Table | Grain | Purpose |
|---|---|---|
| `usage_events` | One row per priced LLM call span (`event_key` = `traceId:spanId`, unique) | Append-only ledger. `reported_user` is what the parser saw at ingest; `username` and `duplicate_of` are written by reconciliation. Calls with `duplicate_of` set are wrapper spans folded into another call and are excluded from reports. |
| `span_contexts` | One row per span carrying new identity evidence (`span_key`) | Content-free correlation (`parent_key`, `span_user`, `resource_user`, `identity_links`, `call_links`) used to resolve unknown users. |
| `daily_usage` | `(usage_date, username, agent, model)` | Materialized aggregate of non-duplicate calls: requests, tokens, cost, unpriced requests, latency totals, first/last seen. Rebuilt after each reconciliation. |
| `store_state` | Single row | `ledger_version` (bumped on every ledger write) and `reconciled_version`, so every instance knows when `daily_usage` is stale. |
| `teams`, `team_members` | Team name; one membership per user | Seeded from `tracker/team_assignments.py`; newly observed users are balanced across teams and persisted (`source = auto`). |
| `catalog_agents`, `catalog_state` | One row per catalogue agent; single state row | Persisted AgentVerse catalogue served when GitHub is unavailable. |

```text
usage_events.duplicate_of ──► usage_events.event_key
team_members.team         ──► teams.name
usage_events ──(reconcile + GROUP BY)──► daily_usage
```

Timestamps are stored in UTC; `usage_date` is the reporting day in `DAILY_TZ`. Because state lives in the database (not process memory), multiple App Service instances share records, deduplication, and reconciliation results.

Azure Monitor/Application Insights is optionally configured for service telemetry using `APPLICATIONINSIGHTS_CONNECTION_STRING`; it is separate from the usage event store.

## 3. Low-Level Design (LLD)

### 3.1 Components

#### FastAPI service — `tracker/server.py`

- Creates the database engine from `DATABASE_URL` (or SQLite in `DATA_DIR`) and the usage store.
- Receives trace exports at `POST /v1/traces`.
- Exposes usage, activity, agent-catalogue, GitHub metrics, health, and user-deletion endpoints.
- Logs HTTP request metadata and can send application telemetry to Azure Monitor.

#### Span parser — `tracker/parser.py`

- Reads token usage, model, timestamps, user, and agent attributes from spans.
- Skips spans without input or output token usage and configured operations to skip.
- Resolves identity and agent information from span/resource attributes and related context.
- Produces an event with a trace/span key, timestamp, user, agent, model, token counts, latency, cost, and priced status.

#### Usage store — `tracker/store.py`

- Inserts unseen calls into `usage_events`, deduplicated by span key, and upserts span contexts.
- Reconciles the full ledger lazily on read when `store_state` shows it is stale (and once per process start, so user-mapping changes apply).
- Materializes `daily_usage` with a single `INSERT … SELECT … GROUP BY`; daily totals are queried from it.
- Serves events with SQL filtering and pagination.
- Supports deleting a user's calls, duplicate spans, identity evidence, and team membership in one transaction.

Dates in usage rows are derived in the configured `DAILY_TZ` time zone (default `Asia/Kolkata`).

#### Dashboard — `frontend/src/app/dashboard/page.tsx`

- Resolves its API base from `NEXT_PUBLIC_USAGE_API_URL`; the local default is `http://127.0.0.1:4318`.
- Fetches `/api/v1/usage` and `/api/v1/agents` in parallel with browser caching disabled.
- Checks response status, parses JSON, then populates usage rows, events, team data, currency, and catalogue state.
- Uses frontend utilities in `frontend/src/lib/usage.ts` for filtering and aggregation before rendering.

#### Agent catalogue — `tracker/marketplace.py`

- Loads catalogue data from its configured source.
- Keeps a memory cache and persists the catalogue in the `catalog_agents` / `catalog_state` tables.
- Returns freshness and error information along with the catalogue, and can serve cached data when refresh fails.

### 3.2 API design

#### Ingestion: `POST /v1/traces`

**Input:** OTLP trace batch in JSON or protobuf format. Gzip-encoded request bodies are decompressed.

**Processing:** Decode request, parse spans, add unique usage events to the store.

**Response:** Empty OTLP success response (`{}` for JSON or an empty protobuf response).

#### Dashboard usage: `GET /api/v1/usage`

Example response shape:

```json
{
  "currency": "USD",
  "rows": [],
  "teams": {}
}
```

- `rows`: daily aggregates grouped by date, user, agent, and model (from `daily_usage`).
- `teams`: team names and user assignments.
- `currency`: currency label used by the API.

Every endpoint declares a typed response model ([`tracker/schemas.py`](../tracker/schemas.py)); the full contract is browsable at `/docs` (OpenAPI). `days` (optional, ≥ 1) limits results to the last N days in `DAILY_TZ`, today included.

#### Agent catalogue: `GET /api/v1/agents`

Returns the agent catalogue and metadata, including source, load time, stale status, and any refresh error.

#### Other endpoints

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/events?days=&limit=&offset=` | Reconciled individual calls with `total`; `limit` without `offset` returns the newest calls (`/api/v1/activity` is an alias) |
| `GET /api/v1/usage/daily-totals?days=` | Daily totals across users, agents, and models |
| `GET /api/v1/teams` | Team membership for observed users |
| `POST /api/v1/usage/attributions` | Attributes unknown calls to verified users; requires the bearer token |
| `DELETE /api/v1/usage/users/{username}` | Deletes a user's events; requires a configured bearer token |
| `GET /api/v1/github/metrics` | Retrieves GitHub organization metrics through a separate integration |
| `GET /api/v1/health` | Service health, including a database connectivity check (503 if unavailable) |

### 3.3 Dashboard request sequence

```text
Browser loads dashboard
    |
    +-- GET {API_BASE}/api/v1/usage
    |
    +-- GET {API_BASE}/api/v1/agents
             |
             v
     Check HTTP responses and parse JSON
             |
             v
     Set page state: rows, events, teams, currency, catalogue
             |
             v
     Apply client-side filters/grouping and render
```

### 3.4 Event and aggregate shapes

An event records one usage-bearing span. Its fields include:

```text
key, timestamp, date, user, agent,
request_model, response_model, model,
input_tokens, output_tokens, total_tokens,
priced_as, latency_ms, cost, priced, duplicate_keys
```

The aggregate key is `(date, user, agent, model)`. Aggregate values include request count, input/output/total tokens, cost, unpriced request count, first/last seen times, and average latency.

## 4. Current constraints and considerations

- **Durability:** Set `DATABASE_URL` in App Service. Without it the service falls back to SQLite on the local filesystem, which is suitable only for development.
- **Schema changes:** Tables are created with `create_all`, which does not alter existing tables; introduce a migration tool (e.g. Alembic) before changing columns.
- **Reconciliation cost:** Reconciliation reads the whole ledger after each change. This is fast at current volumes but grows linearly with retained calls.
- **Response size:** `GET /api/v1/events` without `limit` returns every call in range; use `days`/`limit`/`offset` for large ranges.
- **API access:** The usage GET endpoint has no application-level authentication in this code. CORS is not an authentication mechanism; access should be controlled by an authenticated proxy or equivalent Azure controls if the data is private.
- **Privacy:** User identity is included in events and dashboard responses. Telemetry capture settings and retention/access controls should be reviewed for the deployment.

## 5. Source files

- Backend API and routes: [`tracker/server.py`](../tracker/server.py)
- Span parsing: [`tracker/parser.py`](../tracker/parser.py)
- Database schema and engine: [`tracker/db.py`](../tracker/db.py)
- Usage store: [`tracker/store.py`](../tracker/store.py)
- API response models: [`tracker/schemas.py`](../tracker/schemas.py)
- Dashboard data fetching: [`frontend/src/app/dashboard/page.tsx`](../frontend/src/app/dashboard/page.tsx)
- Dashboard data utilities: [`frontend/src/lib/usage.ts`](../frontend/src/lib/usage.ts)
- Agent catalogue cache: [`tracker/marketplace.py`](../tracker/marketplace.py)
- Backend deployment workflow: [`.github/workflows/main_otel-data.yml`](../.github/workflows/main_otel-data.yml)
- Frontend deployment workflow: [`.github/workflows/azure-static-web-apps-polite-cliff-03667eb10.yml`](../.github/workflows/azure-static-web-apps-polite-cliff-03667eb10.yml)
