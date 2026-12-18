"""OWNERS file parser for repository ownership data.

Parses OWNERS and OWNERS_ALIASES files following Kubernetes-style format.
Ported from reconcile/utils/repo_owners.py but modernized to ADR standards.

Following ADR-012: Fully Typed Pydantic Models Over Nested Dicts
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Protocol

from qontract_utils.ruamel import create_ruamel_instance, yaml
from qontract_utils.vcs.models import OwnersFileData, RepoOwners

logger = logging.getLogger(__name__)


class OwnersAliasesParseError(Exception):
    """Raised when OWNERS_ALIASES exists but cannot be parsed."""


class OwnersFileSourceProtocol(Protocol):
    """Minimal VCS client surface needed to read OWNERS files."""

    repo_url: str

    def get_file(self, path: str, ref: str) -> str | None:
        """Fetch a file's content at ``ref``."""
        ...


class OwnersParser:
    """Parser for OWNERS files in Git repositories.

    Supports:
    - OWNERS files with approvers and reviewers lists
    - OWNERS_ALIASES files for alias resolution

    Args:
        vcs_client: VCS API client (GitHubRepoApi or GitLabRepoApi)
        ref: Git reference (branch, tag, commit SHA)
    """

    def __init__(
        self,
        vcs_client: OwnersFileSourceProtocol,
        ref: str = "master",
        yaml_client: Callable[..., yaml.YAML] | None = None,
    ) -> None:
        self._vcs_client = vcs_client
        self._ref = ref
        self._repo_url = vcs_client.repo_url
        self._aliases: dict[str, list[str]] | None = None
        self._yaml = (
            yaml_client() if yaml_client else create_ruamel_instance(typ="safe")
        )

    def get_owners(self, owners_file: str = "/OWNERS") -> RepoOwners:
        """Get owners defined in OWNERS file at specified path.

        Args:
            owners_file: Path to OWNERS file (default: "/OWNERS")

        Returns:
            RepoOwners with approvers and reviewers from OWNERS file at path

        Note:
            Read errors are caught here so single-file consumers keep their
            fail-closed behaviour. Callers that build a recursive map use
            parse_owners_file directly so a read error aborts the build instead
            of publishing an incomplete map.
        """
        try:
            owners = self.parse_owners_file(owners_file)
        except Exception as e:  # ruff: ignore[blind-except]
            logger.warning(
                f"Non-parsable OWNERS file: {self._repo_url}/{owners_file} - {e}"
            )
            return RepoOwners(approvers=[], reviewers=[])

        return owners if owners is not None else RepoOwners(approvers=[], reviewers=[])

    def parse_owners_file(self, owners_file: str = "/OWNERS") -> RepoOwners | None:
        """Parse an OWNERS file, distinguishing absence from read failure.

        Args:
            owners_file: Path to OWNERS file (default: "/OWNERS")

        Returns:
            RepoOwners when the file exists and parses, otherwise None. A file
            that exists but defines no approvers or reviewers returns an empty
            RepoOwners. Callers that build a per-directory map use None to skip
            the directory instead of shadowing inherited owners with an empty
            entry.

        Raises:
            Exception: propagated from the VCS client when the file cannot be
                read. A transient read failure must not be cached as a missing
                OWNERS file.
        """
        owners_file = owners_file.lstrip("/")
        raw_owners = self._vcs_client.get_file(path=owners_file, ref=self._ref)
        if not raw_owners:
            return None

        if self._aliases is None:
            try:
                self._aliases = self._get_aliases()
            except OwnersAliasesParseError as e:
                # A malformed alias file is treated like a malformed OWNERS
                # file: skip this directory. Read failures are not caught here
                # and propagate to abort the map build.
                logger.warning(
                    f"Non-parsable OWNERS_ALIAS file: "
                    f"{self._repo_url}/OWNERS_ALIASES - {e}"
                )
                return None

        try:
            owners_data = self._parse_owners_file(raw_owners)

            approvers = self._resolve_aliases(owners_data.approvers)
            reviewers = self._resolve_aliases(owners_data.reviewers)

            return RepoOwners(
                approvers=sorted(approvers),
                reviewers=sorted(reviewers),
            )
        except Exception as e:  # ruff: ignore[blind-except]
            logger.warning(
                f"Non-parsable OWNERS file: {self._repo_url}/{owners_file} - {e}"
            )
            return None

    def _parse_owners_file(self, content: str) -> OwnersFileData:
        """Parse OWNERS file YAML content.

        Args:
            content: OWNERS file content as string

        Returns:
            OwnersFileData with approvers/reviewers lists

        Raises:
            yaml.parser.ParserError: If YAML is invalid
            ValueError: If YAML is not a dict or empty
        """
        owners = self._yaml.load(content)

        if owners is None:
            raise ValueError("Empty OWNERS file")

        if not isinstance(owners, dict):
            raise TypeError("OWNERS file content is not a dictionary")

        return OwnersFileData(
            approvers=owners.get("approvers") or [],
            reviewers=owners.get("reviewers") or [],
        )

    def _resolve_aliases(self, usernames: list[str]) -> set[str]:
        """Resolve aliases from OWNERS_ALIASES file.

        Args:
            usernames: List of usernames (may include aliases)

        Returns:
            Set of resolved usernames (aliases expanded to actual users)
        """
        if self._aliases is None:
            self._aliases = self._get_aliases()

        resolved: set[str] = set()
        for username in usernames:
            if username in self._aliases:
                # Expand alias to list of users
                resolved.update(self._aliases[username])
            else:
                # Not an alias, add directly
                resolved.add(username)

        return resolved

    def _get_aliases(self) -> dict[str, list[str]]:
        """Parse OWNERS_ALIASES file.

        Returns:
            Dictionary mapping alias name to list of usernames
            Example: {"platform-team": ["user1", "user2"]}
        """
        raw_aliases = self._vcs_client.get_file(path="OWNERS_ALIASES", ref=self._ref)
        if not raw_aliases:
            return {}

        try:
            return self._parse_aliases(raw_aliases)
        except (TypeError, ValueError, yaml.YAMLError) as e:
            raise OwnersAliasesParseError(str(e)) from e

    def _parse_aliases(self, content: str) -> dict[str, list[str]]:
        """Parse OWNERS_ALIASES content into alias mappings."""
        aliases_data = self._yaml.load(content)
        if not aliases_data:
            return {}

        if not isinstance(aliases_data, dict):
            raise TypeError("OWNERS_ALIASES file content is not a dictionary")

        aliases = aliases_data.get("aliases", {})
        if not isinstance(aliases, dict):
            raise TypeError("OWNERS_ALIASES aliases field is not a dictionary")

        return aliases
