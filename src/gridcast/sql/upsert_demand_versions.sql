-- Load a batch of demand observations into core.demand_versions (used by ingestion).
--
-- Grain: one row per distinct version of (source, metric, interval_start).
-- Identity: (source, metric, interval_start, demand_mw, published_at) - constraint
--   uq_demand_versions_identity (NULLS NOT DISTINCT, so an unknown published_at matches).
-- Re-loading an identical version inserts nothing and only advances last_seen_at.
-- A changed value (a revision) does not conflict, so it is inserted as a NEW row and the
-- earlier version is retained.
--
-- Parameters
--   :rows    JSON array of objects: source, metric, interval_start, settlement_date,
--            settlement_period, demand_mw, published_at, seen_at (all timestamps ISO-8601 UTC)
--   :run_id  ops.pipeline_runs.run_id of the loading job
--
-- Set-based: the whole batch is one statement and one round trip. Rows that appear twice
-- in :rows are collapsed by DISTINCT (otherwise ON CONFLICT would raise "cannot affect row a
-- second time"). (xmax = 0) is a common PostgreSQL idiom meaning "this row was inserted,
-- not updated, by this statement".
WITH incoming AS (
    SELECT DISTINCT ON (r.source, r.metric, r.interval_start, r.demand_mw, r.published_at)
        r.source,
        r.metric,
        r.interval_start,
        r.settlement_date,
        r.settlement_period,
        r.demand_mw,
        r.published_at,
        r.seen_at
    FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r (
        source            text,
        metric            text,
        interval_start    timestamptz,
        settlement_date   date,
        settlement_period smallint,
        demand_mw         numeric(10,3),
        published_at      timestamptz,
        seen_at           timestamptz
    )
    ORDER BY r.source, r.metric, r.interval_start, r.demand_mw, r.published_at, r.seen_at
)
INSERT INTO core.demand_versions AS d (
    source, metric, interval_start, settlement_date, settlement_period, demand_mw,
    published_at, first_seen_at, last_seen_at, first_seen_run_id, last_seen_run_id
)
SELECT
    i.source, i.metric, i.interval_start, i.settlement_date, i.settlement_period, i.demand_mw,
    i.published_at, i.seen_at, i.seen_at, CAST(:run_id AS uuid), CAST(:run_id AS uuid)
FROM incoming AS i
ON CONFLICT ON CONSTRAINT uq_demand_versions_identity DO UPDATE
SET last_seen_at = GREATEST(d.last_seen_at, EXCLUDED.last_seen_at),
    last_seen_run_id = CASE
        WHEN EXCLUDED.last_seen_at >= d.last_seen_at THEN EXCLUDED.last_seen_run_id
        ELSE d.last_seen_run_id
    END
RETURNING d.demand_version_id, (d.xmax = 0) AS inserted
