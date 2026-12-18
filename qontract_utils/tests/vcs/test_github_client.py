"""Tests for GitHub Repository API client with hooks."""

# ruff: file-ignore[unused-function-argument]
from collections.abc import Generator
from unittest.mock import MagicMock, patch

import pytest
from qontract_utils.hooks import Hooks
from qontract_utils.vcs.provider_protocol import CreateMergeRequestInput
from qontract_utils.vcs.providers.github_client import (
    GitHubApiCallContext,
    GitHubRepoApi,
)


@pytest.fixture
def mock_github_client() -> Generator[MagicMock]:
    """Mock GitHub client."""
    with patch("qontract_utils.vcs.providers.github_client.Github") as mock_client:
        yield mock_client


@pytest.fixture
def github_api(mock_github_client: MagicMock) -> GitHubRepoApi:
    """Create GitHubRepoApi instance with mocked client."""
    return GitHubRepoApi(
        owner="test-owner",
        repo="test-repo",
        token="test-token",
    )


def test_github_api_pre_hooks_includes_metrics_and_latency(
    mock_github_client: MagicMock,
) -> None:
    """Test that metrics and latency hooks are always included."""
    api = GitHubRepoApi(
        owner="owner",
        repo="repo",
        token="token",
    )

    # Should have metrics, latency_start, and request_log hooks
    assert len(api._hooks.pre_hooks) >= 3


def test_github_api_pre_hooks_custom(mock_github_client: MagicMock) -> None:
    """Test custom pre_hooks are added after built-in hooks."""
    custom_hook = MagicMock()
    api = GitHubRepoApi(
        owner="owner",
        repo="repo",
        token="token",
        hooks=Hooks(pre_hooks=[custom_hook]),
    )

    # Should have built-in hooks + custom hook
    assert len(api._hooks.pre_hooks) == 4
    assert custom_hook in api._hooks.pre_hooks


def test_github_api_post_hooks_includes_latency(
    mock_github_client: MagicMock,
) -> None:
    """Test that latency_end hook is always included in post_hooks."""
    api = GitHubRepoApi(
        owner="owner",
        repo="repo",
        token="token",
    )

    # Should have at least the latency_end hook
    assert len(api._hooks.post_hooks) >= 1


def test_github_api_post_hooks_custom(mock_github_client: MagicMock) -> None:
    """Test custom post_hooks are added after latency hook."""
    custom_hook = MagicMock()
    api = GitHubRepoApi(
        owner="owner",
        repo="repo",
        token="token",
        hooks=Hooks(post_hooks=[custom_hook]),
    )

    # Should have latency_end hook + custom hook
    assert len(api._hooks.post_hooks) == 2
    assert custom_hook in api._hooks.post_hooks


def test_github_api_error_hooks_custom(mock_github_client: MagicMock) -> None:
    """Test custom error_hooks are added."""
    custom_hook = MagicMock()
    api = GitHubRepoApi(
        owner="owner",
        repo="repo",
        token="token",
        hooks=Hooks(error_hooks=[custom_hook]),
    )

    # Should have custom error hook
    assert len(api._hooks.error_hooks) == 1
    assert api._hooks.error_hooks[0] == custom_hook


def test_github_api_get_file_calls_pre_hooks(
    github_api: GitHubRepoApi,
    mock_github_client: MagicMock,
) -> None:
    """Test get_file calls pre_hooks before API call."""
    pre_hook = MagicMock()
    github_api._hooks = Hooks(pre_hooks=[pre_hook])

    # Mock repository get_contents
    mock_content = MagicMock()
    mock_content.decoded_content = b"file content"
    with patch.object(
        github_api._repository, "get_contents", return_value=mock_content
    ):
        github_api.get_file("test.txt")

    pre_hook.assert_called_once()
    context = pre_hook.call_args[0][0]
    assert context.method == "get_file"
    assert context.repo_url == "https://github.com/test-owner/test-repo"


def test_github_api_get_file_calls_post_hooks(
    github_api: GitHubRepoApi,
    mock_github_client: MagicMock,
) -> None:
    """Test get_file calls post_hooks after API call."""
    post_hook = MagicMock()
    github_api._hooks = Hooks(post_hooks=[post_hook])

    # Mock repository get_contents
    mock_content = MagicMock()
    mock_content.decoded_content = b"file content"
    with patch.object(
        github_api._repository, "get_contents", return_value=mock_content
    ):
        github_api.get_file("test.txt")

    post_hook.assert_called_once()
    context = post_hook.call_args[0][0]
    assert context.method == "get_file"
    assert context.repo_url == "https://github.com/test-owner/test-repo"


