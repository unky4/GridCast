"""API process remains live when a reader URL is not configured."""

from fastapi.testclient import TestClient

from gridcast.api.main import create_app
from gridcast.config import Settings


def test_unconfigured_dependency():
    with TestClient(create_app(Settings(_env_file=None, api_database_url=None))) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/health/ready").status_code == 503
        response = client.get("/v1/status")
        assert response.json()["detail"]["code"] == "dependency_unavailable"
