# Operations runbook

## Operating the ML lifecycle

Training fits Ridge on earlier data, compares validation performance with the baseline and
records candidates in MLflow/PostgreSQL. Rejection retains the champion. Inference loads that
champion's validated JSON and uses only records available at issuance. It commits exactly 48
half-hour UTC targets after one frozen clock, or publishes nothing. Serving reads persisted
completed runs (`analytics.latest_forecast`).
This is periodic batch processing, not streaming.

After the existing owner-role migration procedure, Bash commands are:

```bash
.venv/bin/python -m gridcast batch --fixtures --invocation-key demo-slot-001
.venv/bin/python -m gridcast forecast --source synthetic --invocation-key demo-slot-002
.venv/bin/python -m gridcast monitor --source synthetic --days 7 --grace-minutes 120 --minimum 48
.venv/bin/python -m gridcast storage
.venv/bin/python -m gridcast raw-cleanup  # dry run; --execute deletes only raw samples
.venv/bin/python -m gridcast rollback --source synthetic --model-version 2
```

PowerShell replaces `.venv/bin/python` with `.venv\Scripts\python.exe`; arguments are identical.
Model IDs are examples: inspect analytics.model_health first. Bootstrap requires historical
backfill and training/baseline selection, not just recent ingestion. Real runs omit --fixtures
and use source elexon. Synthetic and real series remain separate.

Batch runs ingestion → inference → monitoring. Child ingestion UUID and results appear in
parent ops details. Demand failure stops publication; optional weather failure permits
inference but returns partial/exit 3. Other failures return 1 and mark the parent failed.
Inference freezes issuance after ingestion so newly ingested rows are actually available.
A monitoring failure can follow forecast commit: retry the same invocation key to reuse
that exact forecast. Recent ingestion safely repeats; old predictions remain immutable.
Manual runs without keys create new issuances. Run training separately on a weekly cadence;
scheduled cloud jobs are configured separately; see [cloud deployment](CLOUD.md).

Inspect a stopped job before recovery:

```sql
SELECT * FROM ops.job_lock;
SELECT * FROM analytics.run_health ORDER BY started_at DESC LIMIT 20;
```

Verify the owner process has stopped, then use `python -m gridcast recover-lock --owner UUID`.
This releases only that owner and marks its parent run failed. Inspect child ingestion runs
separately. No automatic expiration or stale-run sweep. Library callers must acquire
mutation_lock themselves when orchestrating concurrent writers.

Monitoring chooses one latest issuance per target in a bounded 1–90-day window and groups by
model. Missing outcomes count as missing, never zero error. Persisted snapshots include
MAE/RMSE/bias, expected/observed/missing counts, freshness, advisory shift and threshold version.
The weekly-lag baseline is the seasonal reference for distribution shift; prediction error
measures observed performance. Revisions can change later evaluation snapshots. Defaults:
120-minute grace (provisional, measure provider lag before tuning), minimum 48 matches,
shift threshold 2 standard deviations, MAE threshold 3000 MW, stale after six hours.
`monitor --shift-threshold`, `--mae-threshold`, `--minimum`, `--grace-minutes` configure evaluation.
These are illustrative advisories; they do not trigger automatic retraining or promotion.
`storage` reports DB size and a 70% warning threshold assuming 512 MiB: verify provider quota.

Inspect an issuance, substituting its persisted forecast UUID:

```sql
SELECT forecast_run_id, issued_at, model_version_id, model_type
FROM analytics.forecasts_published WHERE forecast_run_id = 'UUID' LIMIT 1;
SELECT count(*) AS observed, avg(abs(error_mw)) AS mae_mw
FROM analytics.forecast_vs_actual
WHERE forecast_run_id = 'UUID' AND actual_available;
SELECT * FROM ml.monitoring_results ORDER BY cutoff DESC LIMIT 10;
```


## REST API

