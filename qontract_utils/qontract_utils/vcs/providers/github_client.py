"""GitHub Repository API client with hook system for metrics and rate limiting."""

from __future__ import annotations

import contextvars
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog
from github import Github
from prometheus_client import Counter, Histogram

from qontract_utils.hooks import Hooks, invoke_with_hooks, with_hooks
from qontract_utils.metrics import DEFAULT_BUCKETS_EXTERNAL_API
from qontract_utils.user_agent import DEFAULT_USER_AGENT

if TYPE_CHECKING:
    from datetime import datetime

    from github.Repository import Repository

    from qontract_utils.vcs.models import (
        MergeRequest,
        MergeRequestNote,
        RepoProjectMetadata,
        RepoTreeItem,
    )
    from qontract_utils.vcs.provider_protocol import CreateMergeRequestInput

logger = structlog.get_logger(__name__)

# Prometheus metrics
github_request = Counter(
    # Following naming convention (qontract_reconcile_external_api_<component>_requests_total) to
    # automatically include this metric in dashboards
    "qontract_reconcile_external_api_github_requests_total",
    "Total number of GitHub API requests",
    ["method", "repo_url"],
)

github_request_duration = Histogram(
    "qontract_reconcile_external_api_github_request_duration_seconds",
    "GitHub API request duration in seconds",
    ["method", "repo_url"],
    buckets=DEFAULT_BUCKETS_EXTERNAL_API,
)

# Local storage for latency tracking (tuple stack to support nested calls)
_latency_tracker: contextvars.ContextVar[tuple[float, ...]] = contextvars.ContextVar(
    f"{__name__}.latency_tracker", default=()
)


@dataclass(frozen=True)
class GitHubApiCallContext:
    """Context for GitHub API call hooks.

    Provides metadata about the API call for hooks to use.
    """

    method: str  # e.g., "get_file", "get_tree"
    repo_url: str


def _metrics_hook(context: GitHubApiCallContext) -> None:
    """Built-in Prometheus metrics hook.

    Records all API calls with method and verb labels.
    """
    github_request.labels(context.method, context.repo_url).inc()


def _latency_start_hook(_context: GitHubApiCallContext) -> None:
    """Built-in hook to start latency measurement.

    Pushes the start time onto the stack to support nested calls.
    """
    _latency_tracker.set((*_latency_tracker.get(), time.perf_counter()))


def _latency_end_hook(context: GitHubApiCallContext) -> None:
    """Built-in hook to record latency measurement.

    Pops the most recent start time from the stack and records duration.
    """
    stack = _latency_tracker.get()
    start_time = stack[-1]
    _latency_tracker.set(stack[:-1])
    duration = time.perf_counter() - start_time
    github_request_duration.labels(context.method, context.repo_url).observe(duration)


def _request_log_hook(context: GitHubApiCallContext) -> None:
    """Built-in hook for logging API requests."""
    logger.debug("API request", method=context.method, repo_url=context.repo_url)


