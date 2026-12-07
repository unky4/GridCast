# Development and local setup

The project uses Python 3.12 with a standard virtual environment (`venv`) and pinned dependency files in `requirements/`. The pinned files are generated from `pyproject.toml` by `pip-compile`.

Linux/macOS:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements/dev.txt
python -m pip install --no-deps -e .
```

Windows PowerShell:

```powershell
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements/dev.txt
python -m pip install --no-deps -e .
```

Optionally copy `.env.example` to `.env` for local overrides (`cp .env.example .env`, or `Copy-Item .env.example .env` in PowerShell). `.env` is git-ignored. Never put real cloud credentials into tracked files.

## Commands

```bash
python -m gridcast --help     # list commands
python -m gridcast smoke      # offline self-check of installation and configuration
python -m gridcast db --help  # database utilities: check, load-synthetic, query
python -m gridcast backfill --start YYYY-MM-DD --end YYYY-MM-DD   # historical demand
python -m gridcast ingest --lookback-hours 72                     # recent demand + weather
python -m gridcast raw-cleanup                                    # retention preview
```

The command result goes to stdout. Structured JSON logs (one object per line, with a `run_id`) go to stderr.

Exit codes: `0` succeeded, `1` failed, `2` invalid arguments or configuration, `3` partial (for example demand loaded but one weather city failed; details in the JSON result and in `ops.pipeline_runs`).

## Data ingestion (Elexon demand, Open-Meteo weather)

Both APIs are public and need no key. Requests have timeouts, bounded retries (only for timeouts, network errors, HTTP 429/5xx), and a per-command request budget. No database transaction is open while a request is in flight. See `docs/DATA_CONTRACT.md` ("Sources") for the verified field semantics and limits.

```bash
# 1. See what a backfill would do: chunks and request count. No network, no database.
python -m gridcast backfill --start 2025-12-06 --end 2026-12-06 --dry-run

# 2. Load a small real range first (settlement dates [start, end), END EXCLUSIVE).
python -m gridcast backfill --start 2026-11-29 --end 2026-12-06

# 3. Incremental update: last 72 h of demand (overlapping, so late data/revisions are
#    picked up) and one weather snapshot per configured city.
python -m gridcast ingest --lookback-hours 72

# Offline rehearsal with SYNTHETIC fake APIs (stored as source='synthetic', local DB only):
python -m gridcast backfill --start 2026-10-20 --end 2026-10-28 --fixtures
python -m gridcast ingest --fixtures
```

- **Re-running is safe.** Identical demand versions are not duplicated; they only update `last_seen_at`. A changed value is stored as a new version. Backfill skips chunks that are already complete (`--refetch` forces them).
- **Limits.** Backfill is capped at `--max-days` (default 365, maximum 731) and fetches at most 28 settlement dates per request (the server-side limit). After 3 consecutive failed chunks it stops and reports `partial`/`failed`; re-run the same command to resume.
- **Weather locations** come from `WEATHER_LOCATIONS` (JSON list, see `.env.example`); the default is London, Manchester and Glasgow. These are representative city forecasts, not a national average.
- **Raw retention.** `raw-cleanup` lists raw response samples older than 14 days; add `--execute` to delete them. Core demand and weather rows are never deleted by it.

Check the result in SQL (reader role):

```sql
SELECT source, count(*) AS intervals, max(interval_start) AS latest,
       now() - (max(interval_start) + interval '30 minutes') AS data_age
