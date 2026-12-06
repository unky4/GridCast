"""Complete SYNTHETIC history for the Docker happy path, never real observations.

The default ingestion fixtures deliberately omit period 20 every fifth day. This
release fixture disables that gap only in this process to guarantee all weekly lags.
Gap/failure behaviour remains covered by the unchanged ingestion/model tests.
"""

from datetime import timedelta

from gridcast.cli import main
from gridcast.ingestion import fixtures
from gridcast.timeutils import utc_now

fixtures.MISSING_PERIOD = -1
end = utc_now().date()
raise SystemExit(
    main(
        [
            "backfill",
            "--fixtures",
            "--refetch",
            "--start",
            (end - timedelta(days=100)).isoformat(),
            "--end",
            end.isoformat(),
        ]
    )
)
