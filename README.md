# GridCast

Forecasting Great Britain electricity demand from public data, with a small batch pipeline,
a read-only API and an operations dashboard.

Electricity demand has strong daily and weekly patterns, but turning those patterns into
a useful forecast also means dealing with missing observations, revisions, daylight saving
time and delayed outcomes. GridCast keeps that whole process inspectable: from the source
interval through the model version to the prediction and its eventual error.

**Dashboard:** [Open GridCast](https://gridcast-gc7t3shgwlbcwc3u29zvht.streamlit.app/) ·
**API:** [Interactive documentation](https://gridcast-api-akfm.onrender.com/docs)

The models are deliberately simple: a weekly seasonal baseline and Ridge regression.
The focus is on repeatable forecasts, explicit data timing and understanding when a model
helps. This is a personal, non-commercial project.

## How it works

```mermaid
flowchart LR
    E[Elexon INDO demand] --> J[Python batch jobs]
    W[Open-Meteo weather] --> J
    J --> DB[(PostgreSQL)]
    J --> M[MLflow tracking]
    DB --> J
    DB --> API[FastAPI]
    API --> UI[Streamlit dashboard]
```

- Ingest demand revisions and weather snapshots through bounded, resumable requests.
- Train on chronological splits and compare Ridge with the seasonal baseline before promotion.
- Persist model coefficients as validated JSON in PostgreSQL, alongside run metadata.
- Issue 48 half-hour forecasts for the next 24 hours using only inputs available at issuance.
- Evaluate forecasts as actuals arrive, keeping missing outcomes separate from measured errors.
- Serve stored predictions, source freshness and monitoring results through the API/dashboard.

Weather is shown as context and is not a model input. Experimental prediction intervals
use a separate historical calibration workflow; historical replay is labelled separately
from live monitoring.

## Current status

The local Docker pipeline has been tested from ingestion through training, forecast storage,
API responses and dashboard health. Real Elexon demand has also been used for a local
historical replay. The [model card](docs/MODEL_CARD.md) documents the assumptions and results.

The cloud pipeline is deployed. Neon PostgreSQL 16 is migrated to revision `0008`, with separate
writer and reader roles and verified reader write denial. GitHub CI and a one-day cloud
backfill have passed. Cloud training and batch forecasting are verified, including a retry
that preserved the same 48-value forecast. The [Render API](https://gridcast-api-akfm.onrender.com/docs)
is deployed and its 48 predictions have been checked against Neon. The public Streamlit
dashboard has been verified in an anonymous browser. Four daily batch runs and weekly
training are enabled. A genuine scheduled batch succeeded on 2026-12-07, and its new
48-value forecast was verified in Neon and the public API. Weekly training is configured
but its first scheduled execution has not yet been observed. Free hosting can sleep
between requests.

![Public dashboard with real Elexon demand and a stored forecast](docs/evidence/cloud-dashboard.png)

Captured on 2026-12-06. The seasonal baseline is serving; live monitoring is waiting for
matured outcomes. Prediction bands are absent until a separate calibration run is available.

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
[Docker guide](docs/DOCKER.md). Keep synthetic and real sources separate.

## Development and checks

Python 3.12; PostgreSQL 16; SQLAlchemy Core and psycopg 3; Alembic; scikit-learn;
MLflow; FastAPI; Streamlit; Docker Compose; GitHub Actions.

[Development setup](docs/DEVELOPMENT.md) covers virtual environments, CLI commands and
running individual services. In the activated development environment:

```bash
ruff check .
ruff format --check .
pytest -q
```

PostgreSQL integration tests require a disposable local `gridcast_test` database. They
refuse remote targets. Live source tests are opt-in; the standard suite uses deterministic
fixtures and mock HTTP transports. CI also exercises the complete Docker fixture path.

## Documentation

- [Data contract](docs/DATA_CONTRACT.md): sources, timing, units, revisions, schemas and SQL.
- [Model card](docs/MODEL_CARD.md): features, validation, promotion and evaluation limits.
- [Architecture decisions](docs/DECISIONS.md): design choices and trade-offs.
- [Operations runbook](docs/RUNBOOK.md): batch jobs, monitoring, recovery and rollback.
- [Docker guide](docs/DOCKER.md): services, persistent state and repeatable acceptance checks.
- [Cloud deployment](docs/CLOUD.md): Neon, GitHub Actions, Render and Streamlit configuration.

## Data and limitations

Demand is Elexon's Initial National Demand Outturn (INDO), stored in MW at UTC half-hour
interval starts. Historical backfills can contain revisions that were unavailable at a
simulated issuance, so retrospective scores are not guaranteed point-in-time results.
The service runs periodically; source freshness is displayed explicitly. It has no
commercial availability guarantee.

Demand: [Elexon Insights / BMRS](https://bmrs.elexon.co.uk/).
Contains BMRS data © Elexon Limited copyright and database right 2026;
[BMRS data licence](https://www.elexon.co.uk/bsc/data/balancing-mechanism-reporting-agent/copyright-licence-bmrs-data/).
Weather: [Open-Meteo](https://open-meteo.com/), licensed under CC BY 4.0; the free API is
used for non-commercial purposes. Tests generate their own data; downloaded source data
and credentials are excluded from the repository.