FROM analytics.demand_latest GROUP BY source;
```

## Local PostgreSQL (Docker Compose)

PostgreSQL 16 runs in Docker; nothing is installed on the host. Prerequisite: Docker Desktop (or Docker Engine + Compose) is running.

### First-time setup

Linux/macOS:

```bash
cp .env.example .env                   # local-only example credentials; edit if you like
docker compose up -d db --wait         # start and wait until the healthcheck passes
docker compose ps                      # STATUS: Up ... (healthy)
alembic upgrade head                   # create schemas, tables, views and grants (owner role)
alembic upgrade head                   # safe to repeat: nothing to do
python -m gridcast db check            # server, role, schema revision, expected views
python -m gridcast db load-synthetic   # optional: SYNTHETIC demo data (source='synthetic')
```

Windows PowerShell:

```powershell
Copy-Item .env.example .env
docker compose up -d db --wait
docker compose ps
alembic upgrade head
python -m gridcast db check
python -m gridcast db load-synthetic
```

What happens on the **first** start of the empty data volume: `sql/roles/init_local.sh` creates the roles `gridcast_owner`, `gridcast_writer`, `gridcast_reader` and the databases `gridcast` (development) and `gridcast_test` (pytest only), using the passwords from `.env` (or the local defaults in `compose.yaml`). Changing those passwords later has no effect until the volume is recreated.

- The port is bound to `127.0.0.1` only. If 5432 is taken, set `GRIDCAST_DB_PORT` in `.env` and change the port in the URLs.
- Data lives in the named volume `gridcast_gridcast_pgdata`. `docker compose down` keeps it; **`docker compose down -v` deletes all local data** (and re-runs the init script on the next start).
- Logs: `docker compose logs db`.

### Connecting with psql and running SQL

No local `psql` install is needed: run it inside the container. Inside the container local connections are trusted, so no password prompt appears.

```bash
docker compose exec db psql -U gridcast_reader -d gridcast    # API role: analytics views only
docker compose exec db psql -U gridcast_writer -d gridcast    # job role: data, no DDL
docker compose exec db psql -U gridcast_owner  -d gridcast    # owner: schema/admin work
```

Useful psql commands: `\dn` schemas, `\dt core.*` tables, `\dv analytics.*` views, `\d+ core.demand_versions` columns/constraints/indexes, `\dp analytics.*` privileges, `\x` expanded rows, `\q` quit. Parameterised SQL in psql:

```sql
PREPARE day_demand(timestamptz, timestamptz) AS
  SELECT interval_start, demand_mw, version_count FROM analytics.demand_latest
  WHERE source = 'synthetic' AND metric = 'indo' AND interval_start >= $1 AND interval_start < $2
  ORDER BY interval_start;
