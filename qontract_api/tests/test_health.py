"""Tests for health check endpoints."""

from __future__ import annotations

from http import HTTPStatus
from unittest.mock import Mock

import httpx2
import pytest
from fastapi.testclient import TestClient
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from qontract_api.cache.redis import RedisCacheBackend
from qontract_api.main import app
from qontract_api.opa import OPAClient


def test_root_endpoint(client: TestClient) -> None:
    """Test root endpoint returns basic info."""
    response = client.get("/", follow_redirects=False)
    assert response.status_code == HTTPStatus.TEMPORARY_REDIRECT


def test_liveness_probe(client: TestClient) -> None:
    """Test liveness probe endpoint."""
    response = client.get("/health/live")
    assert response.status_code == HTTPStatus.OK
    data = response.json()
    assert data["status"] == "healthy"


def test_readiness_probe_without_cache(client: TestClient) -> None:
    """Test readiness probe fails when cache is not initialized."""
    response = client.get("/health/ready")
    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    data = response.json()
    assert data["status"] == "unhealthy"
    assert data["components"]["cache"]["status"] == "unhealthy"


def test_readiness_probe_with_cache(client_with_cache: TestClient) -> None:
    """Test readiness probe succeeds when cache is healthy."""
    response = client_with_cache.get("/health/ready")
    assert response.status_code == HTTPStatus.OK
    data = response.json()
    assert data["status"] == "healthy"
    assert data["components"]["cache"]["status"] == "healthy"


def test_readiness_probe_with_unreachable_redis(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test readiness probe fails when Redis cannot be reached."""
    redis_client = Mock(spec=Redis)
    redis_client.ping.side_effect = RedisConnectionError("connection refused")
    monkeypatch.setattr(
        app.state, "cache", RedisCacheBackend(redis_client), raising=False
    )

    response = client.get("/health/ready")

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    data = response.json()
    assert data["status"] == "unhealthy"
    assert data["components"]["cache"]["status"] == "unhealthy"


def test_readiness_probe_with_unreachable_opa(
    client_with_cache: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test readiness probe fails when OPA refuses the connection."""

    def raise_connect_error(*args: object, **kwargs: object) -> None:
        raise httpx2.ConnectError("connection refused")

    monkeypatch.setattr(httpx2, "get", raise_connect_error)
    monkeypatch.setattr(
        app.state,
        "opa_client",
        Mock(spec=OPAClient, health_url="http://opa:8181/health"),
        raising=False,
    )

    response = client_with_cache.get("/health/ready")

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    data = response.json()
    assert data["status"] == "unhealthy"
    assert data["components"]["opa"]["status"] == "unhealthy"
    assert "connection refused" in data["components"]["opa"]["message"]
