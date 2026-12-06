-- Forecasts vs actuals for ONE lead-time bucket (monitoring; API metrics).
--
-- Overlapping runs (4 per day, 24 h horizon each) forecast every target several times at
-- different lead times. Averaging all of them would weight some targets more than others and
-- mix short- and long-range skill. So:
-- 1. keep forecasts whose lead time is in [:min_lead_minutes, :max_lead_minutes);
-- 2. DISTINCT ON (target_start) keeps exactly one per target: the most recent issuance in
--    the bucket (ties broken by run ID, so the choice is deterministic);
-- 3. LEFT JOIN actuals: a target with no observation yet has actual_mw NULL, never error 0.
WITH in_bucket AS (
    SELECT *
    FROM analytics.forecasts_published
    WHERE source = :source
      AND metric = :metric
      AND target_start >= CAST(:start AS timestamptz)
      AND target_start <  CAST(:end AS timestamptz)
      AND lead_minutes >= :min_lead_minutes
      AND lead_minutes <  :max_lead_minutes
),
one_per_target AS (
    SELECT DISTINCT ON (target_start) *
    FROM in_bucket
    ORDER BY target_start, issued_at DESC, forecast_run_id
)
SELECT
    o.target_start,
    o.issued_at,
    o.lead_minutes,
    o.forecast_run_id,
    o.model_type,
    o.prediction_mw,
    o.baseline_mw,
    a.demand_mw AS actual_mw,
    o.prediction_mw - a.demand_mw AS error_mw
FROM one_per_target AS o
LEFT JOIN analytics.demand_latest AS a
    ON a.source = o.source
   AND a.metric = o.metric
   AND a.interval_start = o.target_start
ORDER BY o.target_start
