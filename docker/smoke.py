"""Isolated Docker acceptance: stdlib only, no cloud URLs or developer .env."""

import json
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = [
    "docker",
    "compose",
    "--env-file",
    "docker/compose-smoke.env",
    "-p",
    "gridcast-phase8",
    "--profile",
    "jobs",
]


def compose(*args: str) -> None:
    subprocess.run([*COMPOSE, *args], cwd=ROOT, check=True)


def get(path: str, expected: int = 200) -> bytes:
    url = f"http://127.0.0.1:18000{path}"
    for attempt in range(30):
        try:
            with urllib.request.urlopen(url, timeout=6) as response:
                assert response.status == expected
                return response.read()
        except urllib.error.HTTPError as exc:
            if exc.code == expected:
                return exc.read()
            if attempt == 29:
                raise
        except urllib.error.URLError:
            if attempt == 29:
                raise
        time.sleep(1)
    raise AssertionError("HTTP check exhausted")


def main() -> None:
    compose("config", "--quiet")
    compose("build")
    compose("up", "-d", "--wait", "db", "mlflow")
    compose("run", "--rm", "migrate")
    compose("run", "--rm", "--entrypoint", "sh", "jobs", "/app/docker/fixture-bootstrap.sh")
    compose("up", "-d", "--wait", "api", "dashboard")
    get("/health/live")
    get("/health/ready")
    before = json.loads(get("/v1/forecasts/latest?source=synthetic"))
    assert len(before["points"]) == 48
    with urllib.request.urlopen("http://127.0.0.1:18501/_stcore/health", timeout=6) as response:
        assert response.status == 200
    # Compare the actual artifact listing and metadata database across replacement.
    evidence = [
        "exec",
        "-T",
        "mlflow",
        "sh",
        "-c",
        "test -s /mlflow/tracking.db && find /mlflow/artifacts -type f | sort",
    ]
    artifacts = subprocess.check_output([*COMPOSE, *evidence], cwd=ROOT)
    assert artifacts.strip(), "training must have persisted artifacts"
    compose("up", "-d", "--force-recreate", "--wait", "api", "db", "mlflow")
    assert json.loads(get("/v1/forecasts/latest?source=synthetic")) == before
    assert subprocess.check_output([*COMPOSE, *evidence], cwd=ROOT) == artifacts
    compose("stop", "db")
    try:
        get("/health/live")
        get("/health/ready", 503)
        get("/v1/forecasts/latest?source=synthetic", 503)
    finally:
        compose("up", "-d", "--wait", "db")
    get("/health/ready")
    assert json.loads(get("/v1/forecasts/latest?source=synthetic")) == before
    print(  # noqa: T201 - acceptance result
        "PASS: 48 forecasts, repeat batch, dashboard, persistence, DB failure/recovery"
    )
    compose("down")  # Preserve named volumes for inspection; never deletes local data.


if __name__ == "__main__":
    main()