Install the pinned environment using the existing setup instructions. Set API_DATABASE_URL
in the ignored .env to the reader role; never use writer/owner credentials for serving.
Start PostgreSQL and apply the latest migrations manually using the existing owner procedure:

```bash
docker compose up -d db
.venv/bin/python -m alembic upgrade head
.venv/bin/python -m uvicorn gridcast.api.main:app --host 127.0.0.1 --port 8000 --no-access-log --limit-concurrency 20 --timeout-keep-alive 5
```

The owner URL must be configured as MIGRATION_DATABASE_URL for Alembic. Startup does not
migrate. Existing batch outputs remain unchanged. The minimal requested serve command is
`uvicorn gridcast.api.main:app --host 127.0.0.1 --port 8000` in the activated environment.
The extended command above bounds concurrent HTTP work and avoids Uvicorn query-string
access logs; GridCast emits its own structured status/duration/request UUID logs.

Windows PowerShell uses `.venv\Scripts\python.exe -m alembic upgrade head` and
`.venv\Scripts\python.exe -m uvicorn gridcast.api.main:app --host 127.0.0.1 --port 8000 --no-access-log --limit-concurrency 20 --timeout-keep-alive 5`.
Use `curl.exe` instead of `curl` below (PowerShell may alias curl).

Open http://127.0.0.1:8000/docs for Swagger UI: expand GET /v1/demand, click **Try it out**,
enter aware ISO timestamps (including Z), then **Execute**. The response schema documents
UTC timestamps and MW fields. http://127.0.0.1:8000/openapi.json is the machine-readable
contract; /redoc is another documentation view. Swagger's assets require browser internet
access; OpenAPI JSON and the API itself do not.

```bash
curl -i http://127.0.0.1:8000/health/live
curl -i http://127.0.0.1:8000/health/ready
curl -i http://127.0.0.1:8000/v1/status
curl -i "http://127.0.0.1:8000/v1/demand?start=2026-09-01T00:00:00Z&end=2026-09-02T00:00:00Z"
curl -i http://127.0.0.1:8000/v1/forecasts/latest
curl -i "http://127.0.0.1:8000/v1/metrics?days=90"
curl -i http://127.0.0.1:8000/v1/weather/latest
```

Dates above illustrate syntax; use dates covered by your data. After producing a synthetic
forecast using the fixture workflow, explicitly request
`/v1/forecasts/latest?source=synthetic`. Copy forecast_run_id into
`/v1/forecasts/UUID` to fetch the same immutable issue. Match model_version_id and
prediction_mw against analytics.forecasts_published. No automatic training or ingestion
happens when you request a forecast.

Demand requires both timestamps with offsets, start < end, and at most 31 elapsed days;
ranges are [start,end) and limited to 1488 points. Metrics days is an integer 1–90;
snapshots cap at 1000 and expose truncated. Metrics are stored monitoring snapshots,
not recomputed overlapping errors. Weather covers [now,now+48h), caps at 1000 and reports
truncation. Weather fields encode Celsius, km/h and percent. Missing observations remain
absent, missing scores remain null. No confidence bounds are invented.

HTTP GET reads a REST resource; JSON schemas describe its fields and types. Validation
rejects malformed requests with 422. Success is 200, unknown/unpublished forecast 404,
and unavailable DB or required view/grant 503; unexpected application failures are 500.
Errors include a safe code and request_id matching X-Request-ID. Liveness uses no database;
readiness checks database/view access even when empty. Stale data stays accessible:
demand age >6h, weather retrieval >6h, forecasts past their final target. These are demo
policies. last_successful_ingestion is global across successful ingestion/backfill runs;
latest_interval and last_new_observation are source/metric-specific and have different
meanings. The response never exposes operational error summaries or raw provider payloads.