@with_hooks(
    hooks=Hooks(
        pre_hooks=[
            _metrics_hook,
            _request_log_hook,
            _latency_start_hook,
        ],
        post_hooks=[_latency_end_hook],
    )
)
class GitHubRepoApi:
    """GitHub Repository API client with hook system.

    Args:
        owner: GitHub repository owner (user or organization)
        repo: GitHub repository name
        token: GitHub personal access token
        github_api_url: GitHub API base URL (default: https://api.github.com)
        timeout: Request timeout in seconds
        hooks: Optional custom hooks to merge with built-in hooks.
            Built-in hooks (metrics, logging, latency) are automatically included.
        user_agent: User-Agent header sent with every request. Defaults to
            identifying qontract-utils itself; callers embedded in a larger
            service should pass their own app name/version instead.
    """

    # Set by @with_hooks decorator
    _hooks: Hooks

    def __init__(
        self,
        owner: str,
        repo: str,
        token: str,
        github_api_url: str = "https://api.github.com",
        timeout: int = 30,
        hooks: Hooks | None = None,  # ruff: ignore[unused-method-argument] - Handled by @with_hooks decorator
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.owner = owner
        self.repo = repo
        self.repo_url = f"https://github.com/{owner}/{repo}"
        self._timeout = timeout

        # PyGithub expects base_url without /api/v3
        self._github = Github(
            login_or_token=token,
            base_url=github_api_url.rstrip("/"),
            timeout=timeout,
            user_agent=user_agent,
        )
        self._repository: Repository = self._github.get_repo(f"{owner}/{repo}")

    @invoke_with_hooks(
        lambda self: GitHubApiCallContext(method="get_file", repo_url=self.repo_url)
    )
    def get_file(self, path: str, ref: str = "master") -> str | None:
        """Fetch file content from repository.

        Args:
            path: File path relative to repository root
            ref: Git reference (branch, tag, commit SHA)

        Returns:
            File content as string, or None if file not found
        """
        try:
            content_file = self._repository.get_contents(path, ref=ref)
            if isinstance(content_file, list):
                # Path is a directory, not a file
                return None
            return content_file.decoded_content.decode("utf-8")
        except Exception:  # ruff: ignore[blind-except]
            # File not found or other error - PyGithub can raise various exceptions
            return None

    def create_merge_request(self, mr_input: CreateMergeRequestInput) -> str:
        """Create a pull request - not yet implemented for GitHub.

        Args:
            mr_input: Merge request details including file operations

        Raises:
            NotImplementedError: GitHub PR creation is not yet supported
        """
        raise NotImplementedError("GitHub PR creation not yet implemented")

    def find_merge_request(self, title: str) -> str | None:
        """Find an open pull request - not yet implemented for GitHub.

        Args:
            title: PR title to search for

        Raises:
            NotImplementedError: GitHub PR search is not yet supported
        """
        raise NotImplementedError("GitHub PR search not yet implemented")

    def get_project_metadata(self) -> RepoProjectMetadata:
        """Return repository metadata.

        Raises:
            NotImplementedError: not yet supported for GitHub
        """
        raise NotImplementedError("GitHub project metadata not yet implemented")

    def get_repository_tree(self, ref: str, *, recursive: bool) -> list[RepoTreeItem]:
        """List files and directories.

        Raises:
            NotImplementedError: not yet supported for GitHub
        """
        raise NotImplementedError("GitHub repository tree not yet implemented")

    def get_ref_commit_sha(self, ref: str) -> str:
        """Return the commit SHA at the tip of a ref.

        Raises:
            NotImplementedError: not yet supported for GitHub
        """
        raise NotImplementedError("GitHub ref commit lookup not yet implemented")

    def list_open_merge_requests(self) -> list[MergeRequest]:
        """List open pull requests.

        Raises:
            NotImplementedError: not yet supported for GitHub
        """
        raise NotImplementedError("GitHub merge request listing not yet implemented")

    def get_latest_commit_created_at(self, iid: int) -> datetime | None:
        """Return the newest commit timestamp on a pull request.

        Raises:
            NotImplementedError: not yet supported for GitHub
        """
        raise NotImplementedError("GitHub merge request commits not yet implemented")

    def get_changed_paths(self, iid: int) -> list[str]:
        """Return files changed by a pull request.

        Raises:
            NotImplementedError: not yet supported for GitHub
        """
        raise NotImplementedError("GitHub merge request changes not yet implemented")

    def list_notes(self, iid: int) -> list[MergeRequestNote]:
        """Return notes on a pull request.

        Raises:
            NotImplementedError: not yet supported for GitHub
        """
        raise NotImplementedError("GitHub merge request notes not yet implemented")

    def current_username(self) -> str:
        """Return the authenticated username.

        Raises:
            NotImplementedError: not yet supported for GitHub
        """
        raise NotImplementedError("GitHub current user lookup not yet implemented")

    def add_label(self, iid: int, label: str) -> None:
        """Add a label to a pull request.

        Raises:
            NotImplementedError: not yet supported for GitHub
        """
        raise NotImplementedError("GitHub merge request labels not yet implemented")

    def remove_label(self, iid: int, label: str) -> None:
        """Remove a label from a pull request.

        Raises:
            NotImplementedError: not yet supported for GitHub
        """
        raise NotImplementedError("GitHub merge request labels not yet implemented")

    def create_note(self, iid: int, body: str) -> None:
        """Create a note on a pull request.

        Raises:
            NotImplementedError: not yet supported for GitHub
        """
        raise NotImplementedError("GitHub merge request notes not yet implemented")

    def delete_note(self, iid: int, note_id: int) -> None:
        """Delete a note from a pull request.

        Raises:
            NotImplementedError: not yet supported for GitHub
        """
        raise NotImplementedError("GitHub merge request notes not yet implemented")
