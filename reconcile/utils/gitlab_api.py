from __future__ import annotations

import io
import logging
import os
import re
import tarfile
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from operator import attrgetter
from typing import (
    TYPE_CHECKING,
    Any,
    Self,
    cast,
)
from urllib.parse import urlparse

import urllib3
from gitlab import (
    Gitlab,
    GitlabCreateError,
    GitlabGetError,
    GitlabListError,
    GitlabOperationError,
)
from gitlab.const import (
    DEVELOPER_ACCESS,
    GUEST_ACCESS,
    MAINTAINER_ACCESS,
    OWNER_ACCESS,
    REPORTER_ACCESS,
    AccessLevel,
    PipelineStatus,
)
from gitlab.v4.objects import (
    CurrentUser,
    Group,
    GroupMember,
    PersonalAccessToken,
    Project,
    ProjectHook,
    ProjectIssue,
    ProjectIssueManager,
    ProjectMergeRequest,
    ProjectMergeRequestManager,
    ProjectMergeRequestNote,
    ProjectMergeRequestPipeline,
    ProjectMergeRequestResourceLabelEvent,
    User,
)
from sretoolbox.utils import retry

from reconcile.utils.instrumented_wrappers import InstrumentedSession
from reconcile.utils.metrics import gitlab_request
from reconcile.utils.secret_reader import SecretReader, SecretReaderBase

if TYPE_CHECKING:
    from collections.abc import (
        Iterable,
        Mapping,
    )

    from requests import Session

# The following line will suppress
# `InsecureRequestWarning: Unverified HTTPS request is being made`
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


MR_DESCRIPTION_COMMENT_ID = 0

DEFAULT_MAIN_BRANCH = "master"
MAX_PER_PAGE = 100
BRANCH_NAME_PREFIX = "qontract-reconcile-"


def ensure_branch_prefix(branch_name: str) -> str:
    """Ensure the fixed qontract-reconcile prefix on a branch name.

    Idempotent: branch names that already carry the prefix are
    returned unchanged.
    """
    if branch_name.startswith(BRANCH_NAME_PREFIX):
        return branch_name
    return f"{BRANCH_NAME_PREFIX}{branch_name}"


class PermanentProjectHookLookupError(GitlabOperationError):
    """A project hook lookup that cannot be fixed by retrying."""


class MRState:
    """
    Data class to help users selecting the correct Merge Request state.
    """

    # Values taken from https://docs.gitlab.com/ee/api/merge_requests.html
    OPENED = "opened"
    CLOSED = "closed"
    LOCKED = "locked"
    MERGED = "merged"
    ALL = "all"


class MRStatus:
    """
    Data class to help users selecting the correct Merge Request status.
    """

    # Values taken from https://docs.gitlab.com/ee/api/merge_requests.html#single-merge-request-response-notes
    UNCHECKED = "unchecked"
    CHECKING = "checking"
    CAN_BE_MERGED = "can_be_merged"
    CANNOT_BE_MERGED = "cannot_be_merged"
    CANNOT_BE_MERGED_RECHECK = "cannot_be_merged_recheck"


GROUP_BOT_NAME_REGEX = re.compile(r"group_.+_bot_.+")


@dataclass(frozen=True)
class Assignment:
    author: str
    assignee: str


@dataclass(frozen=True)
class Comment:
    id: int
    username: str
    body: str
    created_at: str
    note: ProjectMergeRequestNote | None = None


_WORST_PIPELINE_STATUS_SEVERITY = 2

_PIPELINE_STATUS_SEVERITY: dict[PipelineStatus, int] = {
    PipelineStatus.SUCCESS: 0,
    PipelineStatus.RUNNING: 1,
    PipelineStatus.PENDING: 1,
}


def pipeline_status_severity(status: Any) -> int:
    """Ranking used to compare pipeline statuses: SUCCESS < RUNNING/PENDING < any other."""
    return _PIPELINE_STATUS_SEVERITY.get(status, _WORST_PIPELINE_STATUS_SEVERITY)


