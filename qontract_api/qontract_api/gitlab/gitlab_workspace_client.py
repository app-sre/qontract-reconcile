"""GitlabWorkspaceClient: Caching layer for GitLab group/project data.

Layer 2 (Cache + Compute) following ADR-014.

Scoped to a single GitLab instance (one token, many groups)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Self

from pydantic import BaseModel
from qontract_utils.gitlab_api import (
    GitlabAccessLevel,
    GitlabApi,
    GitlabGroup,
    GitlabGroupMember,
    GitlabProject,
    GitlabUser,
)

from qontract_api.logger import get_logger

if TYPE_CHECKING:
    from qontract_api.cache.base import CacheBackend
    from qontract_api.config import Settings

logger = get_logger(__name__)


class CachedGroup(BaseModel, frozen=True):
    """Serializable wrapper for a GitlabGroup's cacheable fields."""

    id: int
    project_names: list[str]


class CachedGroupMembers(BaseModel, frozen=True):
    """Serializable wrapper for a group's cached member list."""

    members: list[GitlabGroupMember]


class CachedGroupExists(BaseModel, frozen=True):
    """Serializable wrapper for a group existence check."""

    exists: bool


class GitlabWorkspaceClient:
    """Layer 2 for GitLab group/project administration."""

    def __init__(
        self,
        gitlab_api: GitlabApi,
        url: str,
        cache: CacheBackend,
        settings: Settings,
    ) -> None:
        self.gitlab_api = gitlab_api
        self._url = url.rstrip("/")
        self.cache = cache
        self.settings = settings

    def _cache_key_group(self, group_name: str) -> str:
        return f"gitlab:{self._url}:group:{group_name}:projects"

    def _cache_key_members(self, group_name: str) -> str:
        return f"gitlab:{self._url}:group:{group_name}:members"

    def _cache_key_user(self, username: str) -> str:
        return f"gitlab:{self._url}:user:{username}"

    def _cache_key_group_exists(self, group_name: str) -> str:
        return f"gitlab:{self._url}:group:{group_name}:exists"

    # ------------------------------------------------------------------
    # Cached read
    # ------------------------------------------------------------------

    def get_group(self, group_name: str) -> GitlabGroup:
        """Fetch a group and its project names (cached).

        Returns:
            GitlabGroup with id, full_path and project_names
        """
        cache_key = self._cache_key_group(group_name)

        if cached := self.cache.get_obj(cache_key, CachedGroup):
            return GitlabGroup(
                id=cached.id, full_path=group_name, project_names=cached.project_names
            )

        with self.cache.lock(cache_key):
            if cached := self.cache.get_obj(cache_key, CachedGroup):
                return GitlabGroup(
                    id=cached.id,
                    full_path=group_name,
                    project_names=cached.project_names,
                )

            group = self.gitlab_api.get_group(group_name)
            self.cache.set_obj(
                cache_key,
                CachedGroup(id=group.id, project_names=group.project_names),
                self.settings.gitlab_projects.group_projects_cache_ttl,
            )
            return group

    def group_exists(self, group_name: str) -> bool:
        """Return whether a group path exists (cached, including misses)."""
        cache_key = self._cache_key_group_exists(group_name)

        if (cached := self.cache.get_obj(cache_key, CachedGroupExists)) is not None:
            return cached.exists

        with self.cache.lock(cache_key):
            if (cached := self.cache.get_obj(cache_key, CachedGroupExists)) is not None:
                return cached.exists

            exists = self.gitlab_api.group_exists(group_name)
            ttl = (
                self.settings.gitlab_projects.group_members_cache_ttl
                if exists
                else self.settings.gitlab_projects.group_not_found_cache_ttl
            )
            self.cache.set_obj(cache_key, CachedGroupExists(exists=exists), ttl)
            return exists

    def get_group_members(
        self, group_name: str, *, use_cache: bool = True
    ) -> list[GitlabGroupMember]:
        """Fetch a group's members, excluding bot users.

        Approval decisions use ``use_cache=False`` so a membership removal in
        GitLab takes effect before the next approval.
        """
        cache_key = self._cache_key_members(group_name)

        if use_cache and (cached := self.cache.get_obj(cache_key, CachedGroupMembers)):
            return cached.members

        with self.cache.lock(cache_key):
            if use_cache and (
                cached := self.cache.get_obj(cache_key, CachedGroupMembers)
            ):
                return cached.members

            members = self.gitlab_api.get_group_members(group_name)
            self.cache.set_obj(
                cache_key,
                CachedGroupMembers(members=members),
                self.settings.gitlab_projects.group_members_cache_ttl,
            )
            return members

    def get_user_by_username(self, username: str) -> GitlabUser:
        """Resolve a username to its GitLab user ID (cached)."""
        cache_key = self._cache_key_user(username)

        if cached := self.cache.get_obj(cache_key, GitlabUser):
            return cached

        with self.cache.lock(cache_key):
            if cached := self.cache.get_obj(cache_key, GitlabUser):
                return cached

            user = self.gitlab_api.get_user_by_username(username)
            self.cache.set_obj(
                cache_key, user, self.settings.gitlab_projects.group_members_cache_ttl
            )
            return user

    # ------------------------------------------------------------------
    # Mutations
    # ------------------------------------------------------------------

    def create_project(
        self, group_name: str, group_id: int, name: str
    ) -> GitlabProject:
        """Create a project under the group and invalidate its cached project list."""
        cache_key = self._cache_key_group(group_name)
        with self.cache.lock(cache_key):
            try:
                project = self.gitlab_api.create_project(group_id, name)
            finally:
                self.cache.delete(cache_key)
            logger.info(
                "Created project",
                project_id=project.id,
                path_with_namespace=project.path_with_namespace,
            )
            return project

    def add_group_member(
        self, group_name: str, user_id: int, access_level: GitlabAccessLevel
    ) -> GitlabGroupMember:
        """Add a user to the group and invalidate its cached member list."""
        cache_key = self._cache_key_members(group_name)
        with self.cache.lock(cache_key):
            try:
                member = self.gitlab_api.add_group_member(
                    group_name, user_id, access_level
                )
            finally:
                self.cache.delete(cache_key)
            logger.info(
                "Added group member",
                group=group_name,
                username=member.username,
                access_level=access_level,
            )
            return member

    def remove_group_member(self, group_name: str, member_id: int) -> None:
        """Remove a member from the group and invalidate its cached member list."""
        cache_key = self._cache_key_members(group_name)
        with self.cache.lock(cache_key):
            try:
                self.gitlab_api.remove_group_member(group_name, member_id)
            finally:
                self.cache.delete(cache_key)
            logger.info("Removed group member", group=group_name, member_id=member_id)

    def update_group_member_access(
        self, group_name: str, member_id: int, access_level: GitlabAccessLevel
    ) -> GitlabGroupMember:
        """Change a group member's access level and invalidate its cached member list."""
        cache_key = self._cache_key_members(group_name)
        with self.cache.lock(cache_key):
            try:
                member = self.gitlab_api.update_group_member_access(
                    group_name, member_id, access_level
                )
            finally:
                self.cache.delete(cache_key)
            logger.info(
                "Updated group member access",
                group=group_name,
                username=member.username,
                access_level=access_level,
            )
            return member

    def close(self) -> None:
        self.gitlab_api.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