The two-connection pool, ten-second acquisition timeout, three-second connect timeout,
three-second per-statement timeout and bounded result sets limit resource use; readiness
performs seven bounded view checks. HTTP concurrency protection in the extended serve
command rejects excess work with Uvicorn 503. This is a local demo, without authentication,
gateway rate limiting or production availability guarantees. Browser CORS is not enabled;
a server-side dashboard can call the API. Reader grants enforce write denial even if a
session switches off its default read-only mode.


## Historical replay and experimental prediction intervals

The local database was inspected on 2026-12-06: Elexon already covered 2025-12-06
through 2026-12-06 (17,540 intervals), so no additional download was required.
For a new installation, fetch a year using the existing bounded INDO backfill:

```bash
.venv/bin/python -m gridcast backfill --start 2025-12-06 --end 2026-12-06 --dry-run
.venv/bin/python -m gridcast backfill --start 2025-12-06 --end 2026-12-06
```

Dates are illustrative; choose a completed historical year ending today. This is a
half-open **Europe/London settlement-date** range, not UTC days; include an extra day
at each end when preparing a strict UTC replay near BST. Requests are split into
at most 28 settlement days, validated, resumable and idempotent. No API key required.
Do not use --fixtures for real history. At least 49 complete days are needed for the
default 28 calibration + 14 holdout + 7 weekly lag days.

```bash
# Owner migration, additive, local only (already applied to this local database):
.venv/bin/python -m alembic upgrade head
# Replay the current serving model, ending at today's UTC midnight:
.venv/bin/python -m gridcast backtest --calibration-days 28 --test-days 14
# Publish a NEW forecast with calibrated bounds; old forecasts remain immutable:
.venv/bin/python -m gridcast forecast
```

Restart the API and dashboard processes to load changed code, then press Refresh.
GET /v1/backtest/latest exposes the separate retrospective report; forecasts expose
interval_calibration_run_id, linking to immutable evidence. The dashboard plots the
stored lower/upper MW values in GW and shows historical held-out scores separately.
No simulated rows enter live forecasts or live monitoring. Future batches automatically
use calibration for the exact same model version, for up to 30 days after creation.
Run backtest again periodically (for example weekly) to refresh using newer completed
demand. Run batch as usual to ingest actuals and update live error and interval coverage.
Dashboard refresh does not run either job. Calibration is manual, not an automatic scheduler.

This first implementation replays a **fixed serving model** with one issuance immediately
before UTC midnight each day, 48 targets, and four six-hour lead buckets. It does not
simulate weekly refits or four daily issuances. Calendar features use Europe/London;
weekly lag is an exact UTC offset. Retrospective extraction ignores ingestion history,
but respects known publication times. Revised backfill is not guaranteed point-in-time
history. Live inference continues to enforce actual availability.

If the active model is Ridge, its recorded validation end must precede calibration start.
An overlapping model is rejected. For example, for replay ending 2026-12-06 (calibration
starts 2026-10-25), train with --end 2026-10-25 or earlier before running backtest:

```bash
.venv/bin/python -m gridcast train --end 2026-10-25 --days 180
.venv/bin/python -m gridcast backtest --end 2026-12-06
```

Training runs the existing validation gate and may retain the previous champion; verify
which model is active. No special training is needed for seasonal naive. With a newer
Ridge model, wait for enough out-of-selection outcomes or explicitly train an earlier model.
No current artifact is fitted on replay targets; held-out labels never set widths.

Intervals use the ceil((n+1)*0.95)-th absolute calibration residual per lead bucket,
minimum 200 samples per bucket and 90% complete coverage in both splits. Missing rows
are counted, never filled. Held-out coverage and mean width must be considered together.
Serial dependence and distribution shifts prevent a guaranteed 95% coverage claim.
Negative lower bounds are not clipped; clipping could change measured coverage.
Each interval is marginal per target, not a 95% simultaneous band for the whole day.

Windows PowerShell: replace `.venv/bin/python` with `.\.venv\Scripts\python.exe`;
arguments and dates are identical. Do not apply any migration or job remotely without
explicit approval.

## Cloud deployment

