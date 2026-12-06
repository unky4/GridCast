"""End-to-end ETL against the real test database (writer role), with mock HTTP transports.

All demand/weather values are SYNTHETIC (``gridcast.ingestion.fixtures`` or ``tests.fakes``);
they are loaded under ``source='synthetic'`` exactly like ``--fixtures`` CLI runs.
"""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, text

from gridcast.config import DEFAULT_WEATHER_LOCATIONS
from gridcast.ingestion import pipeline
from gridcast.ingestion.fixtures import (
    MISSING_PERIOD,
    REVISION_DELTA_MW,
    elexon_handler,
    open_meteo_handler,
)
from gridcast.ingestion.http import JsonHttpClient, RequestBudget, RetryPolicy
from gridcast.ingestion.load import cleanup_raw_batches, finish_run, start_run
from gridcast.ingestion.pipeline import IngestionContext, plan_backfill, run_backfill, run_ingest
from gridcast.logging import new_run_id
from gridcast.settlement import settlement_period_start
from gridcast.timeutils import format_utc
from tests.fakes import FixedClock, ScriptedTransport, json_response

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 6, 9, 17, tzinfo=UTC)


class Harness:
    """Builds an IngestionContext whose HTTP clients use scripted fake transports."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.clock = FixedClock(NOW)
        self.variant = "initial"
        self.elexon_script: list[Any] | None = None  # None -> fixture API
        self.weather_overrides: dict[str, list[Any]] = {}
        self.elexon_transport: ScriptedTransport | None = None
        self.sleeps: list[float] = []

    def _elexon_default(self, request: httpx.Request) -> httpx.Response:
        return elexon_handler(self.clock, variant=self.variant)(request)

    def _weather(self, request: httpx.Request) -> httpx.Response:
        latitude = float(request.url.params["latitude"])
        for location in DEFAULT_WEATHER_LOCATIONS:
            if abs(location.latitude - latitude) < 1e-3 and location.code in self.weather_overrides:
                entries = self.weather_overrides[location.code]
                entry = entries.pop(0) if len(entries) > 1 else entries[0]
                if isinstance(entry, Exception):
                    raise entry
                return httpx.Response(entry) if isinstance(entry, int) else entry
        return open_meteo_handler(self.clock)(request)

    def context(self, run_id: str | None = None) -> IngestionContext:
        scripts = {} if self.elexon_script is None else {"/demand/outturn": self.elexon_script}
        self.elexon_transport = ScriptedTransport(scripts, default=self._elexon_default)
        budget = RequestBudget(200)
        retry = RetryPolicy(max_attempts=3)

        def client(base: str, transport: httpx.BaseTransport) -> JsonHttpClient:
            return JsonHttpClient(
                base,
                budget=budget,
                retry=retry,
                transport=transport,
                sleep=self.sleeps.append,
                clock=self.clock,
            )

        return IngestionContext(
            engine=self.engine,
            run_id=run_id or new_run_id(),
            clock=self.clock,
            elexon_client=client("https://elexon.test/bmrs/api/v1", self.elexon_transport),
            open_meteo_client=client(
                "https://open-meteo.test/v1", httpx.MockTransport(self._weather)
            ),
            locations=DEFAULT_WEATHER_LOCATIONS,
            demand_source="synthetic",
            weather_source="synthetic",
        )

    def backfill(self, start: date, end: date, *, refetch: bool = False) -> pipeline.RunSummary:
        plan = plan_backfill(start, end, today=date(2026, 12, 6), max_days=365, max_attempts=3)
        return run_backfill(self.context(), plan, refetch=refetch)

    def ingest(self, lookback_hours: int = 72) -> pipeline.RunSummary:
        return run_ingest(self.context(), lookback_hours=lookback_hours)


@pytest.fixture
def harness(writer_engine: Engine) -> Iterator[Harness]:
    yield Harness(writer_engine)


def scalar(engine: Engine, sql: str, **params: Any) -> Any:
    with engine.connect() as connection:
        return connection.execute(text(sql), params).scalar_one()


def rows(engine: Engine, sql: str, **params: Any) -> list[Any]:
    with engine.connect() as connection:
        return list(connection.execute(text(sql), params))


def run_row(engine: Engine, run_id: str) -> Any:
    return rows(
        engine, "SELECT * FROM ops.pipeline_runs WHERE run_id = CAST(:r AS uuid)", r=run_id
    )[0]


VERSIONS = "SELECT count(*) FROM core.demand_versions WHERE source = 'synthetic'"

# 2026-10-20..2026-10-27: includes the 50-period autumn DST day (2026-10-25); 2026-10-21 and
# 2026-10-26 have ordinals divisible by 5, so each misses settlement period 20.
OCT_START, OCT_END = date(2026, 10, 20), date(2026, 10, 28)
OCT_ROWS = 7 * 48 + 50 - 2


# --- backfill -----------------------------------------------------------------------------


def test_backfill_loads_records_batches_and_run_log(harness: Harness) -> None:
    summary = harness.backfill(OCT_START, OCT_END)

    assert summary.status == "succeeded"
    assert summary.exit_code == 0
    assert scalar(harness.engine, VERSIONS) == OCT_ROWS
    autumn = scalar(
        harness.engine,
        "SELECT count(*) FROM core.demand_versions WHERE settlement_date = '2026-10-25'",
    )
    assert autumn == 50
    run = run_row(harness.engine, summary.run_id)
    assert (run.kind, run.status, run.rows_read, run.rows_written, run.rows_rejected) == (
        "backfill",
        "succeeded",
        OCT_ROWS,
        OCT_ROWS,
        0,
    )
    assert run.finished_at >= run.started_at
    assert run.watermark == datetime(2026, 10, 27, 23, 30, tzinfo=UTC)
    assert run.details["missing_intervals"] == 2
    batch = rows(harness.engine, "SELECT * FROM raw.ingestion_batches")[0]
    assert batch.source == "synthetic"
    assert batch.endpoint == "demand/outturn"
    assert batch.load_status == "loaded"
    assert (batch.record_count, batch.rows_accepted, batch.rows_rejected) == (OCT_ROWS, OCT_ROWS, 0)
    assert batch.request_params["settlementDateFrom"] == "2026-10-20"
    assert batch.fetch_start == datetime(2026, 10, 19, 23, 0, tzinfo=UTC)  # local midnight (BST)
    assert batch.fetch_end == datetime(2026, 10, 28, 0, 0, tzinfo=UTC)  # local midnight (GMT)
    assert len(batch.checksum_sha256) == 64
    assert len(batch.payload_sample["data"]) == 48 and batch.sample_truncated


def test_rerun_with_same_data_creates_no_duplicates(harness: Harness) -> None:
    harness.backfill(OCT_START, OCT_END)
    first_seen = scalar(harness.engine, "SELECT max(last_seen_at) FROM core.demand_versions")
    harness.clock.now = NOW + timedelta(hours=1)

    again = harness.backfill(OCT_START, OCT_END, refetch=True)

    assert again.status == "succeeded"
    assert again.totals()["inserted"] == 0
    assert again.totals()["unchanged"] == OCT_ROWS
    assert scalar(harness.engine, VERSIONS) == OCT_ROWS
    duplicates = scalar(
        harness.engine,
        "SELECT count(*) FROM (SELECT interval_start FROM core.demand_versions "
        "GROUP BY interval_start HAVING count(*) > 1) d",
    )
    assert duplicates == 0
    assert scalar(harness.engine, "SELECT max(last_seen_at) FROM core.demand_versions") > first_seen
    assert scalar(harness.engine, "SELECT count(*) FROM raw.ingestion_batches") == 2


def test_complete_chunks_are_skipped_unless_refetch(harness: Harness) -> None:
    # 2026-11-02 and 2026-11-03 have no deliberately missing period.
    harness.backfill(date(2026, 11, 2), date(2026, 11, 4))
    requests_before = len(harness.elexon_transport.requests)

    resumed = harness.backfill(date(2026, 11, 2), date(2026, 11, 4))

    assert resumed.status == "succeeded"
    assert [o.reason for o in resumed.outcomes] == ["already_complete"]
    assert len(harness.elexon_transport.requests) == 0  # new context, no request sent
    assert requests_before == 1


def test_revision_creates_a_new_version_and_keeps_the_old(harness: Harness) -> None:
    harness.backfill(OCT_START, OCT_END)
    harness.variant = "revised"  # every interval of the FIRST requested date is revised

    summary = harness.backfill(OCT_START, OCT_END, refetch=True)

    assert summary.totals()["inserted"] == 48
    assert summary.totals()["revisions"] == 48
    assert scalar(harness.engine, VERSIONS) == OCT_ROWS + 48
    latest = rows(
        harness.engine,
        "SELECT demand_mw, version_count FROM analytics.demand_latest "
        "WHERE source = 'synthetic' AND interval_start = '2026-10-19T23:00:00Z'",
    )[0]
    original = scalar(
        harness.engine,
        "SELECT min(demand_mw) FROM core.demand_versions "
        "WHERE interval_start = '2026-10-19T23:00:00Z'",
    )
    assert latest.version_count == 2
    assert latest.demand_mw == original + REVISION_DELTA_MW


def test_missing_intervals_stay_visible(harness: Harness) -> None:
    harness.backfill(OCT_START, OCT_END)
    with harness.engine.connect() as connection:
        gaps = (
            connection.execute(
                text("SELECT gap_start FROM (" + _demand_gaps_sql() + ") g ORDER BY gap_start"),
                {
                    "source": "synthetic",
                    "metric": "indo",
                    "start": datetime(2026, 10, 19, 23, tzinfo=UTC),
                    "end": datetime(2026, 10, 28, tzinfo=UTC),
                },
            )
            .scalars()
            .all()
        )
    # Period 20 = 09:30 local: 08:30Z in BST (Oct 21), 09:30Z in GMT (Oct 26).
    assert gaps == [
        datetime(2026, 10, 21, 8, 30, tzinfo=UTC),
        datetime(2026, 10, 26, 9, 30, tzinfo=UTC),
    ]
    assert MISSING_PERIOD == 20


def _demand_gaps_sql() -> str:
    from gridcast.queries import load_sql

    return load_sql("demand_gaps").text


def test_spring_dst_day_has_46_periods(harness: Harness) -> None:
    harness.backfill(date(2026, 3, 29), date(2026, 3, 30))
    periods = rows(
        harness.engine,
        "SELECT settlement_period, interval_start FROM core.demand_versions ORDER BY 2",
    )
    assert len(periods) == 46
    assert periods[0].interval_start == datetime(2026, 3, 29, 0, 0, tzinfo=UTC)
    assert periods[-1].settlement_period == 46


def test_one_failing_chunk_gives_partial_and_others_load(harness: Harness) -> None:
    good = elexon_handler(harness.clock)
    harness.elexon_script = [400, good]  # first chunk: invalid request (not retried)

    summary = harness.backfill(date(2026, 9, 1), date(2026, 10, 27))  # 56 days = 2 chunks

    assert summary.status == "partial"
    assert summary.exit_code == 3
    assert [o.status for o in summary.outcomes] == ["failed", "succeeded"]
    assert summary.outcomes[0].reason == "http_400"
    run = run_row(harness.engine, summary.run_id)
    assert run.status == "partial"
    assert "http_400" in run.error_summary
    assert scalar(harness.engine, VERSIONS) > 0


def test_backfill_stops_after_consecutive_failures(harness: Harness) -> None:
    harness.elexon_script = [503]

    summary = harness.backfill(date(2026, 1, 1), date(2026, 5, 1))  # 120 days = 5 chunks

    assert summary.status == "failed"
    assert [o.status for o in summary.outcomes] == ["failed"] * 3 + ["skipped"] * 2
    assert len(harness.elexon_transport.requests) == 3 * 3  # 3 chunks x 3 attempts, bounded
    assert scalar(harness.engine, VERSIONS) == 0
    assert run_row(harness.engine, summary.run_id).status == "failed"


def test_schema_mismatch_records_rejected_batch_and_loads_nothing(harness: Harness) -> None:
    harness.elexon_script = [json_response({"data": [{"startTime": "2026-10-20T00:00:00Z"}]})]

    summary = harness.backfill(OCT_START, OCT_END)

    assert summary.status == "failed"
    assert summary.outcomes[0].reason == "schema_mismatch"
    assert scalar(harness.engine, VERSIONS) == 0
    batch = rows(harness.engine, "SELECT * FROM raw.ingestion_batches")[0]
    assert batch.load_status == "rejected"
    assert batch.response_metadata["error"]["reason"] == "schema_mismatch"


def test_empty_source_is_a_failure_not_a_success(harness: Harness) -> None:
    harness.elexon_script = [json_response({"metadata": {"datasets": ["INDO"]}, "data": []})]

    summary = harness.backfill(OCT_START, OCT_END)

    assert summary.status == "failed"
    assert summary.outcomes[0].reason == "empty_response"
    assert rows(harness.engine, "SELECT load_status FROM raw.ingestion_batches")[0][0] == "empty"


def test_rejected_rows_are_counted(harness: Harness) -> None:
    def with_bad_rows(request: httpx.Request) -> httpx.Response:
        response = elexon_handler(harness.clock)(request)
        payload = response.json()
        payload["data"][0]["initialDemandOutturn"] = None
        payload["data"][1]["initialDemandOutturn"] = -1
        return json_response(payload)

    harness.elexon_script = [with_bad_rows]
    summary = harness.backfill(OCT_START, OCT_END)

    assert summary.status == "succeeded"
    run = run_row(harness.engine, summary.run_id)
    assert run.rows_rejected == 2
    batch = rows(harness.engine, "SELECT * FROM raw.ingestion_batches")[0]
    assert (batch.rows_accepted, batch.rows_rejected) == (OCT_ROWS - 2, 2)
    assert batch.response_metadata["validation"]["rejected"] == {
        "missing_value": 1,
        "out_of_bounds": 1,
    }
    assert scalar(harness.engine, VERSIONS) == OCT_ROWS - 2


def test_load_failure_rolls_back_batch_and_rows(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("simulated failure after the batch row was inserted")

    monkeypatch.setattr(pipeline, "upsert_demand", explode)

    summary = harness.backfill(OCT_START, OCT_END)

    assert summary.status == "failed"
    assert summary.outcomes[0].reason == "RuntimeError"
    assert scalar(harness.engine, "SELECT count(*) FROM raw.ingestion_batches") == 0
    assert scalar(harness.engine, VERSIONS) == 0
    assert run_row(harness.engine, summary.run_id).status == "failed"


def test_unexpected_crash_marks_run_failed(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(pipeline, "demand_gaps", crash)
    ctx = harness.context()
    plan = plan_backfill(OCT_START, OCT_END, today=date(2026, 12, 6), max_days=365, max_attempts=3)

    with pytest.raises(RuntimeError):
        run_backfill(ctx, plan, refetch=False)

    run = run_row(harness.engine, ctx.run_id)
    assert run.status == "failed"
    assert "RuntimeError: bug" in run.error_summary


# --- incremental ingest -------------------------------------------------------------------


def test_ingest_loads_demand_and_weather_snapshots(harness: Harness) -> None:
    summary = harness.ingest()

    assert summary.status == "succeeded"
    assert summary.extra["forecast_publication_allowed"] is True
    assert summary.extra["window"] == ["2026-12-03T09:00:00Z", "2026-12-06T09:00:00Z"]
    assert summary.extra["latest_interval_start"] == "2026-12-06T08:30:00Z"
    weather = rows(
        harness.engine,
        "SELECT location_code, count(*) AS n, min(retrieved_at) AS r, "
        "count(ingestion_batch_id) AS linked FROM core.weather_forecasts GROUP BY 1 ORDER BY 1",
    )
    assert [(w.location_code, w.n, w.linked) for w in weather] == [
        ("glasgow", 48, 48),
        ("london", 48, 48),
        ("manchester", 48, 48),
    ]
    assert all(w.r == NOW for w in weather)  # retrieval time = availability time
    run = run_row(harness.engine, summary.run_id)
    assert (run.kind, run.status, run.issued_at) == ("ingest", "succeeded", NOW)
    assert run.details["weather_status"] == "succeeded"


def test_weather_snapshots_accumulate_and_never_overwrite(harness: Harness) -> None:
    harness.ingest()
    before = rows(
        harness.engine,
        "SELECT valid_at, temperature_c FROM core.weather_forecasts "
        "WHERE location_code = 'london' ORDER BY valid_at",
    )
    harness.clock.now = NOW + timedelta(hours=6)

    second = harness.ingest()

    assert second.status == "succeeded"
    snapshots = rows(
        harness.engine,
        "SELECT retrieved_at, count(*) FROM core.weather_forecasts "
        "WHERE location_code = 'london' GROUP BY 1 ORDER BY 1",
    )
    assert [(s[0], s[1]) for s in snapshots] == [(NOW, 48), (NOW + timedelta(hours=6), 48)]
    after = rows(
        harness.engine,
        "SELECT valid_at, temperature_c FROM core.weather_forecasts "
        "WHERE location_code = 'london' AND retrieved_at = :r ORDER BY valid_at",
        r=NOW,
    )
    assert after == before
    # Demand re-fetched in the overlapping window: nothing duplicated.
    assert second.outcomes[0].inserted == 12  # only the 6 new hours
    assert second.outcomes[0].unchanged > 0


def test_weather_failure_is_partial_and_does_not_block_demand(harness: Harness) -> None:
    harness.weather_overrides["manchester"] = [500]

    summary = harness.ingest()

    assert summary.status == "partial"
    assert summary.exit_code == 3
    assert summary.extra["demand_status"] == "succeeded"
    assert summary.extra["weather_status"] == "failed"
    assert summary.extra["forecast_publication_allowed"] is True
    failed = [o for o in summary.outcomes if o.status == "failed"]
    assert [(o.name, o.reason) for o in failed] == [("weather manchester", "http_500")]
    assert scalar(harness.engine, VERSIONS) > 0
    assert (
        scalar(harness.engine, "SELECT count(DISTINCT location_code) FROM core.weather_forecasts")
        == 2
    )
    run = run_row(harness.engine, summary.run_id)
    assert run.status == "partial"
    assert "weather manchester: http_500" in run.error_summary


def test_demand_failure_fails_the_run_and_blocks_publication(harness: Harness) -> None:
    harness.elexon_script = [httpx.ReadTimeout("slow")]

    summary = harness.ingest()

    assert summary.status == "failed"
    assert summary.exit_code == 1
    assert summary.outcomes[0].reason == "timeout"
    assert summary.extra["forecast_publication_allowed"] is False
    assert summary.extra["weather_status"] == "succeeded"  # weather still loaded
    assert scalar(harness.engine, "SELECT count(*) FROM core.weather_forecasts") == 144
    assert scalar(harness.engine, VERSIONS) == 0
    assert run_row(harness.engine, summary.run_id).status == "failed"


def test_429_is_retried_and_the_run_succeeds(harness: Harness) -> None:
    good = elexon_handler(harness.clock)
    harness.elexon_script = [json_response({}, 429, {"Retry-After": "2"}), good]

    summary = harness.ingest()

    assert summary.status == "succeeded"
    assert harness.sleeps == [2.0]
    attempts = rows(
        harness.engine,
        "SELECT response_metadata->>'attempts' FROM raw.ingestion_batches "
        "WHERE endpoint = 'demand/outturn'",
    )
    assert attempts[0][0] == "2"


def test_ingest_extends_window_to_watermark_after_short_outage(harness: Harness) -> None:
    harness.ingest()
    harness.clock.now = NOW + timedelta(hours=100)  # missed ~4 days of runs

    summary = harness.ingest(lookback_hours=24)

    start, end = (datetime.fromisoformat(t) for t in summary.extra["window"])
    assert summary.extra["window_extended_to_watermark"] is True
    assert summary.extra["uncovered_since_watermark"] is None
    assert start == datetime(2026, 12, 6, 9, 0, tzinfo=UTC)  # right after the old watermark
    # The only holes left are the fixture's deliberate ones (period 20 on some dates).
    expected_gaps = [
        settlement_period_start(day, MISSING_PERIOD)
        for day in (date(2026, 12, 6) + timedelta(n) for n in range(6))
        if day.toordinal() % 5 == 0 and start <= settlement_period_start(day, MISSING_PERIOD) < end
    ]
    assert [g["start"] for g in summary.extra["gaps"]] == [format_utc(g) for g in expected_gaps]
    assert summary.extra["missing_intervals"] == len(expected_gaps)


# --- run log and retention ----------------------------------------------------------------


def test_finish_run_only_once(writer_engine: Engine) -> None:
    run_id = new_run_id()
    start_run(writer_engine, run_id=run_id, kind="ingest", started_at=NOW)
    kwargs: dict[str, Any] = dict(
        rows_read=0,
        rows_written=0,
        rows_rejected=0,
        watermark=None,
        details={},
        error_summary=None,
    )
    finish_run(writer_engine, run_id=run_id, status="partial", **kwargs)
    with pytest.raises(RuntimeError, match="not in status 'running'"):
        finish_run(writer_engine, run_id=run_id, status="succeeded", **kwargs)
    assert run_row(writer_engine, run_id).status == "partial"


def test_raw_cleanup_is_dry_run_by_default_and_keeps_core_rows(harness: Harness) -> None:
    harness.ingest()
    cutoff_future = NOW + timedelta(days=1)

    preview = cleanup_raw_batches(harness.engine, cutoff_future, execute=False)
    assert sum(item["batches"] for item in preview.expired) == 4
    assert preview.deleted_batches == 0
    assert scalar(harness.engine, "SELECT count(*) FROM raw.ingestion_batches") == 4

    done = cleanup_raw_batches(harness.engine, cutoff_future, execute=True)
    assert done.deleted_batches == 4
    assert scalar(harness.engine, "SELECT count(*) FROM raw.ingestion_batches") == 0
    # Core rows survive retention; weather loses only its link to the deleted batch.
    assert scalar(harness.engine, "SELECT count(*) FROM core.weather_forecasts") == 144
    assert (
        scalar(harness.engine, "SELECT count(ingestion_batch_id) FROM core.weather_forecasts") == 0
    )
    assert scalar(harness.engine, VERSIONS) > 0