def usable_sha_status(pipelines: list[Any], sha: str) -> Any:
    """Worst status among every usable (non-skipped, non-push) pipeline at this sha.

    A native GitLab pipeline and an external one (Jenkins, Konflux, ...) can
    both report for the same sha. Returning the first match in whatever order
    the API happened to return is order-dependent and unsafe: a lighter
    pipeline reporting SUCCESS first could mask a real failure reported by
    another pipeline for the same commit. Require every matching pipeline to
    agree (treat any non-SUCCESS as the result) before this sha counts as
    usable.

    FAILED outranks every other status sharing the worst severity tier
    (canceled, unrecognized), and CANCELED outranks the unrecognized ones:
    max() keeps the first item of the maximal key, so without these rules
    a canceled or manual pipeline listed before a failed one would mask
    the failure, and row order could flip consumers that treat canceled
    and unrecognized statuses differently (e.g. the OMM member eject).
    """
    statuses = [
        getattr(p, "status", None)
        for p in pipelines
        if getattr(p, "sha", None) == sha
        and getattr(p, "status", None) != PipelineStatus.SKIPPED
        and getattr(p, "source", None) != "push"
    ]
    if not statuses:
        return None
    if PipelineStatus.FAILED in statuses:
        return PipelineStatus.FAILED
    if PipelineStatus.CANCELED in statuses:
        return PipelineStatus.CANCELED
    return max(statuses, key=pipeline_status_severity)


