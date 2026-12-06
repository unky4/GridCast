# GridCast v1 demand model

Target: Elexon INDO national demand in MW, UTC half-hour interval starts. Synthetic runs
use `source=synthetic` throughout and demonstrate mechanics, not predictive performance.
Weather is excluded.

## Features and availability

`src/gridcast/sql/model_features.sql` generates targets and exact 168-hour lag joins.
Python assembly is shared by training and inference; order is weekly demand, local-hour
sine, local-hour cosine, ISO weekday (1–7), weekend flag. Calendar uses Europe/London;
weekly lag uses elapsed UTC hours, so local slot can differ across DST. No scaling, no
14-day feature, no parameter search. Ridge alpha is fixed at 1. Baseline copies weekly lag.
Missing weekly lag fails inference explicitly; incomplete target/lag pairs are excluded
from both models' evaluation on identical timestamps. Coverage includes those exclusions.

Live extraction requires ingestion AND source publication by issuance, and selects the
latest eligible version deterministically. Retrospective evaluation simulates one issuance
at midnight UTC minus one microsecond per day, followed by 48 half-hour targets. It ignores
historical ingestion times (backfilled records were not actually known then), while still
requiring publication by simulated issuance where supplied. Unknown publication is not
invented. This is retrospective evaluation with revision risk, not a point-in-time backtest.
Labels use versions known at extraction cutoff. Query, query hash, dataset hash including
version IDs, source, cutoffs, features and commit are tracked. File content hashes identify
code even when the repository has no commit; commit reviewed code for a recoverable revision.
No raw source records are uploaded to MLflow.

## Evaluation and promotion

Default extraction is 90 days ending at today's UTC midnight; `--days` bounds scope to
42–365 days. The last 14 days are held-out test, preceding 14 validation, earlier rows
training (at least 336 complete rows). No refit on holdouts. The stored training cutoff is
exclusive. MAE, RMSE and prediction-minus-actual bias are MW; sample counts and coverage
are logged for both models. Test is reporting only. Empty evaluation has null errors,
zero samples/coverage, and cannot pass promotion; it never reports zero error.

Promote Ridge if validation coverage >=90%, at least 336 samples, and validation MAE <=
baseline MAE. Otherwise retain existing champion, or initialize baseline. Both model
records and rejected candidate metrics are retained. PostgreSQL serializes promotions
with a per-series transaction advisory lock; the unique partial index enforces one champion.
The baseline cannot forecast when its exact lag is missing; it explicitly fails.

## Artifact, experiment and registry

Version-1 JSON validates model type, feature order, finite intercept/coefficients,
coefficient count, fixed lag and preprocessing policy. Inference evaluates numeric arrays;
no pickle is loaded. Numerical parity with sklearn is tested. PostgreSQL JSON survives
process restart and is the serving state. MLflow is experiment tracking (params, metrics,
JSON artifacts, SQL, summary), not the durable serving registry. The shared MLflow run ID
links both model records. DB promotion and MLflow are separate systems: a tracking failure
after DB commit can leave a failed tracking run with committed model records; inspect SQL
before retrying. No distributed transaction is claimed.

## Running and inspecting

After installing `requirements/dev.txt`, migrating and loading sufficient history:

```bash
docker compose up -d --build --wait mlflow
export MLFLOW_TRACKING_URI=http://127.0.0.1:5000
export MLFLOW_HTTP_REQUEST_MAX_RETRIES=2
export MLFLOW_HTTP_REQUEST_TIMEOUT=15
python -m gridcast train --source synthetic --end 2026-12-06T00:00:00Z --days 90
# For sufficient real history: python -m gridcast train
```

PowerShell replaces exports with `$env:MLFLOW_TRACKING_URI='http://127.0.0.1:5000'`,
`$env:MLFLOW_HTTP_REQUEST_MAX_RETRIES='2'`, and `$env:MLFLOW_HTTP_REQUEST_TIMEOUT='15'`;
other commands are identical with the project's activated Python 3.12 environment.
`DATABASE_URL` must already name the local writer connection; keep credentials
out of logs and version control. For the reproducible synthetic demonstration, first run:
`python -m gridcast backfill --start 2026-09-07 --end 2026-12-06 --fixtures`.

