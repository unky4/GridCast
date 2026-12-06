"""PostgreSQL is the durable registry; serialize promotion per series."""

import json
from datetime import datetime

from sqlalchemy import Engine, text

from gridcast.db import transaction
from gridcast.modeling.model import FEATURES, Artifact


def register(
    engine: Engine,
    *,
    source: str,
    metric: str,
    candidate: Artifact,
    metrics: dict,
    cutoff: datetime | None,
    run_id: str,
    code_sha: str | None,
    promote: bool,
) -> dict:
    with transaction(engine, statement_timeout_ms=30000) as conn:
        conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:series, 0))"),
            {"series": f"{source}/{metric}"},
        )
        previous = conn.execute(
            text(
                "SELECT model_version_id FROM ml.model_versions "
                "WHERE source=:s AND metric=:m AND status='champion'"
            ),
            {"s": source, "m": metric},
        ).scalar_one_or_none()
        if promote:
            conn.execute(
                text(
                    "UPDATE ml.model_versions SET status='retired' "
                    "WHERE source=:s AND metric=:m AND status='champion'"
                ),
                {"s": source, "m": metric},
            )
        ids = {}
        for kind, artifact, status in [
            (
                "baseline",
                Artifact(model_type="seasonal_naive"),
                "champion" if previous is None and not promote else "candidate",
            ),
            ("ridge", candidate, "champion" if promote else "rejected"),
        ]:
            ids[kind] = conn.execute(
                text("""INSERT INTO ml.model_versions
                (source, metric, model_type, model_schema_version, payload, feature_names,
                 metrics, training_cutoff, mlflow_run_id, code_sha, status)
                VALUES (:s,:m,:type,1,CAST(:payload AS jsonb),:features,CAST(:metrics AS jsonb),
                        :cutoff,:run,:sha,:status) RETURNING model_version_id"""),
                {
                    "s": source,
                    "m": metric,
                    "type": artifact.model_type,
                    "payload": artifact.model_dump_json(),
                    "features": list(FEATURES),
                    "metrics": json.dumps(metrics, allow_nan=False),
                    "cutoff": cutoff,
                    "run": run_id,
                    "sha": code_sha,
                    "status": status,
                },
            ).scalar_one()
        ids["active"] = ids["ridge"] if promote else previous or ids["baseline"]
        return ids


def active_model(engine: Engine, source: str, metric: str) -> tuple[int, Artifact]:
    with transaction(engine, read_only=True) as conn:
        row = conn.execute(
            text(
                "SELECT model_version_id, payload FROM ml.model_versions "
                "WHERE source=:s AND metric=:m AND status='champion'"
            ),
            {"s": source, "m": metric},
        ).one()
        return row[0], Artifact.model_validate(row[1])
