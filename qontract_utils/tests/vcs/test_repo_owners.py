"""Tests for recursive OWNERS map building and per-path resolution."""

from collections import Counter

import pytest
from qontract_utils.vcs.models import RepoOwners, RepoOwnersMap, RepoTreeItem
from qontract_utils.vcs.repo_owners import PathOwnersResolver, build_owners_map


class FakeVcsClient:
    """Minimal VCS client for OWNERS map tests."""

    repo_url = "https://gitlab.example.com/group/project"

    def __init__(self, files: dict[str, str | None], paths: list[str]) -> None:
        self.files = files
        self.tree = [
            RepoTreeItem(path=path, type="tree" if path.endswith("/") else "blob")
            for path in paths
        ]
        self.file_reads: Counter[str] = Counter()
        self.read_errors: set[str] = set()

    def get_file(self, path: str, ref: str) -> str | None:  # ruff: ignore[unused-method-argument]
        self.file_reads[path] += 1
        if path in self.read_errors:
            raise RuntimeError(f"read failed for {path}")
        return self.files.get(path)

    def get_repository_tree(
        self,
        ref: str,  # ruff: ignore[unused-method-argument]
        *,
        recursive: bool,  # ruff: ignore[unused-method-argument]
    ) -> list[RepoTreeItem]:
        return self.tree


def _client(files: dict[str, str | None], paths: list[str]) -> FakeVcsClient:
    return FakeVcsClient(files=files, paths=paths)


def test_build_owners_map_resolves_nested_files_and_aliases() -> None:
    """Build a map keyed by directory with aliases resolved."""
    client = _client(
        files={
            "OWNERS": "approvers:\n  - root\n",
            "OWNERS_ALIASES": ("aliases:\n  platform:\n    - alice\n    - bob\n"),
            "src/OWNERS": "approvers:\n  - platform\nreviewers:\n  - carol\n",
        },
        paths=[
            "OWNERS",
            "OWNERS_ALIASES",
            "src/OWNERS",
            "src/main.py",
            "src/deep/OWNERS",
        ],
    )

    owners_map = build_owners_map(client, ref="main")

    assert owners_map == RepoOwnersMap(
        owners={
            ".": RepoOwners(approvers=["root"]),
            "src": RepoOwners(approvers=["alice", "bob"], reviewers=["carol"]),
        }
    )


def test_build_owners_map_skips_missing_and_invalid_files() -> None:
    """Skip files that are missing or not a YAML mapping."""
    client = _client(
        files={
            "OWNERS": "- not\n- a\n- mapping\n",
            "broken/OWNERS": None,
        },
        paths=["OWNERS", "broken/OWNERS", "src/OWNERS"],
    )

    assert build_owners_map(client, ref="main") == RepoOwnersMap()


def test_build_owners_map_aborts_on_read_error() -> None:
    """Abort the build rather than caching a map missing a directory."""
    client = _client(
        files={
            "OWNERS": "approvers:\n  - root\n",
            "src/OWNERS": "approvers:\n  - alice\n",
        },
        paths=["OWNERS", "src/OWNERS"],
    )
    client.read_errors.add("src/OWNERS")

    with pytest.raises(RuntimeError, match="src/OWNERS"):
        build_owners_map(client, ref="main")


def test_build_owners_map_aborts_on_alias_read_error() -> None:
    """Abort the build when the alias file cannot be read."""
    client = _client(
        files={
            "OWNERS": "approvers:\n  - root\n",
            "OWNERS_ALIASES": "aliases: {}\n",
        },
        paths=["OWNERS", "OWNERS_ALIASES"],
    )
    client.read_errors.add("OWNERS_ALIASES")

    with pytest.raises(RuntimeError, match="OWNERS_ALIASES"):
        build_owners_map(client, ref="main")


