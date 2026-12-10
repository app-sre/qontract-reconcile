from __future__ import annotations

import io
import os
import tarfile
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, create_autospec

import pytest
from gitlab.const import PipelineStatus
from gitlab.exceptions import GitlabGetError, GitlabListError
from gitlab.v4.objects import (
    CurrentUser,
    Group,
    GroupManager,
    GroupMember,
    GroupMemberManager,
    GroupProject,
    GroupProjectManager,
    PersonalAccessToken,
    PersonalAccessTokenManager,
    Project,
    ProjectFileManager,
    ProjectIssue,
    ProjectIssueManager,
    ProjectIssueNoteManager,
    ProjectLabel,
    ProjectLabelManager,
    ProjectManager,
    ProjectMemberAll,
    ProjectMemberAllManager,
    ProjectMergeRequest,
    ProjectMergeRequestApproval,
    ProjectMergeRequestApprovalManager,
    ProjectMergeRequestManager,
    ProjectMergeRequestNote,
    ProjectMergeRequestNoteManager,
    ProjectMergeRequestPipeline,
    ProjectMergeRequestPipelineManager,
    ProjectMergeRequestResourceLabelEvent,
    ProjectMergeRequestResourceLabelEventManager,
)
from requests.exceptions import ConnectTimeout

from reconcile.utils.gitlab_api import (
    Assignment,
    Comment,
    GitLabApi,
    PermanentProjectHookLookupError,
    usable_sha_status,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pytest_mock import MockerFixture


def test_gitlab_client_timeout(mocker: MockerFixture, patch_sleep: None) -> None:
    secret_reader_mock = mocker.patch(
        "reconcile.utils.gitlab_api.SecretReader", autospec=True
    )
    secret_reader_mock.return_value.read.return_value = "0000000"

    instance = {
        "url": "http://198.18.0.1",  # Non routable ip address
        "token": "non-existent-token",
        "sslVerify": False,
    }

    with pytest.raises(ConnectTimeout):
        GitLabApi(instance, timeout=0.1)


@pytest.fixture
def instance() -> dict:
    return {
        "url": "http://some-url",
        "token": "some-token",
        "sslVerify": False,
    }


@pytest.fixture
def mocked_gl(mocker: MockerFixture) -> Mock:
    mocked_gl = mocker.patch(
        "reconcile.utils.gitlab_api.Gitlab", autospec=True
    ).return_value
    mocked_gl.user = create_autospec(CurrentUser)
    mocked_gl.projects = create_autospec(ProjectManager)
    mocked_gl.groups = create_autospec(GroupManager)
    mocked_gl.personal_access_tokens = create_autospec(PersonalAccessTokenManager)
    mocker.patch("reconcile.utils.gitlab_api.SecretReader", autospec=True)
    return mocked_gl


@pytest.fixture
def mocked_gitlab_api(
    instance: Mapping,
    mocked_gl: Mock,
) -> GitLabApi:
    """creates a gitlab api instance where the internal gitlab client
    is replaced with a mock"""
    return GitLabApi(instance, project_id=1)


def test_get_project_hooks_fails_closed_when_project_lookup_is_degraded(
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
    patch_sleep: None,
) -> None:
    mocked_gl.projects.get.reset_mock()
    mocked_gl.projects.get.side_effect = GitlabGetError(
        "too many requests", response_code=429
    )

    with pytest.raises(GitlabGetError, match="too many requests"):
        mocked_gitlab_api.get_project_hooks("http://some-url/group/project")
    assert mocked_gl.projects.get.call_count == 3


@pytest.mark.parametrize("response_code", [403, 404])
def test_get_project_hooks_does_not_retry_permanent_lookup_errors(
    response_code: int,
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
    patch_sleep: None,
) -> None:
    mocked_gl.projects.get.reset_mock()
    mocked_gl.projects.get.side_effect = GitlabGetError(
        "project unavailable", response_code=response_code
    )

    with pytest.raises(PermanentProjectHookLookupError) as exc_info:
        mocked_gitlab_api.get_project_hooks("http://some-url/group/project")

    assert exc_info.value.response_code == response_code
    mocked_gl.projects.get.assert_called_once()


@pytest.mark.parametrize("response_code", [403, 404])
def test_get_project_hooks_does_not_retry_permanent_list_errors(
    response_code: int,
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
    patch_sleep: None,
) -> None:
    mocked_gl.projects.get.reset_mock()
    hooks_list = mocked_gl.projects.get.return_value.hooks.list
    hooks_list.side_effect = GitlabListError(
        "hooks unavailable", response_code=response_code
    )

    with pytest.raises(PermanentProjectHookLookupError) as exc_info:
        mocked_gitlab_api.get_project_hooks("http://some-url/group/project")

    assert exc_info.value.response_code == response_code
    mocked_gl.projects.get.assert_called_once()
    hooks_list.assert_called_once()


def test_gitlab_api_init(
    instance: Mapping,
    mocker: MockerFixture,
) -> None:
    """Test that the GitLabApi class is initialized correctly"""
    mocked_gitlab = mocker.patch("reconcile.utils.gitlab_api.Gitlab", autospec=True)
    mocked_user = create_autospec(CurrentUser)
    mocked_gitlab.return_value.user = mocked_user
    mocked_project_manager = create_autospec(ProjectManager)
    mocked_gitlab.return_value.projects = mocked_project_manager
    mocked_secret_reader = mocker.patch(
        "reconcile.utils.gitlab_api.SecretReader", autospec=True
    )
    mocked_secret_reader.return_value.read.return_value = "private-token"
    mocked_gitlab_request = mocker.patch("reconcile.utils.gitlab_api.gitlab_request")
    mocked_session = mocker.patch(
        "reconcile.utils.gitlab_api.InstrumentedSession", autospec=True
    )
    mocker.patch.dict(os.environ, {"INTEGRATION_NAME": "test-gitlab"})

    gitlab_api = GitLabApi(instance, project_id=1)

    mocked_gitlab.assert_called_once_with(
        instance["url"],
        private_token="private-token",
        ssl_verify=False,
        timeout=120,
        session=mocked_session.return_value,
        per_page=100,
        pagination="keyset",
    )
    assert gitlab_api.server == instance["url"]
    assert gitlab_api.ssl_verify is False
    assert gitlab_api.session == mocked_session.return_value
    assert gitlab_api.gl == mocked_gitlab.return_value
    assert gitlab_api.user == mocked_user
    assert gitlab_api.project == mocked_project_manager.get.return_value
    mocked_secret_reader.assert_called_once_with(settings=None)
    mocked_secret_reader.return_value.read.assert_called_once_with("some-token")
    mocked_session.assert_called_once_with(mocked_gitlab_request.labels.return_value)
    mocked_gitlab_request.labels.assert_called_once_with(integration="test-gitlab")


def test_remove_label_from_merge_request() -> None:
    expected_label = "a"
    to_be_removed_label = "b"
    current_labels = [expected_label, to_be_removed_label]
    mr = create_autospec(ProjectMergeRequest)
    mr.manager = create_autospec(ProjectMergeRequestManager)
    mr.manager.get.return_value = mr
    mr.labels = current_labels

    GitLabApi.remove_label(mr, to_be_removed_label)

    assert mr.labels == [expected_label]
    mr.save.assert_called_once()


def test_remove_label_from_issue() -> None:
    expected_label = "a"
    to_be_removed_label = "b"
    current_labels = [expected_label, to_be_removed_label]
    issue = create_autospec(ProjectIssue)
    issue.manager = create_autospec(ProjectIssueManager)
    issue.manager.get.return_value = issue
    issue.labels = current_labels

    GitLabApi.remove_label(issue, to_be_removed_label)

    assert issue.labels == [expected_label]
    issue.save.assert_called_once()


def test_remove_labels_from_merge_request() -> None:
    expected_label = "a"
    to_be_removed_label = "b"
    current_labels = [expected_label, to_be_removed_label]
    mr = create_autospec(ProjectMergeRequest)
    mr.manager = create_autospec(ProjectMergeRequestManager)
    mr.manager.get.return_value = mr
    mr.labels = current_labels

    GitLabApi.remove_labels(mr, [to_be_removed_label])

    assert mr.labels == [expected_label]
    mr.save.assert_called_once()


def test_remove_labels_from_issue() -> None:
    expected_label = "a"
    to_be_removed_label = "b"
    current_labels = [expected_label, to_be_removed_label]
    issue = create_autospec(ProjectIssue)
    issue.manager = create_autospec(ProjectIssueManager)
    issue.manager.get.return_value = issue
    issue.labels = current_labels

    GitLabApi.remove_labels(issue, [to_be_removed_label])

    assert issue.labels == [expected_label]
    issue.save.assert_called_once()


def test_add_label_with_note_to_merge_request() -> None:
    existing_label = "a"
    new_label = "b"
    mr = create_autospec(ProjectMergeRequest)
    mr.manager = create_autospec(ProjectMergeRequestManager)
    mr.manager.get.return_value = mr
    mr.labels = [existing_label]
    mr.notes = create_autospec(ProjectMergeRequestNoteManager)

    GitLabApi.add_label_with_note(mr, new_label)

    assert mr.labels == [existing_label, new_label]
    mr.notes.create.assert_called_once_with({
        "body": f"item has been marked as {new_label}. "
        f"to remove say `/{new_label} cancel`",
    })
    mr.save.assert_called_once()


def test_add_label_with_note_to_issue() -> None:
    existing_label = "a"
    new_label = "b"
    issue = create_autospec(ProjectIssue)
    issue.manager = create_autospec(ProjectIssueManager)
    issue.manager.get.return_value = issue
    issue.labels = [existing_label]
    issue.notes = create_autospec(ProjectIssueNoteManager)

    GitLabApi.add_label_with_note(issue, new_label)

    assert issue.labels == [existing_label, new_label]
    issue.notes.create.assert_called_once_with({
        "body": f"item has been marked as {new_label}. "
        f"to remove say `/{new_label} cancel`",
    })
    issue.save.assert_called_once()


def test_add_label_to_merge_request() -> None:
    existing_label = "a"
    new_label = "b"
    mr = create_autospec(ProjectMergeRequest)
    mr.manager = create_autospec(ProjectMergeRequestManager)
    mr.manager.get.return_value = mr
    mr.labels = [existing_label]

    GitLabApi.add_label_to_merge_request(mr, new_label)

    assert mr.labels == [existing_label, new_label]
    mr.save.assert_called_once()


def test_add_labels_to_merge_request() -> None:
    existing_label = "a"
    new_label = "b"
    mr = create_autospec(ProjectMergeRequest)
    mr.manager = create_autospec(ProjectMergeRequestManager)
    mr.manager.get.return_value = mr
    mr.labels = [existing_label]

    GitLabApi.add_labels_to_merge_request(mr, [new_label])

    assert mr.labels == [existing_label, new_label]
    mr.save.assert_called_once()


def test_set_labels_on_merge_request() -> None:
    existing_label = "a"
    new_label = "b"
    extra_existing_label = "c"
    refreshed_mr = create_autospec(ProjectMergeRequest)
    refreshed_mr.labels = [existing_label, extra_existing_label]
    mr = create_autospec(ProjectMergeRequest)
    mr.labels = [existing_label]
    mr.manager = create_autospec(ProjectMergeRequestManager)
    mr.manager.get.return_value = refreshed_mr

    GitLabApi.set_labels_on_merge_request(mr, [new_label])

    assert set(mr.labels) == {extra_existing_label, new_label}
    mr.save.assert_called_once()


def test_add_comment_to_merge_request() -> None:
    mr = create_autospec(ProjectMergeRequest)
    mr.notes = create_autospec(ProjectMergeRequestNoteManager)
    body = "some body"

    GitLabApi.add_comment_to_merge_request(mr, body)

    mr.notes.create.assert_called_once_with({
        "body": body,
    })


def test_upsert_merge_request_comment_preserves_note(
    mocked_gitlab_api: GitLabApi,
) -> None:
    mocked_gitlab_api.user.username = "bot"
    mr = create_autospec(ProjectMergeRequest)
    mr.notes = create_autospec(ProjectMergeRequestNoteManager)

    def make_note(note_id: int, username: str) -> Mock:
        note = create_autospec(ProjectMergeRequestNote)
        note.id = note_id
        note.author = {"username": username}
        note.system = False
        note.body = "Coverage\n\nOriginal"
        note.created_at = f"2026-01-0{note_id}T00:00:00Z"
        return note

    other_author = make_note(1, "reviewer")
    original_note = make_note(2, "bot")
    newer_note = make_note(3, "bot")
    mr.notes.list.return_value = [newer_note, original_note, other_author]

    mocked_gitlab_api.upsert_merge_request_comment(
        mr, "Coverage", "Coverage\n\nUpdated"
    )
    mocked_gitlab_api.upsert_merge_request_comment(
        mr, "Coverage", "Coverage\n\nUpdated\n"
    )

    assert original_note.body == "Coverage\n\nUpdated"
    original_note.save.assert_called_once_with()
    other_author.save.assert_not_called()
    newer_note.save.assert_not_called()
    mr.notes.create.assert_not_called()


def test_get_merge_request_comments() -> None:
    mr = create_autospec(ProjectMergeRequest)
    mr.author = {"username": "author_a"}
    mr.description = "description"
    mr.created_at = "2023-01-01T00:00:00Z"
    mr.notes = create_autospec(ProjectMergeRequestNoteManager)
    note = create_autospec(ProjectMergeRequestNote)
    note.author = {"username": "author_b"}
    note.body = "body"
    note.created_at = "2023-01-02T00:00:00Z"
    note.id = 2
    note.system = False
    mr.notes.list.return_value = [note]
    mr.approvals = create_autospec(ProjectMergeRequestApprovalManager)
    approvals = create_autospec(ProjectMergeRequestApproval)
    approvals.approved_by = [
        {
            "user": {"id": 3, "username": "author_c"},
            "approved_at": "2023-01-03T00:00:00Z",
        },
    ]
    mr.approvals.get.return_value = approvals

    comments = GitLabApi.get_merge_request_comments(mr, True, True, "/sup")

    expected_comments = [
        Comment(
            username="author_a",
            body="description",
            created_at="2023-01-01T00:00:00Z",
            id=0,
        ),
        Comment(
            username="author_c",
            body="/sup",
            created_at="2023-01-03T00:00:00Z",
            id=3,
        ),
        Comment(
            username="author_b",
            body="body",
            created_at="2023-01-02T00:00:00Z",
            id=2,
            note=note,
        ),
    ]
    assert comments == expected_comments
    mr.notes.list.assert_called_once_with(iterator=True)
    mr.approvals.get.assert_called_once()


def test_delete_comment() -> None:
    note = create_autospec(ProjectMergeRequestNote)

    GitLabApi.delete_comment(note)

    note.delete.assert_called_once_with()


def test_delete_merge_request_comments(
    instance: dict,
    mocked_gitlab_api: GitLabApi,
) -> None:
    mocked_gitlab_api.user.username = "author"
    mr = create_autospec(ProjectMergeRequest)
    mr.notes = create_autospec(ProjectMergeRequestNoteManager)

    note = create_autospec(ProjectMergeRequestNote)
    note.author = {"username": "author"}
    note.body = "body abc"
    note.created_at = "2023-01-02T00:00:00Z"
    note.id = 2
    note.system = False

    mr.notes.list.return_value = [note]

    mocked_gitlab_api.delete_merge_request_comments(mr, "body")

    note.delete.assert_called_once_with()


def test_get_project_labels(
    mocked_gitlab_api: GitLabApi,
) -> None:
    label = create_autospec(ProjectLabel)
    label.name = "a"
    project = create_autospec(Project)
    project.labels = create_autospec(ProjectLabelManager)
    project.labels.list.return_value = [label]

    mocked_gitlab_api.project = project

    labels = mocked_gitlab_api.get_project_labels()

    assert labels == {"a"}
    project.labels.list.assert_called_once_with(iterator=True)


def test_get_merge_request_changed_paths() -> None:
    mr = create_autospec(ProjectMergeRequest)
    mr.changes.return_value = {
        "changes": [
            {
                "old_path": "path",
                "new_path": "path",
            }
        ]
    }

    paths = GitLabApi.get_merge_request_changed_paths(mr)

    assert paths == ["path"]


def test_get_merge_request_author_username() -> None:
    mr = create_autospec(ProjectMergeRequest)
    mr.author = {"username": "author_a"}

    username = GitLabApi.get_merge_request_author_username(mr)

    assert username == "author_a"


def test_mr_exist(
    instance: dict,
    mocked_gitlab_api: GitLabApi,
) -> None:
    project = create_autospec(Project)
    project.mergerequests = create_autospec(ProjectMergeRequestManager)
    mr = create_autospec(ProjectMergeRequest, title="title")
    project.mergerequests.list.return_value = [mr]
    mocked_gitlab_api.project = project

    exists = mocked_gitlab_api.mr_exists("title")

    assert exists is True


def test_refresh_labels_for_merge_request() -> None:
    manager = create_autospec(ProjectMergeRequestManager)

    mr = create_autospec(ProjectMergeRequest)
    mr.get_id.return_value = 1
    mr.labels = ["existing_label"]
    mr.manager = manager

    refreshed_mr = create_autospec(ProjectMergeRequest)
    refreshed_mr.labels = ["existing_label", "new_label"]

    manager.get.return_value = refreshed_mr

    GitLabApi.refresh_labels(mr)

    assert mr.labels == ["existing_label", "new_label"]
    manager.get.assert_called_once_with(1)


def test_refresh_labels_for_issue() -> None:
    manager = create_autospec(ProjectIssueManager)

    issue = create_autospec(ProjectIssue)
    issue.get_id.return_value = 1
    issue.labels = ["existing_label"]
    issue.manager = manager

    refreshed_issue = create_autospec(ProjectIssue)
    refreshed_issue.labels = ["existing_label", "new_label"]

    manager.get.return_value = refreshed_issue

    GitLabApi.refresh_labels(issue)

    assert issue.labels == ["existing_label", "new_label"]
    manager.get.assert_called_once_with(1)


def test_get_group_members(
    mocked_gl: Any,
    mocked_gitlab_api: GitLabApi,
) -> None:
    user = create_autospec(
        GroupMember,
        username="small",
        access_level=50,
        id="123",
    )
    # group bots should be ignored
    group_bot = create_autospec(
        GroupMember,
        username="group_123_bot_deadbeef",
        access_level=50,
        id="121",
    )
    group = create_autospec(Group)
    group.members = create_autospec(GroupMemberManager)
    group.members.list.return_value = [user, group_bot]

    groups = create_autospec(GroupManager)
    groups.get.return_value = group
    mocked_gl.groups = groups

    assert mocked_gitlab_api.get_group_members(group) == [user]
    group.members.list.assert_called_once_with(iterator=True)


def test_get_project_maintainers(
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
) -> None:
    mocked_project = mocked_gl.projects.get.return_value
    mocked_project.members_all = create_autospec(ProjectMemberAllManager)
    member = create_autospec(
        ProjectMemberAll,
        id="1",
        username="m",
        access_level=40,
    )
    mocked_project.members_all.list.return_value = [member]
    query = {
        "user_ids": "1",
    }

    result = mocked_gitlab_api.get_project_maintainers(query=query)

    assert result == ["m"]
    mocked_project.members_all.list.assert_called_once_with(
        iterator=True,
        query_parameters=query,
    )


def test_get_app_sre_group_users(
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
) -> None:
    mocked_group = mocked_gl.groups.get.return_value
    mocked_group.members = create_autospec(GroupMemberManager)
    expected_members = [
        create_autospec(GroupMember, id="1", username="m1"),
    ]
    mocked_group.members.list.return_value = expected_members

    members = mocked_gitlab_api.get_app_sre_group_users()

    assert members == expected_members
    mocked_gl.groups.get.assert_called_once_with("app-sre")
    mocked_group.members.list.assert_called_once_with(get_all=True)


def test_get_group_id_and_projects(
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
) -> None:
    group = create_autospec(Group, id="1")
    mocked_gl.groups.get.return_value = group
    group.projects = create_autospec(GroupProjectManager)
    project = create_autospec(GroupProject)
    project.name = "project_name"
    group.projects.list.return_value = [project]

    group_id, project_names = mocked_gitlab_api.get_group_id_and_projects("group_name")

    assert group_id == "1"
    assert project_names == {"project_name"}


def test_get_issues(
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
) -> None:
    project = mocked_gl.projects.get.return_value
    project.issues = create_autospec(ProjectIssueManager)
    expected_issue = create_autospec(ProjectIssue)
    project.issues.list.return_value = [expected_issue]

    issue = mocked_gitlab_api.get_issues(state="opened")

    assert issue == [expected_issue]
    project.issues.list.assert_called_once_with(state="opened", get_all=True)


def test_get_merge_requests(
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
) -> None:
    project = mocked_gl.projects.get.return_value
    project.mergerequests = create_autospec(ProjectMergeRequestManager)
    expected_mr = create_autospec(ProjectMergeRequest)
    project.mergerequests.list.return_value = [expected_mr]

    mr = mocked_gitlab_api.get_merge_requests(state="opened")

    assert mr == [expected_mr]
    project.mergerequests.list.assert_called_once_with(state="opened", get_all=True)


def test_get_merge_request_label_events() -> None:
    mr = create_autospec(ProjectMergeRequest)
    mr.resourcelabelevents = create_autospec(
        ProjectMergeRequestResourceLabelEventManager
    )
    expected_event = create_autospec(ProjectMergeRequestResourceLabelEvent)
    mr.resourcelabelevents.list.return_value = [expected_event]

    events = GitLabApi.get_merge_request_label_events(mr)

    assert events == [expected_event]
    mr.resourcelabelevents.list.assert_called_once_with(get_all=True)


def test_get_merge_request_pipelines() -> None:
    mr = create_autospec(ProjectMergeRequest)
    mr.pipelines = create_autospec(ProjectMergeRequestPipelineManager)

    pipeline_1 = create_autospec(
        ProjectMergeRequestPipeline,
        id=1,
        created_at="2025-01-01T00:00:00Z",
    )
    pipeline_2 = create_autospec(
        ProjectMergeRequestPipeline,
        id=2,
        created_at="2025-01-02T00:00:00Z",
    )

    mr.pipelines.list.return_value = [pipeline_1, pipeline_2]

    pipelines = GitLabApi.get_merge_request_pipelines(mr)

    assert pipelines == [pipeline_2, pipeline_1]
    mr.pipelines.list.assert_called_once_with(iterator=True)


def test_get_repository_tree_as_git_cli_interface(
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
) -> None:
    project = mocked_gl.projects.get.return_value
    expected_result = [
        {
            "id": "a1e8f8d745cc87e3a9248358d9352bb7f9a0aeba",
            "name": "html",
            "type": "tree",
            "path": "files/html",
            "mode": "040000",
        }
    ]
    project.repository_tree.return_value = expected_result

    result = mocked_gitlab_api.get_repository_tree(
        ref="main",
        recursive=True,
    )

    assert result == expected_result
    project.repository_tree.assert_called_once_with(
        ref="main",
        recursive=True,
        pagination="keyset",
        per_page=100,
        get_all=True,
    )


def test_is_last_action_by_team_handles_non_utc_commit_timezone(
    mocked_gitlab_api: GitLabApi,
) -> None:
    """Commit timestamps carry the committer's local UTC offset (e.g. +10:00),
    while comment timestamps from the GitLab API are always UTC ("Z"). Comparing
    the raw ISO-8601 strings instead of parsed datetimes can flip the ordering."""
    mocked_gitlab_api.user.username = "devtools-bot"

    mr = create_autospec(ProjectMergeRequest)
    mr.notes = create_autospec(ProjectMergeRequestNoteManager)

    bot_note_1 = create_autospec(ProjectMergeRequestNote)
    bot_note_1.system = False
    bot_note_1.author = {"username": "devtools-bot"}
    bot_note_1.body = "Change coverage report"
    bot_note_1.created_at = "2026-08-13T06:28:43.746Z"
    bot_note_1.id = 1

    bot_note_2 = create_autospec(ProjectMergeRequestNote)
    bot_note_2.system = False
    bot_note_2.author = {"username": "devtools-bot"}
    bot_note_2.body = "Build success"
    bot_note_2.created_at = "2026-08-13T06:33:01.036Z"
    bot_note_2.id = 2

    team_note = create_autospec(ProjectMergeRequestNote)
    team_note.system = False
    team_note.author = {"username": "cassing"}
    team_note.body = "Please get an /lgtm from someone from rhobs-dev"
    team_note.created_at = "2026-08-13T07:28:01.558Z"
    team_note.id = 3

    mr.notes.list.return_value = [bot_note_1, bot_note_2, team_note]

    # committer's local timezone (+10:00) is 06:23:51 UTC -- before team_note,
    # but the raw string sorts *after* it because "16" > "07" lexicographically.
    mr.commits.return_value = [Mock(created_at="2026-08-13T16:23:51.000+10:00")]

    mr.resourcelabelevents = create_autospec(
        ProjectMergeRequestResourceLabelEventManager
    )
    mr.resourcelabelevents.list.return_value = []

    result = mocked_gitlab_api.is_last_action_by_team(
        mr, team_usernames={"cassing", "devtools-bot"}, hold_labels=[]
    )

    assert result is True


def test_last_assignment() -> None:
    mr = create_autospec(ProjectMergeRequest)
    mr.notes = create_autospec(ProjectMergeRequestNoteManager)

    note_1 = create_autospec(ProjectMergeRequestNote)
    note_1.system = True
    note_1.body = "assigned to @assignee_1"
    note_1.author = {"username": "author_1"}

    note_2 = create_autospec(ProjectMergeRequestNote)
    note_2.system = True
    note_2.body = "assigned to @assignee_2"
    note_2.author = {"username": "author_2"}

    mr.notes.list.return_value = [note_1, note_2]

    result = GitLabApi.last_assignment(mr)

    assert result == Assignment(author="author_1", assignee="assignee_1")

    mr.notes.list.assert_called_once_with(
        sort="desc",
        order_by="created_at",
        iterator=True,
    )


def test_get_personal_access_tokens(
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
) -> None:
    manager = mocked_gl.personal_access_tokens
    expected_pat = create_autospec(PersonalAccessToken)
    manager.list.return_value = [expected_pat]

    pats = mocked_gitlab_api.get_personal_access_tokens()

    assert pats == [expected_pat]
    manager.list.assert_called_once_with(get_all=True)


def test_get_directory_contents() -> None:
    project = create_autospec(Project)
    expected_result = {
        "dir1/hello1.yaml": b"id: 1",
        "dir1/dir2/hello2.yaml": b"id: 2",
    }
    tar_bytes = io.BytesIO()
    with tarfile.open(fileobj=tar_bytes, mode="w:gz") as tar:
        for name, content in expected_result.items():
            tarinfo = tarfile.TarInfo(name=f"prefix/{name}")
            tarinfo.size = len(content)
            tar.addfile(tarinfo, io.BytesIO(content))

    project.repository_archive.return_value = tar_bytes.getvalue()

    result = GitLabApi.get_directory_contents(project, ref="main", path="dir1")

    assert result == expected_result
    project.repository_archive.assert_called_once_with(
        format="tar.gz",
        sha="main",
        path="dir1",
    )


def test_get_file_as_git_cli_interface(
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
) -> None:
    expected_file = b"# README\nThis is a test file."
    project = mocked_gl.projects.get.return_value
    project_file_manager = create_autospec(ProjectFileManager)
    project.files = project_file_manager
    project_file_manager.raw.return_value = expected_file

    file = mocked_gitlab_api.get_file(path="/README.md", ref="main")

    assert file == expected_file
    project_file_manager.raw.assert_called_once_with(
        file_path="README.md",
        ref="main",
    )


def test_get_file_when_not_found(
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
) -> None:
    project = mocked_gl.projects.get.return_value
    project_file_manager = create_autospec(ProjectFileManager)
    project.files = project_file_manager
    project_file_manager.raw.side_effect = GitlabGetError()

    file = mocked_gitlab_api.get_file(path="/README.md", ref="main")

    assert file is None
    project_file_manager.raw.assert_called_once_with(
        file_path="README.md",
        ref="main",
    )


def test_get_raw_file() -> None:
    expected_file = b"# README\nThis is a test file."
    project = create_autospec(Project)
    project_file_manager = create_autospec(ProjectFileManager)
    project.files = project_file_manager
    project_file_manager.raw.return_value = expected_file

    file = GitLabApi.get_raw_file(project=project, path="/README.md", ref="main")

    assert file == expected_file
    project_file_manager.raw.assert_called_once_with(
        file_path="README.md",
        ref="main",
    )


def test_create_branch_adds_prefix(
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
) -> None:
    project = mocked_gl.projects.get.return_value

    mocked_gitlab_api.create_branch(
        new_branch="app-interface-reporter-abc123", source_branch="master"
    )

    project.branches.create.assert_called_once_with({
        "branch": "qontract-reconcile-app-interface-reporter-abc123",
        "ref": "master",
    })


def test_create_branch_prefix_is_idempotent(
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
) -> None:
    project = mocked_gl.projects.get.return_value

    mocked_gitlab_api.create_branch(
        new_branch="qontract-reconcile-app-interface-reporter-abc123",
        source_branch="master",
    )

    project.branches.create.assert_called_once_with({
        "branch": "qontract-reconcile-app-interface-reporter-abc123",
        "ref": "master",
    })


def test_delete_branch_keeps_name_unchanged(
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
) -> None:
    """deletion must target the exact branch name, including legacy
    MRs that were opened before the prefix was introduced"""
    project = mocked_gl.projects.get.return_value

    mocked_gitlab_api.delete_branch(branch="app-interface-reporter-abc123")

    project.branches.delete.assert_called_once_with("app-interface-reporter-abc123")


@pytest.mark.parametrize(
    ("method", "kwargs"),
    [
        (
            "create_commit",
            {
                "branch_name": "app-interface-reporter-abc123",
                "commit_message": "msg",
                "actions": [{"action": "create", "file_path": "a", "content": "b"}],
            },
        ),
        (
            "create_file",
            {
                "branch_name": "app-interface-reporter-abc123",
                "file_path": "/data/x.yml",
                "commit_message": "msg",
                "content": "content",
            },
        ),
        (
            "update_file",
            {
                "branch_name": "app-interface-reporter-abc123",
                "file_path": "/data/x.yml",
                "commit_message": "msg",
                "content": "content",
            },
        ),
        (
            "delete_file",
            {
                "branch_name": "app-interface-reporter-abc123",
                "file_path": "/data/x.yml",
                "commit_message": "msg",
            },
        ),
    ],
)
def test_commit_methods_add_branch_prefix(
    mocked_gitlab_api: GitLabApi,
    mocked_gl: Mock,
    method: str,
    kwargs: dict[str, Any],
) -> None:
    """all commit-creating methods target the prefixed branch so any
    caller passing an un-prefixed name still lands on the branch that
    create_branch() created"""
    project = mocked_gl.projects.get.return_value

    getattr(mocked_gitlab_api, method)(**kwargs)

    assert project.commits.create.call_args.args[0]["branch"] == (
        "qontract-reconcile-app-interface-reporter-abc123"
    )


# --- usable_sha_status: multiple usable pipelines for the same sha ---


def _pipeline(
    status: str,
    sha: str,
    *,
    source: str = "external",
) -> Mock:
    pipeline = create_autospec(ProjectMergeRequestPipeline, status=status)
    pipeline.sha = sha
    pipeline.source = source
    return pipeline


def test_usable_sha_status_single_pipeline_returns_its_status() -> None:
    pipelines = [_pipeline(PipelineStatus.SUCCESS, "sha1", source="external")]
    assert usable_sha_status(pipelines, "sha1") == PipelineStatus.SUCCESS


def test_usable_sha_status_all_success_returns_success() -> None:
    """A native GitLab pipeline and an external one (Jenkins) both reporting
    for the same sha, both SUCCESS: the sha is usable."""
    pipelines = [
        _pipeline(PipelineStatus.SUCCESS, "sha1", source="merge_request_event"),
        _pipeline(PipelineStatus.SUCCESS, "sha1", source="external"),
    ]
    assert usable_sha_status(pipelines, "sha1") == PipelineStatus.SUCCESS


def test_usable_sha_status_requires_all_matching_pipelines_to_succeed() -> None:
    """Regression guard: a native GitLab pipeline reporting SUCCESS must not
    mask a real failure from another pipeline (e.g. external Jenkins/Konflux)
    for the same sha. Returning the first match, as this function used to,
    is order-dependent and unsafe."""
    pipelines = [
        _pipeline(PipelineStatus.SUCCESS, "sha1", source="merge_request_event"),
        _pipeline(PipelineStatus.FAILED, "sha1", source="external"),
    ]
    assert usable_sha_status(pipelines, "sha1") == PipelineStatus.FAILED


def test_usable_sha_status_result_is_order_independent() -> None:
    """Same two pipelines as above, reversed order: the result must not
    change depending on which one the API happened to list first."""
    pipelines = [
        _pipeline(PipelineStatus.FAILED, "sha1", source="external"),
        _pipeline(PipelineStatus.SUCCESS, "sha1", source="merge_request_event"),
    ]
    assert usable_sha_status(pipelines, "sha1") == PipelineStatus.FAILED


def test_usable_sha_status_running_does_not_mask_failure() -> None:
    pipelines = [
        _pipeline(PipelineStatus.RUNNING, "sha1", source="merge_request_event"),
        _pipeline(PipelineStatus.FAILED, "sha1", source="external"),
    ]
    assert usable_sha_status(pipelines, "sha1") == PipelineStatus.FAILED


def test_usable_sha_status_success_does_not_mask_running() -> None:
    """A still-running pipeline must not be shadowed by another, already-
    successful one for the same sha - merging must still wait."""
    pipelines = [
        _pipeline(PipelineStatus.SUCCESS, "sha1", source="merge_request_event"),
        _pipeline(PipelineStatus.RUNNING, "sha1", source="external"),
    ]
    assert usable_sha_status(pipelines, "sha1") == PipelineStatus.RUNNING


def test_usable_sha_status_failed_outranks_canceled() -> None:
    """FAILED and CANCELED share the worst severity tier and max() keeps the
    first item of the maximal key: without an explicit tie-break, a canceled
    pipeline listed before a failed one would mask the failure for consumers
    that treat the two differently."""
    pipelines = [
        _pipeline(PipelineStatus.CANCELED, "sha1", source="merge_request_event"),
        _pipeline(PipelineStatus.FAILED, "sha1", source="external"),
    ]
    assert usable_sha_status(pipelines, "sha1") == PipelineStatus.FAILED


def test_usable_sha_status_failed_outranks_canceled_reversed_order() -> None:
    pipelines = [
        _pipeline(PipelineStatus.FAILED, "sha1", source="external"),
        _pipeline(PipelineStatus.CANCELED, "sha1", source="merge_request_event"),
    ]
    assert usable_sha_status(pipelines, "sha1") == PipelineStatus.FAILED


def test_usable_sha_status_failed_outranks_unrecognized_status() -> None:
    """Unrecognized statuses (manual, scheduled, ...) also share the worst
    severity tier and must not mask a failure either."""
    pipelines = [
        _pipeline("manual", "sha1", source="merge_request_event"),
        _pipeline(PipelineStatus.FAILED, "sha1", source="external"),
    ]
    assert usable_sha_status(pipelines, "sha1") == PipelineStatus.FAILED


def test_usable_sha_status_failed_outranks_unrecognized_status_reversed() -> None:
    pipelines = [
        _pipeline(PipelineStatus.FAILED, "sha1", source="external"),
        _pipeline("manual", "sha1", source="merge_request_event"),
    ]
    assert usable_sha_status(pipelines, "sha1") == PipelineStatus.FAILED


def test_usable_sha_status_canceled_outranks_unrecognized_status() -> None:
    """CANCELED and unrecognized statuses (manual, scheduled, ...) share the
    worst severity tier below FAILED: without a tie-break, row order decides
    between them, and consumers that treat them differently (the OMM member
    eject) would flip on API row order."""
    pipelines = [
        _pipeline("manual", "sha1", source="merge_request_event"),
        _pipeline(PipelineStatus.CANCELED, "sha1", source="external"),
    ]
    assert usable_sha_status(pipelines, "sha1") == PipelineStatus.CANCELED


def test_usable_sha_status_canceled_outranks_unrecognized_status_reversed() -> None:
    pipelines = [
        _pipeline(PipelineStatus.CANCELED, "sha1", source="external"),
        _pipeline("manual", "sha1", source="merge_request_event"),
    ]
    assert usable_sha_status(pipelines, "sha1") == PipelineStatus.CANCELED
