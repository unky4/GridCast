# Architecture decisions

Short records of decisions that are not obvious from the code. Format: context → decision → consequences. Newest last.

## Key choices at a glance

- **PostgreSQL rather than files.** Demand arrives late and gets revised, and forecasts must
  be joined to outcomes that arrive a day later. Constraints, unique keys, transactions and
  window functions express those rules directly, and roles separate who may write or read.
  CSV or Parquet files would push deduplication, concurrency and access control into code.
- **Batch rather than streaming.** The source publishes half-hourly with delays, and the
  forecast is issued a few times a day. A scheduled job that starts, does bounded work and
  exits is simpler to reason about, retry and pay for than a long-running consumer.
- **Simple models.** A weekly seasonal baseline and a five-feature Ridge regression make
  evaluation, leakage control and promotion the interesting part, and keep every prediction
  explainable. A better model would need better inputs, not just a bigger learner.
- **Model as JSON in PostgreSQL; MLflow for experiments only.** Coefficients, feature order
  and metrics are small and validated, so the serving database can hold the durable registry
  and promote models transactionally. No pickle loading, and no extra always-on service to
  host. MLflow records runs locally (and ephemerally in CI jobs) for comparison.
- **Free managed services.** Neon, GitHub Actions, Render and Streamlit Community Cloud cover
  storage, compute, serving and UI without a billing account. The cost is cold starts and
  best-effort scheduling, which the dashboard makes visible through explicit freshness.

## ADR-001 Dependency management: venv + pip-tools pinned requirements (2026-12-06)

**Context.** Installs must be reproducible locally, in CI and later in Docker. The workflow should use the same dependency files on Linux, macOS and Windows.

**Decision.**
- `pyproject.toml` declares the *direct* dependencies as compatible ranges, e.g. `pydantic>=2.9,<3`.
- `pip-compile` (pip-tools) resolves those ranges into `requirements/base.txt` (runtime) and `requirements/dev.txt` (runtime + pytest/Ruff/pip-tools). Every package is pinned exactly, including transitive ones.
- Installation uses a standard `venv`: `pip install -r requirements/dev.txt`, then `pip install --no-deps -e .`. The package is installed in editable mode, so code changes apply without reinstalling.
- The API and dashboard have separate pinned dependency files to keep serving images small.

**Alternatives considered.** uv or Poetry would also work and uv is faster. Both add another environment-management tool, and pip-tools produces plain `requirements.txt` files that pip, Docker, Render and Streamlit Cloud all understand. Plain `pip freeze` captures whatever happens to be installed rather than a resolution of declared intent.

**Consequences.** Locks are resolved for Python 3.12 on Linux. All current dependencies are platform-independent or ship wheels for all OSes. No hashes yet (`--generate-hashes` can be added later; it requires hashes for every install in that invocation). Build backend: setuptools, chosen because it auto-discovers the src layout. Its version is not pinned in the lock because pip-tools treats it as a build tool.

## ADR-002 src layout and a stdlib argparse CLI

**Decision.** The code lives in `src/gridcast/` and is installed as a package. Tests import the *installed* package, so a missing file or packaging mistake fails in tests rather than in production. `python -m gridcast` runs `gridcast/__main__.py`, which calls `gridcast.cli.main(argv) -> int`. The CLI uses `argparse` (no extra dependency). `main` takes `argv` and returns the exit code, which makes it directly testable. Subcommands cover ingestion, training, forecasting, monitoring and database utilities.

**Exit codes.** 0 = success, 1 = command failure (logged with traceback through the redacting logger), 2 = usage or configuration error (argparse convention).

## ADR-003 Configuration via Pydantic Settings

**Decision.** `gridcast.config.Settings` reads environment variables, with an optional local `.env` underneath. Precedence: constructor kwargs > environment > `.env` > defaults. Defaults are local-only, and DB URLs default to *unset*. Connection strings are `SecretStr`. Validation errors are reported as field + message only, because Pydantic's default message includes the input value, which could be a connection string.

**Consequences.** Configuration is typed and validated once at start-up. Cloud configuration is supplied only via environment/secret stores, never files in git.

## ADR-004 Structured JSON logs with run IDs and redaction

