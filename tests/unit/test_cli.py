import json
import logging
from collections.abc import Iterator

import pytest

from gridcast import __version__
from gridcast.cli import main

FAKE_PASSWORD = "s3cr3t-fake-pw"  # synthetic test value


@pytest.fixture(autouse=True)
def restore_root_logger() -> Iterator[None]:
    root = logging.getLogger()
    old_handlers, old_level = list(root.handlers), root.level
    yield
    root.handlers[:] = old_handlers
    root.setLevel(old_level)


def test_help_lists_smoke_command(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0
    assert "smoke" in capsys.readouterr().out


def test_missing_command_is_a_usage_error() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main([])
    assert excinfo.value.code == 2


def test_smoke_reports_ok_and_redacts_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(
        "DATABASE_URL", f"postgresql://writer:{FAKE_PASSWORD}@db.example.invalid/gridcast"
    )

    exit_code = main(["smoke"])

    captured = capsys.readouterr()
    assert exit_code == 0
    result = json.loads(captured.out)
    assert result["status"] == "ok"
    assert result["checks"]["package_version"] == __version__
    assert result["checks"]["europe_london_tz_ok"] is True
    assert result["settings"]["gridcast_env"] == "local"
    assert result["settings"]["database_url"].endswith(":***@db.example.invalid/gridcast")
    # stdout (result) and stderr (JSON logs) share the same run ID; neither leaks the secret
    log_lines = [json.loads(line) for line in captured.err.splitlines()]
    assert {line["run_id"] for line in log_lines} == {result["run_id"]}
    assert FAKE_PASSWORD not in captured.out + captured.err


def test_invalid_configuration_exits_2_without_leaking(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", f"mysql://writer:{FAKE_PASSWORD}@host/db")

    exit_code = main(["smoke"])

    captured = capsys.readouterr()
    assert exit_code == 2
    assert "DATABASE_URL" in captured.err
    assert FAKE_PASSWORD not in captured.out + captured.err


def test_db_query_list_needs_no_database(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["db", "query", "--list"]) == 0
    out = capsys.readouterr().out
    assert "demand_gaps" in out
    assert "forecast_vs_actual_by_lead" in out


def test_db_check_without_url_is_a_configuration_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["db", "check"]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err


def test_load_synthetic_refuses_remote_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_password = "remote-fake-pw"  # synthetic test value
    monkeypatch.setenv(
        "DATABASE_URL", f"postgresql://gridcast_writer:{fake_password}@db.example.invalid/gridcast"
    )
    assert main(["db", "load-synthetic"]) == 2
    captured = capsys.readouterr()
    assert "non-local" in captured.err
    assert fake_password not in captured.err + captured.out


def test_db_query_rejects_malformed_parameter(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["db", "query", "demand_gaps", "-p", "start"]) == 2
    assert "KEY=VALUE" in capsys.readouterr().err


def test_format_table_renders_nulls_decimals_and_utc() -> None:
    from datetime import UTC, datetime
    from decimal import Decimal

    from gridcast.db_commands import format_table

    table = format_table(
        ["t", "mw", "note"],
        [(datetime(2026, 4, 1, tzinfo=UTC), Decimal("30150.000"), None)],
    )
    assert table.splitlines() == [
        "t                    | mw    | note",
        "---------------------+-------+-----",
        "2026-04-01T00:00:00Z | 30150 | NULL",
    ]


def test_help_lists_ingestion_commands(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    for command in ("backfill", "ingest", "raw-cleanup"):
        assert command in out


def test_backfill_dry_run_needs_no_database_or_network(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main(["backfill", "--start", "2026-01-01", "--end", "2026-03-01", "--dry-run"])

    assert exit_code == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "dry_run"
    assert result["days"] == 59
    assert result["chunks"] == [
        "2026-01-01..2026-01-28",
        "2026-01-29..2026-02-25",
        "2026-02-26..2026-02-28",
    ]
    assert result["max_requests_with_retries"] == 12


@pytest.mark.parametrize(
    "argv",
    [
        ["backfill", "--start", "2026-03-01", "--end", "2026-01-01", "--dry-run"],
        ["backfill", "--start", "2024-01-01", "--end", "2026-01-01", "--dry-run"],
        ["backfill", "--start", "2026-01-01", "--end", "2026-01-10"],  # no DATABASE_URL
        ["ingest"],  # no DATABASE_URL
        ["raw-cleanup", "--older-than-days", "0"],
    ],
)
def test_ingestion_commands_reject_bad_input_with_exit_2(argv: list[str]) -> None:
    assert main(argv) == 2


def test_backfill_rejects_non_iso_date(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["backfill", "--start", "01/02/2026", "--end", "2026-03-01"])
    assert excinfo.value.code == 2
    assert "not an ISO date" in capsys.readouterr().err


def test_fixtures_are_refused_for_a_remote_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(
        "DATABASE_URL", f"postgresql://writer:{FAKE_PASSWORD}@db.example.invalid/gridcast"
    )
    assert main(["ingest", "--fixtures"]) == 2
    captured = capsys.readouterr()
    assert "only allowed against a local database" in captured.err
    assert FAKE_PASSWORD not in captured.out + captured.err