Follow [the guided cloud runbook](CLOUD.md) for account creation, private secret entry,
explicit migration, bounded bootstrap, workflow retries, Render CI gating, Streamlit,
quotas, rollback and shutdown. Neon, manual hosted jobs, public API and dashboard are
verified. Scheduled batches run four times a day (GitHub may delay or skip a slot); weekly
training runs on Sundays at 03:43 UTC. Check Actions for failed or missed runs.

## Incident playbook

Each entry: what you see → what to check → what to do. Commands use the writer
configuration unless stated; cloud equivalents are the manual `workflow_dispatch` runs.

**Stale forecast or stale data.** Dashboard/`/v1/status` shows `stale`. Check the Actions
run list for a missed or failed batch, then `analytics.run_health`. If the schedule simply
did not fire, dispatch *Cloud batch* manually. If it failed, read the failing step's log and
the parent run's details. Never re-label an old forecast as current; the API keeps
reporting it as stale until a new issuance succeeds.

**Bad source data.** Validation rejects an entire malformed response (run fails, nothing
loaded) or individual impossible rows (counted in run details). Rejected rows stay missing;
they are never filled. Inspect `raw.ingestion_batches` samples for that run, then rerun the
same bounded window after the source corrects itself. Repeat ingestion is idempotent.

**Missing weekly lags.** Inference fails explicitly when the value from exactly 168 hours
earlier is absent; nothing is published. List gaps with
`python -m gridcast db query demand_gaps -p source=elexon -p metric=indo -p start=... -p end=...`,
backfill those settlement dates with `python -m gridcast backfill --start ... --end ...`, and
rerun the batch. If the source has no data for the gap, forecasts for affected targets
remain unavailable; there is no silent fallback.

**Failed promotion.** A training run that rejects Ridge still succeeds: the candidate is
recorded with its metrics and the previous champion keeps serving. Compare validation MAE
and coverage in `ml.model_versions` (see the [model card](MODEL_CARD.md)). Do not relax
the rule to force a promotion. A training *failure* (exception) also leaves the champion
unchanged; inspect `analytics.run_health` and the MLflow summary.

**Source format change.** Parsing or validation fails for every response. Run the opt-in
live tests (`GRIDCAST_LIVE_TESTS=1 pytest -m live`) to confirm, compare against the
provider's current documentation, and update the parser and fixtures together. Pause
schedules meanwhile; failed runs publish nothing.

**Quota pressure.** `python -m gridcast storage` reports database size against a 70% warning
threshold (configured conservatively at 512 MiB; the Neon Free project limit is larger).
Also check Neon compute/transfer, GitHub minutes and Render hours in each provider's usage
page. To pause all cloud jobs set the repository variable `CLOUD_SCHEDULES_ENABLED` to
anything other than `true`; manual dispatch still works. `raw-cleanup` (dry run by default)
removes only raw samples past retention.

**Redeploy or roll back the API.** Render deploys each commit that passes CI. To roll back,
use Render's *Deploy specific commit* with the previous green SHA, then check
`/health/live`, `/health/ready` and `/v1/forecasts/latest`. The API is read-only, so a
rollback cannot affect stored data.

**Roll back a model.** Inspect `analytics.model_health`, then
`python -m gridcast rollback --source elexon --model-version N` with a previously promoted
version. The next batch uses it; already published forecasts keep their original version.

**Rotate a secret.** Reset the role password in Neon, update the GitHub `DATABASE_URL`
secret (writer) or the Render `API_DATABASE_URL` (reader), redeploy, and verify before the
next schedule. Full steps, including exposure handling, are in
[cloud deployment](CLOUD.md#recovery-rotation-and-shutdown).

**Shut down.** Disable schedules first, suspend or delete the Render service and the
Streamlit app, export anything worth keeping, then delete the Neon project and revoke
provider authorisations. Locally, `docker compose down` keeps volumes; only `down -v`
deletes local data.
