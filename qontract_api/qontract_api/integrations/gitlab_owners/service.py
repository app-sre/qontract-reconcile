"""GitLab OWNERS approval reconciliation service."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import ParseResult, urlparse

from qontract_utils.vcs.repo_owners import PathOwnersResolver

from qontract_api.external.vcs.vcs_factory import create_vcs_workspace_client
from qontract_api.gitlab.gitlab_client_factory import (
    create_gitlab_workspace_client,
)
from qontract_api.integrations.gitlab_owners.domain import ChangeReport
from qontract_api.integrations.gitlab_owners.report import (
    COMMENT_PREFIX,
    format_report,
)
from qontract_api.integrations.gitlab_owners.schemas import (
    GitlabOwnersAction,
    GitlabOwnersActionAddLabel,
    GitlabOwnersActionCreateComment,
    GitlabOwnersActionDeleteComment,
    GitlabOwnersActionRemoveLabel,
    GitlabOwnersTaskResult,
)
from qontract_api.logger import get_logger
from qontract_api.models import TaskStatus

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from qontract_utils.vcs.models import MergeRequest, MergeRequestNote

    from qontract_api.cache import CacheBackend
    from qontract_api.config import Settings
    from qontract_api.integrations.gitlab_owners.domain import (
        GitlabOwnersInstanceConfig,
        GitlabOwnersRepoConfig,
    )
    from qontract_api.secret_manager import SecretManager

logger = get_logger(__name__)

APPROVED_LABEL = "bot/approved"

_DEFAULT_PORTS = {"http": 80, "https": 443}


def _effective_port(parsed: ParseResult) -> int | None:
    """Return the explicit port or the scheme's default port."""
    if parsed.port is not None:
        return parsed.port
    return _DEFAULT_PORTS.get(parsed.scheme.lower())


def _repo_matches_instance_origin(instance_url: str, repo_url: str) -> bool:
    instance = urlparse(instance_url)
    repo = urlparse(repo_url)
    return (
        instance.scheme.lower(),
        instance.hostname,
        _effective_port(instance),
    ) == (
        repo.scheme.lower(),
        repo.hostname,
        _effective_port(repo),
    )


class OwnerNotFoundError(Exception):
    """Raised when a changed path has no approvers in any OWNERS file."""


@dataclass(frozen=True)
class _ChangeOwners:
    approvers: list[str]
    reviewers: list[str]
    closest_approvers: list[str]
    closest_reviewers: list[str]