**Decision.** Logging uses stdlib `logging` with a custom JSON formatter (no structlog dependency):
- One JSON object per line on stderr. Command results go to stdout, so they can be piped.
- Each CLI invocation gets a UUID4 `run_id`, stored in a `contextvars.ContextVar` and added to every record.
- Redaction runs in the formatter, so it also covers third-party libraries that log through the root logger. It masks:
  - URL passwords (`scheme://user:***@host`),
  - `password=`/`token=`-style pairs,
  - values of extra fields with sensitive names,
  - the exact configured secret values.

**Consequences.** Logs are machine-parseable, for example in GitHub Actions logs. Redaction is defence in depth: code should still avoid logging secrets in the first place. The module is named `gridcast/logging.py` as in the spec. This is safe because Python 3 imports are absolute (`import logging` inside it still means the stdlib).

## ADR-005 CI: GitHub Actions with SHA-pinned actions

**Decision.**
- Independent Linux jobs cover lint/unit tests, ephemeral PostgreSQL integration tests and Docker fixture acceptance on push, pull request and manual dispatch, using Python 3.12.
- `permissions: contents: read`, no secrets, `persist-credentials: false`, a 15-minute timeout, and concurrency cancellation of superseded runs.
- Actions are pinned to full commit SHAs. The SHAs were resolved from the GitHub API for the latest releases on 2026-12-06: `actions/checkout` v7.0.1 and `actions/setup-python` v7.1.0.

## ADR-006 Local PostgreSQL 16 in Docker Compose with bootstrap roles (2026-12-06)

**Context.** The spec fixes PostgreSQL 16 (or a provider-supported compatible major) and asks for the same major version locally and in CI. Roles must be separated.

**Decision.**
- Use the image `postgres:16.16-bookworm`, pinned to major.minor. Debian rather than Alpine, so locale/collation behaviour matches typical servers.
- Store data in the named volume `gridcast_pgdata`. The port is published on `127.0.0.1` only and is configurable through `GRIDCAST_DB_PORT`. A `pg_isready` healthcheck runs against the `gridcast` database, and memory is limited to 1 GB.
- **Role and database bootstrap.**
  - `sql/roles/app_roles.sql` creates `gridcast_writer` and `gridcast_reader`. It is idempotent, sets no passwords, and sets role-level timeouts and connection limits. Making the reader's sessions read-only by default (`default_transaction_read_only`) is a second line of defence.
  - `sql/roles/init_local.sh` adds `gridcast_owner`, sets passwords from environment variables, and creates the `gridcast` and `gridcast_test` databases owned by the owner. It revokes `ALL ON DATABASE` from `PUBLIC` (so: no temporary tables) and grants `CONNECT` to the two application roles.
  - The image runs the script automatically on the first start of an empty volume. CI runs the *same script* inside its service container.
- **Local passwords** are example values (`*-local-only`). They live in `compose.yaml` defaults and `.env.example` and are overridable in `.env`. The cloud uses separate generated credentials. Neon runtime roles are SQL-created, with temporary password initialisation followed by console resets; see [CLOUD.md](CLOUD.md).

**Consequences.** Initial startup creates three roles and two databases. Bootstrap settings apply only to fresh volumes; rotate existing role passwords explicitly rather than deleting data.

## ADR-007 Alembic migrations as explicit SQL; grants versioned with the schema

**Decision.**
- **Explicit SQL.** Migrations are lists of SQL statements run with `op.execute`. There are no ORM models and no `create_all`, so the DDL a reviewer reads is exactly what runs. `alembic upgrade head --sql` renders it without connecting.
- **Revision IDs** are sequential (`0001`, `0002`, …) and files are prefixed with the date.
- **Transactions.** All pending migrations run in one transaction (PostgreSQL DDL is transactional) with `lock_timeout = 10s`.
- **Grants and default privileges live in the migrations.** A grant must change together with the object it refers to.
- **`migrations/env.py` safeguards.**
  - It refuses to run as `gridcast_writer` or `gridcast_reader`.
  - The URL comes from `MIGRATION_DATABASE_URL` (or `config.attributes` in tests) and is never printed.