Open http://127.0.0.1:5000. Select **Experiments → gridcast-demand-v1**, then a run named
`synthetic-ridge` (or `elexon-ridge`). In the run details:

1. Under Metrics compare `validation_ridge_mae_mw` and `validation_baseline_mae_mw`;
   inspect coverage and test metrics separately. Select two runs and Compare to compare runs.
2. Under Parameters inspect alpha, feature order, training cutoff, test start and dataset hash.
3. Under Artifacts open `ridge.json`, `baseline.json`, `features.sql`, and `summary.json`.
4. Under Tags inspect `promoted`, `model_version_active` and `pipeline_run_id`. Copy run ID.

The Compose named volume `gridcast_mlflow` holds SQLite metadata and proxied artifacts;
`docker compose down` preserves it. Port is bound only to localhost. Backend/artifact
configuration follows https://mlflow.org/docs/latest/tracking/server/ . For ephemeral CI,
set an explicit `MLFLOW_TRACKING_URI=sqlite:////tmp/gridcast-mlflow.db` (PowerShell use an
absolute Windows SQLite URI) and retain only redacted JSON summaries if exporting evidence.
The integration test uses a temporary SQLite backend; it never contacts a public server.
The server uses one worker, a health check and a 1536 MB memory limit; four default workers
exceeded the original 1 GB quota on this machine. A disk-full build can cache truncated
executables: after freeing space, use `docker compose build --no-cache mlflow` and start
again with `--wait`. No project commands rely on files in Downloads.

As local owner in psql (or another trusted SQL client):

```sql
SELECT model_version_id, model_type, status, training_cutoff, mlflow_run_id,
       metrics->'validation'->'ridge'->>'mae_mw' AS validation_ridge_mae_mw
FROM ml.model_versions WHERE source='synthetic' ORDER BY model_version_id DESC;
SELECT payload FROM ml.model_versions
WHERE source='synthetic' AND metric='indo' AND status='champion';
```

Manual rollback: inspect and validate a previous artifact, then in ONE transaction acquire
`pg_advisory_xact_lock(hashtextextended('synthetic/indo',0))`, retire current champion,
and set the selected previous known-good row to champion. Match source/metric and inspect
exact row IDs before updating; rollback the transaction if validation fails. Never delete
model records. The Python `active_model` resolver validates persisted JSON on reload.

## Limitations and evidence

The local pipeline has been exercised with real Elexon demand and synthetic fixtures.
A real-demand historical replay is recorded in [real-demand-backtest.json](evidence/real-demand-backtest.json).
It evaluates a fixed serving model, with calibration before the held-out period; it does
not simulate historical refitting or prove live performance. Experimental intervals are
available through the separate backtest workflow. Weather is still excluded from the
model, and there is no hyperparameter search or availability guarantee.

Synthetic scores below verify the training and promotion mechanics. They should not be
compared with real-demand errors or used to estimate future performance.

Observed synthetic run `e08703f9c83a45fcb9b6d33b25c7f24c`: 2620 training rows,
667 common validation rows (99.26% coverage), 666 test rows (99.11%). Validation MAE:
baseline 0 MW, Ridge 0.0000007935 MW; test MAE: baseline 8.64865 MW, Ridge 8.64865 MW.
Strict validation comparison rejected Ridge, initializing baseline model version 2.
Measured training/tracking time with healthy MLflow: 0.83 seconds. Near-zero synthetic
validation error follows the repeating fixture formula; it is not evidence of live skill.
Existing synthetic revisions affect the held-out test. Evidence is in
[synthetic-training.json](evidence/synthetic-training.json), including query/data/code hashes and model/run IDs.

## First cloud training run

[Training run 47659657197](https://github.com/unky4/GridCast/actions/runs/47659657197)
succeeded on 2026-12-06 with real INDO history. On the 672 common validation intervals,
coverage was 100%; seasonal baseline MAE was 1693.68 MW, Ridge MAE 1974.34 MW.
The validation gate rejected Ridge and selected the baseline as champion (model 1).
Training cutoff was 2026-11-08T00:00Z. These are retrospective scores under the availability
assumptions above; they do not establish live forecast performance. The first cloud batch
persisted 48 predictions using the baseline; monitoring initially has insufficient outcomes.
