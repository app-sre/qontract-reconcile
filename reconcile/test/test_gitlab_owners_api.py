"""Tests for the gitlab-owners-api client-side integration."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from qontract_api_client.schemas import (
    GitlabOwnersInstanceConfig,
    GitlabOwnersRepoConfig,
    GitlabOwnersTaskResponse,
    GitlabOwnersTaskResult,
    Secret,
    TaskStatus,
)
from qontract_utils.exceptions import IntegrationError

from reconcile.gitlab_owners_api import (
    GitlabOwnersIntegration,
    GitlabOwnersIntegrationParams,
)
from reconcile.gql_definitions.fragments.vault_secret import VaultSecret
from reconcile.gql_definitions.gitlab_owners_api.app_code_components import (
    AppCodeComponentsV1,
    CodeComponentGitlabOwnersV1,
)
from reconcile.gql_definitions.gitlab_owners_api.gitlab_instances import (
    GitlabInstanceV1,
)

SECRET_MANAGER_URL = "https://vault.example.com"


class _TestableIntegration(GitlabOwnersIntegration):
    @property
    def secret_manager_url(self) -> str:
        return SECRET_MANAGER_URL


def make_integration() -> _TestableIntegration:
    return _TestableIntegration(GitlabOwnersIntegrationParams())


def make_vault_secret(
    path: str = "app-sre/creds/gitlab", field: str = "token", version: int = 1
) -> VaultSecret:
    return VaultSecret(path=path, field=field, version=version, format=None, url=None)


def make_instance(
    url: str = "https://gitlab.example.com", ssl_verify: bool | None = True
) -> GitlabInstanceV1:
    return GitlabInstanceV1(
        name="gitlab-cee",
        url=url,
        token=make_vault_secret(),
        sslVerify=ssl_verify,
    )


def make_component(
    url: str = "https://gitlab.example.com/group/project",
    *,
    enabled: bool = True,
    persistent_lgtm: bool | None = None,
) -> AppCodeComponentsV1:
    return AppCodeComponentsV1(
        url=url,
        gitlabRepoOwners=CodeComponentGitlabOwnersV1(
            enabled=enabled, persistentLgtm=persistent_lgtm
        ),
    )


def test_get_gitlab_instance_returns_single_instance() -> None:
    integration = make_integration()
    instance = make_instance()

    with patch("reconcile.gitlab_owners_api.gitlab_instances_query") as mock_query:
        mock_query.return_value.instances = [instance]
        result = integration.get_gitlab_instance(MagicMock())

    assert result == instance


def test_get_gitlab_instance_raises_when_missing() -> None:
    integration = make_integration()

    with patch("reconcile.gitlab_owners_api.gitlab_instances_query") as mock_query:
        mock_query.return_value.instances = []
        with pytest.raises(Exception, match="No gitlab instance"):
            integration.get_gitlab_instance(MagicMock())


def test_get_gitlab_instance_raises_when_multiple() -> None:
    integration = make_integration()

    with patch("reconcile.gitlab_owners_api.gitlab_instances_query") as mock_query:
        mock_query.return_value.instances = [make_instance(), make_instance()]
        with pytest.raises(Exception, match="More than one"):
            integration.get_gitlab_instance(MagicMock())


def test_compile_desired_state_filters_and_maps_flags() -> None:
    integration = make_integration()
    instance = make_instance()

    desired = integration.compile_desired_state(
        instance,
        [
            make_component(
                "https://gitlab.example.com/group/project", persistent_lgtm=True
            ),
            make_component("https://gitlab.example.com/group/disabled", enabled=False),
            AppCodeComponentsV1(
                url="https://gitlab.example.com/group/no-settings",
                gitlabRepoOwners=None,
            ),
            make_component("https://github.com/other/project"),
        ],
    )

    assert desired == GitlabOwnersInstanceConfig(
        name="gitlab-cee",
        url="https://gitlab.example.com",
        ssl_verify=True,
        token=Secret(
            secret_manager_url=SECRET_MANAGER_URL,
            path="app-sre/creds/gitlab",
            field="token",
            version=1,
        ),
        repos=[
            GitlabOwnersRepoConfig(
                url="https://gitlab.example.com/group/project",
                persistent_lgtm=True,
            )
        ],
    )


def test_compile_desired_state_matches_url_boundaries_and_deduplicates() -> None:
    integration = make_integration()
    instance = make_instance()
    duplicate = "https://gitlab.example.com/group/project"

    desired = integration.compile_desired_state(
        instance,
        [
            make_component("https://gitlab.example.com.other.test/group/project"),
            make_component(duplicate),
            make_component(duplicate),
        ],
    )

    assert desired.repos is not None
    assert [repo.url for repo in desired.repos] == [duplicate]


@pytest.mark.parametrize(
    "component_url",
    [
        "https://gitlab.example.com:443/group/project",
        "https://GITLAB.EXAMPLE.COM/group/project",
    ],
)
def test_compile_desired_state_accepts_equivalent_instance_origins(
    component_url: str,
) -> None:
    """The client accepts origins the server considers equal."""
    desired = make_integration().compile_desired_state(
        make_instance(),
        [make_component(component_url)],
    )

    assert desired.repos is not None
    assert [repo.url for repo in desired.repos] == [component_url]


@pytest.mark.parametrize(
    "persistent_lgtm_values",
    [
        (False, True),
        (True, False),
        (None, True),
        (True, None),
    ],
)
def test_compile_desired_state_merges_conflicting_persistent_lgtm(
    persistent_lgtm_values: tuple[bool | None, bool | None],
) -> None:
    integration = make_integration()
    url = "https://gitlab.example.com/group/project"

    desired = integration.compile_desired_state(
        make_instance(),
        [
            make_component(url, persistent_lgtm=persistent_lgtm_values[0]),
            make_component(url, persistent_lgtm=persistent_lgtm_values[1]),
        ],
    )

    assert desired.repos is not None
    assert len(desired.repos) == 1
    assert desired.repos[0].persistent_lgtm is True


def test_compile_desired_state_skips_components_without_owners_settings() -> None:
    integration = make_integration()
    component = AppCodeComponentsV1(
        url="https://gitlab.example.com/group/project",
        gitlabRepoOwners=None,
    )

    desired = integration.compile_desired_state(make_instance(), [component])

    assert desired.repos == []


@pytest.mark.asyncio
async def test_async_run_skips_post_when_no_repos() -> None:
    integration = make_integration()
    gql_api = MagicMock()

    with (
        patch(
            "reconcile.gitlab_owners_api.get_feature_toggle_state",
            return_value=True,
        ),
        patch("reconcile.gitlab_owners_api.gql.get_api", return_value=gql_api),
        patch.object(integration, "get_gitlab_instance", return_value=make_instance()),
        patch.object(integration, "get_code_components", return_value=[]),
        patch.object(
            integration, "reconcile", new_callable=AsyncMock
        ) as mock_reconcile,
    ):
        await integration.async_run(dry_run=True)

    mock_reconcile.assert_not_called()


@pytest.mark.asyncio
async def test_async_run_dry_run_polls_and_logs_actions() -> None:
    integration = make_integration()
    gql_api = MagicMock()
    component = make_component()
    response = GitlabOwnersTaskResponse(
        id="task-1",
        status=TaskStatus.PENDING,
        status_url="https://qontract-api.example.com/reconcile/task-1",
    )
    result = GitlabOwnersTaskResult(status=TaskStatus.SUCCESS, actions=[], errors=[])

    with (
        patch(
            "reconcile.gitlab_owners_api.get_feature_toggle_state",
            return_value=True,
        ),
        patch("reconcile.gitlab_owners_api.gql.get_api", return_value=gql_api),
        patch.object(integration, "get_gitlab_instance", return_value=make_instance()),
        patch.object(integration, "get_code_components", return_value=[component]),
        patch.object(
            integration, "reconcile", new_callable=AsyncMock, return_value=response
        ) as mock_reconcile,
        patch.object(
            integration,
            "poll_task_status",
            new_callable=AsyncMock,
            return_value=result,
        ),
    ):
        await integration.async_run(dry_run=True)

    mock_reconcile.assert_awaited_once()
    called_instances = mock_reconcile.call_args.kwargs["instances"]
    assert called_instances[0].repos[0].url == component.url


@pytest.mark.asyncio
async def test_async_run_raises_on_task_errors() -> None:
    integration = make_integration()
    gql_api = MagicMock()
    response = GitlabOwnersTaskResponse(
        id="task-1",
        status=TaskStatus.PENDING,
        status_url="https://qontract-api.example.com/reconcile/task-1",
    )
    result = GitlabOwnersTaskResult(
        status=TaskStatus.FAILED,
        actions=[],
        errors=["group/project/!1: boom"],
    )

    with (
        patch(
            "reconcile.gitlab_owners_api.get_feature_toggle_state",
            return_value=True,
        ),
        patch("reconcile.gitlab_owners_api.gql.get_api", return_value=gql_api),
        patch.object(integration, "get_gitlab_instance", return_value=make_instance()),
        patch.object(
            integration, "get_code_components", return_value=[make_component()]
        ),
        patch.object(
            integration, "reconcile", new_callable=AsyncMock, return_value=response
        ),
        patch.object(
            integration,
            "poll_task_status",
            new_callable=AsyncMock,
            return_value=result,
        ),
        pytest.raises(IntegrationError, match="boom"),
    ):
        await integration.async_run(dry_run=True)


@pytest.mark.asyncio
async def test_async_run_skips_when_feature_toggle_disabled() -> None:
    integration = make_integration()

    with (
        patch(
            "reconcile.gitlab_owners_api.get_feature_toggle_state",
            return_value=False,
        ),
        patch("reconcile.gitlab_owners_api.gql.get_api") as get_api,
        patch.object(
            integration, "reconcile", new_callable=AsyncMock
        ) as mock_reconcile,
    ):
        await integration.async_run(dry_run=False)

    get_api.assert_not_called()
    mock_reconcile.assert_not_called()
