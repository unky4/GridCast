"""SQL feature extraction shared by simulated evaluation and future inference."""

from datetime import datetime, timedelta

from sqlalchemy import Engine

from gridcast.db import transaction
from gridcast.queries import load_sql


def extract(
    engine: Engine,
    *,
    source: str,
    metric: str,
    start: datetime,
    end: datetime,
    cutoff: datetime,
    issued_at: datetime,
    retrospective: bool,
) -> list[dict]:
    for value in (start, end, cutoff, issued_at):
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise ValueError("timestamps must be aware UTC")
    if not start < end or end - start > timedelta(days=365):
        raise ValueError("feature scope must be positive and at most 365 days")
    if any(v.minute % 30 or v.second or v.microsecond for v in (start, end)):
        raise ValueError("target bounds must align to half hours")
    first_target = (
        issued_at.replace(second=0, microsecond=0)
        - timedelta(minutes=issued_at.minute % 30)
        + timedelta(minutes=30)
    )
    if not retrospective and not (
        start == first_target and end == first_target + timedelta(hours=24) and cutoff >= issued_at
    ):
        raise ValueError("live targets must follow issuance within the 48-step horizon")
    if retrospective and any(v.hour or v.minute for v in (start, end)):
        raise ValueError("retrospective bounds must be UTC midnight for full daily issuances")
    with transaction(engine, read_only=True, statement_timeout_ms=120000) as conn:
        return [
            dict(row)
            for row in conn.execute(
                load_sql("model_features"),
                {
                    "source": source,
                    "metric": metric,
                    "start": start,
                    "end": end,
                    "cutoff": cutoff,
                    "issued_at": issued_at,
                    "retrospective": retrospective,
                },
            ).mappings()
        ]
