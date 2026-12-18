"""Tests for the gitlab-owners reconciliation service."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Self
from unittest.mock import MagicMock

import pytest
from qontract_utils.gitlab_api import GitlabGroupMember
from qontract_utils.vcs.models import (
    MergeRequest,
    MergeRequestNote,
    MergeRequestState,
    RepoOwners,
    RepoOwnersMap,
    RepoProjectMetadata,
)

from qontract_api.config import Settings
from qontract_api.integrations.gitlab_owners.domain import (
    ChangeReport,
    GitlabOwnersInstanceConfig,
    GitlabOwnersRepoConfig,
)
from qontract_api.integrations.gitlab_owners.report import format_report
from qontract_api.integrations.gitlab_owners.schemas import (
    GitlabOwnersActionAddLabel,
    GitlabOwnersActionCreateComment,
    GitlabOwnersActionDeleteComment,
    GitlabOwnersActionRemoveLabel,
)
from qontract_api.integrations.gitlab_owners.service import (
    APPROVED_LABEL,
    GitlabOwnersService,
)
from qontract_api.models import Secret, TaskStatus

NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
TOP_COMMIT = NOW
OLD = NOW - timedelta(hours=1)
BOT = "qontract-bot"
REPORT = "[OWNERS]"


class FakeVcsClient:
    """In-memory repository client that records mutations."""

    def __init__(
        self,
        *,
        owners: dict[str, RepoOwners] | None = None,
        merge_requests: list[MergeRequest] | None = None,
        commit_times: dict[int, datetime | None] | None = None,
        changed_paths: dict[int, list[str]] | None = None,
        changed_paths_error: Exception | None = None,
        notes: dict[int, list[MergeRequestNote]] | None = None,
        default_branch: str | None = "main",
        commit_sha: str | None = "abc123",
    ) -> None:
        self.owners = (
            {".": RepoOwners(approvers=["alice"])} if owners is None else owners
        )
        self.default_branch = default_branch
        self.commit_sha = commit_sha
        self.merge_requests = merge_requests or []
        self.commit_times = commit_times or {
            mr.iid: TOP_COMMIT for mr in self.merge_requests
        }
        self.changed_paths = changed_paths or {
            mr.iid: ["src/main.py"] for mr in self.merge_requests
        }
        self.changed_paths_error = changed_paths_error
        self.notes = notes or {}
        self.mutations: list[tuple[Any, ...]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def get_project_metadata(self) -> RepoProjectMetadata:
        return RepoProjectMetadata(
            id=1,
            path_with_namespace="group/project",
            default_branch=self.default_branch,
            web_url="https://gitlab.example.com/group/project",
        )

    def get_ref_commit_sha(self, ref: str) -> str:
        if self.commit_sha is None:
            raise ValueError(f"Ref {ref} has no commits")
        return self.commit_sha

    def get_owners_map(self, ref: str) -> RepoOwnersMap:  # ruff: ignore[unused-method-argument]
        return RepoOwnersMap(owners=self.owners)

    def current_username(self) -> str:
        return BOT

    def list_open_merge_requests(self) -> list[MergeRequest]:
        return self.merge_requests

    def get_latest_commit_created_at(self, iid: int) -> datetime | None:
        return self.commit_times.get(iid)

    def get_changed_paths(self, iid: int) -> list[str]:
        if self.changed_paths_error is not None:
            raise self.changed_paths_error
        return self.changed_paths.get(iid, [])

    def list_notes(self, iid: int) -> list[MergeRequestNote]:
        return self.notes.get(iid, [])

    def add_label(self, iid: int, label: str) -> None:
        self.mutations.append(("add_label", iid, label))

    def remove_label(self, iid: int, label: str) -> None:
        self.mutations.append(("remove_label", iid, label))

    def create_note(self, iid: int, body: str) -> None:
        self.mutations.append(("create_note", iid, body))

    def delete_note(self, iid: int, note_id: int) -> None:
        self.mutations.append(("delete_note", iid, note_id))


class FakeGitlabClient:
    """In-memory instance client for group lookups."""

    def __init__(
        self,
        *,
        groups: dict[str, list[str]] | None = None,
    ) -> None:
        self.groups = groups or {}
        self.group_member_calls: list[tuple[str, bool]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def group_exists(self, group_name: str) -> bool:
        return group_name in self.groups

    def get_group_members(
        self, group_name: str, *, use_cache: bool = True
    ) -> list[GitlabGroupMember]:
        self.group_member_calls.append((group_name, use_cache))
        return [
            GitlabGroupMember(
                id=index, username=username, name=username, access_level=30
            )
            for index, username in enumerate(self.groups.get(group_name, []), start=1)
        ]


def _mr(
    *,
    iid: int = 1,
    labels: list[str] | None = None,
) -> MergeRequest:
    return MergeRequest(
        iid=iid,
        title=f"MR {iid}",
        web_url=f"https://gitlab.example.com/group/project/-/mr/{iid}",
        labels=labels or [],
        author_username="author",
        description="",
        created_at=NOW,
        state=MergeRequestState.OPENED,
    )


def _note(
    *,
    note_id: int = 100,
    body: str = "/lgtm",
    username: str = "alice",
    created_at: datetime = OLD,
) -> MergeRequestNote:
    return MergeRequestNote(
        id=note_id,
        author_username=username,
        body=body,
        created_at=created_at,
    )


def _instance(*, persistent_lgtm: bool = False) -> GitlabOwnersInstanceConfig:
    return GitlabOwnersInstanceConfig(
        name="gitlab",
        url="https://gitlab.example.com",
        ssl_verify=True,
        token=Secret(secret_manager_url="vault", path="secret", field="token"),
        repos=[
            GitlabOwnersRepoConfig(
                url="https://gitlab.example.com/group/project",
                persistent_lgtm=persistent_lgtm,
            )
        ],
    )


def _service(
    vcs_client: FakeVcsClient,
    gitlab_client: FakeGitlabClient | None = None,
) -> GitlabOwnersService:
    secret_manager = MagicMock()
    secret_manager.read.return_value = "token"
    return GitlabOwnersService(
        secret_manager=secret_manager,
        cache=MagicMock(),
        settings=Settings(),
        vcs_client_factory=lambda **_: vcs_client,
        gitlab_client_factory=lambda **_: gitlab_client or FakeGitlabClient(),
    )


def test_approved_merge_request_adds_label() -> None:
    """A direct approver LGTM adds the approved label."""
    client = FakeVcsClient(
        merge_requests=[_mr()],
        notes={1: [_note(created_at=NOW + timedelta(minutes=1))]},
    )

    result = _service(client).reconcile([_instance()], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    assert result.actions == [
        GitlabOwnersActionAddLabel(
            repo_url="https://gitlab.example.com/group/project",
            merge_request_iid=1,
            label=APPROVED_LABEL,
        )
    ]
    assert client.mutations == [("add_label", 1, APPROVED_LABEL)]


def test_approved_merge_request_deletes_stale_report() -> None:
    """An approved MR still loses a report older than its latest commit."""
    client = FakeVcsClient(
        merge_requests=[_mr()],
        notes={
            1: [
                _note(
                    note_id=200,
                    body=f"{REPORT} stale",
                    username=BOT,
                    created_at=OLD,
                ),
                _note(
                    note_id=201,
                    body="/lgtm",
                    username="alice",
                    created_at=NOW + timedelta(minutes=1),
                ),
            ]
        },
    )

    result = _service(client).reconcile([_instance()], dry_run=False)

    assert isinstance(result.actions[0], GitlabOwnersActionDeleteComment)
    assert result.actions[0].note_id == 200
    assert isinstance(result.actions[1], GitlabOwnersActionAddLabel)
    assert ("delete_note", 1, 200) in client.mutations


def test_unapproved_merge_request_removes_label_and_comments() -> None:
    """An unapproved MR loses its label and gets the report comment."""
    client = FakeVcsClient(merge_requests=[_mr(labels=[APPROVED_LABEL])])

    result = _service(client).reconcile([_instance()], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    assert len(result.actions) == 2
    assert isinstance(result.actions[0], GitlabOwnersActionCreateComment)
    assert isinstance(result.actions[1], GitlabOwnersActionRemoveLabel)
    comment = result.actions[0]
    assert isinstance(comment, GitlabOwnersActionCreateComment)
    assert comment.body.startswith(REPORT)
    assert ("remove_label", 1, APPROVED_LABEL) in client.mutations
    assert any(mutation[0] == "create_note" for mutation in client.mutations)


def test_planning_error_removes_approval_label() -> None:
    """A planning failure must not leave a stale approval label."""
    client = FakeVcsClient(
        merge_requests=[_mr(labels=[APPROVED_LABEL])],
        changed_paths_error=ValueError("changes overflow"),
    )

    result = _service(client).reconcile([_instance()], dry_run=False)

    assert result.status == TaskStatus.FAILED
    assert "changes overflow" in result.errors[0]
    assert result.actions == [
        GitlabOwnersActionRemoveLabel(
            repo_url="https://gitlab.example.com/group/project",
            merge_request_iid=1,
            label=APPROVED_LABEL,
        )
    ]
    assert client.mutations == [("remove_label", 1, APPROVED_LABEL)]


def test_planning_error_dry_run_plans_label_removal() -> None:
    """A dry run shows the fail-closed label removal without mutating GitLab."""
    client = FakeVcsClient(
        merge_requests=[_mr(labels=[APPROVED_LABEL])],
        changed_paths_error=ValueError("changes overflow"),
    )

    result = _service(client).reconcile([_instance()], dry_run=True)

    assert result.status == TaskStatus.FAILED
    assert result.actions == [
        GitlabOwnersActionRemoveLabel(
            repo_url="https://gitlab.example.com/group/project",
            merge_request_iid=1,
            label=APPROVED_LABEL,
        )
    ]
    assert result.applied_actions == []
    assert client.mutations == []


def test_planning_error_without_label_plans_no_action() -> None:
    """An unlabelled MR needs no fail-closed mutation after a planning error."""
    client = FakeVcsClient(
        merge_requests=[_mr()],
        changed_paths_error=ValueError("changes overflow"),
    )

    result = _service(client).reconcile([_instance()], dry_run=False)

    assert result.status == TaskStatus.FAILED
    assert result.actions == []
    assert client.mutations == []


def test_identical_current_report_comment_is_not_duplicated() -> None:
    """An up-to-date bot report suppresses a new comment."""
    report = format_report({
        "src/main.py": ChangeReport(
            approvers=["alice"],
            closest_approvers=["alice"],
            reviewers=[],
            closest_reviewers=[],
        )
    })
    client = FakeVcsClient(
        merge_requests=[_mr(labels=[APPROVED_LABEL])],
        notes={
            1: [
                _note(
                    note_id=200,
                    body=report,
                    username=BOT,
                    created_at=NOW + timedelta(minutes=1),
                )
            ]
        },
    )

    result = _service(client).reconcile([_instance()], dry_run=False)

    assert result.actions == [
        GitlabOwnersActionRemoveLabel(
            repo_url="https://gitlab.example.com/group/project",
            merge_request_iid=1,
            label=APPROVED_LABEL,
        )
    ]
    assert not any(mutation[0] == "create_note" for mutation in client.mutations)


def test_stale_report_comment_is_deleted_and_replaced() -> None:
    """A bot report older than the top commit is deleted and recreated."""
    client = FakeVcsClient(
        merge_requests=[_mr(labels=[APPROVED_LABEL])],
        notes={
            1: [
                _note(note_id=200, body=f"{REPORT} stale", username=BOT, created_at=OLD)
            ]
        },
    )

    result = _service(client).reconcile([_instance()], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    assert isinstance(result.actions[0], GitlabOwnersActionDeleteComment)
    assert result.actions[0].note_id == 200
    assert ("delete_note", 1, 200) in client.mutations
    assert any(
        mutation[0] == "create_note" and mutation[1] == 1
        for mutation in client.mutations
    )


def test_persistent_lgtm_counts_old_comments() -> None:
    """persistentLgtm accepts LGTMs made before the top commit."""
    client = FakeVcsClient(merge_requests=[_mr()], notes={1: [_note(created_at=OLD)]})

    result = _service(client).reconcile(
        [_instance(persistent_lgtm=True)], dry_run=False
    )

    assert isinstance(result.actions[0], GitlabOwnersActionAddLabel)


def test_group_member_lgtm_approves() -> None:
    """An LGTM from a member of an approver group approves the change."""
    client = FakeVcsClient(
        owners={".": RepoOwners(approvers=["team"])},
        merge_requests=[_mr()],
        notes={1: [_note(username="alice", created_at=NOW + timedelta(minutes=1))]},
    )
    gitlab = FakeGitlabClient(groups={"team": ["alice"]})

    result = _service(client, gitlab).reconcile([_instance()], dry_run=False)

    assert isinstance(result.actions[0], GitlabOwnersActionAddLabel)


def test_missing_owners_skips_approval() -> None:
    """A path without owners cannot be approved and produces no comment."""
    client = FakeVcsClient(
        owners={},
        merge_requests=[_mr()],
        notes={1: [_note(created_at=NOW + timedelta(minutes=1))]},
    )

    result = _service(client).reconcile([_instance()], dry_run=False)

    assert result.actions == []
    assert client.mutations == []


def test_merge_request_with_no_changed_paths_is_not_approved() -> None:
    """An empty change map is never approved, matching the legacy integration."""
    client = FakeVcsClient(
        merge_requests=[_mr(labels=[APPROVED_LABEL])],
        changed_paths={1: []},
        notes={1: [_note(created_at=NOW + timedelta(minutes=1))]},
    )

    result = _service(client).reconcile([_instance()], dry_run=False)

    assert result.actions == [
        GitlabOwnersActionRemoveLabel(
            repo_url="https://gitlab.example.com/group/project",
            merge_request_iid=1,
            label=APPROVED_LABEL,
        )
    ]
    assert client.mutations == [("remove_label", 1, APPROVED_LABEL)]


def test_merge_request_without_commits_is_skipped() -> None:
    """An MR with no commits is skipped entirely."""
    client = FakeVcsClient(
        merge_requests=[_mr(labels=[APPROVED_LABEL])],
        commit_times={1: None},
    )

    result = _service(client).reconcile([_instance()], dry_run=False)

    assert result.actions == []
    assert client.mutations == []


def test_dry_run_reports_actions_without_applying() -> None:
    """Dry run computes the same actions and performs no mutations."""
    client = FakeVcsClient(merge_requests=[_mr(labels=[APPROVED_LABEL])])

    result = _service(client).reconcile([_instance()], dry_run=True)

    assert result.actions
    assert result.applied_actions == []
    assert client.mutations == []


def test_instance_setup_error_retains_previous_actions() -> None:
    """A later instance failing setup must not discard earlier work."""
    healthy = FakeVcsClient(merge_requests=[_mr()], notes={1: [_note(created_at=NOW)]})
    secret_manager = MagicMock()
    secret_manager.read.side_effect = ["token", RuntimeError("secret boom")]
    service = GitlabOwnersService(
        secret_manager=secret_manager,
        cache=MagicMock(),
        settings=Settings(),
        vcs_client_factory=lambda **_: healthy,
        gitlab_client_factory=lambda **_: FakeGitlabClient(),
    )
    instances = [
        _instance(),
        _instance().model_copy(update={"name": "gitlab-2"}),
    ]

    result = service.reconcile(instances, dry_run=False)

    assert result.status == TaskStatus.FAILED
    assert len(result.errors) == 1
    assert "secret boom" in result.errors[0]
    assert isinstance(result.actions[0], GitlabOwnersActionAddLabel)
    assert result.applied_count == 1


def test_repo_error_is_isolated() -> None:
    """A failing repo is recorded without stopping later repos."""
    failing = MagicMock()
    failing.__enter__.return_value = failing
    failing.get_project_metadata.side_effect = RuntimeError("boom")

    healthy = FakeVcsClient(merge_requests=[_mr()], notes={1: [_note(created_at=NOW)]})
    clients = iter([failing, healthy])

    secret_manager = MagicMock()
    secret_manager.read.return_value = "token"
    service = GitlabOwnersService(
        secret_manager=secret_manager,
        cache=MagicMock(),
        settings=Settings(),
        vcs_client_factory=lambda **_: next(clients),
        gitlab_client_factory=lambda **_: FakeGitlabClient(),
    )
    instance = GitlabOwnersInstanceConfig(
        name="gitlab",
        url="https://gitlab.example.com",
        token=Secret(secret_manager_url="vault", path="secret", field="token"),
        repos=[
            GitlabOwnersRepoConfig(url="https://gitlab.example.com/group/broken"),
            GitlabOwnersRepoConfig(url="https://gitlab.example.com/group/project"),
        ],
    )

    result = service.reconcile([instance], dry_run=False)

    assert result.status == TaskStatus.FAILED
    assert len(result.errors) == 1
    assert "boom" in result.errors[0]
    assert isinstance(result.actions[0], GitlabOwnersActionAddLabel)


def test_repo_url_must_match_instance_origin() -> None:
    """A repository on another origin must not receive the instance token."""
    vcs_client_factory = MagicMock(return_value=FakeVcsClient())
    secret_manager = MagicMock()
    secret_manager.read.return_value = "token"
    service = GitlabOwnersService(
        secret_manager=secret_manager,
        cache=MagicMock(),
        settings=Settings(),
        vcs_client_factory=vcs_client_factory,
        gitlab_client_factory=lambda **_: FakeGitlabClient(),
    )
    instance = GitlabOwnersInstanceConfig(
        name="gitlab",
        url="https://gitlab.example.com",
        token=Secret(secret_manager_url="vault", path="secret", field="token"),
        repos=[
            GitlabOwnersRepoConfig(url="https://gitlab.attacker.example/group/project")
        ],
    )

    result = service.reconcile([instance], dry_run=False)

    vcs_client_factory.assert_not_called()
    assert result.status == TaskStatus.FAILED
    assert "origin" in result.errors[0]


@pytest.mark.parametrize(
    ("instance_url", "repo_url"),
    [
        ("https://gitlab.example.com", "https://gitlab.example.com:443/group/project"),
        ("http://localhost", "http://localhost:80/group/project"),
    ],
)
def test_repo_url_with_explicit_default_port_matches_instance(
    instance_url: str,
    repo_url: str,
) -> None:
    """An explicit default port is the same origin as an omitted port."""
    instance = _instance().model_copy(
        update={
            "url": instance_url,
            "repos": [GitlabOwnersRepoConfig(url=repo_url)],
        }
    )
    client = FakeVcsClient(merge_requests=[_mr(labels=[APPROVED_LABEL])])

    result = _service(client).reconcile([instance], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    assert ("remove_label", 1, APPROVED_LABEL) in client.mutations


def test_invalid_repo_url_does_not_abort_valid_repositories() -> None:
    """A malformed repository URL is isolated to that repository."""
    instance = _instance().model_copy(
        update={
            "repos": [
                GitlabOwnersRepoConfig(
                    url="https://gitlab.example.com:bad/group/project"
                ),
                GitlabOwnersRepoConfig(url="https://gitlab.example.com/group/project"),
            ]
        }
    )
    client = FakeVcsClient(merge_requests=[_mr(labels=[APPROVED_LABEL])])

    result = _service(client).reconcile([instance], dry_run=False)

    assert result.status == TaskStatus.FAILED
    assert any("bad" in error or "origin" in error for error in result.errors)
    assert any(
        isinstance(action, GitlabOwnersActionRemoveLabel) for action in result.actions
    )
    assert ("remove_label", 1, APPROVED_LABEL) in client.mutations


def test_group_membership_is_read_once_per_mr() -> None:
    """A group is read once while evaluating one merge request."""
    client = FakeVcsClient(
        owners={".": RepoOwners(approvers=["team"])},
        merge_requests=[_mr()],
        changed_paths={1: ["a.txt", "b.txt"]},
        notes={1: [_note(username="bob", created_at=NOW + timedelta(minutes=1))]},
    )
    gitlab = FakeGitlabClient(groups={"team": ["alice"]})

    _service(client, gitlab).reconcile([_instance()], dry_run=False)

    assert gitlab.group_member_calls == [("team", False)]


def test_repository_without_default_branch_is_skipped() -> None:
    """Archived and empty repositories are skipped without failing the task."""
    client = FakeVcsClient(
        merge_requests=[_mr()],
        default_branch=None,
    )

    result = _service(client).reconcile([_instance()], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    assert result.actions == []
    assert result.applied_count == 0
    assert result.errors == []
    assert client.mutations == []


def test_repository_without_commits_is_skipped() -> None:
    """An initialized repository with no commits is skipped without failing."""
    client = FakeVcsClient(
        merge_requests=[_mr()],
        commit_sha=None,
    )

    result = _service(client).reconcile([_instance()], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    assert result.actions == []
    assert result.applied_count == 0
    assert result.errors == []
    assert client.mutations == []
