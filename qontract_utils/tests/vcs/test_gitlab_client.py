"""Tests for GitLab Repository API client with hooks."""

# ruff: file-ignore[unused-function-argument]
from collections.abc import Generator
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import gitlab
import pytest
from qontract_utils.hooks import Hooks
from qontract_utils.vcs.models import (
    MergeRequest,
    MergeRequestState,
    RepoProjectMetadata,
    RepoTreeItem,
)
from qontract_utils.vcs.provider_protocol import (
    AUTO_MERGE_LABEL,
    CreateMergeRequestInput,
    FileAction,
    MergeRequestFile,
)
from qontract_utils.vcs.providers.gitlab_client import (
    GitLabApiCallContext,
    GitLabRepoApi,
)


@pytest.fixture
def mock_gitlab_client() -> Generator[MagicMock]:
    """Mock GitLab client."""
    with patch(
        "qontract_utils.vcs.providers.gitlab_client.gitlab.Gitlab"
    ) as mock_client:
        yield mock_client


@pytest.fixture
def gitlab_api(mock_gitlab_client: MagicMock) -> GitLabRepoApi:
    """Create GitLabRepoApi instance with mocked client."""
    return GitLabRepoApi(
        project_id="test-group/test-project",
        token="test-token",
        gitlab_url="https://gitlab.com",
    )


def test_gitlab_api_pre_hooks_includes_metrics_and_latency(
    mock_gitlab_client: MagicMock,
) -> None:
    """Test that metrics and latency hooks are always included."""
    api = GitLabRepoApi(
        project_id="group/project",
        token="token",
        gitlab_url="https://gitlab.com",
    )

    # Should have metrics, latency_start, and request_log hooks
    assert len(api._hooks.pre_hooks) >= 3


def test_gitlab_api_pre_hooks_custom(mock_gitlab_client: MagicMock) -> None:
    """Test custom pre_hooks are added after built-in hooks."""
    custom_hook = MagicMock()
    api = GitLabRepoApi(
        project_id="group/project",
        token="token",
        gitlab_url="https://gitlab.com",
        hooks=Hooks(pre_hooks=[custom_hook]),
    )

    # Should have built-in hooks + custom hook
    assert len(api._hooks.pre_hooks) == 4
    assert custom_hook in api._hooks.pre_hooks


def test_gitlab_api_post_hooks_includes_latency(
    mock_gitlab_client: MagicMock,
) -> None:
    """Test that latency_end hook is always included in post_hooks."""
    api = GitLabRepoApi(
        project_id="group/project",
        token="token",
        gitlab_url="https://gitlab.com",
    )

    # Should have at least the latency_end hook
    assert len(api._hooks.post_hooks) >= 1


def test_gitlab_api_post_hooks_custom(mock_gitlab_client: MagicMock) -> None:
    """Test custom post_hooks are added after latency hook."""
    custom_hook = MagicMock()
    api = GitLabRepoApi(
        project_id="group/project",
        token="token",
        gitlab_url="https://gitlab.com",
        hooks=Hooks(post_hooks=[custom_hook]),
    )

    # Should have latency_end hook + custom hook
    assert len(api._hooks.post_hooks) == 2
    assert custom_hook in api._hooks.post_hooks


def test_gitlab_api_error_hooks_custom(mock_gitlab_client: MagicMock) -> None:
    """Test custom error_hooks are added."""
    custom_hook = MagicMock()
    api = GitLabRepoApi(
        project_id="group/project",
        token="token",
        gitlab_url="https://gitlab.com",
        hooks=Hooks(error_hooks=[custom_hook]),
    )

    # Should have custom error hook
    assert len(api._hooks.error_hooks) == 1
    assert api._hooks.error_hooks[0] == custom_hook


