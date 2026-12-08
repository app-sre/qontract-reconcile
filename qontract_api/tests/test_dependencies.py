"""Tests for request parameter extraction in OPA authorization."""

from typing import Annotated, Any
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import Depends, FastAPI, Query, Request
from fastapi.testclient import TestClient

from qontract_api.dependencies import _authorize
from qontract_api.models import User


@pytest.fixture
def opa() -> Mock:
    opa = Mock()
    opa.should_skip.return_value = False
    opa.authorize = AsyncMock()
    return opa


@pytest.fixture
def client(opa: Mock) -> TestClient:
    app = FastAPI()
    app.state.opa_client = opa

    async def authorize(request: Request) -> None:
        await _authorize(request, User(username="tester"))

    @app.get("/orgs/{org_id}", dependencies=[Depends(authorize)])
    def get_org(org_id: str) -> dict[str, str]:
        return {"org_id": org_id}

    @app.post("/orgs/{org_id}", dependencies=[Depends(authorize)])
    def post_org(org_id: str) -> dict[str, str]:
        return {"org_id": org_id}

    @app.get("/orgs", dependencies=[Depends(authorize)])
    def list_orgs(org_ids: Annotated[list[str], Query()]) -> dict[str, list[str]]:
        return {"org_ids": org_ids}

    return TestClient(app, raise_server_exceptions=False)


def _opa_params(opa: Mock) -> dict[str, Any]:
    return opa.authorize.await_args.kwargs["params"]


def test_query_param_cannot_shadow_path_param(client: TestClient, opa: Mock) -> None:
    response = client.get("/orgs/forbidden", params={"org_id": "allowed"})
    assert response.json() == {"org_id": "forbidden"}
    assert _opa_params(opa)["org_id"] == "forbidden"


def test_body_field_cannot_shadow_path_param(client: TestClient, opa: Mock) -> None:
    response = client.post("/orgs/forbidden", json={"org_id": "allowed"})
    assert response.json() == {"org_id": "forbidden"}
    assert _opa_params(opa)["org_id"] == "forbidden"


def test_repeated_query_param_sends_all_values(client: TestClient, opa: Mock) -> None:
    response = client.get(
        "/orgs", params=[("org_ids", "forbidden"), ("org_ids", "allowed")]
    )
    assert response.json() == {"org_ids": ["forbidden", "allowed"]}
    assert _opa_params(opa)["org_ids"] == ["forbidden", "allowed"]


def test_single_query_param_stays_string(client: TestClient, opa: Mock) -> None:
    client.get("/orgs", params={"org_ids": "allowed"})
    assert _opa_params(opa)["org_ids"] == "allowed"