- **Downgrades.** Every downgrade is explicit and calls `assert_downgrade_allowed()`. It runs only if *all* of these hold:
  - `-x allow_destructive=yes` was given;
  - the host is local;
  - `GRIDCAST_ENV` is not `cloud`.
- **Dropping schemas.** Downgrades use `DROP SCHEMA … RESTRICT` (no `CASCADE`), so an unexpected object makes the downgrade fail rather than silently disappear.
- **Preconditions.** Migration 0001 checks that the application roles exist and fails with a clear message if they do not.

**Consequences.**
- Neon owner migrations and runtime SELECT/write-denial checks have passed on revision 0008.
- `alembic_version` lives in `public`. The application roles get `SELECT` on it for readiness checks.

## ADR-008 SQLAlchemy Core with packaged `.sql` files; no ORM

**Decision.**
- **No ORM.** The application uses SQLAlchemy Core: `text()` statements with bound `:name` parameters, psycopg 3, and `engine.begin()` transactions through `gridcast.db.transaction()`. Without ORM models, that transactional `Connection` is the unit of work, so there is no separate ORM `Session` helper.
- **SQL files are package data** under `src/gridcast/sql/`. They are loaded with `importlib.resources`, so they work from an installed wheel and in Docker images.
- **The root `sql/` directory** keeps scripts run by a human with `psql`: roles (`sql/roles/`) and the `EXPLAIN` demo (`sql/demo/`). This refines the spec's target layout, which shows a single `sql/` directory.
- **URL normalisation.** `postgres://` and `postgresql://` become `postgresql+psycopg://`, preserving every query parameter (e.g. `sslmode`).
- **Bounded pool.** The pool is 2 connections + 2 overflow, with `pool_timeout` 10 s, `pool_pre_ping`, `pool_recycle` 30 min, `connect_timeout` 10 s and `hide_parameters=True`.
- **Time zone and timeouts.**
  - Every connection runs `SET TIME ZONE 'UTC'`.
  - Statement timeouts use `set_config(…, is_local => true)` per transaction rather than the `options` startup parameter, which some poolers reject.
- **Registry check.** A unit test checks that each registered query's parameters match the binds in its SQL file. It caught a `:30` inside a comment that SQLAlchemy had parsed as a bind parameter.

## ADR-009 Demand revision identity and deterministic "latest"

**Context.** Elexon may revise demand values. The spec requires retaining changes without duplicating identical versions, and point-in-time reads for live features.

**Decision.**
- **Identity** is `UNIQUE NULLS NOT DISTINCT (source, metric, interval_start, demand_mw, published_at)` (PostgreSQL 15+). It is a natural key, so no content hash is needed, and an unknown publication time still deduplicates.
- **Upsert.** `ON CONFLICT … DO UPDATE` advances only `last_seen_at`/`last_seen_run_id`, monotonically.
- **"Latest"** is `published_at DESC NULLS LAST, first_seen_at DESC, demand_version_id DESC` everywhere: the view uses `DISTINCT ON` and the as-of query uses `ROW_NUMBER`.
- **Point-in-time** reads filter on `first_seen_at <= as_of` and (`published_at` unknown or `<= as_of`).

**Consequences.**
- **The A → B → A case.** Suppose a source without publication times reports A, then B, then A again. The third report matches the original A row, so B remains "latest". This is documented in DATA_CONTRACT. INDO supplies `publishTime` in the verified source responses.
- **Synthetic data.** It uses `source = 'synthetic'` in the same tables (allowed by the `CHECK` lists). Every query filters by source, so it cannot mix with real data. `docker compose down -v` removes it locally.

## ADR-010 Forecast tables enforce the forecast contract in the database

**Decision.**
- `ml.forecasts` stores `issued_at`, with a composite foreign key `(forecast_run_id, issued_at)` to `ml.forecast_runs`. The copy must therefore match the run, and row-level `CHECK`s can enforce "step k is the k-th half-hour start strictly after issuance" and half-hour alignment.
- A partial unique index allows at most one champion model per series.
- Only `completed` runs are visible through `analytics.forecasts_published`.
- `ml.monitoring_results` stores bounded error, freshness and shift evaluation snapshots.

## ADR-011 Indexes only where a query needs them; measured with EXPLAIN

