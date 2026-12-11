"""Tests for the legacy-compatible OWNERS report formatter."""

from typing import TYPE_CHECKING

from qontract_api.integrations.gitlab_owners.domain import ChangeReport
from qontract_api.integrations.gitlab_owners.report import format_report

if TYPE_CHECKING:
    from collections.abc import Mapping


def test_format_report_single_closest_group() -> None:
    """A single closest-approver group uses the singular heading."""
    report: Mapping[str, ChangeReport] = {
        "a.txt": ChangeReport(
            approvers=["root", "alice"],
            closest_approvers=["alice"],
            reviewers=[],
            closest_reviewers=["rev1"],
        )
    }

    assert format_report(report) == (
        '[OWNERS] You will need a "/lgtm" from at least one person from '
        "the following group:\n\n"
        "* alice\n"
        "\nIn case of emergency, the override approvers "
        "(from parent directories) are:\n\n"
        "* root\n"
        "\nRelevant reviewers (with no merge rights) are:\n\n"
        "* rev1"
    )


def test_format_report_multiple_closest_groups() -> None:
    """Multiple groups use the plural heading and sorted group lines."""
    report: Mapping[str, ChangeReport] = {
        "a.txt": ChangeReport(closest_approvers=["bob"]),
        "b.txt": ChangeReport(closest_approvers=["alice"]),
    }

    assert format_report(report) == (
        '[OWNERS] You will need a "/lgtm" from at least one person from '
        "each of the following groups:\n\n"
        "* alice\n"
        "* bob"
    )


def test_format_report_empty() -> None:
    """No entries produce no comment."""
    assert format_report({}) == ""


def test_format_report_marks_inherited_approvers() -> None:
    """Inherited approvers still produce a bot-report marker."""
    report: Mapping[str, ChangeReport] = {
        "a.txt": ChangeReport(approvers=["root"]),
    }

    assert format_report(report).startswith("[OWNERS]")


def test_format_report_overlapping_groups_is_path_order_independent() -> None:
    """Equivalent legacy reports do not depend on changed-path order."""
    first: Mapping[str, ChangeReport] = {
        "a/file": ChangeReport(closest_approvers=["alice", "bob"]),
        "b/file": ChangeReport(closest_approvers=["bob", "carol"]),
    }
    second: Mapping[str, ChangeReport] = {
        "b/file": ChangeReport(closest_approvers=["bob", "carol"]),
        "a/file": ChangeReport(closest_approvers=["alice", "bob"]),
    }

    assert format_report(first) == format_report(second)


def test_format_report_excludes_duplicates_across_sections() -> None:
    """Owners already listed in a higher section are not repeated."""
    report: Mapping[str, ChangeReport] = {
        "a.txt": ChangeReport(
            approvers=["alice", "root"],
            closest_approvers=["alice"],
            reviewers=["alice", "root", "rev2"],
            closest_reviewers=["alice", "root", "rev1"],
        )
    }

    assert format_report(report) == (
        '[OWNERS] You will need a "/lgtm" from at least one person from '
        "the following group:\n\n"
        "* alice\n"
        "\nIn case of emergency, the override approvers "
        "(from parent directories) are:\n\n"
        "* root\n"
        "\nRelevant reviewers (with no merge rights) are:\n\n"
        "* rev1\n"
        "\nOther reviewers (with no merge rights) from parent "
        "directories are:\n\n"
        "* rev2"
    )
