"""Tests for the gitlab-owners Celery task."""

import inspect
from collections.abc import Callable
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from qontract_api.integrations.gitlab_owners.domain import (
    GitlabOwnersInstanceConfig,
    GitlabOwnersRepoConfig,
)
from qontract_api.integrations.gitlab_owners.schemas import (
    GitlabOwnersActionAddLabel,
    GitlabOwnersReconcileRequest,
    GitlabOwnersTaskResult,
)
from qontract_api.integrations.gitlab_owners.tasks import (
    generate_lock_key,
    reconcile_gitlab_owners_task,
)
from qontract_api.models import Secret, TaskStatus


@pytest.fixture
def mock_self() -> MagicMock:
    mock = MagicMock()
    mock.request.id = "test-task-id"
    return mock


def _instance(name: str = "gitlab-cee") -> GitlabOwnersInstanceConfig:
    return GitlabOwnersInstanceConfig(
        name=name,
        url=f"https://{name}.example.com",
        token=Secret(
            secret_manager_url="https://vault.example.com",
            path=f"secret/gitlab/{name}/token",
        ),
        repos=[GitlabOwnersRepoConfig(url=f"https://{name}.example.com/g/p")],
    )


def _action() -> GitlabOwnersActionAddLabel:
    return GitlabOwnersActionAddLabel(
        repo_url="https://gitlab.example.com/group/project",
        merge_request_iid=7,
        label="bot/approved",
    )


def _result(
    applied: list[GitlabOwnersActionAddLabel] | None = None,
    errors: list[str] | None = None,
) -> GitlabOwnersTaskResult:
    applied_actions = applied or []
    return GitlabOwnersTaskResult(
        status=TaskStatus.FAILED if errors else TaskStatus.SUCCESS,
        actions=applied_actions,
        applied_actions=applied_actions,
        applied_count=len(applied_actions),
        errors=errors or [],
    )


def _task_func() -> Callable:
    return inspect.unwrap(reconcile_gitlab_owners_task)


def test_generate_lock_key_uses_instance_name() -> None:
    key = generate_lock_key(
        MagicMock(), [_instance("z-instance"), _instance("a-instance")]
    )

    assert key == "a-instance,z-instance"


def test_overlapping_repo_sets_share_a_lock_key() -> None:
    """Overlapping repository sets are serialized by instance."""
    instance = _instance()
    extra_repo = GitlabOwnersRepoConfig(
        url="https://gitlab-cee.example.com/group/extra"
    )
    expanded = instance.model_copy(update={"repos": [*instance.repos, extra_repo]})

    assert generate_lock_key(MagicMock(), [instance]) == generate_lock_key(
        MagicMock(), [expanded]
    )


def test_reconcile_request_rejects_multiple_instances() -> None:
    """The request schema enforces the single-instance execution model."""
    with pytest.raises(ValidationError, match="exactly one instance"):
        GitlabOwnersReconcileRequest(
            instances=[_instance("a-instance"), _instance("b-instance")]
        )


def test_reconcile_request_accepts_one_instance() -> None:
    """A single-instance request remains valid."""
    request = GitlabOwnersReconcileRequest(instances=[_instance()])

    assert len(request.instances) == 1


@patch("qontract_api.integrations.gitlab_owners.tasks.get_event_manager")
@patch("qontract_api.integrations.gitlab_owners.tasks.get_secret_manager")
@patch("qontract_api.integrations.gitlab_owners.tasks.get_cache")
@patch("qontract_api.integrations.gitlab_owners.tasks.GitlabOwnersService")
def test_task_rejects_multiple_instances(
    mock_service_cls: MagicMock,
    mock_get_cache: MagicMock,
    mock_get_secret_manager: MagicMock,
    mock_get_event_manager: MagicMock,
    mock_self: MagicMock,
) -> None:
    """A direct multi-instance task call fails before reconciliation."""
    result = _task_func()(
        mock_self,
        instances=[_instance("a-instance"), _instance("b-instance")],
        dry_run=False,
    )

    assert result.status == TaskStatus.FAILED
    assert "exactly one instance" in result.errors[0]
    mock_service_cls.assert_not_called()


