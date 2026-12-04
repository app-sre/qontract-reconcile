"""Recursive OWNERS map construction and per-path resolution.

Ported from ``reconcile/utils/repo_owners.py`` for use in qontract-api. The
legacy implementation walked the repository tree, parsed every OWNERS file, and
resolved per-path owners in memory. This module keeps that behaviour while
returning typed models (ADR-012) and using POSIX paths explicitly, since VCS
paths are always slash-separated.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Protocol

from qontract_utils.vcs.models import RepoOwners, RepoOwnersMap
from qontract_utils.vcs.owners_parser import OwnersFileSourceProtocol, OwnersParser

if TYPE_CHECKING:
    from collections.abc import Iterable

    from qontract_utils.vcs.models import RepoTreeItem

_OWNERS_FILE_NAME = "OWNERS"
_ROOT_DIRECTORY = "."


class OwnersSourceProtocol(OwnersFileSourceProtocol, Protocol):
    """VCS client surface needed to build a recursive OWNERS map."""

    def get_repository_tree(self, ref: str, *, recursive: bool) -> list[RepoTreeItem]:
        """List repository files and directories at ``ref``."""
        ...


def _parent_directory(owners_file: str) -> str:
    """Return the repository-relative directory containing an OWNERS file."""
    return str(PurePosixPath(owners_file).parent)


def _is_ancestor(owned_directory: str, path: str) -> bool:
    """Return whether ``owned_directory`` contains ``path``.

    The root OWNERS file applies to every path, matching the legacy
    ``os.path.commonpath`` check.
    """
    if owned_directory == _ROOT_DIRECTORY:
        return True

    owned = PurePosixPath(owned_directory)
    candidate = PurePosixPath(path)
    return candidate == owned or owned in candidate.parents


def _union_owners(owners: Iterable[RepoOwners]) -> RepoOwners:
    """Merge owner lists from several directories into sorted lists."""
    approvers: set[str] = set()
    reviewers: set[str] = set()
    for entry in owners:
        approvers.update(entry.approvers)
        reviewers.update(entry.reviewers)

    return RepoOwners(
        approvers=sorted(approvers),
        reviewers=sorted(reviewers),
    )


def build_owners_map(
    vcs_client: OwnersSourceProtocol,
    ref: str = "master",
) -> RepoOwnersMap:
    """Parse every OWNERS file in the repository at ``ref``.

    One parser instance is reused so OWNERS_ALIASES is fetched once per map
    build. Files that are missing or cannot be parsed are skipped rather than
    recorded as empty entries, so an invalid nested file does not shadow owners
    inherited from a parent directory.
    """
    tree = vcs_client.get_repository_tree(ref=ref, recursive=True)
    parser = OwnersParser(vcs_client=vcs_client, ref=ref)

    owners: dict[str, RepoOwners] = {}
    for item in tree:
        if PurePosixPath(item.path).name != _OWNERS_FILE_NAME:
            continue

        parsed = parser.parse_owners_file(item.path)
        if parsed is None:
            continue

        owners[_parent_directory(item.path)] = parsed

    return RepoOwnersMap(owners=owners)


class PathOwnersResolver:
    """Resolve inherited and closest owners for repository paths."""

    def __init__(self, owners_map: RepoOwnersMap) -> None:
        self._owners_map = owners_map

    @property
    def owners_map(self) -> RepoOwnersMap:
        return self._owners_map

    def get_path_owners(self, path: str) -> RepoOwners:
        """Return owners from the root and every ancestor directory."""
        return _union_owners(
            entry
            for directory, entry in self._owners_map.owners.items()
            if _is_ancestor(directory, path)
        )

    def get_path_closest_owners(self, path: str) -> RepoOwners:
        """Return owners from the deepest ancestor directory."""
        candidates = [
            directory
            for directory in self._owners_map.owners
            if _is_ancestor(directory, path)
        ]
        if not candidates:
            return RepoOwners()

        elected = max(
            candidates,
            key=lambda directory: len(PurePosixPath(directory).parts),
        )
        return self._owners_map.owners[elected]
