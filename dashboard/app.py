"""GridCast operations dashboard. Launch from the repository root."""

import os
import sys
from pathlib import Path

# Standalone Streamlit deployment needs only this folder and requirements.txt.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import client as api  # noqa: E402
import pandas as pd  # noqa: E402
import plotly.graph_objects as go  # noqa: E402
import streamlit as st  # noqa: E402

st.set_page_config(page_title="GridCast | Operations", page_icon="⚡", layout="wide")


@st.cache_data(ttl=300, max_entries=64, show_spinner=False)
def load(base: str, path: str, params: dict) -> dict:
    return api.fetch(base, path, params)


def get(path: str, params: dict | None = None) -> dict:
    try:
        return load(base, path, params or {})
    except api.ApiError as exc:
        st.warning(f"{path}: {exc}")
        return {}


base = os.environ.get("API_BASE_URL")
if not base:
    try:
        base = st.secrets.get("API_BASE_URL")
    except FileNotFoundError:
        base = None
base = base or "http://127.0.0.1:8000"
st.title("⚡ GridCast")
st.caption("Great Britain electricity demand · Operational forecast overview · All times UTC")
with st.sidebar:
    st.header("View controls")
    source = st.selectbox(
        "Demand source",
        ["elexon", "synthetic"],
        index=1 if st.query_params.get("source") == "synthetic" else 0,
    )
    days = st.slider("Demand lookback (days)", 1, 31, 7)
    monitoring_days = st.slider("Monitoring lookback (days)", 1, 90, 7)
    if st.button("Refresh", type="primary"):
        load.clear()
        st.session_state.pop("query_clock", None)
    st.caption("Responses cached for 5 minutes. Refresh fetches on demand; no background polling.")
if source == "synthetic":
    st.warning(
        "SYNTHETIC FIXTURE DATA — demand and forecasts are demonstrations, not real observations."
    )
# Stable query clock avoids cache misses on every widget rerun; roll forward after TTL.
now = api.now_utc()
if (
    "query_clock" not in st.session_state
    or (now - st.session_state.query_clock).total_seconds() >= 300
):
    st.session_state.query_clock = now
end = st.session_state.query_clock
params = {"source": source}
with st.spinner("Reading persisted API outputs…"):
    status = get("/v1/status", params)
    forecast = get("/v1/forecasts/latest", params)
    demand = get("/v1/demand", params | api.demand_range(end, days))
    metrics = get("/v1/metrics", params | {"days": monitoring_days})
    weather = get("/v1/weather/latest")
    runs = get("/v1/pipeline-runs")
    historical = get("/v1/backtest/latest", params)
st.caption(
    f"View requested at {end:%Y-%m-%d %H:%M UTC}. API availability is separate from source age."
)
cols = st.columns(4)
cols[0].metric("Source freshness", status.get("status", "unavailable"))
age = status.get("age_seconds")
cols[1].metric("Source age", f"{age / 3600:.1f} hours" if age is not None else "Unknown")
cols[2].metric("Forecast state", forecast.get("status", "unavailable"))
p = api.peak(forecast.get("points", []), now)
cols[3].metric("Next 24h peak (GW)", f"{p['prediction_mw'] / 1000:.2f}" if p else "Unavailable")
if p:
    cols[3].caption(p["target_start"] + " · peak within available horizon")
if status.get("status") in ("stale", "no_data"):
    st.warning("Demand is stale or absent. Check ingestion before relying on the forecast.")
if forecast.get("status") == "stale":
    st.warning("Forecast horizon has expired. A new successful batch is needed.")
st.caption(
    f"Source interval: {status.get('latest_interval') or 'Unknown'} · "
    f"New observation first seen: {status.get('last_new_observation') or 'Unknown'}"
)
st.caption(
    f"Last successful ingestion (all sources): {status.get('last_successful_ingestion') or 'None'}"
)
st.caption(
    f"Forecast issued: {forecast.get('issued_at') or 'None'} · "
    f"Serving model: {forecast.get('model_version_id', 'Unknown')} "
    f"({forecast.get('model_type', 'Unknown')}) · Run: {forecast.get('forecast_run_id', 'None')}"
)
st.header("Demand & forecast")
fig = go.Figure()
for label, points, time, value, color in [
    ("Actual", demand.get("points", []), "interval_start", "demand_mw", "#148b8b"),
    ("Forecast", forecast.get("points", []), "target_start", "prediction_mw", "#6366f1"),
    ("Seasonal baseline", forecast.get("points", []), "target_start", "baseline_mw", "#99a3b3"),
]:
    frame = api.series(points, time, value)
    fig.add_trace(
        go.Scatter(
            x=frame["UTC"], y=frame["GW"], name=label, line={"color": color}, connectgaps=False
        )
    )
bound_points = forecast.get("points", [])
if bound_points and all(
    p.get("lower_mw") is not None and p.get("upper_mw") is not None for p in bound_points
):
    lower = api.series(bound_points, "target_start", "lower_mw")
    upper = api.series(bound_points, "target_start", "upper_mw")
    fig.add_trace(
        go.Scatter(
            x=upper.UTC,
            y=upper.GW,
            line={"width": 0},
            name="Upper bound",
            showlegend=False,
            connectgaps=False,
        )
    )
    fig.add_trace(
        go.Scatter(
            x=lower.UTC,
            y=lower.GW,
            line={"width": 0},
            fill="tonexty",
            fillcolor="rgba(99,102,241,0.18)",
            name="Nominal 95% prediction interval",
            connectgaps=False,
        )
    )
    st.caption(
        "Shaded band: nominal 95% residual-calibrated prediction interval. "
        "Historical coverage is measured below; future coverage is not guaranteed."
    )
