"""Byte-compatible port of the legacy OWNERS approval report formatter.

The legacy integration compares an existing comment body against this exact
text to decide whether to post another comment. Any formatting change would
create duplicate comments after cutover.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

    from qontract_api.integrations.gitlab_owners.domain import ChangeReport

COMMENT_PREFIX = "[OWNERS]"


def format_report(  # ruff: ignore[complex-structure, too-many-branches, too-many-statements]
    report: Mapping[str, ChangeReport],
) -> str:
    """Format approval gaps as the legacy Markdown comment."""
    markdown_report = ""

    closest_approvers: list[list[str]] = []
    for path in sorted(report):
        owners = report[path]
        if owners.closest_approvers is None:
            continue

        new_group = [
            closest_approver
            for closest_approver in owners.closest_approvers
            if not any(closest_approver in group for group in closest_approvers)
        ]
        if new_group:
            closest_approvers.append(new_group)

    if closest_approvers:
        if len(closest_approvers) == 1:
            markdown_report += (
                f'{COMMENT_PREFIX} You will need a "/lgtm" from at least one '
                "person from the following group:\n\n"
            )
        else:
            markdown_report += (
                f'{COMMENT_PREFIX} You will need a "/lgtm" from at least one '
                "person from each of the following groups:\n\n"
            )

    for group in sorted(closest_approvers):
        markdown_report += f"* {', '.join(group)}\n"

    approvers: set[str] = set()
    for path in sorted(report):
        owners = report[path]
        if owners.approvers is None:
            continue

        for approver in owners.approvers:
            if not any(approver in group for group in closest_approvers):
                approvers.add(approver)

    if approvers:
        if not closest_approvers:
            markdown_report = (
                f'{COMMENT_PREFIX} You will need a "/lgtm" from at least one '
                "approver.\n"
            )
        markdown_report += (
            "\nIn case of emergency, the override approvers "
            "(from parent directories) are:\n\n"
        )
        markdown_report += f"* {', '.join(sorted(approvers))}\n"

    closest_reviewers: set[str] = set()
    for path in sorted(report):
        owners = report[path]
        if owners.closest_reviewers is None:
            continue

        for closest_reviewer in owners.closest_reviewers:
            if any(closest_reviewer in group for group in closest_approvers):
                continue
            if closest_reviewer in approvers:
                continue
            closest_reviewers.add(closest_reviewer)

    if closest_reviewers:
        markdown_report += "\nRelevant reviewers (with no merge rights) are:\n\n"
        markdown_report += f"* {', '.join(sorted(closest_reviewers))}\n"

    reviewers: set[str] = set()
    for path in sorted(report):
        owners = report[path]
        if owners.reviewers is None:
            continue

        for reviewer in owners.reviewers:
            if any(reviewer in group for group in closest_approvers):
                continue
            if reviewer in approvers:
                continue
            if reviewer in closest_reviewers:
                continue
            reviewers.add(reviewer)

    if reviewers:
        markdown_report += (
            "\nOther reviewers (with no merge rights) from parent directories are:\n\n"
        )
        markdown_report += f"* {', '.join(sorted(reviewers))}\n"

    return markdown_report.rstrip()
