# Cloud deployment

GridCast uses Neon for persistent PostgreSQL, GitHub Actions for batch compute,
Render for the Docker API and Streamlit Community Cloud for the dashboard.

**Verified:** Neon Free project in AWS eu-west-2 (London), PostgreSQL 16.16, migration
revision `0008`, direct owner connection and pooled writer/reader connections. Reader
SELECT and write denial passed on 2026-12-06. Hosted CI and a one-day Elexon backfill also
passed. Annual backfill now contains 17,520 demand intervals from 2025-12-06 through
2026-12-05, verified directly in Neon.
Cloud training/batch and same-run retry are also verified; the seasonal baseline is champion.
Render API HTTPS checks and all 48 predictions now match Neon. User confirmed Free instance.
Streamlit public rendering is verified. A genuine scheduled batch also succeeded on
2026-12-07; its 48-value forecast matches Neon and the public API. Weekly retraining is
configured; its first scheduled execution has not yet been observed.

## Plans and resource limits

Check the selected account plans before creating a resource. Provider limits can change.
The limits below were checked against official documentation on 2026-12-06.

| Provider | Configuration | Reference |
|---|---|---|
| Neon | Free: 1 GB/project, 100 CU-hours/project/month, 5 GB transfer; sleeps after 5 minutes | [Plans](https://neon.com/docs/introduction/plans) |
| GitHub | Standard Linux runners are free for public repositories; private repositories use the account's included compute allowance | [Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions) |
| Render | Free web service in Hobby workspace; 750 free instance hours/workspace/month, sleeps after 15 minutes | [Free services](https://render.com/docs/free) |
| Streamlit | Community Cloud; apps can sleep or hit resource limits | [Community Cloud](https://docs.streamlit.io/deploy/streamlit-community-cloud) |

Keep paid usage blocked and schedules off until manual bootstrap succeeds. No keepalive
traffic or automatic paid fallback. Check provider usage dashboards; pause jobs before
reaching limits. Database size alone does not measure compute or network quota.

## Database credentials and migrations

Use three separate credentials. Keep local cloud settings in ignored `.env.cloud`:

```dotenv
GRIDCAST_ENV=cloud
MIGRATION_DATABASE_URL=<direct owner URL>
DATABASE_URL=<pooled gridcast_writer URL>
API_DATABASE_URL=<pooled gridcast_reader URL>
```

Enter real URLs privately, preserve provider query parameters and require TLS. Do not put
URLs in shell arguments, logs or screenshots. Existing shell variables override dotenv
files; use a terminal without conflicting local database variables. Existing `.env` stays
reserved for local development. On Linux/macOS use `chmod 600 .env.cloud`; on Windows
restrict file access to your Windows account. Verify `git check-ignore .env .env.cloud`.

Owner credentials stay local for reviewed migrations. Only writer goes to GitHub Actions;
only reader goes to Render. The dashboard receives the API address and no DB credentials.

For a new Neon project, verify Free/$0, select PostgreSQL 16 and a region near the API host.
Use Connect with pooling off for owner, pooling on for runtime roles. Create runtime roles
with SQL: roles created through the console can inherit elevated neon_superuser membership.
See [Neon roles](https://neon.com/docs/manage/roles).

Commands below use the configured Python 3.12 virtual environment. Windows PowerShell
replaces `.venv/bin/python` with `.\.venv\Scripts\python.exe`.

```bash
.venv/bin/python scripts/cloud_admin.py check
.venv/bin/python scripts/cloud_admin.py psql
```

In psql, initialise restricted roles and inspect the result; all elevated flags must be false:

```text
\i sql/roles/neon.sql
\q
```

For newly created roles, run once:

```bash
.venv/bin/python scripts/cloud_admin.py bootstrap-passwords
```

This sets random temporary passwords without displaying them. **Reset both roles in Neon
Console → Roles immediately afterward**, then save the final runtime URLs privately.
Neon rejects client-hashed psql `\password`. SQL password statements can enter provider
statement history, so temporary values must be invalidated before use by the application.
Do not rerun bootstrap-passwords on an already configured deployment. See
[Neon's reset procedure](https://neon.com/docs/manage/roles#reset-a-password).

Review the target printed by `check` and confirm any remote migration explicitly:

```bash
.venv/bin/python scripts/cloud_admin.py migrate --confirm-host YOUR_DIRECT_HOST --confirm-database YOUR_DATABASE
.venv/bin/python scripts/cloud_admin.py smoke
```

Substitute the exact checked hostname/database, not a connection string. `smoke` verifies
reporting-view access and reader DELETE denial using a rolled-back zero-row statement.
Migrations are manual, never API startup work. Cloud downgrade is disabled. Never point
integration tests at Neon: they reset disposable local schemas.

If psql is missing on Linux Mint/Ubuntu:

```bash
sudo apt update
sudo apt install postgresql-client
psql --version
```

Other platforms: install the client from the [PostgreSQL downloads](https://www.postgresql.org/download/).

## GitHub configuration and bootstrap

Push reviewed source to the repository and wait for all CI jobs: lint/unit tests,
PostgreSQL integration tests and Docker fixture acceptance. CI uses temporary local
services without production secrets. Check account allowance before running private-repo CI.

Repository Settings → Secrets and variables → Actions → Secrets → New repository secret:

- `DATABASE_URL`: pooled writer URL only.

Under Variables, leave `CLOUD_SCHEDULES_ENABLED` unset or false. Enable
`CLOUD_TRACKING_ARTIFACTS_ENABLED=true` only after checking artifact quota: it exports
three allowlisted numeric metrics and MLflow run ID with one-day retention. Never upload
MLflow databases/directories, environment files, raw data or full logs.

Run workflows on the trusted default branch, in order:

1. **Cloud backfill:** start with one completed settlement day. Dates are YYYY-MM-DD,
   start inclusive/end exclusive, at most 28 days per dispatch. Inspect rows and logs,
   then extend contiguous history towards 365 days (at least 90 if available).
2. **Cloud train:** default extraction uses the latest 90 days, with chronological holdouts.
   Inspect promotion status and validation metrics; a rejected candidate is a valid outcome.
3. **Cloud batch:** ingest recent actuals/weather, publish 48 forecasts, record monitoring.
   Missing matured outcomes mean insufficient data, not zero error.
4. Re-run the successful batch using **Re-run jobs**. The same Actions run ID reuses the
   forecast invocation key and forecast ID. A new **Run workflow** creates a new issuance.

Backfill reruns skip complete chunks; identical source versions are idempotent. Train
reruns create new candidates. Resolve partial/failed jobs before enabling schedules.
Models and metrics live in PostgreSQL; future inference never relies on a runner filesystem.

Inspect in Neon SQL Editor using read-only queries:

```sql
SELECT version_num FROM public.alembic_version;
SELECT pg_database_size(current_database()) AS database_bytes;
SELECT count(*), min(interval_start), max(interval_start) FROM core.demand_versions;
SELECT model_version_id, status, training_cutoff
FROM ml.model_versions ORDER BY model_version_id DESC LIMIT 5;
SELECT forecast_run_id, issued_at, status, invocation_key
FROM ml.forecast_runs ORDER BY issued_at DESC LIMIT 5;
SELECT forecast_run_id, count(*) FROM ml.forecasts GROUP BY forecast_run_id;
SELECT run_id, kind, status, started_at, finished_at
FROM ops.pipeline_runs ORDER BY started_at DESC LIMIT 10;
```

After successful manual bootstrap and retry checks, set `CLOUD_SCHEDULES_ENABLED=true`.
Batch: 00:17, 06:17, 12:17 and 18:17 UTC. Train: Sunday 03:43 UTC. Shared concurrency
prevents overlapping cloud mutations without cancelling an active transaction; the DB
lease also protects writers. GitHub can replace an older pending job, delay/drop schedules,
and disable public-repo schedules after inactivity. Inspect missed runs and dispatch
manually; do not assume FIFO delivery. Re-enable disabled schedules in Actions.

After a hard kill/timeout, inspect `ops.job_lock` and confirm the process is dead before
using the explicit `recover-lock --owner UUID` procedure in [RUNBOOK.md](RUNBOOK.md).

## Render API

Connect only the project repository to a Free Web Service in a Hobby workspace. Choose
Docker runtime, repository-root Dockerfile/default API stage, a nearby region and Free
instance type. No Render database, disks or paid add-ons. Deploy only a green CI commit.

Runtime environment:

- `API_DATABASE_URL`: pooled Neon reader URL, secret.
- `GRIDCAST_ENV=cloud`, `LOG_LEVEL=INFO`.
- Leave `PORT` provider-defined; the entrypoint binds `0.0.0.0:$PORT`.
- Health path: `/health/live`, independent of DB availability.

Set Auto-Deploy to **After CI Checks Pass**. If unavailable, disable automatic deployment
and manually deploy the specific green SHA; that is manual deployment, not full CD.
Render accepts neutral/skipped checks, so verify required CI jobs actually ran.
See [Render deploys](https://render.com/docs/deploys#automatic-deploys).

Verify HTTPS `/docs`, `/health/live`, `/health/ready`, `/v1/status` and
`/v1/forecasts/latest` from another browser/device. Compare forecast ID, model, 48 points
and timestamps with Neon. Free cold starts can take about a minute; wait and refresh
manually. If Free hosting/network access is unavailable, record that blocker rather
than upgrading or claiming a working API.

## Streamlit dashboard

Sign in at https://share.streamlit.io with GitHub. Create app from the correct repository
and branch, entrypoint `dashboard/app.py`, Python 3.12. Advanced settings → Secrets:

```toml
API_BASE_URL = "https://YOUR_ACTUAL_SERVICE.onrender.com"
```

Use the real HTTPS API URL. `dashboard/requirements.txt` supplies pinned lightweight
dependencies. No database credential belongs here. Check public access in a private
browser, predictions/model/source freshness, missing outcomes and source attribution.
On API timeout the app reports unavailable; wait then press Refresh. Any saved screenshot
must show actual results and exclude account/secret panels.

## Operations and deployment record

Check Neon storage/compute/transfer, GitHub compute/artifact/cache usage and Render hours.
Pause schedules at 70% of a quota; verify current plan limits instead of upgrading.
For failures, rotation, forward schema repair, rollback and cleanup, see
[the operations runbook](RUNBOOK.md).

Record actual run URLs, commit SHAs, verification times and screenshots as each service
is deployed. Current verified milestone: initial Neon migration and role smoke on
2026-12-06, revision 0008, database size 8,331,264 bytes; no cloud data/jobs yet.
The initial milestone above preceded data bootstrap. Subsequent hosted evidence:

- [CI run 47653451169](https://github.com/unky4/GridCast/actions/runs/47653451169): all three jobs passed.
- [Backfill run 47654763954](https://github.com/unky4/GridCast/actions/runs/47654763954): succeeded
  on 2026-12-06, commit `b7bc8b98372fbe6b078e54f7d65e42154a6a2ee0`. Read-only Neon verification
  found 48 real INDO intervals from 2026-12-04 00:00 through 23:30 UTC; database 8,478,720 bytes.

The fourteen bounded annual backfills also succeeded (latest
[run 47658958066](https://github.com/unky4/GridCast/actions/runs/47658958066)). Neon confirms
17,520 intervals over [2025-12-06, 2026-12-06), with 15 successful backfill records including
the initial smoke. Database size after loading history: 13,221,888 bytes.
Further verified runs on commit `b7bc8b98372fbe6b078e54f7d65e42154a6a2ee0`:

- [Training 47659657197](https://github.com/unky4/GridCast/actions/runs/47659657197): succeeded;
  model 1 seasonal_naive champion, model 2 ridge rejected by the validation gate.
- [Batch 47660048034](https://github.com/unky4/GridCast/actions/runs/47660048034): succeeded,
  including attempt 2; one forecast `35e6ccde-d343-420c-b2d5-6af99e750beb`, 48 values,
  issued 2026-12-06T14:19:34.342183Z. Two monitoring snapshots are insufficient_data.

Render API: https://gridcast-api-akfm.onrender.com/ . Liveness, readiness, Swagger docs,
status and latest forecast returned HTTP 200. All 48 target timestamps/predictions and
model ID matched Neon directly; see [sanitised verification](evidence/render-api-check.json).
Free instance and After CI Checks Pass setting confirmed by the account owner.
Render deployment SHA remains a console-side check.

Dashboard: https://gridcast-gc7t3shgwlbcwc3u29zvht.streamlit.app/ . Verified in a clean,
anonymous Chrome browser on 2026-12-06: real demand chart, model 1 forecast, source/forecast
freshness and insufficient-data live monitoring. The displayed forecast ID matches the
API/Neon result. [Actual screenshot](evidence/cloud-dashboard.png).

`CLOUD_SCHEDULES_ENABLED=true` independently verified, set 2026-12-06T14:56:39Z. First
scheduled slot at 18:17 UTC that day did not produce an observed run during the evening
checks. Subsequently [scheduled run 47720923639](https://github.com/unky4/GridCast/actions/runs/47720923639)
succeeded, created 2026-12-07T00:13:13Z and completed 00:14:25Z, on commit
`7c5c527b2c7d4d20cdb477173416fbb31511d202`. These are observed event times, not evidence
of exact cron delivery or attribution to a particular slot. The cron remains unchanged.
Neon contains one completed 48-point forecast for its invocation key, issued
2026-12-07T00:14:18.539441Z, model 1, ID `af6254aa-7e57-482a-842a-2ad7c26dc352`;
the public API serves the same ID and 48 points. See
[scheduled-run verification](evidence/scheduled-batch-check.json).
Weekly training remains configured Sunday 03:43 UTC. The scheduled batch path works
without a local process; GitHub delivery time remains best effort.

### Recovery, rotation and shutdown

For an API failure, inspect Render logs, then test liveness and readiness separately.
Check Neon status and reader grants. For a data failure, inspect the workflow and
`ops.pipeline_runs`; resolve the source/validation error and rerun the bounded job.
Never describe an old forecast as fresh because its HTTP request succeeded.

Rotate runtime credentials in Neon Console → Roles. Update the GitHub writer secret
or Render reader secret and local `.env.cloud`, restart/redeploy affected consumers,
and verify access before resuming schedules. For owner rotation, update the local owner
URL only. On exposure, invalidate the credential and remove exposed logs/artifacts;
deleting the latest Git file does not remove prior history.

Roll back the API through Render Manual Deploy → Deploy specific commit, selecting a
previous green SHA. Model rollback uses a previously promoted version and the writer CLI;
inspect the active version before publishing a new batch. Back up before later schema
upgrades and use reviewed forward repairs; cloud downgrades are prohibited. Keep dumps
outside the repository and verify restores in a disposable local database.

To retire a deployment, disable scheduled workflows first, then confirm service shutdown.
Export wanted data before confirming database deletion. Remove provider authorisations
when no longer needed. Routine troubleshooting must preserve database and MLflow volumes.
