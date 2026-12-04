"""VCS Workspace Client with two-tier caching and distributed locking."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self

from qontract_utils.vcs.models import RepoOwners, RepoOwnersMap
from qontract_utils.vcs.owners_parser import OwnersParser
from qontract_utils.vcs.repo_owners import build_owners_map

if TYPE_CHECKING:
    from datetime import datetime

    from qontract_utils.vcs.models import (
        MergeRequest,
        MergeRequestNote,
        RepoProjectMetadata,
    )
    from qontract_utils.vcs.provider_protocol import CreateMergeRequestInput

    from qontract_api.cache import CacheBackend
    from qontract_api.config import Settings
    from qontract_api.external.vcs.provider_factory import VCSProviderFactory


class VCSWorkspaceClient:
    """VCS Workspace Client with caching for OWNERS files.

    Provides two-tier caching (memory + Redis) with distributed locking for
    repository OWNERS data. Uses provider factory for extensible provider support.

    Args:
        repo_url: Repository URL (e.g., https://github.com/owner/repo)
        provider_factory: VCS provider factory for creating API clients
        cache: Cache backend for distributed cache
        settings: Application settings with VCS configuration

    Example:
        >>> factory = VCSProviderFactory(registry, cache, settings, token_providers)
        >>> client = VCSWorkspaceClient(
        ...     repo_url="https://github.com/owner/repo",
        ...     provider_factory=factory,
        ...     cache=cache,
        ...     settings=settings,
        ... )
        >>> owners = client.get_owners(owners_file="/OWNERS", ref="main")
    """

    def __init__(
        self,
        repo_url: str,
        provider_factory: VCSProviderFactory,
        cache: CacheBackend,
        settings: Settings,
        *,
        ssl_verify: bool = True,
    ) -> None:
        """Initialize VCS workspace client.

        Args:
            repo_url: Repository URL
            provider_factory: VCS provider factory (dependency injection)
            cache: Cache backend
            settings: Application settings
            ssl_verify: Whether to verify the VCS server's TLS certificate
        """
        self.repo_url = repo_url
        self._cache = cache
        self._settings = settings

        # Provider factory creates API client with rate limiting
        self._api_client, provider_name = provider_factory.create_api_client(
            repo_url, ssl_verify=ssl_verify
        )

        self.provider_name = provider_name

    def get_owners(self, owners_file: str, ref: str) -> RepoOwners:
        """Get OWNERS data for repository path with caching.

        Implements two-tier caching with distributed locking:
        1. Check cache for existing data
        2. If cache miss: acquire lock, fetch from VCS API, update cache
        3. Return cached data

        Args:
            owners_file: Owners file path
            ref: Git reference (branch, tag, commit SHA)

        Returns:
            RepoOwners with approvers and reviewers lists
        """
        # Cache key includes repo_url, path, and ref
        cache_key = f"vcs:owners:{self.repo_url}:{owners_file}:{ref}"

        # Try to get from cache first
        cached_owners = self._cache.get_obj(cache_key, RepoOwners)
        if cached_owners is not None:
            return cached_owners

        # Cache miss - acquire lock and fetch from API
        with self._cache.lock(cache_key, timeout=30):
            # Double-check cache after acquiring lock (another process may have updated it)
            cached_owners = self._cache.get_obj(cache_key, RepoOwners)
            if cached_owners is not None:
                return cached_owners

            # Fetch from VCS API
            owners = self._fetch_owners(owners_file, ref)

            # Update cache
            self._cache.set_obj(
                cache_key,
                owners,
                ttl=self._settings.vcs.owners_cache_ttl,
            )

            return owners

    def get_owners_map(self, ref: str) -> RepoOwnersMap:
        """Get the recursive OWNERS map for a repository reference.

        The whole map is cached under one key rather than each file, so a cache
        hit costs one Redis read. Callers should pass a commit SHA so a new
        commit produces a new key and stale approvals are impossible.
        """
        cache_key = f"vcs:owners_map:{self.repo_url}:{ref}"

        if (cached := self._cache.get_obj(cache_key, RepoOwnersMap)) is not None:
            return cached

        with self._cache.lock(cache_key, timeout=30):
            if (cached := self._cache.get_obj(cache_key, RepoOwnersMap)) is not None:
                return cached

            owners_map = self._fetch_owners_map(ref)
            self._cache.set_obj(
                cache_key,
                owners_map,
                ttl=self._settings.vcs.owners_cache_ttl,
            )
            return owners_map

    def find_merge_request(self, title: str) -> str | None:
        """Find an open merge request by title.

        Args:
            title: MR title to search for (exact match)

        Returns:
            URL of the open merge request, or None if not found

        """
        return self._api_client.find_merge_request(title)

    def create_merge_request(self, mr_input: CreateMergeRequestInput) -> str:
        """Create a merge request with file changes.

        Delegates to the underlying VCS API client.

        Args:
            mr_input: Merge request details including file operations

        Returns:
            URL of the created merge request

        """
        return self._api_client.create_merge_request(mr_input)

    def get_file(self, path: str, ref: str) -> str | None:
        """Get file content from repository.

        Delegates to the underlying VCS API client (no caching).

        Args:
            path: File path relative to repository root
            ref: Git reference (branch, tag, commit SHA)

        Returns:
            File content as string, or None if not found
        """
        return self._api_client.get_file(path, ref=ref)

    def get_project_metadata(self) -> RepoProjectMetadata:
        """Return repository metadata, including the default branch."""
        return self._api_client.get_project_metadata()

    def get_ref_commit_sha(self, ref: str) -> str:
        """Return the commit SHA at the tip of a ref."""
        return self._api_client.get_ref_commit_sha(ref)

    def list_open_merge_requests(self) -> list[MergeRequest]:
        """List open merge requests."""
        return self._api_client.list_open_merge_requests()

    def get_latest_commit_created_at(self, iid: int) -> datetime | None:
        """Return the newest commit timestamp on a merge request."""
        return self._api_client.get_latest_commit_created_at(iid)

    def get_changed_paths(self, iid: int) -> list[str]:
        """Return the files changed by a merge request."""
        return self._api_client.get_changed_paths(iid)

    def list_notes(self, iid: int) -> list[MergeRequestNote]:
        """Return non-system notes on a merge request."""
        return self._api_client.list_notes(iid)

    def current_username(self) -> str:
        """Return the authenticated VCS username."""
        return self._api_client.current_username()

    def add_label(self, iid: int, label: str) -> None:
        """Add a label to a merge request."""
        self._api_client.add_label(iid, label)

    def remove_label(self, iid: int, label: str) -> None:
        """Remove a label from a merge request."""
        self._api_client.remove_label(iid, label)

    def create_note(self, iid: int, body: str) -> None:
        """Create a note on a merge request."""
        self._api_client.create_note(iid, body)

    def delete_note(self, iid: int, note_id: int) -> None:
        """Delete a note from a merge request."""
        self._api_client.delete_note(iid, note_id)

    def _fetch_owners(self, owners_file: str, ref: str) -> RepoOwners:
        """Fetch OWNERS data from VCS API.

        Args:
            owners_file: Owners file path
            ref: Git reference (branch, tag, commit SHA)

        Returns:
            RepoOwners with approvers and reviewers
        """
        parser = OwnersParser(vcs_client=self._api_client, ref=ref)
        return parser.get_owners(owners_file)

    def _fetch_owners_map(self, ref: str) -> RepoOwnersMap:
        """Build the recursive OWNERS map from the VCS API."""
        return build_owners_map(self._api_client, ref=ref)

    def close(self) -> None:
        """Close the underlying VCS API client when it supports cleanup."""
        close = getattr(self._api_client, "close", None)
        if callable(close):
            close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
