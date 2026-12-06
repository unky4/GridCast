"""Trusted Actions entry point; validate dispatch inputs before touching the database."""

import os
from datetime import date

from gridcast.cli import main


def command(env: dict[str, str]) -> list[str]:
    kind = env["CLOUD_JOB"]
    if kind == "backfill":
        start = date.fromisoformat(env["BACKFILL_START"])
        end = date.fromisoformat(env["BACKFILL_END"])
        if not 1 <= (end - start).days <= 28:
            raise ValueError("backfill must cover 1..28 days, end exclusive")
        if end > date.today():
            raise ValueError("backfill end cannot be in the future")
        return [
            "backfill",
            "--start",
            start.isoformat(),
            "--end",
            end.isoformat(),
            "--max-days",
            "28",
        ]
    if kind == "train":
        return ["train"]
    if kind == "batch":
        # Re-run jobs retains run_id, whereas a new dispatch creates a new issuance.
        key = f"github:{env['GITHUB_REPOSITORY']}:{env['GITHUB_RUN_ID']}"
        return ["batch", "--invocation-key", key]
    raise ValueError("unknown cloud job")


if __name__ == "__main__":
    raise SystemExit(main(command(dict(os.environ))))