**Decision.** An extra index on `core.demand_versions (source, metric, interval_start, published_at DESC NULLS LAST, first_seen_at DESC, demand_version_id DESC)` was first added to match the "latest" ordering, then removed before release. With ANALYZEd statistics on about 53k representative synthetic rows, the planner chose the unique-constraint index (same leading columns) plus an incremental sort over the one or two versions per interval. The second index would have cost write time and space for no benefit.

The integration test asserts "an index scan, no sequential scan" for a one-day read on that volume. It does not name a specific index, because the choice belongs to the planner. On tiny tables any plan is acceptable.

## ADR-012 One Elexon endpoint (`/demand/outturn`, INDO) for backfill and incremental ingest (2026-12-06)

**Context.** The spec requires the same metric for history and live data and forbids splicing demand definitions. Elexon offers `/demand/outturn` (by settlement date) and `/datasets/INDO` (by publish time).

**Decision.**
- Both `backfill` and `ingest` call `/demand/outturn` and store only `initialDemandOutturn` (metric `indo`). ITSDO in the same response is ignored.
- Requests are chunked to at most 28 settlement dates, the observed server limit.
- `/datasets/INDO` is used only by the opt-in live test, to prove that the two feeds report identical INDO values and `publishTime` (13 of 13 overlapping intervals matched on 2026-12-06; in discovery, 96 of 96).

**Why.**
- Querying by settlement date maps directly to backfill chunks and to "the last 72 hours".
- History back to 2020 is available on the same endpoint, so no NESO fallback is needed.

**Consequences.** The spec text needs no change; the 28-day limit and timing semantics are recorded in DATA_CONTRACT ("Sources").

## ADR-013 Validation: reject the response, reject the row, or flag

**Decision.**
- **Structural problems reject the whole response.** Examples: a missing field, a renamed field, a unit change, a non-UTC offset, INDO absent from `metadata.datasets`. If the shape is not what we think it is, no row of it can be trusted.
- **Value problems reject only the row**, counted by reason, and the interval stays missing. Nothing is interpolated.
- **Plausibility problems are flagged**, e.g. INDO outside 10–65 GW, or new unknown fields. They are kept, because they may be real.
- Hard bounds equal the database `CHECK` bounds, so a validated row cannot fail a constraint.
- Counts and up to 10 example keys go to `raw.ingestion_batches.response_metadata` and `ops.pipeline_runs.details`. Data values are never logged.

**Consequence.** A provider schema change fails loudly (status `failed`, reason `schema_mismatch`) instead of silently loading wrong or partial data.

## ADR-014 Unit of work = one HTTP response; run statuses and exit codes

**Decision.**
- **Each response is one unit of work:** fetch (no DB connection held), validate in memory, then one short transaction that inserts the raw batch row *and* upserts its rows. A failure rolls back both.
- **Completed units stay committed.** A failed backfill is resumed by re-running the same command: identical data is a no-op, and complete chunks are skipped.
- **Run status** goes in `ops.pipeline_runs`; migration 0004 adds `partial`:
  - backfill: `succeeded` / `partial` / `failed`, by chunk;
  - ingest: demand is required (its failure means `failed`). Weather is optional (its failure means `partial`).
- **Exit codes:** 0 succeeded, 1 failed, 2 usage/config, 3 partial.
- **Publication rule.** `forecast_publication_allowed` = demand succeeded in this batch (`stale_data_policy = "stop"`). Batch publication honours this rule.
- **Catch-up.** Incremental ingest extends its window back to the stored watermark after an outage, but never more than 168 h. A longer hole is reported (`uncovered_since_watermark`) and needs an explicit backfill.
- **Request bounds:** retries only for timeouts, network errors, 429 and 5xx. Exponential backoff with jitter; `Retry-After` honoured up to 60 s; a request budget per command. Backfill stops after 3 consecutive failed chunks.

**Alternative rejected:** one transaction for a whole backfill. A failure on chunk 13 would discard 12 good chunks, and the transaction would stay open across network calls.

## ADR-015 Offline `--fixtures` mode with SYNTHETIC fake APIs

