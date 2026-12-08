# Per-Agent LLM Usage

Each LLM call processes input tokens and usually generates output tokens. Use
the provider's reported usage, not a count of characters or a guessed token count.
An agent invocation can make multiple LLM calls, including calls from subagents.

## VS Code Copilot Agents

Start the receiver from this directory in WSL:

```sh
venv/bin/python run.py
```

In VS Code user settings, enable the built-in exporter:

```json
{
  "github.copilot.chat.otel.enabled": true,
  "github.copilot.chat.otel.exporterType": "otlp-http",
  "github.copilot.chat.otel.otlpEndpoint": "http://localhost:4318",
  "github.copilot.chat.otel.captureContent": false
}
```

Reload the VS Code window after changing these settings. Environment variables
can override settings. These settings require a Copilot Chat version supporting
OpenTelemetry. See the [official monitoring documentation](https://code.visualstudio.com/docs/copilot/guides/monitoring-agents).

### Organization-Wide Identity Capture (managed-settings.json)

This is the recommended configuration for capturing every team member's identity
automatically without each user having to configure anything manually.

In your `.github-private/managed-settings.json` (applied via your GitHub organization
policy), use this configuration:

```json
{
  "telemetry": {
    "enabled": true,
    "endpoint": "https://<your-azure-receiver>.azurewebsites.net",
    "protocol": "http/protobuf",
    "capture": {
      "identity": true
    },
    "captureContent": false,
    "lockCaptureContent": true,
    "serviceName": "copilot",
    "resourceAttributes": {
      "deployment.environment": "production"
    }
  }
}
```

**What `"capture": { "identity": true }` does for every user in your org:**

| What is captured | Attribute key in OTel span |
| :--- | :--- |
| GitHub account login (e.g. `alice`, `bob`) | `user.name` |
| Local OS username | `process.user.name` *(normalized through the alias mapping)* |
| Machine hostname | `host.name` |

With `captureIdentity` enabled at the **managed (org) level**, every Copilot Chat
user in your organization automatically emits their GitHub login on each trace.
The receiver picks this up from `user.name` on the root span and attributes **all**
LLM sub-calls in that trace to that user — including background spans like
`thinkingTitle` and `XtabProvider` that would otherwise fall into `unknown`.

> **Important:** Do **not** add `user.name` as a static value in `resourceAttributes`.
> The managed setting `"capture": { "identity": true }` makes Copilot Chat inject
> each user's **actual** GitHub login dynamically per-session. A static
> `resourceAttributes` entry would overwrite every user's identity with the same
> fixed value.

**Summary of fields in your current managed-settings.json:**

| Field | Keep as-is? | Reason |
| :--- | :---: | :--- |
| `"enabled": true` | ✅ Yes | Required to turn on OTel export |
| `"endpoint"` | ✅ Yes | Your Azure receiver URL |
| `"protocol": "http/protobuf"` | ✅ Yes | Standard OTLP protocol |
| `"capture": { "identity": true }` | ✅ Yes | **This is the key setting** — auto-captures each user's GitHub login |
| `"captureContent": false` | ✅ Yes | Keeps prompt/response content private |
| `"lockCaptureContent": true` | ✅ Yes | Prevents individual users from enabling content capture |
| `"serviceName": "copilot"` | ✅ Yes | Labels all spans with the service name |
| `"resourceAttributes": { "deployment.environment": "production" }` | ✅ Yes | Adds an org-level tag to every span |

Unknown calls can result from missing identity attributes, out-of-order exports,
or conflicting identities. Enable approved identity capture on the emitting clients.
The receiver retains content-free identity evidence from all spans, including
non-usage root spans, so later batches can repair earlier calls.

For Copilot custom agents, the tracker prefers `copilot_chat.mode_name` on the
nearest available agent invocation over internal labels such as `panel/editAgent`.
Otherwise it uses `gen_ai.agent.name` on the LLM span or an available ancestor.
Parent `invoke_agent` token rollups are
excluded to avoid counting the same tokens twice. Nested agents with distinct
names are grouped separately, not charged to both parent and child.

Coverage depends on what the client exports. A custom agent cannot be identified
by its markdown filename unless the runtime exports that identity. Spans without
an agent name or an available named ancestor fall back to `service.name`. A parent
that arrives in a later batch does not retroactively relabel existing events.
For reliable custom-agent attribution, set the name on each LLM-call span.

If a plugin agent is missing, check the GitHub Copilot Chat output for `[OTel]`
initialization and export errors. Configure OTel in VS Code **User** settings;
the installed extension defines these as application-scoped settings, so workspace
settings are not sufficient. Keep the Azure collector URL for cloud reporting.
Deploy receiver changes to Azure before expecting new attribution in the cloud;
existing usage rows are not retroactively renamed by this parser change.

Optional identity capture (`github.copilot.chat.otel.captureIdentity`) records
the authenticated account name, OS username, and machine hostname for Local
harness sessions; enable it only with appropriate consent and retention policy.
No prompt or response content is needed for usage tracking.

If identity capture is disabled or managed settings prohibit enabling it, you
can attribute usage with an explicitly supplied GitHub alias instead. Set the
`OTEL_RESOURCE_ATTRIBUTES` environment variable for the VS Code process:

```text
OTEL_RESOURCE_ATTRIBUTES=user.name=octocat
```

This adds only the supplied `user.name` resource attribute; the tracker uses it
to group usage by user. The tracker also accepts `enduser.id` and `user.id`.
If your organization manages OTel resource attributes, its managed value
overrides `OTEL_RESOURCE_ATTRIBUTES`, so ask your administrator to configure
the approved alias there. This alternative does not enable machine identity
capture.

### Why several user names can appear

The receiver groups usage by the identity it finds on each span or its ancestors.
Identity comes from span attributes (`user.name`, `enduser.id`, `github.actor`, etc.)
or resource attributes pushed by the OTel SDK on every client machine.
If two different attribute keys are used by different parts of the client, they may
resolve to the same person but appear as different labels in the ledger.
An OS-style name in the User column means that name was supplied through
`user.name`, `enduser.id`, or `user.id`; the ledger alone cannot prove which client
configuration supplied it. The receiver also accepts `process.user.name` as a resource fallback, normalizing
configured OS aliases and employee IDs to their GitHub account.

The receiver resolves identity in this order:

1. The call span, then its ancestor spans (span attributes only).
2. Another span in the same trace, then the same conversation/session, that
   carries a span-level identity.
3. The call's own resource identity (for example, `OTEL_RESOURCE_ATTRIBUTES`).
4. A resource identity seen on the same trace, then session, in another resource
   group or earlier batch.

Span identity describes the request, while resource identity describes the
sending process, so a GitHub login on a parent span wins over an OS-style
resource `user.name`. If one trace or session carries two different identities
at the same level, it is not used for inheritance, so calls fall back to the
next step or `unknown` rather than being charged to the wrong user. Recognized
user attributes are `user.name`, `enduser.id`, `user.id`, `github.actor`,
`github.user.login`, `github.user`, `actor.login`, `user.login`,
`enduser.pseudo.id`, `copilot.user`, `copilot.user.login`, and `copilot.actor`.

The parser caches earlier batches, while the store independently reconciles the
whole retained ledger against `span_contexts.jsonl` (only spans that add new
identity evidence are retained). Reconciliation runs when data is read, not on
every upload. This includes parent/trace,
conversation/session, explicit user IDs/OIDs, and unique service-instance IDs.
An OID is an identity link, not a display username. Co-observed identities can
resolve anonymous calls; conflicting evidence stays unknown. Neither hostname
alone nor proximity to another person's call is sufficient evidence.

The raw ledger remains intact for audit. Summaries, totals, and recorded calls
use the reconciled view, including on restart. Exact repeated span keys count
once. A `copilotLanguageModelWrapper`/provider pair counts once only when model
(ignoring its provider prefix) and both token counts match, with a shared request
ID, parent relationship, or tightly nested timing plus a shared trace, session,
or known person. Timing fallback requires one span nested in the other, starting
within two seconds of it.
Ambiguous many-to-one matches and calls from different known people remain
separate. The provider row is retained with `duplicate_keys` for audit.

### Replaying Log Analytics data

The API dashboard reads the file-backed ledger, not Log Analytics directly.
Azure telemetry is append-only: reconciliation does not delete workspace rows.
New ingestion exports `gen_ai_usage_record` and `gen_ai_span_context` (new identity
evidence only) logs with a
JSON `record` dimension, preserving original timestamps, span IDs, correlation
IDs, and direct identity evidence without prompt/response content.
`gen_ai_agent_call` is a compatibility/raw log; do not sum it as reconciled usage. It
also carries `key` and `session_ids` dimensions for correlation.

Use an existing Azure CLI login with permission to query the workspace-backed
Application Insights application:

```sh
venv/bin/python -m scripts.reconcile_workspace \
  --app-id <Application-Insights-AppId> \
  --start 2026-11-26T00:00:00+00:00 --end 2026-11-28T00:00:00+00:00 \
  --data-dir data --save-export /secure/path/workspace-rows.json
```

This previews repairs using a temporary ledger. It queries **all** traces,
dependencies, and requests in the interval, not just a filtered person's rows;
identity evidence may be on a different span. It uses hourly windows, subdivides
large/partial results, and fails rather than applying an incomplete result.
Choose a range containing the associated identity/session spans as well as calls.
For a Portal export, use `--export /secure/path/workspace-rows.json` instead of
`--app-id`, with a complete JSON array of query rows.

To persist the repaired view, stop the receiver, back up the data directory, run
the same command with `--apply`, then restart it. Do not run an applying command
against a data directory used by a live receiver. Exported data contains identity
metadata; protect it under the same access and retention policy as the ledger.

Old logs without a replay record are reported, not invented as model calls.
Historical ledger rows can still be deduplicated from saved timing/person
evidence, and old unknown rows with saved span/resource attributes can use their
identity links. If an old log lacks original span IDs, timestamps, or a matching
identity, automatic attribution cannot be proven and it remains unresolved.

### Repairing historical unknown calls

Calls recorded before span contexts were retained can only be attributed from
the workspace upload metadata. Each OTLP upload is one request whose
`OperationId` is shared by its `gen_ai_agent_call` / `unresolved_user_span` logs.
Run this in the Log Analytics workspace (widen `start` to cover the affected days)
and export the result as CSV. The `AppRoleName` filter keeps only rows from the
deployed receiver (`usage-api`):

```kusto
let start = datetime(2026-11-24T00:00:00Z);
let calls = AppTraces
| where TimeGenerated >= start and AppRoleName == "usage-api"
| where Message == "gen_ai_agent_call" or Message startswith "unresolved_user_span"
| extend user = tostring(Properties.user), key = extract(@"key=(\S+)", 1, Message);
let batchUsers = calls
| where Message == "gen_ai_agent_call" and isnotempty(user) and user != "unknown"
| summarize batch_users = make_set(user) by OperationId;
calls
| where Message startswith "unresolved_user_span"
| summarize keys = make_set(key), first_seen = min(TimeGenerated), calls = count() by OperationId
| join kind=leftouter batchUsers on OperationId
| project first_seen, OperationId, calls, batch_users, keys
| order by first_seen asc
```

A group is assigned only when its upload batch names exactly one person. If an
export also has `ClientIP`/`ip_users` columns (request telemetry, when enabled),
an unmasked client IP that named exactly one person in that hour is used as a
fallback. Assigning a call also attributes the other
unknown calls in its session. Preview, then apply to the deployed receiver:

```sh
venv/bin/python -m scripts.reconcile_workspace --attributions unknown-calls.csv
USER_DATA_DELETE_TOKEN=... venv/bin/python -m scripts.reconcile_workspace \
  --attributions unknown-calls.csv --apply --api-url https://<receiver-host>
```

The endpoint is `POST /api/v1/usage/attributions` (`{"<call key>": "<user>"}`,
bearer `USER_DATA_DELETE_TOKEN`). Ambiguous groups are reported and left unknown.

## Custom Python Agents

Install the project dependencies into the agent's Python environment. Create one
`AgentTelemetry` per process and wrap every LLM request, including subagent calls:

```python
from telemetry import AgentTelemetry

with AgentTelemetry(endpoint="http://localhost:4318/v1/traces") as telemetry:
    with telemetry.llm_call("Reviewer", "gpt-4o") as span:
        response = client.chat.completions.create(
            model="gpt-4o",
            messages=messages,
        )
        span.set_attribute("gen_ai.response.model", response.model)
        span.set_attribute("gen_ai.usage.input_tokens", response.usage.prompt_tokens)
        span.set_attribute("gen_ai.usage.output_tokens", response.usage.completion_tokens)
```

The example assumes an existing OpenAI-compatible `client` and `messages`.
Adapt the usage fields for your provider. For streaming, wrap the whole stream
and record the final reported usage before leaving the context. The helper
records elapsed LLM-call time automatically and exports through the official
OpenTelemetry SDK. It does not make LLM requests or capture message content.
Shutdown flushes pending spans. Call `telemetry.flush()` for an immediate export.
Omit `endpoint` to use the SDK's standard OTLP environment configuration.

## Reports and Limits

Read `http://localhost:4318/api/v1/usage`. Rows are grouped by date, user, agent,
and model and include `requests`, `input_tokens`, `output_tokens`, `total_tokens`,
`cost`, `latency_ms_total`, `latency_requests`, and `latency_ms_avg`.
Rows also include `first_seen` and `last_seen`: the earliest and latest call
start timestamps in each daily group, normalized to UTC. These fields are also
included in `daily_usage.csv` and dashboard CSV exports. The Activity table
displays both in the browser's local timezone, and Recent activity shows the
last call time and sorts by it. Daily grouping still uses `DAILY_TZ` (UTC by
default), so the local call date may differ from the group's date. Historical
events without timestamps show "Time unavailable"; no midnight time is invented.
The latency average includes only spans with valid start and end timestamps;
it is LLM-call latency, not total agent execution time. Old ledger entries still
work and do not contribute unknown latency as zero.

Cost is the project's flat USD estimate: $1.00 per billion ($0.001 per million) combined
input and output tokens. It is not a provider invoice or Copilot premium-request
charge and does not distinguish cached-token pricing. The current pricing code
does not read `prices.yaml`.

This application derives usage from `/v1/traces`. `/v1/metrics` and `/v1/logs`
are accepted but not stored; it is not a full OTel collector or trace backend.
Spans without nonzero token usage are not included in usage reports. Missing
provider usage cannot be reconstructed by this tracker.
Bind only to localhost unless you add authenticated transport and access control.
