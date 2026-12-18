"""VCS (Version Control System) API clients for GitHub and GitLab.

Provides a unified interface for interacting with Git repositories across
different platforms (GitHub, GitLab) to fetch OWNERS files and repository data.

Following ADR-011: Dependency Injection Pattern
Following ADR-014: Three-Layer Architecture (Layer 1)
Following ADR-017: VCS Provider Registry Pattern
"""

from qontract_utils.vcs.app_interface_paths import normalize_app_interface_path
from qontract_utils.vcs.models import (
    MergeRequest,
    MergeRequestCommit,
    MergeRequestNote,
    MergeRequestState,
    OwnersFileData,
    Provider,
    RepoOwners,
    RepoOwnersMap,
    RepoProjectMetadata,
    RepoTreeItem,
)
from qontract_utils.vcs.owners_parser import OwnersParser
from qontract_utils.vcs.provider_protocol import VCSApiProtocol, VCSProviderProtocol
from qontract_utils.vcs.provider_registry import (
    VCSProviderRegistry,
    get_default_registry,
)
from qontract_utils.vcs.providers.github_client import GitHubRepoApi
from qontract_utils.vcs.providers.github_provider import (
    GitHubProvider,
    GitHubProviderSettings,
)
from qontract_utils.vcs.providers.gitlab_client import GitLabRepoApi
from qontract_utils.vcs.providers.gitlab_provider import (
    GitLabProvider,
    GitLabProviderSettings,
)
from qontract_utils.vcs.repo_owners import PathOwnersResolver, build_owners_map
from qontract_utils.vcs.vcs_client import VCSClient

__all__ = [
    "GitHubProvider",
    "GitHubProviderSettings",
    "GitHubRepoApi",
    "GitLabProvider",
    "GitLabProviderSettings",
    "GitLabRepoApi",
    "MergeRequest",
    "MergeRequestCommit",
    "MergeRequestNote",
    "MergeRequestState",
    "OwnersFileData",
    "OwnersParser",
    "PathOwnersResolver",
    "Provider",
    "RepoOwners",
    "RepoOwnersMap",
    "RepoProjectMetadata",
    "RepoTreeItem",
    "VCSApiProtocol",
    "VCSClient",
    "VCSProviderProtocol",
    "VCSProviderRegistry",
    "build_owners_map",
    "get_default_registry",
    "normalize_app_interface_path",
]