class GitLabApi:
    def __init__(
        self,
        instance: Mapping,
        project_id: str | int | None = None,
        settings: Mapping | None = None,
        secret_reader: SecretReaderBase | None = None,
        project_url: str | None = None,
        timeout: float = 120,
        session: Session | None = None,
    ):
        self.server = instance["url"]
        if not secret_reader:
            secret_reader = SecretReader(settings=settings)
        token = secret_reader.read(instance["token"])
        self.ssl_verify = (
            instance["sslVerify"] if instance["sslVerify"] is not None else True
        )
        self.session = session or InstrumentedSession(
            gitlab_request.labels(integration=os.getenv("INTEGRATION_NAME", ""))
        )
        self.gl = Gitlab(
            self.server,
            private_token=token,
            ssl_verify=self.ssl_verify,
            timeout=timeout,
            session=self.session,
            per_page=MAX_PER_PAGE,
            pagination="keyset",
        )
        self._auth()
        assert self.gl.user
        self.user: CurrentUser = self.gl.user
        if project_id is None:
            # When project_id is not provide, we try to get the project
            # using the project_url
            if project_url is not None:
                parsed_project_url = urlparse(project_url)
                name_with_namespace = parsed_project_url.path.strip("/")
                self.project = self.gl.projects.get(name_with_namespace)
        else:
            self.project = self.gl.projects.get(project_id)

    @cached_property
    def project_main_branch(self) -> str:
        return next(
            (b.name for b in self.project.branches.list(iterator=True) if b.default),
            DEFAULT_MAIN_BRANCH,
        )

    @property
    def main_branch(self) -> str:
        return self.project_main_branch

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.cleanup()

    def __str__(self) -> str:
        return self.project.web_url

    def cleanup(self) -> None:
        """
        Close session.
        """
        self.session.close()

    @retry()
    def _auth(self) -> None:
        self.gl.auth()

    def create_branch(self, new_branch: str, source_branch: str) -> None:
        data = {
            "branch": ensure_branch_prefix(new_branch),
            "ref": source_branch,
        }
        self.project.branches.create(data)

    def delete_branch(self, branch: str) -> None:
        self.project.branches.delete(branch)

    def create_commit(
        self, branch_name: str, commit_message: str, actions: Iterable[Mapping]
    ) -> None:
        """
        actions is a list of 'action' dictionaries. The 'action' dict is
        documented here: https://docs.gitlab.com/ee/api/commits.html
                         #create-a-commit-with-multiple-files-and-actions
        """

        self.project.commits.create({
            "branch": ensure_branch_prefix(branch_name),
            "commit_message": commit_message,
            "actions": actions,
        })

    def create_file(
        self, branch_name: str, file_path: str, commit_message: str, content: str
    ) -> None:
        data = {
            "branch": ensure_branch_prefix(branch_name),
            "commit_message": commit_message,
            "actions": [
                {"action": "create", "file_path": file_path, "content": content}
            ],
        }
        self.project.commits.create(data)

    def delete_file(
        self, branch_name: str, file_path: str, commit_message: str
    ) -> None:
        data = {
            "branch": ensure_branch_prefix(branch_name),
            "commit_message": commit_message,
            "actions": [{"action": "delete", "file_path": file_path}],
        }
        self.project.commits.create(data)

    def update_file(
        self, branch_name: str, file_path: str, commit_message: str, content: str
    ) -> None:
        data = {
            "branch": ensure_branch_prefix(branch_name),
            "commit_message": commit_message,
            "actions": [
                {"action": "update", "file_path": file_path, "content": content}
            ],
        }
        self.project.commits.create(data)

    def mr_exists(self, title: str) -> bool:
        mrs = self.get_merge_requests(state=MRState.OPENED)
        # since we are using a naming convention for these MRs
        # we can determine if a pending MR exists based on the title
        return any(mr.title == title for mr in mrs)

    @retry(no_retry_exceptions=(RuntimeError,))
    def get_project_maintainers(
        self, repo_url: str | None = None, query: dict | None = None
    ) -> list[str]:
        project = self.project if repo_url is None else self.get_project(repo_url)
        if project is None:
            raise RuntimeError("project not found")
        members = project.members_all.list(iterator=True, query_parameters=query or {})
        return [m.username for m in members if m.access_level >= 40]

    def get_app_sre_group_users(self) -> list[GroupMember]:
        app_sre_group = self.gl.groups.get("app-sre")
        return app_sre_group.members.list(get_all=True)

    def get_group_if_exists(self, group_name: str) -> Group | None:
        try:
            return self.gl.groups.get(group_name)
        except GitlabGetError:
            return None

    @staticmethod
    def _is_bot_username(username: str) -> bool:
        """
        Checks if a given username matches the pattern for an internal GitLab bot user.

        This method uses a regular expression (GROUP_BOT_NAME_REGEX) to determine
        if the username conforms to the naming convention for internal GitLab bots,
        as described in the GitLab documentation.

        Reference:
            - GitLab Internal Users Documentation: https://docs.gitlab.com/administration/internal_users/
        """
        return GROUP_BOT_NAME_REGEX.match(username) is not None

    def get_group_members(self, group: Group) -> list[GroupMember]:
        return [
            m
            for m in group.members.list(iterator=True)
            if not self._is_bot_username(m.username)
        ]

    def add_group_member(self, group: Group, username: str, access_level: int) -> None:
        gitlab_user = self.get_user(username)
        if gitlab_user is not None:
            try:
                group.members.create({
                    "user_id": gitlab_user.id,
                    "access_level": access_level,
                })
            except GitlabCreateError:
                member = group.members.get(gitlab_user.id)
                member.access_level = access_level
                member.save()

    def remove_group_member(self, group: Group, user_id: str) -> None:
        group.members.delete(user_id)

    def change_access(self, member: GroupMember, access_level: int) -> None:
        member.access_level = access_level
        member.save()

    @staticmethod
    def get_access_level_string(access_level: int) -> str:
        return AccessLevel(access_level).name.lower()

    @staticmethod
    def get_access_level(access: str) -> int:
        match access.lower():
            case "owner":
                return OWNER_ACCESS
            case "maintainer":
                return MAINTAINER_ACCESS
            case "developer":
                return DEVELOPER_ACCESS
            case "reporter":
                return REPORTER_ACCESS
            case "guest":
                return GUEST_ACCESS
            case _:
                raise ValueError(f"Invalid access level: {access}")

    def get_group_id_and_projects(self, group_name: str) -> tuple[str, set[str]]:
        group = self.gl.groups.get(group_name)
        return group.id, {p.name for p in group.projects.list(iterator=True)}

    def get_group(self, group_name: str) -> Group:
        return self.gl.groups.get(group_name)

    def get_project_url(self, group: str, project: str) -> str:
        return f"{self.server}/{group}/{project}"

    @retry()
    def get_project(self, repo_url: str) -> Project | None:
        repo = repo_url.removeprefix(self.server).strip("/")
        try:
            project = self.gl.projects.get(repo)
        except GitlabGetError:
            logging.warning(f"{repo_url} not found")
            project = None
        return project

    def get_project_by_id(self, project_id: int) -> Project:
        return self.gl.projects.get(project_id)

    def get_issues(self, state: str) -> list[ProjectIssue]:
        return self.project.issues.list(state=state, get_all=True)

    def get_merge_request(
        self,
        mr_id: str | int,
        *,
        include_rebase_in_progress: bool = False,
    ) -> ProjectMergeRequest:
        if include_rebase_in_progress:
            return self.project.mergerequests.get(
                mr_id, include_rebase_in_progress=True
            )
        return self.project.mergerequests.get(mr_id)

    @retry()
    def get_commit(self, project_id: int | str, sha: str) -> Any:
        """Return the commit object for sha in project_id."""
        project = self.gl.projects.get(project_id)
        return project.commits.get(sha)

    def get_merge_requests(self, state: str) -> list[ProjectMergeRequest]:
        return self.project.mergerequests.list(state=state, get_all=True)

    @staticmethod
    def get_merge_request_label_events(
        mr: ProjectMergeRequest,
    ) -> list[ProjectMergeRequestResourceLabelEvent]:
        return mr.resourcelabelevents.list(get_all=True)

    @staticmethod
    def get_merge_request_pipelines(
        mr: ProjectMergeRequest,
    ) -> list[ProjectMergeRequestPipeline]:
        return sorted(
            mr.pipelines.list(iterator=True),
            key=attrgetter("created_at"),
            reverse=True,
        )

    @staticmethod
    def create_merge_request_pipeline(
        mr: ProjectMergeRequest,
    ) -> ProjectMergeRequestPipeline:
        """Trigger a new pipeline for this MR's current HEAD commit.

        For a fork MR, this runs in the *target* (parent) project's context
        rather than the fork's, provided the target project has
        ci_allow_fork_pipelines_to_run_in_parent_project enabled -- the same
        effect as a maintainer clicking "Run pipeline" and accepting the
        warning in the UI, or using the `/rebase` quick action, except the
        API path skips that confirmation dialog entirely.
        """
        return mr.pipelines.create({})

    @staticmethod
    def get_merge_request_changed_paths(
        merge_request: ProjectMergeRequest,
    ) -> list[str]:
        result = merge_request.changes()
        changes = cast("dict", result)["changes"]
        changed_paths = set()
        for change in changes:
            old_path = change["old_path"]
            new_path = change["new_path"]
            changed_paths.add(old_path)
            changed_paths.add(new_path)
        return list(changed_paths)

    @staticmethod
    def get_merge_request_author_username(
        merge_request: ProjectMergeRequest,
    ) -> str:
        return merge_request.author["username"]

    @staticmethod
    def get_merge_request_comments(
        merge_request: ProjectMergeRequest,
        include_description: bool = False,
        include_approvals: bool = False,
        approval_body: str = "",
    ) -> list[Comment]:
        comments = []
        if include_description:
            comments.append(
                Comment(
                    id=MR_DESCRIPTION_COMMENT_ID,
                    username=merge_request.author["username"],
                    body=merge_request.description or "",
                    created_at=merge_request.created_at,
                )
            )
        if include_approvals:
            comments.extend(
                Comment(
                    id=approval["user"]["id"],
                    username=approval["user"]["username"],
                    body=approval_body,
                    created_at=approval["approved_at"],
                )
                for approval in merge_request.approvals.get().approved_by
            )
        comments.extend(
            Comment(
                id=note.id,
                username=note.author["username"],
                body=note.body or "",
                created_at=note.created_at,
                note=note,
            )
            for note in merge_request.notes.list(iterator=True)
            if not note.system
        )
        return comments

    @staticmethod
    def delete_comment(note: ProjectMergeRequestNote) -> None:
        note.delete()

    def delete_merge_request_comments(
        self,
        merge_request: ProjectMergeRequest,
        startswith: str,
    ) -> None:
        comments = self.get_merge_request_comments(merge_request)
        for c in comments:
            if (
                c.username == self.user.username
                and c.body.startswith(startswith)
                and c.note is not None
            ):
                self.delete_comment(c.note)

    @retry()
    def get_project_labels(self) -> set[str]:
        return {label.name for label in self.project.labels.list(iterator=True)}

    @staticmethod
    def add_label_to_merge_request(
        merge_request: ProjectMergeRequest,
        label: str,
    ) -> None:
        # merge_request maybe stale, refresh it to reduce the possibility of labels overwriting
        GitLabApi.refresh_labels(merge_request)

        labels = merge_request.labels
        if label in labels:
            return
        labels.append(label)
        merge_request.save()

    @staticmethod
    def add_labels_to_merge_request(
        merge_request: ProjectMergeRequest,
        labels: Iterable[str],
    ) -> None:
        """Adds labels to a Merge Request"""
        # merge_request maybe stale, refresh it to reduce the possibility of labels overwriting
        GitLabApi.refresh_labels(merge_request)

        new_labels = set(labels) - set(merge_request.labels)
        if not new_labels:
            return
        merge_request.labels.extend(new_labels)
        merge_request.save()

    @staticmethod
    def set_labels_on_merge_request(
        merge_request: ProjectMergeRequest,
        labels: Iterable[str],
    ) -> None:
        """Set labels to a Merge Request"""
        desired_labels = set(labels)
        current_labels = set(merge_request.labels)
        labels_to_add = desired_labels - current_labels
        labels_to_remove = current_labels - desired_labels

        if not labels_to_add and not labels_to_remove:
            return

        # merge_request maybe stale, refresh it to reduce the possibility of labels overwriting
        GitLabApi.refresh_labels(merge_request)

        refreshed_current_labels = set(merge_request.labels)
        new_desired_labels = (
            refreshed_current_labels - labels_to_remove
        ) | labels_to_add

        if new_desired_labels == refreshed_current_labels:
            return

        merge_request.labels = list(new_desired_labels)
        merge_request.save()

    @staticmethod
    def add_comment_to_merge_request(
        merge_request: ProjectMergeRequest,
        body: str,
    ) -> None:
        merge_request.notes.create({"body": body})

    def upsert_merge_request_comment(
        self, merge_request: ProjectMergeRequest, header: str, body: str
    ) -> None:
        """Edit the oldest matching note authored by the authenticated user."""
        existing = min(
            (
                comment
                for comment in self.get_merge_request_comments(merge_request)
                if comment.note is not None
                and comment.username == self.user.username
                and comment.body.partition("\n")[0] == header
            ),
            key=attrgetter("created_at", "id"),
            default=None,
        )
        body = body.rstrip()
        if existing is None:
            self.add_comment_to_merge_request(merge_request, body)
        elif existing.body != body and existing.note is not None:
            existing.note.body = body
            existing.note.save()

    def create_label(self, label_text: str, label_color: str) -> None:
        self.project.labels.create({"name": label_text, "color": label_color})

    @staticmethod
    def refresh_labels(item: ProjectMergeRequest | ProjectIssue) -> None:
        manager: ProjectMergeRequestManager | ProjectIssueManager
        match item:
            case ProjectMergeRequest():
                manager = cast("ProjectMergeRequestManager", item.manager)
            case ProjectIssue():
                manager = cast("ProjectIssueManager", item.manager)
            case _:
                raise ValueError("item must be a ProjectMergeRequest or ProjectIssue")
        item_id = item.get_id()
        if item_id is None:
            raise ValueError("item must have an id")
        refreshed_item = manager.get(item_id)
        item.labels = refreshed_item.labels

    @staticmethod
    def add_label_with_note(
        item: ProjectMergeRequest | ProjectIssue,
        label: str,
    ) -> None:
        # item maybe stale, refresh it to reduce the possibility of labels overwriting
        GitLabApi.refresh_labels(item)

        labels = item.labels
        if label in labels:
            return
        labels.append(label)
        note_body = f"item has been marked as {label}. to remove say `/{label} cancel`"
        item.notes.create({"body": note_body})
        item.save()

    @staticmethod
    def remove_label(
        item: ProjectMergeRequest | ProjectIssue,
        label: str,
    ) -> None:
        # item maybe stale, refresh it to reduce the possibility of labels overwriting
        GitLabApi.refresh_labels(item)

        labels = item.labels
        if label not in labels:
            return
        labels.remove(label)
        item.save()

    @staticmethod
    def remove_labels(
        item: ProjectMergeRequest | ProjectIssue,
        labels: Iterable[str],
    ) -> None:
        # item maybe stale, refresh it to reduce the possibility of labels overwriting
        GitLabApi.refresh_labels(item)

        current_labels = set(item.labels)
        to_be_removed = set(labels) & current_labels

        if not to_be_removed:
            return
        item.labels = list(current_labels - to_be_removed)
        item.save()

    @staticmethod
    def close(item: ProjectIssue | ProjectMergeRequest) -> None:
        item.state_event = "close"
        item.save()

    def get_user(self, username: str) -> User | None:
        user = self.gl.users.list(search=username, page=1, per_page=1)
        if not user:
            logging.error(f"{username} user not found")
            return None
        return user[0]

    @retry(no_retry_exceptions=(PermanentProjectHookLookupError,))
    def get_project_hooks(self, repo_url: str) -> list[ProjectHook]:
        repo = repo_url.removeprefix(self.server).strip("/")
        # A failed project lookup must not look like an empty hook list: callers
        # would create every desired hook again during a GitLab API outage.
        try:
            p = self.gl.projects.get(repo)
            return p.hooks.list(per_page=100, get_all=True)
        except (GitlabGetError, GitlabListError) as e:
            if e.response_code not in {403, 404}:
                raise
            raise PermanentProjectHookLookupError(
                e.error_message,
                response_code=e.response_code,
                response_body=e.response_body,
            ) from e

    def create_project_hook(self, repo_url: str, data: Mapping) -> None:
        p = self.get_project(repo_url)
        if p is None:
            return
        url = data["job_url"]
        trigger = data["trigger"]
        hook = {
            "url": url,
            "enable_ssl_verification": 1,
            "note_events": int("note" in trigger),
            "push_events": int("push" in trigger),
            "merge_requests_events": int("mr" in trigger),
        }
        p.hooks.create(hook)

    def get_repository_tree(
        self,
        *,
        ref: str = "master",
        recursive: bool = False,
    ) -> list[dict]:
        """
        Get a list of repository files and directories in a project.

        :param ref: The name of a repository branch or tag or, if not given, the default branch.
        :param recursive: Boolean value used to get a recursive tree. Default is false.

        :return: list of tree objects
        """
        return cast(
            "list[dict]",
            self.project.repository_tree(
                ref=ref,
                recursive=recursive,
                pagination="keyset",
                per_page=MAX_PER_PAGE,
                get_all=True,
            ),
        )

    @staticmethod
    def get_raw_file(
        project: Project,
        path: str,
        ref: str,
    ) -> bytes:
        file_path = path.lstrip("/")
        return project.files.raw(
            file_path=file_path,
            ref=ref,
        )

    def get_file(
        self,
        path: str,
        ref: str = "master",
    ) -> bytes | None:
        """
        Get the raw content of a file in a project.

        :param path: The path to the file in the repository.
        :param ref: The name of branch, tag or commit.
        :return: The content of the file as bytes, or None if the file does not exist.
        """
        try:
            return self.get_raw_file(
                project=self.project,
                path=path,
                ref=ref,
            )
        except GitlabGetError:
            return None

    def is_last_action_by_team(
        self, mr: ProjectMergeRequest, team_usernames: set[str], hold_labels: list[str]
    ) -> bool:
        # what is the time of the last app-sre response?
        last_action_by_team = None
        # comments
        comments = self.get_merge_request_comments(mr)
        comments.sort(key=lambda c: datetime.fromisoformat(c.created_at), reverse=True)
        for comment in comments:
            username = comment.username
            if username == self.user.username:
                continue
            if username in team_usernames:
                last_action_by_team = datetime.fromisoformat(comment.created_at)
                break
        # labels
        label_events = mr.resourcelabelevents.list(get_all=True)
        for label in reversed(label_events):
            if label.action == "add" and label.label["name"] in hold_labels:
                username = label.user["username"]
                if username == self.user.username:
                    continue
                if username in team_usernames:
                    label_created_at = datetime.fromisoformat(label.created_at)
                    if not last_action_by_team:
                        last_action_by_team = label_created_at
                    else:
                        last_action_by_team = max(label_created_at, last_action_by_team)
                    break
        if not last_action_by_team:
            return False
        # possible responses from tenants (ignore the bot)
        last_action_not_by_team = None
        # commits
        commits = list(mr.commits())
        commits.sort(key=lambda c: datetime.fromisoformat(c.created_at), reverse=True)
        for commit in commits:
            last_action_not_by_team = datetime.fromisoformat(commit.created_at)
            break
        # comments
        for comment in comments:
            username = comment.username
            if username == self.user.username:
                continue
            if username not in team_usernames:
                last_action_not_by_team = datetime.fromisoformat(comment.created_at)
                break

        if not last_action_not_by_team:
            return True

        return last_action_not_by_team < last_action_by_team

    def is_assigned_by_team(
        self, mr: ProjectMergeRequest, team_usernames: set[str]
    ) -> bool:
        if not mr.assignee:
            return False
        last_assignment = self.last_assignment(mr)
        if last_assignment is None:
            return False
        return (
            last_assignment.author in team_usernames
            and mr.assignee["username"] == last_assignment.assignee
        )

    @staticmethod
    def last_assignment(mr: ProjectMergeRequest) -> Assignment | None:
        """
        Get the last assignment of a merge request.
        :param mr: merge request
        :return: tuple of author name and assignee name or None
        """
        body_format = "assigned to @"
        notes = mr.notes.list(sort="desc", order_by="created_at", iterator=True)
        return next(
            (
                Assignment(
                    author=note.author["username"],
                    assignee=note.body.removeprefix(body_format),
                )
                for note in notes
                if note.system and note.body.startswith(body_format)
            ),
            None,
        )

    def last_comment(
        self, mr: ProjectMergeRequest, exclude_bot: bool = True
    ) -> Comment | None:
        comments = self.get_merge_request_comments(mr)
        comments.sort(key=attrgetter("created_at"), reverse=True)
        return next(
            (
                comment
                for comment in comments
                if not (exclude_bot and comment.username == self.user.username)
            ),
            None,
        )

    def get_commit_sha(self, ref: str, repo_url: str) -> str:
        if not (project := self.get_project(repo_url)):
            raise ValueError(f"Project not found for repo_url: {repo_url}")
        commits = project.commits.list(ref_name=ref, per_page=1, page=1)
        return commits[0].id

    def repository_compare(
        self, repo_url: str, ref_from: str, ref_to: str
    ) -> list[dict[str, Any]]:
        if not (project := self.get_project(repo_url)):
            raise ValueError(f"Project not found for repo_url: {repo_url}")
        response: Any = project.repository_compare(ref_from, ref_to)
        return response.get("commits", [])

    def get_personal_access_tokens(self) -> list[PersonalAccessToken]:
        return self.gl.personal_access_tokens.list(get_all=True)

    @staticmethod
    def get_directory_contents(
        project: Project,
        ref: str | None = None,
        path: str | None = None,
    ) -> dict[str, bytes]:
        """
        Get the contents of a directory in a project.

        :param project: The project to get the contents from.
        :param ref: The commit SHA to download. A tag, branch reference, or SHA can be used. If not specified, defaults to the tip of the default branch.
        :param path: The subpath of the repository to download. If an empty string, defaults to the whole repository.
        :return: A dictionary with the file path as keys and the file content bytes as values.
        """
        archive = project.repository_archive(format="tar.gz", sha=ref, path=path)
        tar_bytes = io.BytesIO(archive)
        with tarfile.open(fileobj=tar_bytes, mode="r:gz") as tar:
            return {
                file_path: file.read()
                for member in tar.getmembers()
                if member.isfile()
                # skip leading prefix xxx/
                and (file_path := member.name.split("/", 1)[-1])
                and (file := tar.extractfile(member))
            }
