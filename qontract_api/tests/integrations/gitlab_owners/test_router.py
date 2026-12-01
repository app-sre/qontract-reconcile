"""Unit tests for the gitlab-owners router endpoints."""

from http import HTTPStatus
from typing import TypedDict
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from qontract_api.auth import create_access_token
from qontract_api.constants import REQUEST_ID_HEADER
from qontract_api.integrations.gitlab_owners.schemas import (
    GitlabOwnersActionAddLabel,
    GitlabOwnersTaskResult,
)
from qontract_api.models import TaskStatus, TokenData
from qontract_api.tasks import QUEUE_MR_CHECK, QUEUE_PROD


class _SecretPayload(TypedDict):
    secret_manager_url: str
    path: str


class _RepoPayload(TypedDict):
    url: str
    persistent_lgtm: bool


class _InstancePayload(TypedDict):
    name: str
    url: str
    token: _SecretPayload
    repos: list[_RepoPayload]


class ReconcileRequestPayload(TypedDict):
    instances: list[_InstancePayload]
    dry_run: bool


@pytest.fixture
def auth_headers() -> dict[str, str]:
    token_data = TokenData(sub="testuser")
    test_token = create_access_token(data=token_data)
    return {"Authorization": f"Bearer {test_token}"}


@pytest.fixture
def sample_reconcile_request() -> ReconcileRequestPayload:
    return {
        "instances": [
            {
                "name": "gitlab-cee",
                "url": "https://gitlab.cee.redhat.com",
                "token": {
                    "secret_manager_url": "https://vault.example.com",
                    "path": "secret/gitlab/token",
                },
                "repos": [
                    {
                        "url": "https://gitlab.cee.redhat.com/group/project",
                        "persistent_lgtm": False,
                    }
                ],
            }
        ],
        "dry_run": True,
    }


@patch("qontract_api.integrations.gitlab_owners.router.reconcile_gitlab_owners_task")
def test_post_reconcile_queues_task(
    mock_task: MagicMock,
    client: TestClient,
    auth_headers: dict[str, str],
    sample_reconcile_request: ReconcileRequestPayload,
) -> None:
    response = client.post(
        "/api/v1/integrations/gitlab-owners/reconcile",
        json=sample_reconcile_request,
        headers=auth_headers,
    )

    assert response.status_code == HTTPStatus.ACCEPTED
    data = response.json()
    request_id = response.headers[REQUEST_ID_HEADER]
    assert data["id"] == request_id
    assert data["status"] == TaskStatus.PENDING.value
    assert f"/reconcile/{request_id}" in data["status_url"]
    mock_task.apply_async.assert_called_once()


@patch("qontract_api.integrations.gitlab_owners.router.reconcile_gitlab_owners_task")
def test_post_reconcile_dry_run_uses_mr_check_queue(
    mock_task: MagicMock,
    client: TestClient,
    auth_headers: dict[str, str],
    sample_reconcile_request: ReconcileRequestPayload,
) -> None:
    client.post(
        "/api/v1/integrations/gitlab-owners/reconcile",
        json=sample_reconcile_request,
        headers=auth_headers,
    )

    assert mock_task.apply_async.call_args.kwargs["queue"] == QUEUE_MR_CHECK


@patch("qontract_api.integrations.gitlab_owners.router.reconcile_gitlab_owners_task")
def test_post_reconcile_apply_uses_prod_queue(
    mock_task: MagicMock,
    client: TestClient,
    auth_headers: dict[str, str],
    sample_reconcile_request: ReconcileRequestPayload,
) -> None:
    sample_reconcile_request["dry_run"] = False

    client.post(
        "/api/v1/integrations/gitlab-owners/reconcile",
        json=sample_reconcile_request,
        headers=auth_headers,
    )

    assert mock_task.apply_async.call_args.kwargs["queue"] == QUEUE_PROD


def test_post_reconcile_requires_auth(
    client: TestClient,
    sample_reconcile_request: ReconcileRequestPayload,
) -> None:
    response = client.post(
        "/api/v1/integrations/gitlab-owners/reconcile",
        json=sample_reconcile_request,
    )
    assert response.status_code == HTTPStatus.UNAUTHORIZED


@patch("qontract_api.integrations.gitlab_owners.router.get_celery_task_result")
def test_get_task_status_success(
    mock_get_result: MagicMock,
    client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    mock_get_result.return_value = GitlabOwnersTaskResult(
        status=TaskStatus.SUCCESS,
        actions=[
            GitlabOwnersActionAddLabel(
                repo_url="https://gitlab.cee.redhat.com/group/project",
                merge_request_iid=7,
                label="bot/approved",
            )
        ],
    )

    response = client.get(
        "/api/v1/integrations/gitlab-owners/reconcile/task-123",
        headers=auth_headers,
    )

    assert response.status_code == HTTPStatus.OK
    data = response.json()
    assert data["status"] == TaskStatus.SUCCESS.value
    assert data["actions"][0]["action_type"] == "add_label"
