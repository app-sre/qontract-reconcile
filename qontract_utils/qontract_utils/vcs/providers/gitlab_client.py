"""GitLab Repository API client with hook system for metrics and rate limiting."""

from __future__ import annotations

import contextlib
import contextvars
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import gitlab
import structlog
from prometheus_client import Counter, Histogram

from qontract_utils.hooks import (
    NO_RETRY_CONFIG,
    Hooks,
    RetryConfig,
    invoke_with_hooks,
    with_hooks,
)
from qontract_utils.metrics import DEFAULT_BUCKETS_EXTERNAL_API
from qontract_utils.user_agent import DEFAULT_USER_AGENT
from qontract_utils.vcs.models import (
    MergeRequest,
    MergeRequestNote,
    MergeRequestState,
    RepoProjectMetadata,
    RepoTreeItem,
)
from qontract_utils.vcs.provider_protocol import (
    AUTO_MERGE_LABEL,
    CreateMergeRequestInput,
    FileAction,
)

if TYPE_CHECKING:
    from gitlab.v4.objects import Project, ProjectMergeRequest

logger = structlog.get_logger(__name__)

_HTTP_NOT_FOUND = 404

# Validation failures are deterministic. Retry transport and server errors,
# but fail fast on invalid data so each affected merge request is not retried.
RETRY_EXCEPT_VALUE_ERROR = RetryConfig(on=lambda exc: not isinstance(exc, ValueError))

# Prometheus metrics
gitlab_request = Counter(
    # Following naming convention (qontract_reconcile_external_api_<component>_requests_total) to
    # automatically include this metric in dashboards
    "qontract_reconcile_external_api_gitlab_requests_total",
    "Total number of GitLab API requests",
    ["method", "repo_url"],
)

gitlab_request_duration = Histogram(
    "qontract_reconcile_external_api_gitlab_request_duration_seconds",
    "GitLab API request duration in seconds",
    ["method", "repo_url"],
    buckets=DEFAULT_BUCKETS_EXTERNAL_API,
)

# Local storage for latency tracking (tuple stack to support nested calls)
_latency_tracker: contextvars.ContextVar[tuple[float, ...]] = contextvars.ContextVar(
    f"{__name__}.latency_tracker", default=()
)


@dataclass(frozen=True)
class GitLabApiCallContext:
    """Context for GitLab API call hooks.

    Provides metadata about the API call for hooks to use.
    """

    method: str  # e.g., "get_file", "get_tree"
    repo_url: str


def _metrics_hook(context: GitLabApiCallContext) -> None:
    """Built-in Prometheus metrics hook.

    Records all API calls with method and verb labels.
    """
    gitlab_request.labels(context.method, context.repo_url).inc()


def _latency_start_hook(_context: GitLabApiCallContext) -> None:
    """Built-in hook to start latency measurement.

    Pushes the start time onto the stack to support nested calls.
    """
    _latency_tracker.set((*_latency_tracker.get(), time.perf_counter()))


def _latency_end_hook(context: GitLabApiCallContext) -> None:
    """Built-in hook to record latency measurement.

    Pops the most recent start time from the stack and records duration.
    """
    stack = _latency_tracker.get()
    start_time = stack[-1]
    _latency_tracker.set(stack[:-1])
    duration = time.perf_counter() - start_time
    gitlab_request_duration.labels(context.method, context.repo_url).observe(duration)


def _request_log_hook(context: GitLabApiCallContext) -> None:
    """Built-in hook for logging API requests."""
    logger.debug("API request", method=context.method, repo_url=context.repo_url)


