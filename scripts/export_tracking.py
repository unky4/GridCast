"""Export numeric tracking metrics only; never upload MLflow databases or directories."""

import json
import math
from pathlib import Path

from mlflow import MlflowClient


def numeric_metrics(metrics: dict) -> dict[str, float]:
    return {
        key: float(value)
        for key, value in metrics.items()
        if key in {"train_samples", "overall_coverage", "runtime_seconds"}
        and isinstance(value, (int, float))
        and math.isfinite(value)
    }


def main() -> None:
    client = MlflowClient(tracking_uri="sqlite:////tmp/gridcast-mlflow.db")
    experiment = client.get_experiment_by_name("gridcast-demand-v1")
    if experiment is None:
        raise RuntimeError("training experiment missing")
    runs = client.search_runs(
        [experiment.experiment_id], max_results=1, order_by=["attributes.start_time DESC"]
    )
    if len(runs) != 1 or runs[0].info.status != "FINISHED":
        raise RuntimeError("successful training run missing")
    payload = {
        "mlflow_run_id": runs[0].info.run_id,
        "metrics": numeric_metrics(runs[0].data.metrics),
    }
    Path("tracking-summary.json").write_text(json.dumps(payload), encoding="utf-8")


if __name__ == "__main__":
    main()
