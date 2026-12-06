"""Cloud input boundary tests, with no credentials or network."""

import pytest
from scripts.cloud_job import command


def test_backfill_bounds_and_canonical_dates():
    assert (
        command(
            {"CLOUD_JOB": "backfill", "BACKFILL_START": "2026-01-01", "BACKFILL_END": "2026-01-29"}
        )[-1]
        == "28"
    )
    for end in ("2026-01-01", "2026-01-30", "$(echo injected)"):
        with pytest.raises(ValueError):
            command({"CLOUD_JOB": "backfill", "BACKFILL_START": "2026-01-01", "BACKFILL_END": end})


def test_retry_key_ignores_attempt_but_distinguishes_dispatch():
    env = {
        "CLOUD_JOB": "batch",
        "GITHUB_REPOSITORY": "example/gridcast",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "1",
    }
    first = command(env)
    env["GITHUB_RUN_ATTEMPT"] = "2"
    assert command(env) == first
    env["GITHUB_RUN_ID"] = "124"
    assert command(env) != first


def test_unknown_job_refused():
    with pytest.raises(ValueError):
        command({"CLOUD_JOB": "shell"})


def test_tracking_export_excludes_metadata_and_nonfinite_metrics():
    from scripts.export_tracking import numeric_metrics

    assert numeric_metrics(
        {
            "train_samples": 100,
            "runtime_seconds": float("inf"),
            "DATABASE_URL": "private",
            "overall_coverage": 0.9,
        }
    ) == {"train_samples": 100.0, "overall_coverage": 0.9}


def test_missing_psql_reports_actionable_error_without_starting_client(monkeypatch, capsys):
    import sys

    from scripts import cloud_admin

    from gridcast.config import Settings

    settings = Settings(
        _env_file=None,
        migration_database_url="postgresql://owner:fake-password@ep-example.eu-west-2.aws.neon.tech/neondb?sslmode=require",
    )
    monkeypatch.setattr(cloud_admin, "Settings", lambda **kwargs: settings)
    monkeypatch.setattr(cloud_admin.shutil, "which", lambda executable: None)
    monkeypatch.setattr(sys, "argv", ["cloud_admin.py", "psql"])
    with pytest.raises(SystemExit) as exc:
        cloud_admin.main()
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert "PostgreSQL client 'psql' is not installed" in output.err
    assert "fake-password" not in output.out + output.err


def test_neon_initial_password_uses_quoted_literal_and_restricts_roles(monkeypatch):
    from types import SimpleNamespace

    from scripts import cloud_admin

    statements = []
    cursor = SimpleNamespace(
        execute=lambda *args: statements.append(args),
        fetchone=lambda: (False, False, False, False, False),
    )
    monkeypatch.setattr(cloud_admin.secrets, "token_urlsafe", lambda size: "synthetic'quote")
    cloud_admin.initialize_temporary_password(cursor, "gridcast_writer")
    assert statements[0][1] == ("gridcast_writer",)
    assert statements[1][0].as_string() == (
        "ALTER ROLE \"gridcast_writer\" WITH PASSWORD 'synthetic''quote'"
    )
    with pytest.raises(ValueError):
        cloud_admin.initialize_temporary_password(cursor, "neondb_owner")
    assert len(statements) == 2


@pytest.mark.parametrize(
    "flags", [None, (False, True, False, False, False), (False, False, False, False, True)]
)
def test_neon_initial_password_refuses_elevated_or_missing_roles(flags):
    from types import SimpleNamespace

    from scripts import cloud_admin

    statements = []
    cursor = SimpleNamespace(execute=lambda *args: statements.append(args), fetchone=lambda: flags)
    with pytest.raises(RuntimeError):
        cloud_admin.initialize_temporary_password(cursor, "gridcast_reader")
    assert len(statements) == 1