**Decision.**
- `backfill --fixtures` and `ingest --fixtures` swap the HTTP transport for in-process fake APIs (`gridcast.ingestion.fixtures`). The fakes produce formula-generated values in the verified real JSON layout, including the 28-day 400 error, missing intervals and an optional revision variant.
- Fixture rows are stored with `source = 'synthetic'`.
- Fixture mode is refused for non-local databases and for `GRIDCAST_ENV=cloud`.

**Why.** The full ETL path, including the real database and CLI, runs offline and in CI, without recording or redistributing provider data, and synthetic rows can never be mistaken for Elexon data.

## ADR-016 Version hash computed, not stored

**Context.** ADR-009 makes the natural key `(source, metric, interval_start, demand_mw, published_at)` the revision identity.

**Decision.**
- `DemandRecord.version_hash` is a SHA-256 of exactly those fields. It is used in memory, e.g. in tests that tell versions apart.
- It is **not** a database column: a stored hash would duplicate the unique constraint and could drift from it.
- Response bodies *are* hashed and stored (`raw.ingestion_batches.checksum_sha256`): two identical responses have equal checksums, which was observed on real data.

## ADR-017 Features, evaluation and model registry

Use five fixed demand/calendar features, unscaled Ridge alpha=1 and exact weekly seasonal
baseline. Exclude incomplete pairs on common coverage; fail inference when lag is absent.
Use daily simulated 48-step UTC issuances with explicitly retrospective ingestion assumptions,
14-day validation and test holdouts, and no refit/tuning on test. Require >=90% validation
coverage, >=336 samples and MAE no worse than baseline. Retain previous champion on rejection,
initialize baseline otherwise. Persist validated versioned numeric JSON in PostgreSQL;
MLflow 3.18.0 is tracking only. Serialize registry writes per series using transaction advisory
locks plus the existing unique champion index. Local MLflow uses a named volume for SQLite
and proxied artifacts, bound to localhost. No additional schema migration is needed.

## ADR-018 Operational lifecycle (2026-12-06)

- Reuse weekly-lag JSON inference; missing inputs fail the horizon, no clipping.
- CLI mutations share a durable PostgreSQL lease, with no connection held during HTTP.
  No automatic expiration: a slow process cannot lose ownership. After SIGKILL, verify
  termination before recovering the exact owner UUID. Library orchestration must use it too.
- Forecast invocation keys deduplicate published horizons. Monitoring appends evaluation
  snapshots; repeats preserve evidence. Prediction publication is one atomic transaction.
- Monitoring selects latest issuance per target, then groups by model version. Standardized
  mean shift compares actual demand with weekly-lag baseline, an illustrative seasonal input
  shift proxy, not proof of concept drift. Constant reference/nonzero shift flags advisory.
- Grace 120 minutes and freshness six hours are provisional policies, not measured SLAs.
  Minimum 48 labels; absent labels yield null errors. Latest reconciled actuals can revise.
- Manual rollback requires a previously promoted model and shares the promotion series lock.
  Existing validation gates remain authoritative; alerts never auto-promote or retrain.

## ADR-019 Persisted read-only API (2026-12-06)

FastAPI serves explicit Pydantic response projections from analytics reporting views, with
no training, migration or scheduler in the web process. API_DATABASE_URL is mandatory for
readiness; never fall back to the writer URL. Pool: two connections, no overflow; connect
timeout three seconds, pool acquisition ten seconds, statements three seconds per query.
Each dependency transaction is read-only. The reader also lacks underlying-table privileges.
Migration 0006 adds only a monitoring projection and SELECT grant; no data-table grant.

Demand uses half-open UTC ranges up to 31 elapsed days/1488 rows. Metrics returns persisted
snapshots within 1–90 days, maximum 1000; truncation is explicit. Weather returns the next
48 hours, maximum 1000 with truncation. Latest forecast is scoped to source/metric (default
elexon/indo); synthetic is an explicit separate source. Forecasts expire after their last
target; demand/weather freshness uses six hours as an illustrative policy. Empty demand
and metrics return empty collections, missing forecast returns 404, unavailable DB/schema
returns 503. Readiness checks all required views and grants, independent of data freshness.