def test_github_api_get_file_returns_content(
    github_api: GitHubRepoApi,
    mock_github_client: MagicMock,
) -> None:
    """Test get_file returns file content."""
    mock_content = MagicMock()
    mock_content.decoded_content = b"file content"
    with patch.object(
        github_api._repository, "get_contents", return_value=mock_content
    ) as mock_get:
        result = github_api.get_file("test.txt")

    assert result == "file content"
    mock_get.assert_called_once_with("test.txt", ref="master")


def test_github_api_get_file_returns_none_for_directory(
    github_api: GitHubRepoApi,
    mock_github_client: MagicMock,
) -> None:
    """Test get_file returns None when path is a directory."""
    # Mock repository get_contents returning a list (directory)
    with patch.object(github_api._repository, "get_contents", return_value=[]):
        result = github_api.get_file("directory")

    assert result is None


def test_github_api_get_file_returns_none_on_exception(
    github_api: GitHubRepoApi,
    mock_github_client: MagicMock,
) -> None:
    """Test get_file returns None when file not found."""
    with patch.object(
        github_api._repository, "get_contents", side_effect=Exception("Not found")
    ):
        result = github_api.get_file("nonexistent.txt")

    assert result is None


def test_github_api_create_merge_request_not_implemented(
    github_api: GitHubRepoApi,
    mock_github_client: MagicMock,
) -> None:
    """Test create_merge_request raises NotImplementedError."""
    mr_input = CreateMergeRequestInput(
        title="test",
        description="",
    )
    with pytest.raises(NotImplementedError, match="GitHub PR creation"):
        github_api.create_merge_request(mr_input)


def test_github_api_find_merge_request_not_implemented(
    github_api: GitHubRepoApi,
    mock_github_client: MagicMock,
) -> None:
    """Test find_merge_request raises NotImplementedError."""
    with pytest.raises(NotImplementedError, match="GitHub PR search"):
        github_api.find_merge_request("some title")


def test_github_api_default_user_agent(mock_github_client: MagicMock) -> None:
    """Test GitHubRepoApi passes the default qontract-utils User-Agent to PyGithub."""
    GitHubRepoApi(
        owner="owner",
        repo="repo",
        token="token",
    )

    assert mock_github_client.call_args.kwargs["user_agent"].startswith(
        "qontract-utils/"
    )


def test_github_api_custom_user_agent(mock_github_client: MagicMock) -> None:
    """Test GitHubRepoApi passes a custom User-Agent to PyGithub."""
    GitHubRepoApi(
        owner="owner",
        repo="repo",
        token="token",
        user_agent="qontract-api/1.2.3",
    )

    assert mock_github_client.call_args.kwargs["user_agent"] == "qontract-api/1.2.3"


def test_github_api_call_context_immutable() -> None:
    """Test GitHubApiCallContext is immutable (frozen dataclass)."""
    context = GitHubApiCallContext(
        method="get_file",
        repo_url="https://github.com/owner/repo",
    )

    with pytest.raises(AttributeError):
        context.method = "different"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("method", "args", "match"),
    [
        ("get_project_metadata", (), "GitHub project metadata"),
        ("get_ref_commit_sha", ("main",), "GitHub ref commit lookup"),
        ("list_open_merge_requests", (), "GitHub merge request listing"),
        ("get_latest_commit_created_at", (1,), "GitHub merge request commits"),
        ("get_changed_paths", (1,), "GitHub merge request changes"),
        ("list_notes", (1,), "GitHub merge request notes"),
        ("current_username", (), "GitHub current user lookup"),
        ("add_label", (1, "bot/approved"), "GitHub merge request labels"),
        ("remove_label", (1, "bot/approved"), "GitHub merge request labels"),
        ("create_note", (1, "body"), "GitHub merge request notes"),
        ("delete_note", (1, 2), "GitHub merge request notes"),
    ],
)
def test_github_api_merge_request_operations_not_implemented(
    github_api: GitHubRepoApi,
    mock_github_client: MagicMock,
    method: str,
    args: tuple[object, ...],
    match: str,
) -> None:
    """Test GitLab-only merge request primitives raise on GitHub."""
    with pytest.raises(NotImplementedError, match=match):
        getattr(github_api, method)(*args)


def test_github_api_get_repository_tree_not_implemented(
    github_api: GitHubRepoApi,
    mock_github_client: MagicMock,
) -> None:
    """Test repository tree listing raises on GitHub."""
    with pytest.raises(NotImplementedError, match="GitHub repository tree"):
        github_api.get_repository_tree("main", recursive=True)
