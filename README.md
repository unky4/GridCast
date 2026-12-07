# GridCast

Forecasting Great Britain electricity demand from public data, with a small batch pipeline,
a read-only API and an operations dashboard.

Electricity demand has strong daily and weekly patterns, but turning those patterns into
a useful forecast also means dealing with missing observations, revisions, daylight saving
time and delayed outcomes. GridCast keeps that whole process inspectable: from the source
interval through the model version to the prediction and its eventual error.

**Dashboard:** [Open GridCast](https://gridcast-gc7t3shgwlbcwc3u29zvht.streamlit.app/) ·
**API:** [Interactive documentation](https://gridcast-api-akfm.onrender.com/docs) ·
**CI:** [GitHub Actions](https://github.com/unky4/GridCast/actions/workflows/ci.yml)

The models are deliberately simple: a weekly seasonal baseline and Ridge regression.
The focus is on repeatable forecasts, explicit data timing and understanding when a model
helps. This is a personal, non-commercial project. The hosted services run on free tiers
and can take up to a minute to wake after a quiet period.

![Public dashboard with real Elexon demand and a stored forecast](docs/evidence/cloud-dashboard.png)

*Public dashboard, captured 2026-12-06: real Elexon demand, the stored 48-point forecast
and live monitoring waiting for matured outcomes.*

## How it works

```mermaid
flowchart LR
    E[Elexon INDO demand] --> J[Python batch jobs<br/>GitHub Actions]
    W[Open-Meteo weather] --> J
    J --> DB[(PostgreSQL<br/>Neon)]
    J --> M[MLflow tracking]
    DB --> J
    DB -->|read-only role| API[FastAPI<br/>Render]
    API --> UI[Streamlit dashboard]
```

- Ingest demand revisions and weather snapshots through bounded, resumable requests.
- Train on chronological splits and compare Ridge with the seasonal baseline before promotion.
- Persist model coefficients as validated JSON in PostgreSQL, alongside run metadata.
- Issue 48 half-hour forecasts for the next 24 hours using only inputs available at issuance.
- Evaluate forecasts as actuals arrive, keeping missing outcomes separate from measured errors.
- Serve stored predictions, source freshness and monitoring results through the API/dashboard.

A scheduled batch (four times a day) ingests, forecasts and monitors in one job; training
runs weekly and separately. Each published forecast is written in a single transaction, and
a retried run reuses its original forecast rather than creating a duplicate. Weather is shown
as context and is not a model input.

| Layer | Technology |
|---|---|
| Language and data | Python 3.12, PostgreSQL 16, SQLAlchemy Core, psycopg 3, Alembic, plain `.sql` files |
| Ingestion | httpx, Pydantic validation, idempotent upserts, revision history |
| Modelling | NumPy, scikit-learn Ridge, MLflow tracking, JSON model artifacts |
| Serving | FastAPI and Uvicorn (Docker), Streamlit and Plotly |
| Operations | Docker Compose, GitHub Actions (CI and scheduled jobs), Neon, Render, Streamlit Community Cloud |
| Quality | pytest (unit, PostgreSQL integration, mocked HTTP), Ruff, pinned dependencies |

## Results so far

The cloud training run used the most recent 90 days of real demand and held out the last
28: 14 days for validation, 14 for reporting only. On the 672 validation half-hours
(8–22 November 2026), the **seasonal baseline (same half-hour a week earlier) scored MAE
1,694 MW; Ridge scored 1,974 MW**. Ridge was therefore rejected by the promotion rule, and
the baseline serves the live forecasts. For scale, demand in that fortnight ranged from
about 22 to 44 GW.

A separate historical replay of the serving model (14 held-out days, 672 targets) gave MAE
between 1,763 MW (0–6 h ahead) and 2,788 MW (12–18 h ahead). These are retrospective scores
on revised history, not live performance; details are in the [model card](docs/MODEL_CARD.md).
Live monitoring is reported only once enough forecasts have matured. Missing outcomes are
never counted as zero error.

The weekly lag is hard to beat with a few calendar features. More informative inputs (for
example archived weather forecasts) are the obvious next step, but only if their historical
availability can be established.

## Run locally

Requires Docker Engine/Desktop with Compose v2. From the repository root, create `.env`
only if you do not already have one:

```bash
cp .env.example .env
```

On Windows PowerShell, use `Copy-Item .env.example .env`. The following commands work
in both shells:

```text
docker compose --profile jobs build
docker compose up -d --wait db mlflow
docker compose run --rm migrate
docker compose run --rm --entrypoint sh jobs /app/docker/fixture-bootstrap.sh
docker compose up -d --wait api dashboard
```

This loads **generated synthetic data** so the full pipeline can run without calling the
source APIs. Open:

- Dashboard: http://localhost:8501/?source=synthetic
- API documentation: http://localhost:8000/docs
- MLflow: http://localhost:5000

For real data, use the bounded backfill, training and batch commands in the
[Docker guide](docs/DOCKER.md). Synthetic and real series are stored under separate source
names and never mixed.

## A look at the SQL

Most transformations are plain, reviewed SQL in [`src/gridcast/sql/`](src/gridcast/sql/).
For example, finding missing half-hours and merging them into contiguous gaps
("gaps and islands"):

```sql
WITH expected AS (
    SELECT generate_series(CAST(:start AS timestamptz),
                           CAST(:end AS timestamptz) - interval '30 minutes',
                           interval '30 minutes') AS interval_start
),
missing AS (
    SELECT e.interval_start FROM expected AS e
    WHERE NOT EXISTS (SELECT 1 FROM core.demand_versions AS v
                      WHERE v.source = :source AND v.metric = :metric
                        AND v.interval_start = e.interval_start)
),
islands AS (
    SELECT interval_start,
           interval_start - ROW_NUMBER() OVER (ORDER BY interval_start)
                            * interval '30 minutes' AS island_key
    FROM missing
)
SELECT min(interval_start) AS gap_start,
       max(interval_start) + interval '30 minutes' AS gap_end,
       count(*) AS missing_intervals
FROM islands GROUP BY island_key ORDER BY gap_start;
```

Consecutive missing intervals share the same `interval_start − row_number × 30 min`, so
grouping by that value collapses each run into one gap. Other queries cover revision-aware
"latest" views, point-in-time feature extraction, rolling windows and forecast-versus-actual
joins; the [data contract](docs/DATA_CONTRACT.md) lists them.

## Development and checks

[Development setup](docs/DEVELOPMENT.md) covers virtual environments, CLI commands and
running individual services. In the activated development environment:

```bash
ruff check .
ruff format --check .
pytest -q
```

The suite has 348 tests: 345 run by default (unit tests and PostgreSQL integration tests),
plus three opt-in tests against the live source APIs. Integration tests require a disposable
local `gridcast_test` database and refuse remote targets. CI runs lint, unit tests,
integration tests against a throwaway PostgreSQL service, and the complete Docker fixture
pipeline on every push.

## Hosting, costs and limits

| Component | Service | Notes |
|---|---|---|
| Database | Neon Free (PostgreSQL 16) | Separate owner, writer and read-only roles; about 14 MB used |
| Batch and training jobs | GitHub Actions | Scheduled runs can be delayed or occasionally skipped by GitHub |
| API | Render Free (Docker) | Deploys after CI passes; sleeps when idle |
| Dashboard | Streamlit Community Cloud | Calls the API only; holds no database credentials |

Nothing here is paid, and there is no keep-alive traffic. Free-tier limits and provider
dashboards are documented in [cloud deployment](docs/CLOUD.md). Data freshness is shown
explicitly, so a sleeping service or a delayed schedule is visible rather than hidden.

![Public API documentation](docs/evidence/cloud-api-docs.png)

## Documentation

- [Data contract](docs/DATA_CONTRACT.md): sources, timing, units, revisions, schemas and SQL.
- [Model card](docs/MODEL_CARD.md): features, validation, promotion and evaluation limits.
- [Architecture decisions](docs/DECISIONS.md): design choices and trade-offs.
- [Operations runbook](docs/RUNBOOK.md): batch jobs, monitoring, incidents, recovery and rollback.
- [Docker guide](docs/DOCKER.md): services, persistent state and repeatable acceptance checks.
- [Cloud deployment](docs/CLOUD.md): Neon, GitHub Actions, Render and Streamlit configuration.

## Data and limitations

Demand is Elexon's Initial National Demand Outturn (INDO), stored in MW at UTC half-hour
interval starts. Historical backfills can contain revisions that were unavailable at a
simulated issuance, so retrospective scores are not guaranteed point-in-time results.
The service runs periodically rather than in real time and has no availability guarantee.
Prediction intervals exist as an experimental, separately calibrated feature and are not
currently enabled in the hosted deployment.

Demand: [Elexon Insights / BMRS](https://bmrs.elexon.co.uk/).
Contains BMRS data © Elexon Limited copyright and database right 2026;
[BMRS data licence](https://www.elexon.co.uk/bsc/data/balancing-mechanism-reporting-agent/copyright-licence-bmrs-data/).
Weather: [Open-Meteo](https://open-meteo.com/), licensed under CC BY 4.0; the free API is
used for non-commercial purposes. Tests generate their own data; downloaded source data
and credentials are excluded from the repository.

## Licence

Code is released under the [MIT License](LICENSE). The licence covers the code only;
data from Elexon and Open-Meteo remains under the terms linked above.
