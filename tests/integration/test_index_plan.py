"""The planner uses an index for one-day reads on REPRESENTATIVE data volumes.

On the tiny fixture tables a sequential scan is cheaper and the planner rightly picks it, so
this test inserts ~3 years of half-hourly SYNTHETIC rows (about 52,600) inside a transaction,
runs ANALYZE, inspects the plan, and rolls everything back.
"""

import json
from typing import Any

import pytest
from sqlalchemy import Engine, text

pytestmark = pytest.mark.integration

GENERATE_ROWS = """
INSERT INTO core.demand_versions (source, metric, interval_start, demand_mw, published_at,
    first_seen_at, last_seen_at)
SELECT 'synthetic', 'plan_test', t, 30000 + (extract(epoch FROM t)::bigint % 5000),
       t + interval '45 minutes', t + interval '50 minutes', t + interval '50 minutes'
FROM generate_series(timestamptz '2023-01-01 00:00Z', timestamptz '2025-12-31 23:30Z',
                     interval '30 minutes') AS t
"""

INDEX_SCAN_TYPES = {"Index Scan", "Index Only Scan", "Bitmap Heap Scan"}
KNOWN_INDEXES = {"uq_demand_versions_identity", None}  # None: bitmap heap node has no name

ONE_DAY_FROM_VIEW = """
EXPLAIN (FORMAT JSON)
SELECT interval_start, demand_mw
FROM analytics.demand_latest
WHERE source = 'synthetic' AND metric = 'plan_test'
  AND interval_start >= timestamptz '2025-06-01 00:00Z'
  AND interval_start <  timestamptz '2025-06-02 00:00Z'
"""


def plan_nodes(node: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = [node]
    for child in node.get("Plans", []):
        nodes += plan_nodes(child)
    return nodes


def test_one_day_read_uses_index_on_representative_data(owner_engine: Engine) -> None:
    with owner_engine.connect() as connection:
        connection.begin()
        inserted = connection.execute(text(GENERATE_ROWS)).rowcount
        connection.execute(text("ANALYZE core.demand_versions"))
        raw_plan = connection.execute(text(ONE_DAY_FROM_VIEW)).scalar_one()
        connection.rollback()

    plan = raw_plan if isinstance(raw_plan, list) else json.loads(raw_plan)
    nodes = plan_nodes(plan[0]["Plan"])
    scans = [node for node in nodes if node.get("Relation Name") == "demand_versions"]
    assert inserted > 50_000
    assert scans, "plan does not read core.demand_versions"
    # Which index the planner prefers is its choice; a full sequential scan is not acceptable.
    assert all(node["Node Type"] in INDEX_SCAN_TYPES for node in scans), scans
    assert {node.get("Index Name") for node in scans} <= KNOWN_INDEXES