def test_gitlab_api_get_file_calls_pre_hooks(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test get_file calls pre_hooks before API call."""
    pre_hook = MagicMock()
    gitlab_api._hooks = Hooks(pre_hooks=[pre_hook])

    # Mock project files.get
    mock_file = MagicMock()
    mock_file.decode.return_value.decode.return_value = "file content"
    with patch.object(gitlab_api._project.files, "get", return_value=mock_file):
        gitlab_api.get_file("test.txt")

    pre_hook.assert_called_once()
    context = pre_hook.call_args[0][0]
    assert context.method == "get_file"
    assert context.repo_url == "https://gitlab.com/test-group/test-project"


def test_gitlab_api_get_file_calls_post_hooks(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test get_file calls post_hooks after API call."""
    post_hook = MagicMock()
    gitlab_api._hooks = Hooks(post_hooks=[post_hook])

    # Mock project files.get
    mock_file = MagicMock()
    mock_file.decode.return_value.decode.return_value = "file content"
    with patch.object(gitlab_api._project.files, "get", return_value=mock_file):
        gitlab_api.get_file("test.txt")

    post_hook.assert_called_once()
    context = post_hook.call_args[0][0]
    assert context.method == "get_file"
    assert context.repo_url == "https://gitlab.com/test-group/test-project"


def test_gitlab_api_get_file_returns_content(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test get_file returns file content."""
    mock_file = MagicMock()
    mock_file.decode.return_value.decode.return_value = "file content"
    with patch.object(
        gitlab_api._project.files, "get", return_value=mock_file
    ) as mock_get:
        result = gitlab_api.get_file("test.txt")

    assert result == "file content"
    mock_get.assert_called_once_with(file_path="test.txt", ref="master")


def test_gitlab_api_get_file_with_custom_ref(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test get_file with custom ref parameter."""
    mock_file = MagicMock()
    mock_file.decode.return_value.decode.return_value = "file content"
    with patch.object(
        gitlab_api._project.files, "get", return_value=mock_file
    ) as mock_get:
        result = gitlab_api.get_file("test.txt", ref="develop")

    assert result == "file content"
    mock_get.assert_called_once_with(file_path="test.txt", ref="develop")


def test_gitlab_api_get_file_returns_none_on_404(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test get_file returns None only when the file is absent."""
    with patch.object(
        gitlab_api._project.files,
        "get",
        side_effect=gitlab.GitlabGetError("Not found", response_code=404),
    ):
        result = gitlab_api.get_file("nonexistent.txt")

    assert result is None


def test_gitlab_api_get_file_raises_on_other_errors(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test get_file does not hide transient read failures."""
    with (
        patch.object(
            gitlab_api._project.files,
            "get",
            side_effect=gitlab.GitlabGetError("Server error", response_code=500),
        ),
        pytest.raises(gitlab.GitlabGetError),
    ):
        gitlab_api.get_file("OWNERS")


def test_gitlab_api_find_merge_request_found(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test find_merge_request returns URL when MR with matching title exists."""
    mock_mr = MagicMock()
    mock_mr.title = "[ldap-users] delete user alice"
    mock_mr.web_url = "https://gitlab.com/group/project/-/merge_requests/42"
    with patch.object(
        gitlab_api._project.mergerequests,
        "list",
        return_value=[mock_mr],
    ) as mock_list:
        result = gitlab_api.find_merge_request("[ldap-users] delete user alice")

    assert result == "https://gitlab.com/group/project/-/merge_requests/42"
    mock_list.assert_called_once_with(
        search="[ldap-users] delete user alice",
        state="opened",
        per_page=100,
        iterator=True,
    )


def test_gitlab_api_find_merge_request_not_found(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test find_merge_request returns None when no MR matches."""
    with patch.object(
        gitlab_api._project.mergerequests,
        "list",
        return_value=[],
    ):
        result = gitlab_api.find_merge_request("nonexistent title")

    assert result is None


def test_gitlab_api_find_merge_request_no_exact_match(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test find_merge_request returns None when search returns partial matches only."""
    mock_mr = MagicMock()
    mock_mr.title = "[ldap-users] delete user alice AND bob"
    with patch.object(
        gitlab_api._project.mergerequests,
        "list",
        return_value=[mock_mr],
    ):
        result = gitlab_api.find_merge_request("[ldap-users] delete user alice")

    assert result is None


def test_gitlab_api_find_merge_request_calls_hooks(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test find_merge_request triggers hooks."""
    pre_hook = MagicMock()
    gitlab_api._hooks = Hooks(pre_hooks=[pre_hook])

    with patch.object(gitlab_api._project.mergerequests, "list", return_value=[]):
        gitlab_api.find_merge_request("some title")

    pre_hook.assert_called_once()
    context = pre_hook.call_args[0][0]
    assert context.method == "find_merge_request"


def test_gitlab_api_create_merge_request(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test create_merge_request creates branch, applies ops, and opens MR."""
    mock_mr = MagicMock()
    mock_mr.web_url = "https://gitlab.com/group/project/-/merge_requests/99"

    mr_input = CreateMergeRequestInput(
        title="Delete user foo",
        description="Cleanup",
        target_branch="master",
        file_operations=[
            MergeRequestFile(
                path="data/users/foo.yml",
                action=FileAction.DELETE,
                commit_message="delete user foo",
            ),
            MergeRequestFile(
                path="data/config.yml",
                action=FileAction.UPDATE,
                content="updated: true",
                commit_message="update config",
            ),
        ],
        labels=["cleanup"],
    )

    mock_file = MagicMock()
    with (
        patch.object(gitlab_api._project.branches, "create") as mock_branch_create,
        patch.object(gitlab_api._project.files, "get", return_value=mock_file),
        patch.object(gitlab_api._project.files, "create"),
        patch.object(
            gitlab_api._project.mergerequests, "create", return_value=mock_mr
        ) as mock_mr_create,
    ):
        result = gitlab_api.create_merge_request(mr_input)

    assert result == "https://gitlab.com/group/project/-/merge_requests/99"

    # Branch created with auto-generated name
    branch_call = mock_branch_create.call_args[0][0]
    assert branch_call["branch"].startswith("qontract-api-")
    assert branch_call["ref"] == "master"

    # MR created with correct title
    mr_call = mock_mr_create.call_args[0][0]
    assert mr_call["title"] == "Delete user foo"
    assert mr_call["source_branch"].startswith("qontract-api-")


def test_gitlab_api_create_merge_request_create_action(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test create_merge_request with CREATE action calls files.create()."""
    mock_mr = MagicMock()
    mock_mr.web_url = "https://gitlab.com/mr/1"

    mr_input = CreateMergeRequestInput(
        title="Add file",
        description="",
        file_operations=[
            MergeRequestFile(
                path="new_file.yml",
                action=FileAction.CREATE,
                content="key: value",
                commit_message="add new file",
            ),
        ],
    )

    with (
        patch.object(gitlab_api._project.branches, "create"),
        patch.object(gitlab_api._project.files, "create") as mock_file_create,
        patch.object(gitlab_api._project.mergerequests, "create", return_value=mock_mr),
    ):
        gitlab_api.create_merge_request(mr_input)

    mock_file_create.assert_called_once()
    call_data = mock_file_create.call_args[0][0]
    assert call_data["file_path"] == "new_file.yml"
    assert call_data["content"] == "key: value"


def test_gitlab_api_create_merge_request_update_action(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test create_merge_request with UPDATE action calls file.save()."""
    mock_mr = MagicMock()
    mock_mr.web_url = "https://gitlab.com/mr/1"
    mock_file = MagicMock()

    mr_input = CreateMergeRequestInput(
        title="Update file",
        description="",
        file_operations=[
            MergeRequestFile(
                path="existing.yml",
                action=FileAction.UPDATE,
                content="updated: true",
                commit_message="update file",
            ),
        ],
    )

    with (
        patch.object(gitlab_api._project.branches, "create"),
        patch.object(gitlab_api._project.files, "get", return_value=mock_file),
        patch.object(gitlab_api._project.mergerequests, "create", return_value=mock_mr),
    ):
        gitlab_api.create_merge_request(mr_input)

    assert mock_file.content == "updated: true"
    mock_file.save.assert_called_once()


def test_gitlab_api_create_merge_request_delete_action(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test create_merge_request with DELETE action calls file.delete()."""
    mock_mr = MagicMock()
    mock_mr.web_url = "https://gitlab.com/mr/1"
    mock_file = MagicMock()

    mr_input = CreateMergeRequestInput(
        title="Delete file",
        description="",
        file_operations=[
            MergeRequestFile(
                path="old_file.yml",
                action=FileAction.DELETE,
                commit_message="delete file",
            ),
        ],
    )

    with (
        patch.object(gitlab_api._project.branches, "create"),
        patch.object(gitlab_api._project.files, "get", return_value=mock_file),
        patch.object(gitlab_api._project.mergerequests, "create", return_value=mock_mr),
    ):
        gitlab_api.create_merge_request(mr_input)

    mock_file.delete.assert_called_once()


def test_gitlab_api_create_merge_request_auto_merge(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test create_merge_request adds auto-merge label when requested."""
    mock_mr = MagicMock()
    mock_mr.web_url = "https://gitlab.com/mr/1"

    mr_input = CreateMergeRequestInput(
        title="Auto MR",
        description="",
        file_operations=[],
        labels=["existing-label"],
        auto_merge=True,
    )

    with (
        patch.object(gitlab_api._project.branches, "create"),
        patch.object(
            gitlab_api._project.mergerequests, "create", return_value=mock_mr
        ) as mock_mr_create,
    ):
        gitlab_api.create_merge_request(mr_input)

    created_labels = mock_mr_create.call_args[0][0]["labels"]
    assert AUTO_MERGE_LABEL in created_labels
    assert "existing-label" in created_labels


def test_gitlab_api_create_merge_request_no_auto_merge(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test create_merge_request does not add auto-merge label by default."""
    mock_mr = MagicMock()
    mock_mr.web_url = "https://gitlab.com/mr/1"

    mr_input = CreateMergeRequestInput(
        title="Normal MR",
        description="",
        file_operations=[],
    )

    with (
        patch.object(gitlab_api._project.branches, "create"),
        patch.object(
            gitlab_api._project.mergerequests, "create", return_value=mock_mr
        ) as mock_mr_create,
    ):
        gitlab_api.create_merge_request(mr_input)

    created_labels = mock_mr_create.call_args[0][0]["labels"]
    assert AUTO_MERGE_LABEL not in created_labels


def test_gitlab_api_create_merge_request_calls_hooks(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test create_merge_request triggers hooks."""
    pre_hook = MagicMock()
    gitlab_api._hooks = Hooks(pre_hooks=[pre_hook])

    mock_mr = MagicMock()
    mock_mr.web_url = "https://gitlab.com/mr/1"
    mr_input = CreateMergeRequestInput(
        title="test",
        description="",
        file_operations=[],
    )

    with (
        patch.object(gitlab_api._project.branches, "create"),
        patch.object(gitlab_api._project.mergerequests, "create", return_value=mock_mr),
    ):
        gitlab_api.create_merge_request(mr_input)

    pre_hook.assert_called_once()
    context = pre_hook.call_args[0][0]
    assert context.method == "create_merge_request"


def test_gitlab_api_default_user_agent(mock_gitlab_client: MagicMock) -> None:
    """Test GitLabRepoApi passes the default qontract-utils User-Agent to python-gitlab."""
    GitLabRepoApi(
        project_id="group/project",
        token="token",
        gitlab_url="https://gitlab.com",
    )

    assert mock_gitlab_client.call_args.kwargs["user_agent"].startswith(
        "qontract-utils/"
    )


def test_gitlab_api_custom_user_agent(mock_gitlab_client: MagicMock) -> None:
    """Test GitLabRepoApi passes a custom User-Agent to python-gitlab."""
    GitLabRepoApi(
        project_id="group/project",
        token="token",
        gitlab_url="https://gitlab.com",
        user_agent="qontract-api/1.2.3",
    )

    assert mock_gitlab_client.call_args.kwargs["user_agent"] == "qontract-api/1.2.3"


def test_gitlab_api_call_context_immutable() -> None:
    """Test GitLabApiCallContext is immutable (frozen dataclass)."""
    context = GitLabApiCallContext(
        method="get_file",
        repo_url="https://gitlab.com/group/project",
    )

    with pytest.raises(AttributeError):
        context.method = "different"  # type: ignore[misc]


def _project(mock_gitlab_client: MagicMock) -> MagicMock:
    return mock_gitlab_client.return_value.projects.get.return_value


def test_gitlab_api_passes_ssl_verify(mock_gitlab_client: MagicMock) -> None:
    """Test ssl_verify is forwarded to the python-gitlab client."""
    GitLabRepoApi(
        project_id="group/project",
        token="token",
        gitlab_url="https://gitlab.example.com",
        ssl_verify=False,
    )

    assert mock_gitlab_client.call_args.kwargs["ssl_verify"] is False


def test_gitlab_api_defaults_ssl_verify(mock_gitlab_client: MagicMock) -> None:
    """Test ssl_verify defaults to True."""
    GitLabRepoApi(
        project_id="group/project",
        token="token",
        gitlab_url="https://gitlab.example.com",
    )

    assert mock_gitlab_client.call_args.kwargs["ssl_verify"] is True


def test_get_project_metadata(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test project metadata is read from the cached project object."""
    project = _project(mock_gitlab_client)
    project.id = 42
    project.path_with_namespace = "group/project"
    project.default_branch = "main"
    project.web_url = "https://gitlab.example.com/group/project"

    metadata = gitlab_api.get_project_metadata()

    assert metadata == RepoProjectMetadata(
        id=42,
        path_with_namespace="group/project",
        default_branch="main",
        web_url="https://gitlab.example.com/group/project",
    )


def test_get_project_metadata_without_default_branch(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test a project without a default branch returns no branch."""
    project = _project(mock_gitlab_client)
    project.id = 42
    project.path_with_namespace = "group/project"
    project.default_branch = None
    project.web_url = "https://gitlab.example.com/group/project"

    metadata = gitlab_api.get_project_metadata()

    assert metadata.default_branch is None


def test_get_repository_tree(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test repository tree items are mapped to typed models."""
    _project(mock_gitlab_client).repository_tree.return_value = [
        {"path": "OWNERS", "type": "blob", "id": "abc123"},
        {"path": "src", "type": "tree", "id": "def456"},
    ]

    tree = gitlab_api.get_repository_tree(ref="main", recursive=True)

    assert tree == [
        RepoTreeItem(path="OWNERS", type="blob", sha="abc123"),
        RepoTreeItem(path="src", type="tree", sha="def456"),
    ]
    _project(mock_gitlab_client).repository_tree.assert_called_once_with(
        ref="main",
        recursive=True,
        per_page=100,
        pagination="keyset",
        get_all=True,
    )


def test_get_ref_commit_sha(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test the tip commit SHA is read from the ref."""
    _project(mock_gitlab_client).commits.list.return_value = [
        SimpleNamespace(id="abc123")
    ]

    assert gitlab_api.get_ref_commit_sha("main") == "abc123"
    _project(mock_gitlab_client).commits.list.assert_called_once_with(
        ref_name="main", per_page=1, get_all=False
    )


def test_get_ref_commit_sha_without_commits(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test an empty ref raises."""
    _project(mock_gitlab_client).commits.list.return_value = []

    with pytest.raises(ValueError, match="no commits"):
        gitlab_api.get_ref_commit_sha("empty")


def test_list_open_merge_requests(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test open merge requests are mapped to typed models."""
    merge_request = MagicMock()
    merge_request.iid = 7
    merge_request.title = "Update config"
    merge_request.web_url = "https://gitlab.example.com/group/project/-/mr/7"
    merge_request.labels = ["bot/approved"]
    merge_request.author = {"username": "alice"}
    merge_request.description = "body"
    merge_request.created_at = "2026-01-02T03:04:05.000Z"
    merge_request.state = "opened"
    _project(mock_gitlab_client).mergerequests.list.return_value = [merge_request]

    result = gitlab_api.list_open_merge_requests()

    assert result == [
        MergeRequest(
            iid=7,
            title="Update config",
            web_url="https://gitlab.example.com/group/project/-/mr/7",
            labels=["bot/approved"],
            author_username="alice",
            description="body",
            created_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
            state=MergeRequestState.OPENED,
        )
    ]
    _project(mock_gitlab_client).mergerequests.list.assert_called_once_with(
        state="opened",
        iterator=True,
        per_page=100,
    )


def test_get_latest_commit_created_at(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test the newest commit timestamp is returned regardless of order."""
    merge_request = _project(mock_gitlab_client).mergerequests.get.return_value
    merge_request.commits.return_value = [
        SimpleNamespace(created_at="2026-01-01T00:00:00.000Z"),
        SimpleNamespace(created_at="2026-01-03T12:00:00.000Z"),
        SimpleNamespace(created_at="2026-01-02T00:00:00.000Z"),
    ]

    created_at = gitlab_api.get_latest_commit_created_at(7)

    assert created_at == datetime(2026, 1, 3, 12, 0, 0, tzinfo=UTC)


def test_get_latest_commit_created_at_without_commits(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test an empty merge request returns None."""
    merge_request = _project(mock_gitlab_client).mergerequests.get.return_value
    merge_request.commits.return_value = []

    assert gitlab_api.get_latest_commit_created_at(7) is None


def test_get_changed_paths_uses_paginated_diffs(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Changed paths include both sides, are deduplicated, and use /diffs."""
    project = _project(mock_gitlab_client)
    project.id = 123
    merge_request = project.mergerequests.get.return_value
    merge_request.changes_count = "2"
    mock_gitlab_client.return_value.http_list.return_value = [
        {"old_path": "b.txt", "new_path": "c.txt"},
        {"old_path": "a.txt", "new_path": "b.txt"},
    ]

    assert gitlab_api.get_changed_paths(7) == ["a.txt", "b.txt", "c.txt"]
    mock_gitlab_client.return_value.http_list.assert_called_once_with(
        "/projects/123/merge_requests/7/diffs",
        get_all=True,
        per_page=100,
    )


def test_get_changed_paths_returns_empty_list_for_no_diffs(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """An empty diff list produces no changed paths."""
    merge_request = _project(mock_gitlab_client).mergerequests.get.return_value
    merge_request.changes_count = "0"
    mock_gitlab_client.return_value.http_list.return_value = []

    assert gitlab_api.get_changed_paths(7) == []


def test_get_changed_paths_rejects_capped_changes_count(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """A capped changes count means the diff list may be incomplete."""
    merge_request = _project(mock_gitlab_client).mergerequests.get.return_value
    merge_request.changes_count = "1000+"
    mock_gitlab_client.return_value.http_list.return_value = [
        {"old_path": "a.txt", "new_path": "a.txt"},
    ]

    with pytest.raises(ValueError, match="overflow"):
        gitlab_api.get_changed_paths(7)

    mock_gitlab_client.return_value.http_list.assert_not_called()


def test_get_changed_paths_rejects_truncated_diffs(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """A diff list shorter than changes_count must not be treated as complete."""
    merge_request = _project(mock_gitlab_client).mergerequests.get.return_value
    merge_request.changes_count = "3"
    mock_gitlab_client.return_value.http_list.return_value = [
        {"old_path": "a.txt", "new_path": "a.txt"},
        {"old_path": "b.txt", "new_path": "b.txt"},
    ]

    with pytest.raises(ValueError, match="truncated"):
        gitlab_api.get_changed_paths(7)


def test_get_changed_paths_rejects_missing_changes_count(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """An unpopulated changes count cannot prove the diff list is complete."""
    merge_request = _project(mock_gitlab_client).mergerequests.get.return_value
    merge_request.changes_count = ""
    mock_gitlab_client.return_value.http_list.return_value = []

    with pytest.raises(ValueError, match="unavailable"):
        gitlab_api.get_changed_paths(7)

    mock_gitlab_client.return_value.http_list.assert_not_called()


def test_get_changed_paths_does_not_retry_validation_errors(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
    enable_retry: None,
) -> None:
    """A deterministic overflow error must not be retried."""
    project = _project(mock_gitlab_client)
    merge_request = project.mergerequests.get.return_value
    merge_request.changes_count = "1000+"
    mock_gitlab_client.return_value.http_list.return_value = [
        {"old_path": "a.txt", "new_path": "a.txt"},
    ]

    with pytest.raises(ValueError, match="overflow"):
        gitlab_api.get_changed_paths(7)

    project.mergerequests.get.assert_called_once_with(7)


def test_get_changed_paths_retries_transient_errors(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
    enable_retry: None,
) -> None:
    """A non-validation error is still retried."""
    project = _project(mock_gitlab_client)
    merge_request = project.mergerequests.get.return_value
    merge_request.changes_count = "1"
    project.mergerequests.get.side_effect = [
        RuntimeError("transient"),
        merge_request,
    ]
    mock_gitlab_client.return_value.http_list.return_value = [
        {"old_path": "a.txt", "new_path": "a.txt"},
    ]

    assert gitlab_api.get_changed_paths(7) == ["a.txt"]
    assert project.mergerequests.get.call_count == 2


def test_list_notes_excludes_system_notes(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test system notes are filtered out."""
    note = MagicMock()
    note.id = 11
    note.author = {"username": "alice"}
    note.body = "/lgtm"
    note.created_at = "2026-01-02T03:04:05.000Z"
    note.system = False

    system_note = MagicMock()
    system_note.system = True

    merge_request = _project(mock_gitlab_client).mergerequests.get.return_value
    merge_request.notes.list.return_value = [note, system_note]

    notes = gitlab_api.list_notes(7)

    assert len(notes) == 1
    assert notes[0].id == 11
    assert notes[0].author_username == "alice"
    assert notes[0].body == "/lgtm"
    assert notes[0].created_at == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    merge_request.notes.list.assert_called_once_with(iterator=True, per_page=100)


def test_current_username_authenticates_on_cache_miss(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test the username lookup authenticates before reading the user."""
    client = mock_gitlab_client.return_value
    client.user = None

    def auth() -> None:
        client.user = SimpleNamespace(username="qontract-bot")

    client.auth.side_effect = auth

    assert gitlab_api.current_username() == "qontract-bot"
    client.auth.assert_called_once()


def test_current_username_authenticates_only_once(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test the cached username avoids repeated authentication."""
    client = mock_gitlab_client.return_value
    client.user = None

    def auth() -> None:
        client.user = SimpleNamespace(username="qontract-bot")

    client.auth.side_effect = auth

    gitlab_api.current_username()
    gitlab_api.current_username()

    client.auth.assert_called_once()


def test_current_username_raises_when_still_unavailable(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test a missing user after authentication raises."""
    mock_gitlab_client.return_value.user = None

    with pytest.raises(RuntimeError, match="unavailable"):
        gitlab_api.current_username()


def test_close_closes_the_session(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test close releases the underlying HTTP session."""
    gitlab_api.close()

    mock_gitlab_client.return_value.session.close.assert_called_once()


def test_add_label_sends_incremental_update(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test adding a label does not replace the full label list."""
    _project(mock_gitlab_client).id = 42

    gitlab_api.add_label(7, "bot/approved")

    mock_gitlab_client.return_value.http_put.assert_called_once_with(
        "/projects/42/merge_requests/7",
        post_data={"add_labels": "bot/approved"},
    )


def test_remove_label_sends_incremental_update(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test removing a label does not replace the full label list."""
    _project(mock_gitlab_client).id = 42

    gitlab_api.remove_label(7, "bot/approved")

    mock_gitlab_client.return_value.http_put.assert_called_once_with(
        "/projects/42/merge_requests/7",
        post_data={"remove_labels": "bot/approved"},
    )


def test_create_note(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test creating a merge request note."""
    merge_request = _project(mock_gitlab_client).mergerequests.get.return_value

    gitlab_api.create_note(7, "[OWNERS] report")

    merge_request.notes.create.assert_called_once_with({"body": "[OWNERS] report"})


def test_delete_note(
    gitlab_api: GitLabRepoApi,
    mock_gitlab_client: MagicMock,
) -> None:
    """Test deleting a merge request note."""
    merge_request = _project(mock_gitlab_client).mergerequests.get.return_value

    gitlab_api.delete_note(7, 11)

    merge_request.notes.delete.assert_called_once_with(11)