Server-generated UUID request IDs correlate response headers/errors with structured request
logs; request parameters, SQL and exception strings are excluded. Invalid inputs return
422 without echoing input. No CORS middleware or auth is needed for the local/server-side
aggregate-data demo. The hosted API is deployed on Render; gateway rate limiting is outside the current scope.

## ADR-020 API consumer and global run status

The standalone dashboard imports no GridCast backend or SQL driver. HTTP cache TTL is
300 seconds, bounded to 64 keys, with manual invalidation and no polling. A stable
five-minute query clock prevents timestamp parameters defeating caching on widget reruns.
Added `/v1/pipeline-runs`: seven days, 50 rows, reader reporting view, explicit safe fields
only. Existing status cannot expose failed/latest ingestion attempts on its own.
Reuse persisted monitoring's latest issuance per target policy; do not relabel it a
fixed-lead bucket. Model shown is the forecast's serving version, not inferred champion.

## ADR-021 Historical uncertainty calibration

Use frozen-model daily replay rather than inventing past live forecast runs. Persist
small immutable summaries in ops.pipeline_runs (kind backtest), expose a safe reporting
view and separate API/dashboard section. Migrations 0007 and 0008 add the run kind/view
and forecast calibration provenance respectively. No simulation enters live monitoring.
Exact model-version matching and 30-day report expiry prevent silent reuse after promotion.
Use 28-day calibration and later 14-day holdout, four six-hour lead buckets, finite-sample
absolute residual quantiles. Fail sparse histories. Ridge training/selection must predate
calibration. Updated live monitoring measures stored interval coverage as labels arrive;
operators rerun backtest to refresh calibration, without automatic background work.
These are nominal experimental intervals: time dependence, revised history and daily vs
intraday issuance limit interpretation. Show held-out undercoverage rather than tuning
against that holdout. No promise of walk-forward retraining in this first version.

## ADR-022 Local container boundaries

Use Dockerfile targets for jobs/dashboard/API, with API last for Render's default build.
API uses a small exact dependency closure of the existing resolved backend lock and
imports only serving modules. Jobs retain the installable package and training stack.
Separate profiled migration service carries owner credentials; jobs and API receive only
writer/reader URLs. Compose constructs local URLs explicitly rather than forwarding host
`.env` URLs. Preserve SQLite metadata and proxied MLflow artifacts in the existing named
volume; non-root UID 10001 owns fresh volumes. No automatic migrations or scheduled jobs.
Acceptance uses a separate project, ports and fixture-only data, preserving user volumes.

## ADR-023 Trusted cloud jobs and manual bootstrap

Use standard GitHub-hosted Linux runners with pinned dependencies and action commits.
Default-branch-only dispatch/schedules share a non-cancelling concurrency group, backed
by the existing durable database lease. Schedules require CLOUD_SCHEDULES_ENABLED=true
after manual acceptance; GitHub pending-job replacement is documented, not treated as FIFO.
Use run ID (excluding attempt) for batch invocation keys. Retain durable model JSON and
metrics in PostgreSQL; ephemeral MLflow SQLite tracking exports only allowlisted numeric
metrics/run ID, opt-in with one-day retention. No persistent cloud MLflow service.

Create Neon runtime roles through SQL, avoiding console roles' neon_superuser membership.
Owner connection remains local in ignored .env.cloud. Explicit host/database confirmation
is required by the local migration helper; no automatic migrations or cloud downgrades.
Render's documented After CI Checks Pass setting is the intended API deploy gate; manual
green-SHA deploy is a fallback and is not full CD. Existing Dockerfile and dashboard already
support the provider PORT and API_BASE_URL secret-store configuration. The deployment was
completed and verified on 2026-12-06/07; see [cloud deployment](CLOUD.md).

### Neon password initialisation correction

Neon rejects psql `\password` because it sends a client-generated hash. Official role
documentation requires a plaintext initial password over TLS and warns SQL password
statements can enter pg_stat_statements. Initialise temporary random credentials using
psycopg safely quoted utility DDL, never printed or written to local files, then reset
both roles in Neon Console before runtime use. Final console-generated credentials do
not enter our SQL statements. No elevated role grants or role recreation is needed.
Reference: https://neon.com/docs/manage/roles#reset-a-password .
