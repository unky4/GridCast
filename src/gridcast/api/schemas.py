"""Public response contracts; timestamps are always serialized in UTC."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field


def utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


Timestamp = Annotated[AwareDatetime, AfterValidator(utc)]
Source = Literal["elexon", "neso", "synthetic"]


class Schema(BaseModel):
    model_config = ConfigDict(extra="ignore")


class Health(Schema):
    status: Literal["ok", "ready"]


class ErrorDetail(Schema):
    code: str
    request_id: str


class Error(Schema):
    detail: ErrorDetail


class Freshness(Schema):
    latest_interval: Timestamp | None
    last_new_observation: Timestamp | None
    age_seconds: float | None
    status: Literal["fresh", "stale", "no_data"]


class Status(Freshness):
    source: Source
    metric: str
    last_successful_ingestion: Timestamp | None = Field(
        description="Last fully successful ingestion/backfill across all sources; "
        "this is not a series watermark."
    )


class DemandPoint(Schema):
    interval_start: Timestamp
    demand_mw: float
    published_at: Timestamp | None
    first_seen_at: Timestamp
    demand_version_id: int


class Demand(Schema):
    source: Source
    metric: str
    unit: Literal["MW"] = "MW"
    start: Timestamp
    end: Timestamp
    points: list[DemandPoint]


class ForecastPoint(Schema):
    target_start: Timestamp
    horizon_step: int
    prediction_mw: float
    baseline_mw: float | None
    lower_mw: float | None
    upper_mw: float | None


class Forecast(Schema):
    interval_calibration_run_id: UUID | None = None
    source: Source
    metric: str
    unit: Literal["MW"] = "MW"
    forecast_run_id: UUID
    model_version_id: int
    model_type: str
    issued_at: Timestamp
    status: Literal["fresh", "stale"]
    points: list[ForecastPoint]


class Monitoring(Schema):
    monitoring_id: int
    model_version_id: int
    pipeline_run_id: UUID | None
    cutoff: Timestamp
    window_start: Timestamp
    status: str
    results: dict
    thresholds: dict


class Metrics(Schema):
    unit: Literal["MW"] = "MW"
    days: int
    truncated: bool
    snapshots: list[Monitoring]


class WeatherPoint(Schema):
    source: str
    location_code: str
    valid_at: Timestamp
    retrieved_at: Timestamp
    temperature_c: float
    wind_speed_kmh: float
    relative_humidity_pct: float


class Weather(Schema):
    status: Literal["fresh", "stale", "no_data"]
    truncated: bool
    points: list[WeatherPoint]


class PipelineRun(Schema):
    run_id: UUID
    kind: str
    started_at: Timestamp
    finished_at: Timestamp | None
    status: str


class PipelineRuns(Schema):
    runs: list[PipelineRun]
