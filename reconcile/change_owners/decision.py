from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum
from operator import attrgetter
from typing import TYPE_CHECKING

from reconcile.change_owners.approver import (
    Approver,
    ApproverReachability,
)
from reconcile.change_owners.bundle import FileRef
from reconcile.change_owners.change_types import ChangeTypeContext
from reconcile.change_owners.diff import Diff

if TYPE_CHECKING:
    from collections.abc import Iterable

    from reconcile.change_owners.change_types import DiffCoverage
    from reconcile.change_owners.changes import BundleFileChange
    from reconcile.utils.gitlab_api import Comment


class DecisionCommand(Enum):
    APPROVED = "/lgtm"
    CANCEL_APPROVED = "/lgtm cancel"
    HOLD = "/hold"
    CANCEL_HOLD = "/hold cancel"
    OK_TO_TEST = "/ok-to-test"


@dataclass
class Decision:
    approver_name: str
    command: DecisionCommand


def get_approver_decisions_from_mr_comments(
    comments: Iterable[Comment],
) -> list[Decision]:
    decisions: list[Decision] = []
    for c in sorted(comments, key=attrgetter("created_at")):
        commenter = c.username
        comment_body = c.body
        for line in comment_body.split("\n") if comment_body else []:
            line = line.strip()
            if line == DecisionCommand.APPROVED.value:
                decisions.append(
                    Decision(approver_name=commenter, command=DecisionCommand.APPROVED)
                )
            if line == DecisionCommand.CANCEL_APPROVED.value:
                decisions.append(
                    Decision(
                        approver_name=commenter, command=DecisionCommand.CANCEL_APPROVED
                    )
                )
            if line == DecisionCommand.HOLD.value:
                decisions.append(
                    Decision(approver_name=commenter, command=DecisionCommand.HOLD)
                )
            if line == DecisionCommand.CANCEL_HOLD.value:
                decisions.append(
                    Decision(
                        approver_name=commenter, command=DecisionCommand.CANCEL_HOLD
                    )
                )
    return decisions


@dataclass
class ChangeResponsibles:
    context: str
    approvers: list[Approver]
    approver_reachability: list[ApproverReachability] | None = None


@dataclass
class ChangeDecision:
    file: FileRef
    diff: Diff
    coverage: list[ChangeTypeContext]
    coverable_by_fragment_decisions: bool = False
    # populated alongside coverable_by_fragment_decisions, so callers can
    # inspect each fragment's own coverage/approval instead of only the
    # aggregate approved-if-all-fragments-approved outcome
    fragment_decisions: list[ChangeDecision] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.approve: dict[str, bool] = defaultdict(bool)
        self.approved_by_context: dict[str, set[str]] = defaultdict(set)
        self.hold: dict[str, bool] = defaultdict(bool)
        self.context_auto_approval: dict[str, bool] = defaultdict(bool)

    def apply_decision(
        self, ctx: ChangeTypeContext, decision: Decision
    ) -> ChangeDecision:
        if decision.command == DecisionCommand.APPROVED:
            self.approved_by_context[ctx.context].add(decision.approver_name)
        elif decision.command == DecisionCommand.CANCEL_APPROVED:
            self.approved_by_context.pop(ctx.context, None)
        return self.apply_context_decision(ctx.context, decision.command)

    def apply_context_decision(
        self, context: str, decision_cmd: DecisionCommand
    ) -> ChangeDecision:
        if decision_cmd == DecisionCommand.APPROVED:
            self.approve[context] = True
        elif decision_cmd == DecisionCommand.CANCEL_APPROVED:
            self.approve[context] = False
        elif decision_cmd == DecisionCommand.HOLD:
            self.hold[context] = True
        elif decision_cmd == DecisionCommand.CANCEL_HOLD:
            self.hold[context] = False
        return self

    def auto_approve(self, ctx: ChangeTypeContext, decision: bool) -> None:
        self.context_auto_approval[ctx.context] = decision

    def is_approved(self) -> bool:
        """
        A diff is considered approved if
        * at least one eligible approver party (context) approved it
          OR
        * ALL eligible approver parties (contexts) have issued an auto-approval

        An approved diff does not imply that the MR is approved. There might still be holds.
        """
        return any(self.approve.values()) or (
            len(self.context_auto_approval) > 0
            and all(self.context_auto_approval.values())
        )

    def is_held(self) -> bool:
        return any(self.hold.values())

    @property
    def approval_usernames(self) -> set[str]:
        usernames = {
            username
            for approvers in self.approved_by_context.values()
            for username in approvers
        }
        if self.approve.get("fragments"):
            for fragment in self.fragment_decisions:
                usernames.update(fragment.approval_usernames)
        return usernames

    @property
    def change_responsibles(self) -> list[ChangeResponsibles]:
        unique_contexts: dict[str, ChangeResponsibles] = {}
        for ctx in self.coverage:
            if ctx.context in unique_contexts:
                continue
            unique_contexts[ctx.context] = ChangeResponsibles(
                context=ctx.context,
                approvers=ctx.approvers,
                approver_reachability=ctx.approver_reachability,
            )
        return list(unique_contexts.values())