def _parse_gitlab_datetime(value: str) -> datetime:
    """Parse a GitLab timestamp into a timezone-aware UTC datetime."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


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
class GitLabRepoApi:
    """GitLab Repository API client with hook system.

    Args:
        project_id: GitLab project ID or path (e.g., "group/project")
        token: GitLab personal access token
        gitlab_url: GitLab instance URL (default: https://gitlab.com)
        timeout: Request timeout in seconds
        hooks: Optional custom hooks to merge with built-in hooks.
            Built-in hooks (metrics, logging, latency) are automatically included.
        user_agent: User-Agent header sent with every request. Defaults to
            identifying qontract-utils itself; callers embedded in a larger
            service should pass their own app name/version instead.
        ssl_verify: Whether to verify the GitLab server's TLS certificate.
    """

    # Set by @with_hooks decorator
    _hooks: Hooks

    def __init__(
        self,
        project_id: str,
        token: str,
        gitlab_url: str,
        timeout: int = 30,
        hooks: Hooks | None = None,  # ruff: ignore[unused-method-argument] - Handled by @with_hooks decorator
        user_agent: str = DEFAULT_USER_AGENT,
        *,
        ssl_verify: bool = True,
    ) -> None:
        self.project_id = project_id
        self.repo_url = f"{gitlab_url}/{project_id}"
        self._timeout = timeout
        self._current_username: str | None = None

        # Create GitLab client
        self._gitlab = gitlab.Gitlab(
            url=gitlab_url,
            private_token=token,
            timeout=timeout,
            user_agent=user_agent,
            ssl_verify=ssl_verify,
        )
        self._project: Project = self._gitlab.projects.get(project_id)

    @invoke_with_hooks(
        lambda self: GitLabApiCallContext(method="get_file", repo_url=self.repo_url)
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
            file = self._project.files.get(file_path=path, ref=ref)
            return file.decode().decode("utf-8")
        except gitlab.GitlabGetError as error:
            # Only a genuine 404 means the file is absent. A 500 must not be
            # cached as a missing OWNERS file, which would silently widen the
            # approver set for every path under that directory.
            if error.response_code == _HTTP_NOT_FOUND:
                return None
            raise

    @invoke_with_hooks(
        lambda self: GitLabApiCallContext(
            method="find_merge_request", repo_url=self.repo_url
        ),
        retry_config=NO_RETRY_CONFIG,
    )
    def find_merge_request(self, title: str) -> str | None:
        """Find an open merge request by title.

        Args:
            title: MR title to search for (exact match)

        Returns:
            URL of the open merge request, or None if not found
        """
        mrs = self._project.mergerequests.list(
            search=title, state="opened", per_page=100, iterator=True
        )
        for mr in mrs:
            if mr.title == title:
                return mr.web_url
        return None

    @invoke_with_hooks(
        lambda self: GitLabApiCallContext(
            method="get_project_metadata", repo_url=self.repo_url
        )
    )
    def get_project_metadata(self) -> RepoProjectMetadata:
        """Return repository metadata needed to resolve OWNERS content.

        Archived and empty projects have no default branch. The GitLab API can
        omit the attribute entirely instead of returning null, so use getattr
        rather than attribute access.
        """
        return RepoProjectMetadata(
            id=self._project.id,
            path_with_namespace=self._project.path_with_namespace,
            default_branch=getattr(self._project, "default_branch", None),
            web_url=self._project.web_url,
        )

    @invoke_with_hooks(
        lambda self: GitLabApiCallContext(
            method="get_repository_tree", repo_url=self.repo_url
        )
    )
    def get_repository_tree(
        self, ref: str = "master", *, recursive: bool = True
    ) -> list[RepoTreeItem]:
        """List files and directories in the repository at ``ref``."""
        items = self._project.repository_tree(
            ref=ref,
            recursive=recursive,
            per_page=100,
            pagination="keyset",
            get_all=True,
        )
        return [
            RepoTreeItem(
                path=item["path"],
                type=item["type"],
                sha=item.get("id", ""),
            )
            for item in items
        ]

    @invoke_with_hooks(
        lambda self: GitLabApiCallContext(
            method="get_ref_commit_sha", repo_url=self.repo_url
        )
    )
    def get_ref_commit_sha(self, ref: str) -> str:
        """Return the commit SHA at the tip of ``ref``.

        Raises:
            ValueError: if the ref has no commits.
        """
        commits = self._project.commits.list(ref_name=ref, per_page=1, get_all=False)
        if not commits:
            raise ValueError(f"Ref {ref} has no commits in {self.project_id}")

        return commits[0].id

    @invoke_with_hooks(
        lambda self: GitLabApiCallContext(
            method="list_open_merge_requests", repo_url=self.repo_url
        )
    )
    def list_open_merge_requests(self) -> list[MergeRequest]:
        """List open merge requests."""
        merge_requests = self._project.mergerequests.list(
            state=MergeRequestState.OPENED.value,
            iterator=True,
            per_page=100,
        )
        return [
            MergeRequest(
                iid=mr.iid,
                title=mr.title,
                web_url=mr.web_url,
                labels=list(mr.labels or []),
                author_username=mr.author["username"],
                description=mr.description or "",
                created_at=_parse_gitlab_datetime(mr.created_at),
                state=MergeRequestState(mr.state),
            )
            for mr in merge_requests
        ]

    @invoke_with_hooks(
        lambda self: GitLabApiCallContext(
            method="get_latest_commit_created_at", repo_url=self.repo_url
        )
    )
    def get_latest_commit_created_at(self, iid: int) -> datetime | None:
        """Return the newest commit timestamp on a merge request, if any."""
        commits = self._merge_request(iid).commits()
        if not commits:
            return None

        return max(_parse_gitlab_datetime(commit.created_at) for commit in commits)

    @invoke_with_hooks(
        lambda self: GitLabApiCallContext(
            method="get_changed_paths", repo_url=self.repo_url
        ),
        retry_config=RETRY_EXCEPT_VALUE_ERROR,
    )
    def get_changed_paths(self, iid: int) -> list[str]:
        """Return the files changed by a merge request.

        The ``/changes`` endpoint is deprecated. Use the paginated ``/diffs``
        endpoint instead, but still fail closed when GitLab limits the result.
        """
        merge_request = self._merge_request(iid)
        changes_count = merge_request.changes_count
        if changes_count == "1000+":
            raise ValueError(
                "GitLab changes overflow: changes count is capped for merge "
                f"request {iid}"
            )
        if not changes_count:
            raise ValueError(
                f"GitLab changes count is unavailable for merge request {iid}"
            )

        diffs = self._gitlab.http_list(
            f"/projects/{self._project.id}/merge_requests/{iid}/diffs",
            get_all=True,
            per_page=100,
        )
        if len(diffs) < int(changes_count):
            raise ValueError(
                "GitLab changes truncated: /diffs returned "
                f"{len(diffs)} of {changes_count} changes for merge request {iid}"
            )

        paths: set[str] = set()
        for diff in diffs:
            paths.add(diff["old_path"])
            paths.add(diff["new_path"])
        return sorted(paths)

    @invoke_with_hooks(
        lambda self: GitLabApiCallContext(method="list_notes", repo_url=self.repo_url)
    )
    def list_notes(self, iid: int) -> list[MergeRequestNote]:
        """Return non-system notes on a merge request."""
        notes = self._merge_request(iid).notes.list(iterator=True, per_page=100)
        return [
            MergeRequestNote(
                id=note.id,
                author_username=note.author["username"],
                body=note.body or "",
                created_at=_parse_gitlab_datetime(note.created_at),
                system=bool(note.system),
            )
            for note in notes
            if not note.system
        ]

    @invoke_with_hooks(
        lambda self: GitLabApiCallContext(
            method="current_username", repo_url=self.repo_url
        )
    )
    def current_username(self) -> str:
        """Return the username of the authenticated API user."""
        if self._current_username is None:
            # python-gitlab leaves `user` as None until auth() populates it.
            self._gitlab.auth()
            user = self._gitlab.user
            if user is None:
                raise RuntimeError("GitLab current user is unavailable")
            self._current_username = user.username

        return self._current_username

    @invoke_with_hooks(
        lambda self: GitLabApiCallContext(method="add_label", repo_url=self.repo_url),
        retry_config=NO_RETRY_CONFIG,
    )
    def add_label(self, iid: int, label: str) -> None:
        """Add a label without replacing the merge request's label list."""
        # python-gitlab 6.5.0 does not expose `add_labels` in its typed update
        # attributes, so the raw endpoint is used. Sending the incremental
        # parameter avoids dropping a label added by another actor between the
        # read and the write.
        self._gitlab.http_put(
            f"/projects/{self._project.id}/merge_requests/{iid}",
            post_data={"add_labels": label},
        )

    @invoke_with_hooks(
        lambda self: GitLabApiCallContext(
            method="remove_label", repo_url=self.repo_url
        ),
        retry_config=NO_RETRY_CONFIG,
    )
    def remove_label(self, iid: int, label: str) -> None:
        """Remove a label without replacing the merge request's label list."""
        self._gitlab.http_put(
            f"/projects/{self._project.id}/merge_requests/{iid}",
            post_data={"remove_labels": label},
        )

    @invoke_with_hooks(
        lambda self: GitLabApiCallContext(method="create_note", repo_url=self.repo_url),
        retry_config=NO_RETRY_CONFIG,
    )
    def create_note(self, iid: int, body: str) -> None:
        """Create a note on a merge request."""
        self._merge_request(iid).notes.create({"body": body})

    @invoke_with_hooks(
        lambda self: GitLabApiCallContext(method="delete_note", repo_url=self.repo_url),
        retry_config=NO_RETRY_CONFIG,
    )
    def delete_note(self, iid: int, note_id: int) -> None:
        """Delete a note from a merge request."""
        self._merge_request(iid).notes.delete(note_id)

    def _merge_request(self, iid: int) -> ProjectMergeRequest:
        """Fetch a fresh merge request so label writes do not clobber others."""
        return self._project.mergerequests.get(iid)

    @invoke_with_hooks(
        lambda self: GitLabApiCallContext(
            method="create_merge_request", repo_url=self.repo_url
        ),
        retry_config=NO_RETRY_CONFIG,
    )
    def create_merge_request(self, mr_input: CreateMergeRequestInput) -> str:
        """Create a merge request with file changes.

        Generates a unique branch name automatically. Callers should check
        for existing MRs via ``find_merge_request(title=...)`` before calling
        this method to avoid duplicate MR creation.

        Args:
            mr_input: Merge request details including file operations

        Returns:
            URL of the created merge request
        """
        # Validate file operations before creating branch to avoid stray branches
        for file_op in mr_input.file_operations:
            if (
                file_op.action in {FileAction.CREATE, FileAction.UPDATE}
                and file_op.content is None
            ):
                raise ValueError(
                    f"Content is required for {file_op.action.value} action: {file_op.path}"
                )

        branch = f"qontract-api-{secrets.token_hex(4)}"

        # Create branch from target
        self._project.branches.create(
            {
                "branch": branch,
                "ref": mr_input.target_branch,
            }
        )

        try:  # ruff: ignore[too-many-statements-in-try-clause]
            # Apply file operations
            for file_op in mr_input.file_operations:
                match file_op.action:
                    case FileAction.CREATE if file_op.content is not None:
                        self._project.files.create(
                            {
                                "file_path": file_op.path,
                                "branch": branch,
                                "content": file_op.content,
                                "commit_message": file_op.commit_message,
                            }
                        )
                    case FileAction.UPDATE if file_op.content is not None:
                        file = self._project.files.get(
                            file_path=file_op.path, ref=branch
                        )
                        file.content = file_op.content
                        file.save(
                            branch=branch,
                            commit_message=file_op.commit_message,
                        )
                    case FileAction.DELETE:
                        file = self._project.files.get(
                            file_path=file_op.path, ref=branch
                        )
                        file.delete(
                            branch=branch,
                            commit_message=file_op.commit_message,
                        )

            # Build labels, adding auto-merge label if requested
            labels = list(mr_input.labels)
            if mr_input.auto_merge:
                labels.append(AUTO_MERGE_LABEL)

            # Create merge request
            mr = self._project.mergerequests.create(
                {
                    "source_branch": branch,
                    "target_branch": mr_input.target_branch,
                    "title": mr_input.title,
                    "description": mr_input.description,
                    "labels": labels,
                    "remove_source_branch": True,
                }
            )
        except Exception:
            with contextlib.suppress(Exception):
                self._project.branches.delete(branch)
            raise

        return mr.web_url

    def close(self) -> None:
        """Close the underlying HTTP session and release connections."""
        self._gitlab.session.close()
