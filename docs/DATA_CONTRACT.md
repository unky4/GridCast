# GridCast data contract

Schema revision `0008`. The migrations in `migrations/versions/` are the authoritative definition. This document explains what each object *means*. When the schema changes, update both in the same commit.

## Conventions

- **Time.** Every timestamp is `timestamptz` and holds UTC. Interval timestamps are interval **starts**. Ranges are half-open: `[start, end)`. Sessions opened by `gridcast.db` run with `TimeZone = UTC`.
- **Lag arithmetic** uses elapsed time, for example `interval '168 hours'`. It never uses calendar units such as `'7 days'`: with a Europe/London session time zone those follow DST and give 167 or 169 hours. A weekly lag is therefore the same **UTC** half-hour one week earlier. Across a DST change that is a different *local* clock time.
- **Local calendar fields** use an explicit `AT TIME ZONE 'Europe/London'`. A local day runs from local midnight to the next local midnight, so it has 48 half-hours, 46 on the spring change (last Sunday of March) and 50 on the autumn change. GB settlement periods count half-hours from local midnight (1…46/48/50). `gridcast.synthetic.settlement_fields` shows the derivation and the unit tests check 46/48/50.
- **Units are in column names**: `_mw`, `_c`, `_kmh`, `_pct`. Values are validated against bounds by `CHECK` constraints.
- **Source labels.**
  - Allowed values are `elexon`, `neso` and `open_meteo`.
  - `synthetic` marks generated test and demo data (`gridcast.synthetic`). Every query filters by `source`, so synthetic rows can never mix with real data. To remove them locally, recreate the database (`docker compose down -v`).
- **Availability times.** Four kinds of time are kept separate:
  - *event*: `interval_start`, `valid_at`, `target_start`;
  - *publication*: `published_at`, set only when the source states it and never inferred;
  - *ingestion*: `first_seen_at`, `last_seen_at`, `retrieved_at`;
  - *issuance*: `issued_at`.

## Sources (verified 2026-12-06)

Verified against the providers' documentation and small real responses. Re-verify if a request starts failing validation (`schema_mismatch`, `unit_mismatch`).

### Elexon INDO demand (`source = 'elexon'`, `metric = 'indo'`)

- **Endpoint** (both backfill and incremental ingest): `GET https://data.elexon.co.uk/bmrs/api/v1/demand/outturn?settlementDateFrom=YYYY-MM-DD&settlementDateTo=YYYY-MM-DD&format=json`. Documented in the OpenAPI file `https://data.elexon.co.uk/swagger/v1/swagger.json`. No key.
- **Query semantics.** Both dates are *inclusive* GB settlement dates (Europe/London days). **At most 28 days per request**: a longer range returns HTTP 400 "The date range … inclusive must not exceed 28 days". This limit is enforced by the server but not stated in the OpenAPI text. Future dates return HTTP 200 with `data: []`. Invalid dates return HTTP 400 with an RFC 9110 problem object.
- **Response:** `{"metadata": {"datasets": ["INDO", "ITSDO"]}, "data": [row, …]}`, rows sorted by time. Row fields:

  | Field | Meaning | Stored as |
  |---|---|---|
  | `startTime` | UTC start of the half-hour | `interval_start` |
  | `settlementDate`, `settlementPeriod` | local day and period 1–46/48/50 | same names (checked against `startTime`) |
  | `initialDemandOutturn` | **INDO**, MW, integer | `demand_mw` |
  | `publishTime` | UTC publication time | `published_at` |
  | `initialTransmissionSystemDemandOutturn` | ITSDO: a *different* metric (adds station load, pumping, exports) | not stored |

