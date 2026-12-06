"""Application settings loaded from environment variables (and an optional local ``.env``).

Precedence, highest first:
1. keyword arguments passed to ``Settings(...)`` (used in tests),
2. real environment variables (used in CI and cloud),
3. values in ``.env`` in the current working directory (local development only),
4. the defaults below, which are local-only and never point at cloud resources.

Connection strings are ``SecretStr`` so they are masked by ``repr()`` and must be
unwrapped deliberately with ``.get_secret_value()``.
"""

from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from gridcast.redaction import redact_url

Environment = Literal["local", "test", "cloud"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

_DATABASE_SCHEMES = ("postgresql", "postgresql+psycopg", "postgres")


class WeatherLocation(BaseModel):
    """A named point for weather forecasts (a representative city, not a national average)."""

    model_config = {"frozen": True, "extra": "forbid"}

    code: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
    latitude: Annotated[float, Field(ge=-90, le=90)]
    longitude: Annotated[float, Field(ge=-180, le=180)]


DEFAULT_WEATHER_LOCATIONS: tuple[WeatherLocation, ...] = (
    WeatherLocation(code="london", latitude=51.5072, longitude=-0.1276),
    WeatherLocation(code="manchester", latitude=53.4808, longitude=-2.2426),
    WeatherLocation(code="glasgow", latitude=55.8642, longitude=-4.2518),
)
MAX_WEATHER_LOCATIONS = 10


class Settings(BaseSettings):
    """Runtime configuration. Field names map case-insensitively to env vars."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",  # unrelated variables in the environment are not errors
        frozen=True,
    )

    gridcast_env: Environment = "local"
    log_level: LogLevel = "INFO"

    # Database URLs are optional until the database is introduced.
    database_url: SecretStr | None = None  # job writer role
    migration_database_url: SecretStr | None = None  # owner role, manual migrations only
    api_database_url: SecretStr | None = None  # read-only API role

    mlflow_tracking_uri: str | None = None
    api_base_url: str = "http://localhost:8000"
    port: int = 8000

    # Source APIs. Base URLs are configurable so tests and local fakes can replace
    # them; neither provider needs a key for this project's (non-commercial) use.
    elexon_base_url: str = "https://data.elexon.co.uk/bmrs/api/v1"
    open_meteo_base_url: str = "https://api.open-meteo.com/v1"
    http_timeout_s: Annotated[float, Field(gt=0, le=120)] = 30.0
    http_max_attempts: Annotated[int, Field(ge=1, le=6)] = 4
    # JSON list in the environment, e.g.
    # WEATHER_LOCATIONS='[{"code":"london","latitude":51.5072,"longitude":-0.1276}]'
    weather_locations: tuple[WeatherLocation, ...] = DEFAULT_WEATHER_LOCATIONS

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: Any) -> Any:
        return value.upper() if isinstance(value, str) else value

    @field_validator("mlflow_tracking_uri")
    @classmethod
    def _empty_as_none(cls, value: str | None) -> str | None:
        return value or None

    @field_validator("database_url", "migration_database_url", "api_database_url")
    @classmethod
    def _check_database_scheme(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        if not value.get_secret_value().strip():
            return None  # an empty variable means "not configured"
        scheme = urlsplit(value.get_secret_value()).scheme
        if scheme not in _DATABASE_SCHEMES:
            # Deliberately do not echo the value: it may contain a password.
            raise ValueError(f"unsupported database URL scheme {scheme!r}; expected PostgreSQL")
        return value

    @field_validator("weather_locations")
    @classmethod
    def _check_locations(cls, value: tuple[WeatherLocation, ...]) -> tuple[WeatherLocation, ...]:
        if not 1 <= len(value) <= MAX_WEATHER_LOCATIONS:
            raise ValueError(f"must list 1 to {MAX_WEATHER_LOCATIONS} locations")
        codes = [location.code for location in value]
        if len(set(codes)) != len(codes):
            raise ValueError("location codes must be unique")
        return value

    @field_validator("api_base_url", "elexon_base_url", "open_meteo_base_url")
    @classmethod
    def _check_http_url(cls, value: str) -> str:
        if urlsplit(value).scheme not in ("http", "https"):
            raise ValueError("must start with http:// or https://")
        return value.rstrip("/")

    @field_validator("port")
    @classmethod
    def _check_port(cls, value: int) -> int:
        if not 1 <= value <= 65535:
            raise ValueError("must be between 1 and 65535")
        return value

    def secret_values(self) -> list[str]:
        """Return configured secret strings, so the logger can mask them anywhere."""
        secrets: list[str] = []
        for secret in (self.database_url, self.migration_database_url, self.api_database_url):
            if secret is None:
                continue
            raw = secret.get_secret_value()
            secrets.append(raw)
            password = urlsplit(raw).password
            if password:
                secrets.append(password)
        return secrets

    def redacted_summary(self) -> dict[str, Any]:
        """Return a log-safe view of the settings: passwords removed, presence still visible."""

        def show(secret: SecretStr | None) -> str | None:
            return None if secret is None else redact_url(secret.get_secret_value())

        return {
            "gridcast_env": self.gridcast_env,
            "log_level": self.log_level,
            "database_url": show(self.database_url),
            "migration_database_url": show(self.migration_database_url),
            "api_database_url": show(self.api_database_url),
            "mlflow_tracking_uri": self.mlflow_tracking_uri,
            "api_base_url": self.api_base_url,
            "port": self.port,
            "elexon_base_url": self.elexon_base_url,
            "open_meteo_base_url": self.open_meteo_base_url,
            "http_timeout_s": self.http_timeout_s,
            "http_max_attempts": self.http_max_attempts,
            "weather_locations": [location.code for location in self.weather_locations],
        }


def describe_validation_error(error: ValidationError) -> list[str]:
    """Summarise a settings ValidationError without the offending input values.

    Pydantic's default message includes ``input_value=...``, which could leak a
    connection string, so only the field location and message are kept.
    """
    lines = []
    for item in error.errors(include_input=False, include_url=False):
        field = ".".join(str(part) for part in item["loc"]) or "<settings>"
        lines.append(f"{field.upper()}: {item['msg']}")
    return lines