def test_build_owners_map_only_reads_files_named_owners() -> None:
    """Ignore other files, including OWNERS_ALIASES, when building the map."""
    client = _client(
        files={
            "OWNERS.md": "approvers:\n  - nope\n",
            "src/OWNERS": "approvers:\n  - alice\n",
        },
        paths=["OWNERS.md", "src/OWNERS", "OWNERS_ALIASES"],
    )

    owners_map = build_owners_map(client, ref="main")

    assert set(owners_map.owners) == {"src"}


def test_build_owners_map_reads_aliases_once() -> None:
    """Read OWNERS_ALIASES a single time for all OWNERS files."""
    client = _client(
        files={
            "OWNERS_ALIASES": "aliases:\n  team:\n    - alice\n",
            "OWNERS": "approvers:\n  - team\n",
            "src/OWNERS": "approvers:\n  - team\n",
            "src/api/OWNERS": "approvers:\n  - team\n",
        },
        paths=["OWNERS_ALIASES", "OWNERS", "src/OWNERS", "src/api/OWNERS"],
    )

    build_owners_map(client, ref="main")

    assert client.file_reads["OWNERS_ALIASES"] == 1


def test_path_owners_include_all_ancestors_and_root() -> None:
    """A path inherits owners from root and every ancestor directory."""
    owners_map = RepoOwnersMap(
        owners={
            ".": RepoOwners(approvers=["root"]),
            "src": RepoOwners(approvers=["alice"], reviewers=["bob"]),
            "src/api": RepoOwners(approvers=["carol"]),
        }
    )
    resolver = PathOwnersResolver(owners_map=owners_map)

    owners = resolver.get_path_owners("src/api/main.py")

    assert owners.approvers == ["alice", "carol", "root"]
    assert owners.reviewers == ["bob"]


def test_path_closest_owners_picks_deepest_ancestor() -> None:
    """The closest owners come from the longest matching ancestor."""
    owners_map = RepoOwnersMap(
        owners={
            ".": RepoOwners(approvers=["root"]),
            "src": RepoOwners(approvers=["alice"]),
            "src/api": RepoOwners(approvers=["carol"], reviewers=["dave"]),
        }
    )
    resolver = PathOwnersResolver(owners_map=owners_map)

    owners = resolver.get_path_closest_owners("src/api/handlers/main.py")

    assert owners == RepoOwners(approvers=["carol"], reviewers=["dave"])


def test_path_closest_owners_uses_component_depth_not_string_length() -> None:
    """A single-letter directory outranks the root even when both are short."""
    owners_map = RepoOwnersMap(
        owners={
            ".": RepoOwners(approvers=["root"]),
            "a": RepoOwners(approvers=["alice"]),
        }
    )
    resolver = PathOwnersResolver(owners_map=owners_map)

    assert resolver.get_path_closest_owners("a/file.py") == RepoOwners(
        approvers=["alice"]
    )


def test_path_closest_owners_falls_back_to_root() -> None:
    """A path outside any nested OWNERS directory inherits root owners."""
    owners_map = RepoOwnersMap(owners={".": RepoOwners(approvers=["root"])})
    resolver = PathOwnersResolver(owners_map=owners_map)

    owners = resolver.get_path_closest_owners("docs/readme.md")

    assert owners == RepoOwners(approvers=["root"])


def test_path_owners_with_empty_map() -> None:
    """An empty map yields empty owners for every path."""
    resolver = PathOwnersResolver(owners_map=RepoOwnersMap())

    assert resolver.get_path_owners("src/main.py") == RepoOwners()
    assert resolver.get_path_closest_owners("src/main.py") == RepoOwners()


def test_non_ancestor_directories_do_not_contribute() -> None:
    """Sibling directories with a common prefix are not ancestors."""
    owners_map = RepoOwnersMap(
        owners={
            "src": RepoOwners(approvers=["alice"]),
            "src-other": RepoOwners(approvers=["bob"]),
        }
    )
    resolver = PathOwnersResolver(owners_map=owners_map)

    owners = resolver.get_path_owners("src-other/main.py")

    assert owners.approvers == ["bob"]