- **Definition (Elexon):** half-hour average MW demand metered by the transmission company; includes transmission losses; excludes station transformer load, pumped-storage demand and interconnector exports. Updated every 30 minutes, within 15 minutes of the end of the settlement period.
- **Observed timing.** `publishTime` is normally exactly the *end* of the interval (`startTime + 30 min`); a few were 33–152 minutes after the start. The latest interval was about 11 minutes old at ingestion time.
- **Revisions.** Unlike daily NESO data, INDO is the *initial* outturn. In 97 rows (a 48-hour publish window of `/datasets/INDO`) every interval was published exactly once, and `/demand/outturn` returned the same value and `publishTime` for all 96 overlapping intervals. Revisions therefore appear to be rare. If one occurs (a new `publishTime` and/or value), it is stored as a new version and becomes "latest" through `published_at`. The A → B → A limitation of ADR-009 does not apply, because every INDO row carries a `publishTime`.
- **History.** Data exists back to at least 2020-06-01, so the 365-day target is available from the same endpoint and metric. DST days verified: 2026-03-29 has 46 periods starting 00:00Z; 2026-10-25 has 50 periods starting 2026-10-24T23:00Z.
- **Historical point-in-time caveat.** A backfill sees today's version of history. With a stored `publishTime` the as-of query can still exclude data published after an issuance, but a revision that happened *before* GridCast first saw the interval is invisible. Backfilled rows have `first_seen_at` = the backfill time, so live point-in-time reads correctly treat them as unknown before that.
- **Rate limits.** The OpenAPI file lists HTTP 429 for this endpoint but no number. GridCast sends requests sequentially and honours `Retry-After`.
- **Licence:** "Contains BMRS data © Elexon Limited copyright and database right [year]", with a link to the BMRS data licence.

### Open-Meteo weather (`source = 'open_meteo'`)