def apply_decisions_to_changes(
    changes: Iterable[BundleFileChange],
    approver_decisions: Iterable[Decision],
    auto_approver_usernames: set[str],
    mr_author: str = "",
) -> list[ChangeDecision]:
    """
    Apply and aggregate approver decisions to changes. Each diff of a
    BundleFileChange is mapped to a ChangeDecisions that carries the
    decisions of their respective approvers. This datastructure is used
    to generate the coverage report and to reason about the approval
    state of the MR.
    """
    return [
        _apply_decision_to_diff(
            c,
            d,
            approver_decisions,
            auto_approver_usernames,
            mr_author,
        )
        for c in changes
        for d in c.diff_coverage
    ]


def _apply_decision_to_diff(
    c: BundleFileChange,
    diff: DiffCoverage,
    approver_decisions: Iterable[Decision],
    auto_approver_usernames: set[str],
    mr_author: str = "",
) -> ChangeDecision:
    approvers_decisions_by_name = {
        d.approver_name: d.command for d in approver_decisions
    }
    change_decision = ChangeDecision(
        file=c.fileref, diff=diff.diff, coverage=diff.coverage
    )

    # if the diff is splittable in parts, and each of these parts is covered by
    # a change-type, then we consider the diff approved if all parts have
    # been approved by their respective change-type approvers
    if diff.diff_fragments and diff.is_covered_by_splits():
        change_decision.coverable_by_fragment_decisions = True
        fragment_decisions = [
            _apply_decision_to_diff(
                c, fragment, approver_decisions, auto_approver_usernames, mr_author
            )
            for fragment in diff.diff_fragments
        ]
        change_decision.fragment_decisions = fragment_decisions
        if all(
            fragment.is_approved() and not fragment.is_held()
            for fragment in fragment_decisions
        ):
            change_decision.apply_context_decision(
                "fragments", DecisionCommand.APPROVED
            )

    for change_type_context in diff.coverage:
        # approvers of a disabled change-type are ignored
        if change_type_context.disabled:
            continue

        # a context is auto-approved if
        #  * it has only one approver
        #  * the approver is an auto-approver
        #  * the approver has not issued an explicit hold decision
        context_auto_approved = (
            len(change_type_context.approvers) == 1
            and change_type_context.approvers[0].org_username in auto_approver_usernames
            and approvers_decisions_by_name.get(
                change_type_context.approvers[0].org_username
            )
            != DecisionCommand.HOLD
        )
        change_decision.auto_approve(change_type_context, context_auto_approved)

        for decision in approver_decisions:
            if change_type_context.includes_approver(decision.approver_name):
                change_decision.apply_decision(change_type_context, decision)

    # The MR author can /hold and /hold cancel their own MR even if they are
    # not a change owner. A change owner can also /hold cancel an author's hold.
    # These decisions are tracked under the "mr-author" context, which is
    # independent of change-owner contexts — so an author /hold cancel cannot
    # remove a change owner's hold.
    if mr_author:
        is_approver = any(
            ctx.includes_approver(mr_author)
            for ctx in diff.coverage
            if not ctx.disabled
        )
        if not is_approver:
            for decision in approver_decisions:
                is_author_hold = (
                    decision.approver_name == mr_author
                    and decision.command == DecisionCommand.HOLD
                )
                is_author_cancel = (
                    decision.approver_name == mr_author
                    and decision.command == DecisionCommand.CANCEL_HOLD
                )
                is_owner_cancel = (
                    decision.command == DecisionCommand.CANCEL_HOLD
                    and decision.approver_name != mr_author
                    and any(
                        ctx.includes_approver(decision.approver_name)
                        for ctx in diff.coverage
                        if not ctx.disabled
                    )
                )
                if is_author_hold or is_author_cancel or is_owner_cancel:
                    change_decision.apply_context_decision(
                        "mr-author", decision.command
                    )
    return change_decision