class GitlabOwnersService:
    """Evaluate GitLab merge requests against repository OWNERS files.

    Talks to Layer 2 clients only: the repository-scoped VCS workspace client
    for merge requests and OWNERS data, and the GitLab workspace client for
    group existence and membership.
    """

    def __init__(
        self,
        secret_manager: SecretManager,
        cache: CacheBackend,
        settings: Settings,
        *,
        vcs_client_factory: Callable[..., Any] | None = None,
        gitlab_client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.secret_manager = secret_manager
        self.cache = cache
        self.settings = settings
        self._vcs_client_factory: Callable[..., Any] = (
            vcs_client_factory
            if vcs_client_factory is not None
            else create_vcs_workspace_client
        )
        self._gitlab_client_factory: Callable[..., Any] = (
            gitlab_client_factory
            if gitlab_client_factory is not None
            else create_gitlab_workspace_client
        )

    def reconcile(
        self,
        instances: list[GitlabOwnersInstanceConfig],
        *,
        dry_run: bool = True,
    ) -> GitlabOwnersTaskResult:
        """Reconcile open merge requests across all configured instances."""
        all_actions: list[GitlabOwnersAction] = []
        applied_actions: list[GitlabOwnersAction] = []
        errors: list[str] = []

        for instance in instances:
            logger.info(f"Reconciling GitLab instance {instance.name}")
            try:
                instance_actions, instance_applied, instance_errors = (
                    self._reconcile_instance(instance, dry_run=dry_run)
                )
            except Exception as error:
                message = f"{instance.name}: Unexpected setup error: {error}"
                logger.exception(message)
                errors.append(message)
                continue

            all_actions.extend(instance_actions)
            applied_actions.extend(instance_applied)
            errors.extend(instance_errors)

        return GitlabOwnersTaskResult(
            status=TaskStatus.FAILED if errors else TaskStatus.SUCCESS,
            actions=all_actions,
            applied_actions=applied_actions,
            applied_count=len(applied_actions),
            errors=errors,
        )

    def _reconcile_instance(
        self,
        instance: GitlabOwnersInstanceConfig,
        *,
        dry_run: bool,
    ) -> tuple[list[GitlabOwnersAction], list[GitlabOwnersAction], list[str]]:
        actions: list[GitlabOwnersAction] = []
        applied: list[GitlabOwnersAction] = []
        errors: list[str] = []

        valid_repos: list[GitlabOwnersRepoConfig] = []
        for repo in instance.repos:
            try:
                matches_origin = _repo_matches_instance_origin(instance.url, repo.url)
            except ValueError as error:
                errors.append(
                    f"{instance.name}/{repo.url}: invalid repository URL: {error}"
                )
                continue
            if not matches_origin:
                errors.append(
                    f"{instance.name}/{repo.url}: repository URL does not "
                    f"match instance origin {instance.url}"
                )
                continue
            valid_repos.append(repo)

        if not valid_repos:
            return [], [], errors

        token = self.secret_manager.read(instance.token)
        with self._gitlab_client_factory(
            secret=instance.token,
            url=instance.url,
            cache=self.cache,
            secret_manager=self.secret_manager,
            settings=self.settings,
            ssl_verify=instance.ssl_verify,
            resolved_token=token,
        ) as gitlab_client:
            for repo in valid_repos:
                try:
                    repo_actions, repo_applied, repo_errors = self._reconcile_repo(
                        instance,
                        repo,
                        token,
                        gitlab_client,
                        dry_run=dry_run,
                    )
                except Exception as error:
                    message = f"{instance.name}/{repo.url}: Unexpected error: {error}"
                    logger.exception(message)
                    errors.append(message)
                    continue

                actions.extend(repo_actions)
                applied.extend(repo_applied)
                errors.extend(repo_errors)

        return actions, applied, errors

    def _reconcile_repo(
        self,
        instance: GitlabOwnersInstanceConfig,
        repo: GitlabOwnersRepoConfig,
        token: str,
        gitlab_client: Any,
        *,
        dry_run: bool,
    ) -> tuple[list[GitlabOwnersAction], list[GitlabOwnersAction], list[str]]:
        actions: list[GitlabOwnersAction] = []
        applied: list[GitlabOwnersAction] = []
        errors: list[str] = []

        with self._vcs_client_factory(
            repo_url=repo.url,
            token=token,
            cache=self.cache,
            settings=self.settings,
            ssl_verify=instance.ssl_verify,
        ) as client:
            metadata = client.get_project_metadata()
            if metadata.default_branch is None:
                # Archived and empty repositories have no branch to evaluate.
                logger.info(f"Skipping {repo.url}: no default branch")
                return [], [], []

            try:
                commit_sha = client.get_ref_commit_sha(metadata.default_branch)
            except ValueError:
                # An initialized project can still have no commits. There is
                # nothing to evaluate and no OWNERS data to resolve.
                logger.info(
                    f"Skipping {repo.url}: no commits on {metadata.default_branch}"
                )
                return [], [], []

            resolver = PathOwnersResolver(client.get_owners_map(commit_sha))
            username = client.current_username()

            for merge_request in client.list_open_merge_requests():
                try:
                    merge_request_actions = [
                        action.model_copy(update={"repo_url": repo.url})
                        for action in self._plan_merge_request(
                            client=client,
                            gitlab_client=gitlab_client,
                            resolver=resolver,
                            merge_request=merge_request,
                            persistent_lgtm=repo.persistent_lgtm,
                            current_username=username,
                        )
                    ]
                except Exception as error:
                    message = (
                        f"{instance.name}/{repo.url}/!{merge_request.iid}: {error}"
                    )
                    logger.exception(message)
                    errors.append(message)
                    # Fail closed: an existing approval cannot be trusted when
                    # planning could not establish the current state.
                    merge_request_actions = self._failed_plan_actions(
                        merge_request, repo.url
                    )

                actions.extend(merge_request_actions)

                if dry_run:
                    continue

                for action in merge_request_actions:
                    try:
                        self._execute_action(client, action)
                        applied.append(action)
                    except Exception as error:
                        message = (
                            f"{instance.name}/{repo.url}/!{action.merge_request_iid}/"
                            f"{action.action_type}: {error}"
                        )
                        logger.exception(message)
                        errors.append(message)

        return actions, applied, errors

    def _plan_merge_request(
        self,
        *,
        client: Any,
        gitlab_client: Any,
        resolver: PathOwnersResolver,
        merge_request: MergeRequest,
        persistent_lgtm: bool,
        current_username: str,
    ) -> list[GitlabOwnersAction]:
        top_commit_created_at = client.get_latest_commit_created_at(merge_request.iid)
        if top_commit_created_at is None:
            return []

        notes = client.list_notes(merge_request.iid)
        lgtms = self._get_lgtms(
            notes, top_commit_created_at, persistent_lgtm=persistent_lgtm
        )

        try:
            change_owners_map = self._get_change_owners_map(
                client, resolver, merge_request.iid
            )
        except OwnerNotFoundError:
            return self._unapproved_label_actions(merge_request)

        approved, report = self._get_approval_status(
            change_owners_map, lgtms, gitlab_client
        )

        if approved:
            # The legacy integration removed stale reports even when the MR
            # became approved in the same cycle. Keep that behaviour, but do
            # not post a new report for an approved MR.
            stale_deletions = (
                self._stale_report_deletions(
                    merge_request,
                    notes,
                    top_commit_created_at,
                    current_username,
                )
                if change_owners_map
                else []
            )
            return [*stale_deletions, *self._approved_actions(merge_request)]

        return self._unapproved_actions(
            merge_request=merge_request,
            notes=notes,
            report=report,
            top_commit_created_at=top_commit_created_at,
            current_username=current_username,
        )

    @staticmethod
    def _get_lgtms(
        notes: list[MergeRequestNote],
        top_commit_created_at: datetime,
        *,
        persistent_lgtm: bool,
    ) -> set[str]:
        return {
            note.author_username
            for note in notes
            if note.body == "/lgtm"
            and (persistent_lgtm or note.created_at >= top_commit_created_at)
        }

    @staticmethod
    def _get_change_owners_map(
        client: Any,
        resolver: PathOwnersResolver,
        iid: int,
    ) -> dict[str, _ChangeOwners]:
        change_owners_map: dict[str, _ChangeOwners] = {}
        for path in client.get_changed_paths(iid):
            owners = resolver.get_path_owners(path)
            if not owners.approvers:
                raise OwnerNotFoundError(path)

            closest_owners = resolver.get_path_closest_owners(path)
            change_owners_map[path] = _ChangeOwners(
                approvers=owners.approvers,
                reviewers=owners.reviewers,
                closest_approvers=closest_owners.approvers,
                closest_reviewers=closest_owners.reviewers,
            )

        return change_owners_map

    def _get_approval_status(
        self,
        change_owners_map: dict[str, _ChangeOwners],
        lgtms: set[str],
        gitlab_client: Any,
    ) -> tuple[bool, dict[str, ChangeReport]]:
        # An empty changed-path set is never approved. The legacy integration
        # removed the label and posted no report in that case.
        approved = bool(change_owners_map)
        report: dict[str, ChangeReport] = {}
        group_members_cache: dict[str, set[str]] = {}

        for path, owners in change_owners_map.items():
            change_approved = bool(set(owners.approvers) & lgtms)
            if not change_approved and lgtms:
                change_approved = bool(
                    self._expand_groups(
                        gitlab_client,
                        owners.approvers,
                        group_members_cache,
                    )
                    & lgtms
                )

            entry = ChangeReport()
            if not change_approved:
                approved = False
                entry = entry.model_copy(
                    update={
                        "approvers": owners.approvers,
                        "closest_approvers": owners.closest_approvers,
                    }
                )

            change_reviewed = bool(set(owners.reviewers) & lgtms)
            if not change_reviewed:
                entry = entry.model_copy(
                    update={
                        "reviewers": owners.reviewers,
                        "closest_reviewers": owners.closest_reviewers,
                    }
                )

            if (
                entry.approvers is not None
                or entry.closest_approvers is not None
                or entry.reviewers is not None
                or entry.closest_reviewers is not None
            ):
                report[path] = entry

        return approved, report

    @staticmethod
    def _expand_groups(
        gitlab_client: Any,
        owners: list[str],
        group_members_cache: dict[str, set[str]],
    ) -> set[str]:
        """Expand groups with membership cached for one MR evaluation."""
        members: set[str] = set()
        for name in owners:
            if name not in group_members_cache:
                group_members_cache[name] = (
                    {
                        member.username
                        for member in gitlab_client.get_group_members(
                            name, use_cache=False
                        )
                    }
                    if gitlab_client.group_exists(name)
                    else set()
                )
            members.update(group_members_cache[name])

        return members | set(owners)

    @staticmethod
    def _approved_actions(
        merge_request: MergeRequest,
    ) -> list[GitlabOwnersAction]:
        if APPROVED_LABEL in merge_request.labels:
            return []

        return [
            GitlabOwnersActionAddLabel(
                repo_url="",
                merge_request_iid=merge_request.iid,
                label=APPROVED_LABEL,
            )
        ]

    @staticmethod
    def _unapproved_label_actions(
        merge_request: MergeRequest,
    ) -> list[GitlabOwnersAction]:
        if APPROVED_LABEL not in merge_request.labels:
            return []

        return [
            GitlabOwnersActionRemoveLabel(
                repo_url="",
                merge_request_iid=merge_request.iid,
                label=APPROVED_LABEL,
            )
        ]

    @staticmethod
    def _failed_plan_actions(
        merge_request: MergeRequest,
        repo_url: str,
    ) -> list[GitlabOwnersAction]:
        """Fail closed when planning cannot prove the approval is current."""
        if APPROVED_LABEL not in merge_request.labels:
            return []

        return [
            GitlabOwnersActionRemoveLabel(
                repo_url=repo_url,
                merge_request_iid=merge_request.iid,
                label=APPROVED_LABEL,
            )
        ]

    @staticmethod
    def _stale_report_deletions(
        merge_request: MergeRequest,
        notes: list[MergeRequestNote],
        top_commit_created_at: datetime,
        current_username: str,
    ) -> list[GitlabOwnersAction]:
        return [
            GitlabOwnersActionDeleteComment(
                repo_url="",
                merge_request_iid=merge_request.iid,
                note_id=note.id,
            )
            for note in notes
            if note.author_username == current_username
            and note.body.startswith(COMMENT_PREFIX)
            and note.created_at < top_commit_created_at
        ]

    def _unapproved_actions(
        self,
        *,
        merge_request: MergeRequest,
        notes: list[MergeRequestNote],
        report: dict[str, ChangeReport],
        top_commit_created_at: datetime,
        current_username: str,
    ) -> list[GitlabOwnersAction]:
        comment_actions: list[GitlabOwnersAction] = []
        if report:
            formatted_report = format_report(report)
            comment_actions.extend(
                self._stale_report_deletions(
                    merge_request,
                    notes,
                    top_commit_created_at,
                    current_username,
                )
            )
            duplicate_found = any(
                note.author_username == current_username
                and note.body.startswith(COMMENT_PREFIX)
                and note.created_at >= top_commit_created_at
                and note.body == formatted_report
                for note in notes
            )

            if not duplicate_found:
                comment_actions.append(
                    GitlabOwnersActionCreateComment(
                        repo_url="",
                        merge_request_iid=merge_request.iid,
                        body=formatted_report,
                    )
                )

        return [
            *comment_actions,
            *self._unapproved_label_actions(merge_request),
        ]

    @staticmethod
    def _execute_action(client: Any, action: GitlabOwnersAction) -> None:
        match action:
            case GitlabOwnersActionAddLabel():
                client.add_label(action.merge_request_iid, action.label)
            case GitlabOwnersActionRemoveLabel():
                client.remove_label(action.merge_request_iid, action.label)
            case GitlabOwnersActionCreateComment():
                client.create_note(action.merge_request_iid, action.body)
            case GitlabOwnersActionDeleteComment():
                client.delete_note(action.merge_request_iid, action.note_id)