else:
    st.caption("Prediction intervals unavailable for this issuance: run backtest, then forecast.")
fig.update_layout(
    yaxis_title="Demand (GW)",
    xaxis_title="Interval start (UTC)",
    height=430,
    margin=dict(l=20, r=20, t=20, b=20),
    legend={"orientation": "h"},
    hovermode="x unified",
)
st.plotly_chart(fig, width="stretch")
st.caption(
    "1 GW = 1,000 MW. Gaps remain missing. Actuals are latest reconciled versions; "
    "latest-run overlaps are matched by exact UTC target, without interpolation."
)
a = api.series(demand.get("points", []), "interval_start", "demand_mw")
f = api.series(forecast.get("points", []), "target_start", "prediction_mw")
matched = a.merge(f, on="UTC", suffixes=("_actual", "_forecast")).dropna()
with st.expander(f"Latest forecast vs matched actuals · {len(matched)} intervals"):
    st.dataframe(matched, hide_index=True)
    if matched.empty:
        st.info("No matched outcomes yet. Forecast targets may not have matured.")
performance, context, pipeline = st.tabs(
    ["Model performance & quality", "Weather context", "Pipeline status"]
)
with performance:
    report = historical.get("report")
    with st.expander("Historical replay · separate from live monitoring", expanded=bool(report)):
        if report:
            st.write(
                f"Model {report['model_version_id']} · {report['model_type']} · "
                f"calibration {report['calibration_start']} → {report['test_start']} · "
                f"held-out test → {report['end']}"
            )
            st.dataframe(report["test"], hide_index=True)
            if any(r["coverage"] is not None and r["coverage"] < 0.95 for r in report["test"]):
                st.warning(
                    "Held-out coverage falls below nominal 95% in at least one lead bucket. "
                    "Treat these bands as experimental uncertainty estimates."
                )
            st.caption(
                "coverage is the fraction of held-out outcomes inside the band; "
                "width_mw is total interval width. Scores are in MW. " + report["caveat"]
            )
            st.caption(report["evaluation"])
        else:
            st.info("No historical replay yet. Run the backtest command after backfilling demand.")
    snapshots = metrics.get("snapshots", [])
    if not snapshots:
        st.info("Insufficient data: no monitoring snapshots in this window.")
    else:
        selected = st.selectbox(
            "Monitoring snapshot",
            range(len(snapshots)),
            format_func=lambda i: (
                f"{snapshots[i]['cutoff']} · model {snapshots[i]['model_version_id']}"
            ),
        )
        snap = snapshots[selected]
        result = snap["results"]
        st.write(f"Evaluation: {snap['status']} · window {snap['window_start']} → {snap['cutoff']}")
        c = st.columns(3)
        for col, key, label in zip(
            c, ["mae_mw", "rmse_mw", "bias_mw"], ["MAE", "RMSE", "Bias"], strict=True
        ):
            score = result.get(key)
            col.metric(
                label + " (MW)", f"{score:,.1f}" if score is not None else "Insufficient data"
            )
        st.write(
            {
                k: result.get(k)
                for k in [
                    "expected",
                    "observed",
                    "missing",
                    "drift",
                    "stale",
                    "standardized_shift",
                    "interval_observed",
                    "interval_coverage",
                    "interval_mean_width_mw",
                ]
            }
        )
        st.caption(
            "MAE: average absolute error; RMSE: emphasizes large errors; "
            "bias: prediction minus actual. "
            "Persisted monitoring selects latest issuance per target, so overlapping runs do not "
            "double-weight targets. This is not a fixed-lead comparison; do not compare to "
            "12–24h bucket scores. Missing outcomes are never zero error. Drift is advisory."
        )
        st.json(snap["thresholds"], expanded=False)
    if metrics.get("truncated"):
        st.warning("Monitoring history truncated by API; narrow the window.")
with context:
    st.caption(
        "Open-Meteo forecasts are contextual city feeds, not national weather or model inputs. "
        "Weather is independent of the selected demand source."
    )
    st.write("Weather freshness: " + weather.get("status", "unavailable"))
    wp = weather.get("points", [])
    if wp:
        frame = pd.DataFrame(wp)
        city = st.selectbox("City", sorted(frame.location_code.unique()))
        st.dataframe(frame[frame.location_code == city], hide_index=True)
        st.caption(
            "temperature_c: °C · wind_speed_kmh: km/h · relative_humidity_pct: %. "
            "valid_at is event time; retrieved_at is snapshot availability."
        )
    else:
        st.info("No weather available.")
    if weather.get("truncated"):
        st.warning("Weather response truncated.")
with pipeline:
    st.caption(
        "Global recent pipeline runs, across sources. Failed/running states are reported as stored."
    )
    if runs.get("runs"):
        st.dataframe(runs["runs"], hide_index=True)
    else:
        st.info("No recent pipeline runs available.")
st.divider()
st.markdown(
    "Sources: [Elexon INDO](https://bmrs.elexon.co.uk/) · "
    "[Open-Meteo](https://open-meteo.com/). Non-commercial personal project; "
    "batch data, no real-time SLA."
)
st.caption(
    "Storage and charts use UTC. Europe/London settlement dates have 46/48/50 half-hours "
    "across DST. Source publication, ingestion and forecast issuance are distinct clocks. "
    "Source revisions can change reconciled evaluation. Intervals require separate calibration."
)
