from pathlib import Path
from urllib.parse import urlsplit

import pytest
from pydantic import ValidationError

from gridcast.config import Settings, describe_validation_error

FAKE_PASSWORD = "s3cr3t-fake-pw"  # synthetic test value, not a real credential
FAKE_URL = f"postgresql://gridcast_writer:{FAKE_PASSWORD}@db.example.invalid:5432/gridcast"


def test_defaults_are_local_and_have_no_database() -> None:
    settings = Settings(_env_file=None)
    assert settings.gridcast_env == "local"
    assert settings.log_level == "INFO"
    assert settings.database_url is None
    assert settings.api_base_url == "http://localhost:8000"
    assert settings.port == 8000


def test_environment_variables_override_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRIDCAST_ENV", "test")
    monkeypatch.setenv("LOG_LEVEL", "debug")
    monkeypatch.setenv("PORT", "9001")
    monkeypatch.setenv("API_BASE_URL", "https://api.example.invalid/")

    settings = Settings(_env_file=None)

    assert settings.gridcast_env == "test"
    assert settings.log_level == "DEBUG"  # normalised to upper case
    assert settings.port == 9001  # parsed from string to int
    assert settings.api_base_url == "https://api.example.invalid"  # trailing slash removed


def test_environment_variable_beats_dotenv_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("GRIDCAST_ENV=test\nLOG_LEVEL=WARNING\n", encoding="utf-8")
    monkeypatch.setenv("LOG_LEVEL", "ERROR")

    settings = Settings(_env_file=env_file)

    assert settings.gridcast_env == "test"  # from .env
    assert settings.log_level == "ERROR"  # real env var wins over .env


def test_invalid_environment_name_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRIDCAST_ENV", "production")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_database_url_is_secret_and_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", FAKE_URL)
    settings = Settings(_env_file=None)

    assert settings.database_url is not None
    assert settings.database_url.get_secret_value() == FAKE_URL
    assert FAKE_PASSWORD not in repr(settings)
    summary = settings.redacted_summary()
    assert summary["database_url"] == (
        "postgresql://gridcast_writer:***@db.example.invalid:5432/gridcast"
    )
    assert FAKE_PASSWORD not in str(summary)
    assert FAKE_URL in settings.secret_values()
    assert FAKE_PASSWORD in settings.secret_values()


def test_empty_database_url_means_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "")
    assert Settings(_env_file=None).database_url is None


def test_invalid_database_url_error_does_not_echo_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", f"mysql://user:{FAKE_PASSWORD}@host/db")
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)

    lines = describe_validation_error(excinfo.value)
    assert lines and lines[0].startswith("DATABASE_URL:")
    assert FAKE_PASSWORD not in "\n".join(lines)


def test_committed_env_example_is_valid_local_configuration() -> None:
    env_example = Path(__file__).resolve().parents[2] / ".env.example"
    settings = Settings(_env_file=env_example)
    assert settings.gridcast_env == "local"
    # Phase 2: the template holds LOCAL-ONLY example URLs for the Compose database, one per
    # role. They must never point anywhere but this machine.
    expected_users = {
        "database_url": "gridcast_writer",
        "migration_database_url": "gridcast_owner",
        "api_database_url": "gridcast_reader",
    }
    for field, user in expected_users.items():
        secret = getattr(settings, field)
        assert secret is not None
        url = urlsplit(secret.get_secret_value())
        assert (url.hostname, url.username, url.path) == ("localhost", user, "/gridcast")
        assert "local-only" in (url.password or "")
    assert settings.mlflow_tracking_uri == "http://127.0.0.1:5000"
    assert settings.api_base_url.startswith("http://localhost")


def test_weather_locations_default_to_three_cities() -> None:
    codes = [location.code for location in Settings(_env_file=None).weather_locations]
    assert codes == ["london", "manchester", "glasgow"]


def test_weather_locations_from_json_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "WEATHER_LOCATIONS", '[{"code": "leeds", "latitude": 53.8008, "longitude": -1.5491}]'
    )
    (leeds,) = Settings(_env_file=None).weather_locations
    assert (leeds.code, leeds.latitude, leeds.longitude) == ("leeds", 53.8008, -1.5491)


@pytest.mark.parametrize(
    "value",
    [
        "[]",
        '[{"code": "a", "latitude": 1, "longitude": 1},'
        ' {"code": "a", "latitude": 2, "longitude": 2}]',
        '[{"code": "London", "latitude": 51.5, "longitude": 0}]',
        '[{"code": "x", "latitude": 95, "longitude": 0}]',
    ],
)
def test_invalid_weather_locations_are_rejected(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("WEATHER_LOCATIONS", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_source_base_urls_must_be_http(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELEXON_BASE_URL", "ftp://example.invalid")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
