-- One daily simulated issuance: midnight UTC minus 1 microsecond, 48 targets.
-- retrospective=true explicitly ignores ingestion history, but never publication after issuance.
-- Live inference MUST set retrospective=false. Actual labels are selected as of extraction cutoff.
WITH targets AS (
 SELECT t AS target_start,
 CASE WHEN :retrospective THEN date_trunc('day', t) - interval '1 microsecond'
 ELSE CAST(:issued_at AS timestamptz) END AS issued_at
 FROM generate_series(CAST(:start AS timestamptz),
 CAST(:end AS timestamptz) - interval '30 minutes', interval '30 minutes') t
)
SELECT t.target_start, t.issued_at,
 EXTRACT(HOUR FROM t.target_start AT TIME ZONE 'Europe/London') * 2
 + EXTRACT(MINUTE FROM t.target_start AT TIME ZONE 'Europe/London') / 30 AS local_half_hour,
 EXTRACT(ISODOW FROM t.target_start AT TIME ZONE 'Europe/London') AS local_iso_dow,
 EXTRACT(ISODOW FROM t.target_start AT TIME ZONE 'Europe/London') IN (6,7) AS is_weekend,
 lag.demand_mw AS demand_lag_168h_mw, lag.demand_version_id AS lag_version_id,
 actual.demand_mw, actual.demand_version_id AS actual_version_id
FROM targets t
LEFT JOIN LATERAL (
 SELECT v.demand_mw, v.demand_version_id FROM core.demand_versions v
 WHERE v.source=:source AND v.metric=:metric
 AND v.interval_start=t.target_start - interval '168 hours'
 AND v.interval_start < t.issued_at
 AND v.first_seen_at <= CAST(:cutoff AS timestamptz)
 AND (:retrospective OR v.first_seen_at <= t.issued_at)
 AND (v.published_at IS NULL OR v.published_at <= t.issued_at)
 ORDER BY v.published_at DESC NULLS LAST, v.first_seen_at DESC, v.demand_version_id DESC
 LIMIT 1
) lag ON true
LEFT JOIN LATERAL (
 SELECT v.demand_mw, v.demand_version_id FROM core.demand_versions v
 WHERE v.source=:source AND v.metric=:metric AND v.interval_start=t.target_start
 AND v.first_seen_at <= CAST(:cutoff AS timestamptz)
 AND (v.published_at IS NULL OR v.published_at <= CAST(:cutoff AS timestamptz))
 ORDER BY v.published_at DESC NULLS LAST, v.first_seen_at DESC, v.demand_version_id DESC
 LIMIT 1
) actual ON true
ORDER BY t.target_start
