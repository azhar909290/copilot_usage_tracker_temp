"""Public API response models (the contract consumed by the dashboard)."""
from pydantic import BaseModel, Field


class UsageRow(BaseModel):
    """Usage for one (date, user, agent, model) combination."""

    date: str = Field(description="Reporting day (YYYY-MM-DD) in the configured DAILY_TZ")
    user: str
    agent: str
    model: str
    requests: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cost: float
    unpriced_requests: int = Field(description="Calls whose model had no known price")
    latency_ms_total: float
    latency_requests: int = Field(description="Calls that reported a latency")
    latency_ms_avg: float | None
    first_seen: str | None = Field(description="Earliest call start (UTC, ISO 8601)")
    last_seen: str | None = Field(description="Latest call start (UTC, ISO 8601)")


class Teams(BaseModel):
    demo: bool
    organization: str
    names: list[str]
    assignments: dict[str, str] = Field(description="User -> team for observed users")


class UsageSummary(BaseModel):
    currency: str
    rows: list[UsageRow]
    teams: Teams


class DailyTotal(BaseModel):
    date: str
    requests: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cost: float


class DailyTotals(BaseModel):
    currency: str
    rows: list[DailyTotal]


class CallEvent(BaseModel):
    """One reconciled LLM call; duplicate wrapper spans are folded into `duplicate_keys`."""

    key: str = Field(description="traceId:spanId of the call span")
    timestamp: str | None = Field(description="Call start (UTC, ISO 8601)")
    date: str
    user: str
    agent: str
    model: str
    request_model: str | None
    response_model: str | None
    priced_as: str | None
    input_tokens: int
    output_tokens: int
    total_tokens: int
    latency_ms: float | None
    cost: float
    priced: bool
    duplicate_keys: list[str]


class CallEvents(BaseModel):
    currency: str
    total: int = Field(description="Calls matching the filter, ignoring pagination")
    events: list[CallEvent]


class CatalogAgent(BaseModel):
    id: str
    name: str
    display_name: str
    description: str
    argument_hint: str
    plugin_id: str
    plugin_name: str
    version: str
    status: str
    path: str
    url: str
    kind: str
    skills: list[str]
    has_definition: bool
    catalogue: str | None


class Catalog(BaseModel):
    source: str
    loaded_at: str | None
    stale: bool = Field(description="True when serving the cached catalogue after a failed refresh")
    error: str | None
    agents: list[CatalogAgent]


class DeletedUser(BaseModel):
    user: str
    deleted_events: int


class AttributionResult(BaseModel):
    assigned: int
    unknown_calls_remaining: int


class Health(BaseModel):
    ok: bool
    database: str