EXECUTE day_demand('2026-04-01 00:00Z', '2026-04-01 02:00Z');
```

Run a SQL file: `docker compose exec -T db psql -U gridcast_owner -d gridcast < sql/demo/explain_demand_latest.sql` (PowerShell: `Get-Content sql/demo/explain_demand_latest.sql | docker compose exec -T db psql -U gridcast_owner -d gridcast`).

From the host, GUI tools (DBeaver, pgAdmin, PyCharm) connect to `localhost:5432` with the role and password from `.env`.

The packaged queries in `src/gridcast/sql/` (used by the jobs, API and dashboard) can be run from the CLI in a read-only transaction:

```bash
python -m gridcast db query --list
python -m gridcast db query demand_gaps -p start=2026-03-16T00:00Z -p end=2026-04-06T00:00Z
python -m gridcast db query demand_latest_range --role api -p start=2026-04-01T00:00Z -p end=2026-04-02T00:00Z
```

### Migrations

```bash
alembic current                  # applied revision
alembic history --verbose        # all revisions
alembic upgrade head --sql       # print the SQL without connecting (for review)
alembic -x allow_destructive=yes downgrade -1    # LOCAL disposable databases only
```

Alembic uses `MIGRATION_DATABASE_URL` (owner). Downgrades drop data and are refused unless `-x allow_destructive=yes` is given (before the subcommand), the host is local and `GRIDCAST_ENV` is not `cloud`. Migrations refuse to run as the writer or reader role. Never run migrations automatically from the API.

### Database tests

`pytest -q` runs unit tests and, if the `TEST_*` URLs in `.env` point at a reachable local `*_test` database, the PostgreSQL integration tests (`-m integration`). The integration session **drops and recreates** the GridCast schemas in `gridcast_test`; the fixtures refuse any database not named `*_test` or not on localhost. Without a database they are skipped with a reason (CI sets `GRIDCAST_REQUIRE_DB_TESTS=1` so they fail instead).

```bash
pytest -q                       # everything except live API tests (they skip)
pytest -q -m "not integration"  # no database needed
pytest -q -m integration        # PostgreSQL only
```

The Docker acceptance check (`docker/smoke.py`) leaves a stopped, disposable database that
also contains `gridcast_test`. To reuse it, start it with
`docker compose --env-file docker/compose-smoke.env -p gridcast-smoke up -d --wait db` and
point the three `TEST_*` URLs at `127.0.0.1:15432/gridcast_test`, using the local-only
`owner-local-only`, `writer-local-only` and `reader-local-only` passwords from `compose.yaml`.

Live API smoke tests are **opt-in**. They send a handful of tiny requests to Elexon and Open-Meteo and write nothing:

```bash
GRIDCAST_LIVE_TESTS=1 pytest -m live -s      # Linux/macOS
```

```powershell
$env:GRIDCAST_LIVE_TESTS = "1"; pytest -m live -s; Remove-Item Env:GRIDCAST_LIVE_TESTS
```

## Quality checks

These are the same checks CI runs (`.github/workflows/ci.yml`):

```bash
ruff check .
ruff format --check .
pytest -q
```

`ruff format .` applies the formatting.

## Updating dependencies

1. Edit the version ranges in `pyproject.toml`.
2. Regenerate the pinned files on Python 3.12:

```bash
pip-compile --strip-extras --output-file=requirements/base.txt pyproject.toml
pip-compile --strip-extras --extra=dev --output-file=requirements/dev.txt pyproject.toml
pip-sync requirements/dev.txt && pip install --no-deps -e .
```

To upgrade everything within the allowed ranges, add `--upgrade`. Commit `pyproject.toml` and `requirements/*.txt` together.

## Data sources and attribution

- **Demand:** Elexon Insights Solution (BMRS), Initial National Demand Outturn (INDO), `https://data.elexon.co.uk/bmrs/api/v1/demand/outturn`. *Contains BMRS data © Elexon Limited copyright and database right 2026.* Licence: https://www.elexon.co.uk/bsc/data/balancing-mechanism-reporting-agent/copyright-licence-bmrs-data/
- **Weather:** Weather data by Open-Meteo.com (https://open-meteo.com/), licensed under CC BY 4.0. The free API is for non-commercial use only (fewer than 10,000 calls per day); GridCast is a non-commercial personal project.

The repository contains no downloaded data. Tests use generated SYNTHETIC values in the providers' JSON layout.

## Training and MLflow

See [MODEL_CARD.md](MODEL_CARD.md) for exact training commands, the MLflow interface
walkthrough, SQL registry inspection, evaluation assumptions and manual rollback. Start local
tracking with `docker compose up -d --build --wait mlflow`, set
`MLFLOW_TRACKING_URI=http://127.0.0.1:5000`, then `python -m gridcast train` once real history
is sufficient. Synthetic fixture commands are in the model card.

## Dashboard

The dashboard calls FastAPI only and requires no database credentials. Start the API in
one terminal using the existing read-only `API_DATABASE_URL` configuration:

```bash
.venv/bin/python -m pip install -r dashboard/requirements.txt
.venv/bin/python -m uvicorn gridcast.api.main:app --host 127.0.0.1 --port 8000
```

Then in another terminal:

```bash
API_BASE_URL=http://127.0.0.1:8000 .venv/bin/python -m streamlit run dashboard/app.py --server.address 127.0.0.1
```

Windows PowerShell equivalents:

```powershell
.\.venv\Scripts\python.exe -m pip install -r dashboard/requirements.txt
.\.venv\Scripts\python.exe -m uvicorn gridcast.api.main:app --host 127.0.0.1 --port 8000
# In a second terminal:
$env:API_BASE_URL = "http://127.0.0.1:8000"
.\.venv\Scripts\python.exe -m streamlit run dashboard/app.py --server.address 127.0.0.1
```

Open http://127.0.0.1:8501. `streamlit run dashboard/app.py` also works with the
virtual environment activated. `API_BASE_URL` can alternatively be set in Streamlit
secrets; environment takes precedence, default is loopback. Inside Compose, the dashboard uses `http://api:8000`.

Demand uses GW (MW / 1000); monitoring errors use MW. The peak is over available
forecast targets within the next 24 hours from viewing time. Source age measures the
latest event interval, not app uptime or ingestion latency. Cached responses live for
five minutes; Refresh clears the cache. Filters bound demand to 31 days and monitoring
to 90 days. Missing outcomes remain insufficient data. Monitoring uses the persisted
latest issuance per target policy, not a fixed lead-time bucket. Weather remains a
separate contextual forecast feed. Serving model means the model attached to the latest
published forecast; it does not claim that a subsequently promoted champion issued it.
Pipeline status is global and shows up to 50 runs from seven days, without error payloads.

### Historical replay and prediction intervals

Your existing demand history can calibrate experimental nominal 95% prediction intervals.
Run `python -m gridcast backtest`, then `python -m gridcast forecast` in the activated
project environment, after applying migrations. Restart API/dashboard and refresh.
The dashboard separates historical held-out evaluation from live statistics, which still
need observed outcomes. See [the runbook](RUNBOOK.md#historical-replay-and-experimental-prediction-intervals)
for data download commands, chronological splits, Ridge training constraints and updates.

## Container stack

See [the Docker guide](DOCKER.md) for clean repository startup, synthetic or real
bootstrap, ports, persistent volumes, health checks and troubleshooting.

Cloud configuration is covered in [the deployment guide](CLOUD.md).