@patch("qontract_api.integrations.gitlab_owners.tasks.get_event_manager")
@patch("qontract_api.integrations.gitlab_owners.tasks.get_secret_manager")
@patch("qontract_api.integrations.gitlab_owners.tasks.get_cache")
@patch("qontract_api.integrations.gitlab_owners.tasks.GitlabOwnersService")
def test_publishes_success_event_for_applied_action(
    mock_service_cls: MagicMock,
    mock_get_cache: MagicMock,
    mock_get_secret_manager: MagicMock,
    mock_get_event_manager: MagicMock,
    mock_self: MagicMock,
) -> None:
    mock_service_cls.return_value.reconcile.return_value = _result(applied=[_action()])
    event_manager = MagicMock()
    mock_get_event_manager.return_value = event_manager

    _task_func()(mock_self, instances=[_instance()], dry_run=False)

    event_manager.publish_event.assert_called_once()
    published = event_manager.publish_event.call_args[0][0]
    assert published.type == "qontract-api.gitlab-owners.add_label"
    assert published.data["merge_request_iid"] == 7


@patch("qontract_api.integrations.gitlab_owners.tasks.get_event_manager")
@patch("qontract_api.integrations.gitlab_owners.tasks.get_secret_manager")
@patch("qontract_api.integrations.gitlab_owners.tasks.get_cache")
@patch("qontract_api.integrations.gitlab_owners.tasks.GitlabOwnersService")
def test_publishes_error_event(
    mock_service_cls: MagicMock,
    mock_get_cache: MagicMock,
    mock_get_secret_manager: MagicMock,
    mock_get_event_manager: MagicMock,
    mock_self: MagicMock,
) -> None:
    mock_service_cls.return_value.reconcile.return_value = _result(
        errors=["gitlab/group/project/!7: boom"]
    )
    event_manager = MagicMock()
    mock_get_event_manager.return_value = event_manager

    _task_func()(mock_self, instances=[_instance()], dry_run=False)

    published = event_manager.publish_event.call_args[0][0]
    assert published.type == "qontract-api.gitlab-owners.error"


@patch("qontract_api.integrations.gitlab_owners.tasks.get_event_manager")
@patch("qontract_api.integrations.gitlab_owners.tasks.get_secret_manager")
@patch("qontract_api.integrations.gitlab_owners.tasks.get_cache")
@patch("qontract_api.integrations.gitlab_owners.tasks.GitlabOwnersService")
def test_setup_failure_publishes_error_event(
    mock_service_cls: MagicMock,
    mock_get_cache: MagicMock,
    mock_get_secret_manager: MagicMock,
    mock_get_event_manager: MagicMock,
    mock_self: MagicMock,
) -> None:
    """Apply-mode setup failures reach the event stream."""
    mock_get_secret_manager.side_effect = RuntimeError("vault unavailable")
    event_manager = MagicMock()
    mock_get_event_manager.return_value = event_manager

    result = _task_func()(mock_self, instances=[_instance()], dry_run=False)

    assert result.status == TaskStatus.FAILED
    event_manager.publish_event.assert_called_once()
    assert event_manager.publish_event.call_args[0][0].type == (
        "qontract-api.gitlab-owners.error"
    )


@patch("qontract_api.integrations.gitlab_owners.tasks.get_event_manager")
@patch("qontract_api.integrations.gitlab_owners.tasks.get_secret_manager")
@patch("qontract_api.integrations.gitlab_owners.tasks.get_cache")
@patch("qontract_api.integrations.gitlab_owners.tasks.GitlabOwnersService")
def test_one_event_failure_does_not_stop_remaining_events(
    mock_service_cls: MagicMock,
    mock_get_cache: MagicMock,
    mock_get_secret_manager: MagicMock,
    mock_get_event_manager: MagicMock,
    mock_self: MagicMock,
) -> None:
    """A failed event publication must not skip later events."""
    mock_service_cls.return_value.reconcile.return_value = _result(
        applied=[_action(), _action()]
    )
    event_manager = MagicMock()
    event_manager.publish_event.side_effect = [RuntimeError("broker"), None]
    mock_get_event_manager.return_value = event_manager

    result = _task_func()(mock_self, instances=[_instance()], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    assert event_manager.publish_event.call_count == 2


@patch("qontract_api.integrations.gitlab_owners.tasks.get_secret_manager")
@patch("qontract_api.integrations.gitlab_owners.tasks.get_cache")
@patch("qontract_api.integrations.gitlab_owners.tasks.GitlabOwnersService")
def test_service_failure_returns_failed_result(
    mock_service_cls: MagicMock,
    mock_get_cache: MagicMock,
    mock_get_secret_manager: MagicMock,
    mock_self: MagicMock,
) -> None:
    mock_service_cls.return_value.reconcile.side_effect = RuntimeError("boom")

    result = _task_func()(mock_self, instances=[_instance()], dry_run=True)

    assert result.status == TaskStatus.FAILED
    assert "boom" in result.errors[0]
