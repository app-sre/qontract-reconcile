"""GitLab OWNERS approval reconciliation via qontract-api.

The client fetches the managed GitLab instance and the repositories with
``gitlabRepoOwners.enabled`` from App-Interface, then sends the desired
configuration to qontract-api. Merge request reads, OWNERS parsing, group
lookups, label changes, and report comments all happen server-side.

See ADR-002 (client-side GraphQL) and ADR-008 (integration naming).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from qontract_api_client.client import gitlab_owners as reconcile_gitlab_owners
from qontract_api_client.schemas import (
    GitlabOwnersInstanceConfig,
    GitlabOwnersReconcileRequest,
    GitlabOwnersRepoConfig,
    GitlabOwnersTaskResponse,
    GitlabOwnersTaskResult,
    Secret,
    TaskStatus,
)
from qontract_utils.exceptions import IntegrationError
from qontract_utils.urls import same_origin

from reconcile.gql_definitions.gitlab_owners_api.app_code_components import (
    AppCodeComponentsV1,
)
from reconcile.gql_definitions.gitlab_owners_api.app_code_components import (
    query as app_code_components_query,
)
from reconcile.gql_definitions.gitlab_owners_api.gitlab_instances import (
    GitlabInstanceV1,
)
from reconcile.gql_definitions.gitlab_owners_api.gitlab_instances import (
    query as gitlab_instances_query,
)
from reconcile.utils import gql
from reconcile.utils.exceptions import AppInterfaceSettingsError
from reconcile.utils.runtime.integration import (
    PydanticRunParams,
    QontractReconcileApiIntegration,
)
from reconcile.utils.unleash.client import get_feature_toggle_state

if TYPE_CHECKING:
    from collections.abc import Callable

QONTRACT_INTEGRATION = "gitlab-owners-api"


def _repo_belongs_to_instance(instance_url: str, repo_url: str) -> bool:
    """Match a repository URL to an instance at URL boundaries."""
    instance = urlparse(instance_url)
    repo = urlparse(repo_url)
    try:
        if not same_origin(instance, repo):
            return False
    except ValueError as exc:
        logging.warning(
            f"Skipping repo with invalid URL {repo_url!r} for instance {instance_url!r}: {exc}"
        )
        return False

    instance_path = instance.path.rstrip("/")
    if not instance_path:
        return True

    return repo.path == instance_path or repo.path.startswith(f"{instance_path}/")


class GitlabOwnersIntegrationParams(PydanticRunParams):
    """Parameters for gitlab-owners-api integration."""


class GitlabOwnersIntegration(
    QontractReconcileApiIntegration[GitlabOwnersIntegrationParams]
):
    """Manage GitLab OWNERS approvals via qontract-api."""

    @property
    def name(self) -> str:
        return QONTRACT_INTEGRATION

    @staticmethod
    def get_gitlab_instance(query_func: Callable) -> GitlabInstanceV1:
        """Return the single managed GitLab instance."""
        if instances := gitlab_instances_query(query_func=query_func).instances:
            if len(instances) != 1:
                raise AppInterfaceSettingsError("More than one gitlab instance found!")
            return instances[0]
        raise AppInterfaceSettingsError("No gitlab instance found!")

    @staticmethod
    def get_code_components(
        query_func: Callable,
    ) -> list[AppCodeComponentsV1]:
        """Return every code component that declares GitLab OWNERS settings."""
        result = app_code_components_query(query_func=query_func)
        return [
            component
            for app in result.apps or []
            for component in app.code_components or []
        ]

    def compile_desired_state(
        self,
        instance: GitlabInstanceV1,
        code_components: list[AppCodeComponentsV1],
    ) -> GitlabOwnersInstanceConfig:
        """Build the desired repo list for the managed instance."""
        repos_by_url: dict[str, bool] = {}
        for component in code_components:
            owners_settings = component.gitlab_repo_owners
            if owners_settings is None or not owners_settings.enabled:
                continue
            if not _repo_belongs_to_instance(instance.url, component.url):
                continue

            persistent_lgtm = bool(owners_settings.persistent_lgtm)
            if component.url in repos_by_url:
                # Duplicate code components are allowed in app-interface.
                # `persistentLgtm` is an explicit opt-in, so retain it when any
                # entry for the repository enables it. The legacy integration
                # evaluated both entries; this keeps the explicit setting while
                # producing one deterministic repository entry.
                repos_by_url[component.url] = (
                    repos_by_url[component.url] or persistent_lgtm
                )
                continue

            repos_by_url[component.url] = persistent_lgtm

        repos = [
            GitlabOwnersRepoConfig(url=url, persistent_lgtm=persistent_lgtm)
            for url, persistent_lgtm in repos_by_url.items()
        ]

        return GitlabOwnersInstanceConfig(
            name=instance.name,
            url=instance.url,
            ssl_verify=(True if instance.ssl_verify is None else instance.ssl_verify),
            token=Secret(
                secret_manager_url=self.secret_manager_url,
                path=instance.token.path,
                field=instance.token.field,
                version=instance.token.version,
            ),
            repos=repos,
        )

    async def reconcile(
        self,
        instances: list[GitlabOwnersInstanceConfig],
        dry_run: bool,
    ) -> GitlabOwnersTaskResponse:
        """Send desired state to qontract-api and return the task response."""
        request = GitlabOwnersReconcileRequest(
            instances=instances,
            dry_run=dry_run,
        )
        with self.log_api_exceptions():
            response = await reconcile_gitlab_owners(request)
        logging.info(f"request_id: {response.id}")
        return response

    async def async_run(self, dry_run: bool) -> None:
        """Run the integration."""
        if not get_feature_toggle_state(
            integration_name=f"{self.name}-enabled", default=True
        ):
            logging.warning("gitlab-owners-api disabled by feature toggle")
            return

        gqlapi = gql.get_api()
        instance = self.get_gitlab_instance(gqlapi.query)
        code_components = self.get_code_components(gqlapi.query)
        desired_instance = self.compile_desired_state(instance, code_components)

        if not desired_instance.repos:
            logging.debug("No repositories with gitlabRepoOwners enabled")
            return

        task = await self.reconcile(instances=[desired_instance], dry_run=dry_run)

        if not dry_run:
            # The task completes asynchronously and publishes change events.
            return

        task_result = await self.poll_task_status(
            status_url=task.status_url, result_type=GitlabOwnersTaskResult
        )
        if task_result.status == TaskStatus.PENDING:
            raise IntegrationError(
                "gitlab-owners-api: task did not complete within the timeout period"
            )

        for action in task_result.actions or []:
            logging.info(
                f"{action.action_type=} {action.repo_url=} {action.merge_request_iid=}"
            )

        if task_result.errors:
            errors_summary = "; ".join(task_result.errors)
            raise IntegrationError(
                f"gitlab-owners-api: {len(task_result.errors)} error(s): "
                f"{errors_summary}"
            )
