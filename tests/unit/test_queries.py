from importlib import resources

import pytest

from gridcast.queries import READ_QUERIES, load_sql, parse_params

SQL_FILES = sorted(
    entry.name.removesuffix(".sql")
    for entry in resources.files("gridcast").joinpath("sql").iterdir()
    if entry.name.endswith(".sql")
)


def test_every_sql_file_is_packaged_and_loadable() -> None:
    assert "upsert_demand_versions" in SQL_FILES
    assert set(READ_QUERIES) <= set(SQL_FILES)
    for name in SQL_FILES:
        assert load_sql(name).text.strip()


@pytest.mark.parametrize("name", sorted(READ_QUERIES))
def test_registry_parameters_match_the_sql_bind_parameters(name: str) -> None:
    # Catches typos and accidental binds such as ':30' inside a comment.
    bind_names = set(load_sql(name)._bindparams)
    assert bind_names == set(READ_QUERIES[name].params)


@pytest.mark.parametrize("name", ["upsert_demand_versions", "upsert_weather_forecasts"])
def test_upserts_bind_only_rows_and_run_id(name: str) -> None:
    assert set(load_sql(name)._bindparams) == {"rows", "run_id"}


def test_load_sql_rejects_path_tricks() -> None:
    with pytest.raises(ValueError):
        load_sql("../config")
    with pytest.raises(KeyError):
        load_sql("no_such_query")


def test_parse_params_applies_defaults_and_types() -> None:
    params = parse_params(
        READ_QUERIES["demand_latest_range"],
        {"start": "2026-04-01T01:00:00+01:00", "end": "2026-04-02T00:00:00Z"},
    )
    assert params["source"] == "synthetic"
    assert params["max_rows"] == 1000
    assert params["start"].isoformat() == "2026-04-01T00:00:00+00:00"  # converted to UTC


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"start": "2026-04-01T00:00:00Z"}, "missing parameter"),
        ({"start": "x", "end": "2026-04-02T00:00:00Z"}, "parameter start"),
        ({"start": "2026-04-01T00:00:00", "end": "2026-04-02T00:00:00Z"}, "naive"),
        ({"start": "2026-04-01T00:00Z", "end": "2026-04-02T00:00Z", "oops": "1"}, "unknown"),
        (
            {"start": "2026-04-01T00:00Z", "end": "2026-04-02T00:00Z", "max_rows": "-5"},
            "non-negative",
        ),
    ],
)
def test_parse_params_rejects_bad_input(raw: dict[str, str], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_params(READ_QUERIES["demand_latest_range"], raw)