- **Endpoint:** `GET https://api.open-meteo.com/v1/forecast?latitude=…&longitude=…&hourly=temperature_2m,wind_speed_10m,relative_humidity_2m&timezone=GMT&forecast_days=2`. One request per configured location. No key.
- **Response:** `latitude`/`longitude` of the model grid cell (snapped, about 0.01° from the request), `utc_offset_seconds`, `timezone`, `elevation`, `hourly_units`, and `hourly` = parallel arrays (`time` plus one per variable). 48 hourly values from 00:00 UTC today.
- **Time:** `hourly.time` strings carry **no offset** (`2026-12-06T00:00`). They are UTC only because `utc_offset_seconds = 0`, so the parser checks it.
- **Units:** `°C`, `km/h`, `%`; each is checked against `hourly_units`.
- **Pitfall:** a misspelled variable is silently dropped with HTTP 200. The parser therefore requires every requested variable, with matching length and unit.
- **Model and issue time:** neither is in the response (the default model selection is `best_match`). `retrieved_at` (GridCast's receive time) is the availability time; `model` and `source_run_at` stay NULL.
- **Stored coordinates** are the *configured* ones (the location identity); the returned grid cell is kept in the raw batch's `response_metadata`.
- **Terms:** non-commercial use only; fewer than 10,000 calls/day, 5,000/hour, 600/minute (rate-limit headers confirm 600/min); data under CC BY 4.0, attribution required.

### Validation policy (both sources)

| Problem | Action | Recorded as |
|---|---|---|
| Not JSON, no `data`/`hourly`, required field missing, INDO not in `metadata.datasets`, wrong unit, non-UTC offset, array lengths differ, grid point > 0.5° away | **Whole response rejected**; nothing goes to `core` | `raw.ingestion_batches.load_status = 'rejected'`, run outcome reason (`schema_mismatch`, `unit_mismatch`, `location_mismatch`) |
| `data: []` / no hours | Unit of work **failed** (`empty_response`) | `load_status = 'empty'` |
| Row value missing, non-numeric, non-integer MW, outside hard bounds, `startTime` not on the half-hour or inconsistent with settlement date/period, interval not yet ended, published before the interval ended or in the future, naive timestamp | **Row rejected** and counted by reason; the interval stays missing (never filled) | `rows_rejected`, `response_metadata.validation.rejected`, up to 10 example keys |
| INDO outside 10–65 GW, extra unknown fields, unexpected hour count | **Kept and flagged** | `validation.flags`, `unexpected_fields` |
| The same row twice | Collapsed | `duplicates_dropped` |
| Same interval and `publishTime` with different values | Both rejected (`conflicting_duplicate`) | |

## Roles and access

| Role | Used by | Rights |
|---|---|---|
| `gridcast_owner` (local) / provider owner role (Neon) | `alembic upgrade` only, run manually | Owns every schema object. Never used by a running service. |
| `gridcast_writer` | batch jobs (`DATABASE_URL`) | `USAGE` on all GridCast schemas. `SELECT, INSERT, UPDATE` on tables in `raw, core, ml, ops`. `DELETE` in `raw` (retention) and on `ops.job_lock` (lease release). `SELECT` on `analytics` views. Sequence usage. **No** `CREATE` anywhere, no `TRUNCATE`, no temporary tables. Role defaults: `statement_timeout 5min`, `idle_in_transaction_session_timeout 60s`, `CONNECTION LIMIT 10`. |
| `gridcast_reader` | API (`API_DATABASE_URL`), optional BI | `USAGE` on `analytics`. `SELECT` on explicitly granted analytics reporting views, including demand, weather, forecasts, model/run health, monitoring and backtest summaries. `SELECT` on `public.alembic_version` (readiness check). Sessions are read-only by default. Role defaults: `statement_timeout 15s`, `CONNECTION LIMIT 10`. |

- **Who grants what.** The roles themselves come from `sql/roles/app_roles.sql`. Locally, `sql/roles/init_local.sh` runs it on the first container start. Object grants live in the migrations, next to the objects they refer to.
- **Default privileges.** These come from 0001: the writer automatically gets DML on tables that future migrations create in `raw/core/ml/ops`, and `SELECT` in `analytics`.
- **Reader grants** are always explicit, one view at a time.
- **Why the reader can query a view without table access.** Views execute with their owner's privileges, so the reader can query a granted view without any right on the `core` tables underneath.
- Integration tests check all of the above (`tests/integration/test_privileges.py`).

## Tables

### `ops.pipeline_runs`

- **Grain:** one row per job invocation (`run_id` uuid, primary key).
- **Columns:**
  - `kind`: backfill, ingest, train, forecast, monitor, batch or fixture_load;
  - `status`: running, succeeded, **partial** (0004: some chunks/sources failed, others loaded) or failed. `finished_at` is set exactly when `status` is not `running`;
  - `rows_read` (records received), `rows_written` (new versions/snapshot rows), `rows_rejected` (0004);
  - `details` (0004): a JSON object of at most 64 kB holding per-unit outcomes, rejection counts and coverage. It never holds raw data;
  - `scheduled_for`, `issued_at`, `started_at`, `finished_at`;
  - row counts;
  - `watermark`;
  - `code_sha` (hex);
  - `error_summary` (at most 2,000 characters, redacted by the caller).
- **Unique** `invocation_key`: a retried scheduled run reuses its key, so it cannot create a second run for the same slot. A manual run leaves it NULL.
- **Retention:** keep.

### `raw.ingestion_batches`

- **Grain:** one row per source HTTP response.
- **Columns:**
  - `run_id`, a foreign key to the run log;
  - `source`, `endpoint`, `request_params`;
  - the fetch window `[fetch_start, fetch_end)`;
  - `retrieved_at`, `http_status`, `record_count`;
  - `checksum_sha256` of the response body;
  - `response_metadata`;
  - an optional `payload_sample`, a bounded sample (≤ 256 kB as text; the loader keeps ≤ 64 kB, i.e. the first 48 rows, and sets `sample_truncated`);
  - `load_status` (0004): `loaded`, `empty` or `rejected`, plus `rows_accepted` and `rows_rejected`.
- **One row per received 2xx response**, including rejected ones (evidence). Requests that never got a usable response (timeouts, 4xx/5xx) appear only in the run's `details`.
- **Loaded atomically with its data:** the batch row and its `core` rows are written in one transaction.
- **Provenance:** the source response exactly as received. This table is for debugging and audit, not the system of record.
- **Retention:** 14 days, removed by `python -m gridcast raw-cleanup [--older-than-days 14] --execute` (a dry run without `--execute`). The writer may `DELETE` here, and only here.

### `core.demand_versions`

- **Grain:** one row per distinct reported *version* of half-hourly demand for `(source, metric, interval_start)`.
- **Provenance:** Elexon INDO (phase 3; metric code `indo`) or `synthetic`. One series never mixes metrics.
- **Columns:**
  - `demand_mw`: numeric(10,3), MW, 0–100,000;
  - `settlement_date`, `settlement_period` (1–50): both present or both NULL;
  - `published_at`: the source publication time, when supplied;
  - `first_seen_at`, `last_seen_at`: GridCast ingestion times, with `last_seen_at >= first_seen_at`;
  - `first_seen_run_id`, `last_seen_run_id`: foreign keys to `ops.pipeline_runs`.
- **Revision identity:** `UNIQUE NULLS NOT DISTINCT (source, metric, interval_start, demand_mw, published_at)`.
  - Re-loading an identical version inserts nothing. It only advances `last_seen_at`, and never backwards: `GREATEST`.
  - A changed value is a revision. It is inserted as a **new row** and earlier versions are **retained**.
  - `NULLS NOT DISTINCT` makes two unknown `published_at` values count as equal, so re-loading a source without publication times also cannot duplicate.
- **Revision order** ("latest"), the same in every query:
  1. `published_at DESC NULLS LAST`;
  2. then `first_seen_at DESC`;
  3. then `demand_version_id DESC` as the final deterministic tie-break.
- **Known limitation.** Suppose a source without publication times reports A, then B, then A again. The third report matches the first row, so ordering by `first_seen_at` keeps B as "latest". Elexon INDO supplies `publishTime` on every row (verified on 2026-12-06), so this does not affect it.
- **Point-in-time (live) reads** consider only versions with `first_seen_at <= as_of` AND (`published_at IS NULL` OR `published_at <= as_of`). Among those, the revision order above picks the latest. See `gridcast/sql/demand_lag_features_as_of.sql`.
- **Retention:** at least 90 days, preferably 365. No automatic purge.
- **Loader:** `gridcast/sql/upsert_demand_versions.sql`. It is set-based (`jsonb_to_recordset`), uses `INSERT … ON CONFLICT … DO UPDATE` and returns one `inserted` flag per row.

### `core.weather_forecasts`

- **Grain:** one row per `(source, location_code, valid_at, retrieved_at)`, i.e. one hourly value of one forecast *snapshot*. This identity is unique.
- **Provenance:** Open-Meteo `/v1/forecast` or `synthetic`. These are representative city point forecasts (London, Manchester, Glasgow), **not** a national average.
- **Columns and units:**
  - `valid_at`: on the hour (`CHECK`);
  - `temperature_c` (°C, −60…60), `wind_speed_kmh` (km/h, 0…500) and `relative_humidity_pct` (%, 0…100). Any of the three may be NULL, but not all three;
  - `retrieved_at`: the **availability time**;
  - `source_run_at`: set only if the provider states the model run time;
  - `model`: nullable.
- **Links:**
  - `ingestion_batch_id` is a foreign key with `ON DELETE SET NULL`. When the raw batch expires, the forecast row stays.
  - `run_id` is a foreign key to the run log.
- **Snapshots are immutable.** A later retrieval is a new snapshot. Loading uses `ON CONFLICT DO NOTHING`.
- **Historical rule:** for an issuance at time T, use only snapshots with `retrieved_at <= T`, the latest per `(location, valid_at)`. A later retrieval must never be used for a past issuance (`demand_with_weather_as_of.sql`).
- **Retention:** target a rolling 365 days in the cloud.

### `ml.model_versions`

- **Grain:** one row per fitted or configured model for a series `(source, metric)`.
- **Columns:**
  - `model_type`: `seasonal_naive` or `ridge`;
  - `model_schema_version`;
  - `payload`: a JSON object holding coefficients or baseline configuration. It is never code or pickle;
  - `feature_names`: an ordered array;
  - `metrics`: a JSON object;
  - `training_cutoff`, `mlflow_run_id`, `code_sha`;
  - `status`: candidate, champion, rejected or retired.
- A **partial unique index** allows at most one `champion` per series.
- Model payloads are validated by the versioned artifact schema.

### `ml.forecast_runs`

- **Grain:** one row per forecast issuance.
- **Columns:**
  - `forecast_run_id` uuid;
  - `model_version_id`, a foreign key;
  - `pipeline_run_id`, a foreign key;
  - the series `(source, metric)`;
  - `issued_at`, the frozen run clock;
  - `expected_horizon` (default 48);
  - `status`: running, completed or failed. `finished_at` is set exactly when the run is not running.
- **Publication:** the run's forecast rows and its `completed` status are written in **one transaction**. Views publish only completed runs, so a failed or partial run is never visible.

### `ml.forecasts`

- **Grain:** one row per `(forecast_run_id, target_start)`, the primary key. `(forecast_run_id, horizon_step)` is also unique.
- **`issued_at`** is copied from the run and enforced by a **composite foreign key** to `ml.forecast_runs (forecast_run_id, issued_at)`. That lets row-level `CHECK`s guarantee:
  - targets lie on the half-hour;
  - step *k* is the *k*-th half-hour start **strictly after** issuance: `(k−1)·30 min < target_start − issued_at ≤ k·30 min`.
- **Values** (MW): `prediction_mw`, `baseline_mw`, and the optional `lower_mw`/`upper_mw` bounds. The bounds must be both present or both absent and must bracket the prediction. Store them only if calibrated.

### `ml.monitoring_results`

Stores bounded evaluation snapshots per model: cutoff/window, status, observed and missing counts, errors, freshness, shift flags and the thresholds used. Migration `0005` defines the table; the API reads its reporting view.

## Views (`analytics`)

| View | Grain | Notes | Reader |
|---|---|---|---|
| `demand_latest` | `(source, metric, interval_start)` | Latest version by the revision order. Adds `version_count`. Current knowledge, **not** point-in-time. | yes |
| `demand_features` | `(source, metric, interval_start)` | Europe/London calendar fields. Exact `-168 h` and `-336 h` lags joined on timestamps, with `has_lag_*` flags. Retrospective (latest data); live features use the as-of query. No target leakage: lags only look backwards. | no (jobs only) |
| `weather_latest` | `(source, location_code, valid_at)` | Most recently retrieved forecast per valid hour | yes |
| `forecasts_published` | `(forecast_run_id, target_start)` | Completed runs only. Adds `lead_minutes` and `model_type`. | yes |
| `forecast_vs_actual` | `(forecast_run_id, target_start)` | Published forecasts left-joined to the latest actual. A missing actual stays NULL, never an error of 0. One target appears once per overlapping run, so **filter one lead bucket** (`forecast_vs_actual_by_lead.sql`) before averaging. | yes |

## Indexes and trade-offs

- **Every unique constraint is an index.** `uq_demand_versions_identity` leads with `(source, metric, interval_start)`. It therefore also serves range reads and the latest-version `DISTINCT ON` / `ROW_NUMBER` (the plan uses an *incremental sort* over the one or two versions per interval).
- **A second "revision order" index was tried and removed.** `EXPLAIN` on about 53k rows showed the planner preferred the unique index. An extra index costs write time and disk for no read benefit. Measure before adding indexes (`sql/demo/explain_demand_latest.sql`).
- **The remaining secondary indexes:**
  - `ops.pipeline_runs (kind, started_at DESC)`: most recent run of a kind;
  - `raw.ingestion_batches (retrieved_at)`: retention cleanup;
  - `raw.ingestion_batches (run_id)`: run drill-down;
  - `core.weather_forecasts (retrieved_at)`: retention and latest snapshot;
  - `ml.forecast_runs (source, metric, issued_at DESC)`: latest run;
  - `ml.forecasts (target_start)`: joining forecasts to actuals.
- **Not indexed:**
  - `core.demand_versions.first_seen_at`: point-in-time reads always also bound `interval_start`, which the unique index covers.
  - Low-cardinality `status` columns.

## Packaged SQL queries (`src/gridcast/sql/`)

| File | Used by | Technique |
|---|---|---|
| `upsert_demand_versions.sql` | ingestion | `jsonb_to_recordset`, `INSERT … ON CONFLICT DO UPDATE`, `RETURNING (xmax = 0)` |
| `upsert_weather_forecasts.sql` | ingestion | `ON CONFLICT DO NOTHING` |
| `demand_gaps.sql` | ingestion coverage, backfill planning | `generate_series`, `NOT EXISTS`, gaps-and-islands with `ROW_NUMBER` |
| `demand_lag_features_as_of.sql` | forecasting/training | availability filter, `ROW_NUMBER` latest revision, CTEs, timestamp-aligned lag joins |
| `demand_lag_pitfall.sql` | feature data-quality diagnostic | `LAG(…, 336)` vs aligned join |
| `demand_latest_range.sql` | API `/v1/demand` | bounded range read from a view |
| `demand_rolling_24h.sql` | dashboard | `ROWS` vs `RANGE` window frames |
| `demand_daily_summary.sql` | dashboard, quality report | local-day `GROUP BY`, `LEFT JOIN` keeps empty days |
| `demand_with_weather_as_of.sql` | dashboard weather panel | `DISTINCT ON` snapshot selection by `retrieved_at <= as_of` |
| `forecast_vs_actual_by_lead.sql` | monitoring, API metrics | lead-time bucket, one forecast per target, `LEFT JOIN` actuals |

Loader statements: `pipeline_run_start.sql` / `pipeline_run_finish.sql` (the latter updates only a `running` row, so a run is closed exactly once), `insert_ingestion_batch.sql`, `count_revised_intervals.sql` (`EXISTS` on another version of the same interval), `demand_interval_count.sql` (backfill resume), `demand_watermark.sql` (incremental window), `raw_batches_expired.sql` / `delete_expired_raw_batches.sql` (retention).

All of these use bound parameters (`:name`). Values never become part of the SQL text.
