# Local Docker stack

Requires Docker Engine/Desktop with Compose v2 and roughly 6 GB free disk space.
Run commands from repository root. No cloud accounts or paid services are needed.
The build downloads pinned dependencies; the fixture workflow makes no source API calls.

## Clean repository startup

Create local configuration only if `.env` does not already exist. Bash (Linux/macOS):

```bash
cp .env.example .env
```

Windows PowerShell:

```powershell
Copy-Item .env.example .env
```

All following Docker commands are identical in Bash and PowerShell:

```text
docker version
docker compose version
docker compose --profile jobs config --quiet
docker compose --profile jobs build
docker compose up -d --wait db mlflow
docker compose run --rm migrate
docker compose run --rm --entrypoint sh jobs /app/docker/fixture-bootstrap.sh
docker compose up -d --wait api dashboard
docker compose ps
```

The bootstrap script loads 100 days of **synthetic** demand, trains with chronological
holdouts and runs two fixture batches (demand and weather). The date arithmetic runs
inside Debian, so it also works from PowerShell. Synthetic data is labelled in storage;
select **synthetic** in the dashboard, or open http://localhost:8501/?source=synthetic.
It may report insufficient matured monitoring outcomes; that is expected.

First database startup runs `sql/roles/init_local.sh` to create owner, writer and reader
roles and databases. The explicit `migrate` service runs Alembic as owner, including
schema/default privileges and grants on reporting views. API startup never migrates.
Jobs receive only the writer URL; API receives only the reader URL; dashboard receives
only the API address. The owner URL exists only in the one-off migration container.
Bootstrap role passwords take effect only on an empty database volume. Changing `.env`
does not rotate existing database passwords. Use URL-safe local passwords (letters,
digits, hyphens); connection URLs currently interpolate them without percent encoding.

Bash health checks (`curl.exe` instead of `curl` in PowerShell):

```bash
curl --fail http://localhost:8000/health/live
curl --fail http://localhost:8000/health/ready
curl --fail 'http://localhost:8000/v1/forecasts/latest?source=synthetic'
curl --fail http://localhost:8501/_stcore/health
```

