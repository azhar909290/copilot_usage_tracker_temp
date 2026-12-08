# Copilot Usage Tracker

OTLP/HTTP receiver that prices GenAI spans from VS Code / Copilot / custom agents, plus a Next.js dashboard.

## Layout

```text
run.py              Local entry point for the FastAPI receiver
requirements.txt    Python dependencies (kept at the root for Azure Oryx builds)
tracker/            Backend package (FastAPI app, span parser, store, pricing, teams, ...)
tests/              Python unit tests
scripts/            One-off utilities (seed data, cost report, send a sample trace)
data/               Local SQLite database (usage.db) when DATABASE_URL is unset (git-ignored)
docs/               Design docs, telemetry notes, architecture diagram, presentation
frontend/           Next.js dashboard (original variant)
lookandfeel/        Next.js dashboard (variant deployed to Azure Static Web Apps)
.github/            CI/CD workflows and Copilot skills
```

## Commands

Run these from the repository root:

```bash
venv/bin/python run.py                                   # API on 127.0.0.1:4318
venv/bin/python -m unittest discover -s tests -t .       # Python tests
venv/bin/python -m scripts.seed_telemetry --direct       # seed the database directly
venv/bin/python -m scripts.import_file_data              # one-time import of legacy data/*.jsonl/json files
venv/bin/python scripts/report.py                        # daily cost report
venv/bin/python scripts/send_sample_trace.py             # POSTs a sample trace to the deployed endpoint
venv/bin/python -m scripts.reconcile_workspace --help     # preview/replay workspace usage safely
```

In production, Azure App Service starts the API with
`python -m uvicorn tracker.server:app --host 0.0.0.0 --port 8000`. This command is set in
[`.github/workflows/main_otel-data.yml`](.github/workflows/main_otel-data.yml).

Data is stored in PostgreSQL when `DATABASE_URL` is set (production: Azure Database for
PostgreSQL), otherwise in SQLite at `data/usage.db`. Tables are created on startup; see the data
model in [docs/HLD-LLD.md](docs/HLD-LLD.md#23-storage-and-operational-boundary).

See [docs/TELEMETRY.md](docs/TELEMETRY.md) and [docs/HLD-LLD.md](docs/HLD-LLD.md) for details.