Open http://localhost:8000/docs, http://localhost:8501 and http://localhost:5000.
MLflow is local only, with SQLite metadata and proxied artifacts on its named volume.
This follows the [MLflow tracking server configuration](https://mlflow.org/docs/latest/self-hosting/architecture/tracking-server/).

For a separate real-data bootstrap, use bounded dates you have reviewed (at least 90
completed days), then run the following instead of the fixture bootstrap:

```text
docker compose run --rm jobs backfill --start YYYY-MM-DD --end YYYY-MM-DD
docker compose run --rm jobs train
docker compose run --rm jobs batch
```

These three commands call real public APIs. Dates are exclusive at the end. Never
present the fixture result as evidence of real source availability.

## Services and Docker concepts

| Service | Purpose and connections | Host port (localhost only) | Persistent state |
|---|---|---|---|
| db | PostgreSQL 16; accepts owner/writer/reader connections | 5432 | gridcast_pgdata |
| mlflow | Local training metadata and JSON artifacts | 5000 | gridcast_mlflow |
| jobs | One-off CLI: writes db, tracks training at mlflow | none | db and mlflow |
| migrate | Explicit owner-only Alembic command | none | schema in db |
| api | Reads persisted forecasts/reporting views from db | 8000 | none |
| dashboard | Requests API over HTTP; no database access | 8501 | none |

An **image** is the built filesystem and startup recipe. A **container** is a running
instance with an isolated process and writable layer. Dockerfile **layers** cache
successive instructions: dependency installation precedes source copying so code edits
reuse dependencies. The jobs and dashboard targets have their own dependency locks;
the final/default target is the slim API used by a repo-root Render build. All Python
runtimes run as UID 10001; PostgreSQL uses its upstream entrypoint and postgres user.
The API binds `0.0.0.0` and validates Render's runtime `PORT`; `exec` forwards signals.

**Volumes** outlive container replacement. PostgreSQL and MLflow write to named volumes,
not their disposable container layers. **Networks** connect containers; Compose's default
network provides DNS names `db`, `mlflow` and `api`. `localhost` inside a container refers
to that container, so jobs use `db:5432` and `mlflow:5000`, dashboard uses `api:8000`.
**Ports** map a host socket to a container socket. Changing `GRIDCAST_DB_PORT` changes only
the host mapping; internal clients still use 5432. The other mappings use
`GRIDCAST_API_PORT`, `GRIDCAST_DASHBOARD_PORT`, `GRIDCAST_MLFLOW_PORT`.

**Environment variables** supply runtime settings. Compose reads `.env` for interpolation
but does not inject that entire file. Host/cloud URLs in `.env` are ignored by Compose;
local URLs are constructed explicitly. `.dockerignore` excludes credentials, env files,
IDE settings, AWS configuration, data and caches. No secret build arguments are used.
The Python base is patch/distro pinned; Python dependencies are exact version pins.
Tags can be republished; this is not a claim of bit-for-bit image reproducibility.
`requirements/api.txt` is the runtime dependency closure selected from `base.txt`;
update and verify it when backend dependency ranges change. Jobs install the package
without resolving dependencies again; dashboard remains independently deployable.

**Health checks** test readiness, not just whether a process exists. Compose waits for
healthy dependencies as described in [Docker's startup ordering documentation](https://docs.docker.com/compose/how-tos/startup-order/).
DB readiness does not imply migrations have run: migrate before starting API/dashboard.
API liveness stays healthy during DB failure; readiness and data endpoints return 503.
An unhealthy state alone does not restart a container. Compose runs a local stack;
cloud deployment uses a separate managed database and API-only image; see [CLOUD.md](CLOUD.md).

## Operating the stack

Rebuild the API, inspect its logs, and restart it without losing forecasts:

```text
docker compose build api
docker compose up -d --no-deps api
docker compose logs --tail 100 api
docker compose restart api
docker compose ps
docker compose stop
docker compose up -d --wait
docker compose down
```

`down` removes containers and the network, preserving volumes. **`docker compose down -v`
deletes all local database and MLflow state.** Do not use it to fix ordinary startup
errors. If a port is occupied, change its host mapping. For MLflow volume permission
errors on an existing volume, inspect ownership before changing it; do not reset data.
For authentication errors, check that passwords match the existing volume's roles.
Never paste expanded `docker compose config`, inspect environments, or DB URLs into logs.

The Compose project is named `gridcast` in `compose.yaml`, so **every checkout of this
repository shares the same containers and volumes** by default. To run a second, independent
copy (for example a fresh clone for testing), give it its own project name, e.g. add
`COMPOSE_PROJECT_NAME=gridcast-test` to that clone's `.env`, and only ever run `down -v`
with that name. With Docker Desktop, `mounts denied` on the `db` service means the
repository is outside the folders Docker Desktop shares with its VM (on Linux, `/tmp` is
not shared by default). Move the checkout under your home directory or add the folder in
*Settings → Resources → File sharing*.

## Repeatable acceptance

`docker/smoke.py` uses only Python's standard library and Docker CLI. With Python 3.12
installed, Bash: `python3.12 docker/smoke.py`; PowerShell: `py -3.12 docker/smoke.py`.
It uses project `gridcast-smoke`, `docker/compose-smoke.env`, separate named volumes and
ports 15432/15000/18000/18501. It builds every target, migrates, trains on fixtures,
runs two batches, asserts 48 forecast points, checks dashboard health, recreates DB/API/
MLflow containers, compares stored predictions/artifact filenames, stops DB and asserts
503 readiness/data responses while liveness remains 200, then verifies recovery.
It stops its stack with `down`, preserving its volumes. A failed run leaves containers
for diagnosis. Reserve these ports/project for the check. Existing fixture data is safe
to reuse, but a new Compose project/empty volumes are needed to repeat first-start proof.
CI runs the same check with ephemeral local storage, never production credentials.
Browser chart interaction and Windows execution remain manual checks.

The Docker happy-path history explicitly disables the normal fixture's deliberate
missing-period pattern in that one fixture process. This guarantees weekly lags for
all 48 predictions at any run date. Gap handling tests continue to use the unchanged
incomplete fixtures. This is generated synthetic history, never imputed real demand.
