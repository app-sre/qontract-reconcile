from __future__ import annotations

import logging
from enum import StrEnum
from typing import TYPE_CHECKING

import gitlab
from gitlab.const import PipelineStatus

from reconcile.gitlab_housekeeping.helpers import (
    clean_pipelines,
    filter_authoritative_pipelines,
    get_timed_out_pipelines,
    is_rebased,
    rebase_cap_overload,
    rebased_merge_requests,
)
from reconcile.gitlab_housekeeping.queue import get_merge_requests
from reconcile.utils.gitlab_api import usable_sha_status
from reconcile.utils.mr.labels import OMM_PENDING
from reconcile.utils.unleash import get_feature_variant

if TYPE_CHECKING:
    from collections.abc import Iterable

    from gitlab.v4.objects import (
        ProjectMergeRequest,
        ProjectMergeRequestPipeline,
    )

    from reconcile.utils.gitlab_api import GitLabApi
    from reconcile.utils.state import State


class RebaseStrategy(StrEnum):
    ACTIVE_CAP = "active-cap"
    ACTIVE_CAP_MULTI_MERGE = "active-cap-multi-merge"


REBASE_STRATEGY_TOGGLE = "gitlab-housekeeping-rebase-strategy"
DEFAULT_REBASE_STRATEGY = RebaseStrategy.ACTIVE_CAP


def get_rebase_strategy() -> RebaseStrategy:
    """Resolve the rebase strategy from an Unleash feature variant."""
    value = get_feature_variant(
        REBASE_STRATEGY_TOGGLE, default_variant=DEFAULT_REBASE_STRATEGY.value
    )
    try:
        return RebaseStrategy(value)
    except ValueError:
        logging.warning(
            f"Unknown rebase strategy variant '{value}', "
            f"falling back to {DEFAULT_REBASE_STRATEGY.value}"
        )
        return DEFAULT_REBASE_STRATEGY


def _try_rebase(
    dry_run: bool,
    gl: GitLabApi,
    mr: ProjectMergeRequest,
) -> bool:
    """Attempt to rebase a MR. Returns True on success, False on failure."""
    try:
        logging.info(["rebase", gl.project.name, mr.iid])
        if not dry_run:
            mr.rebase()
            rebased_merge_requests.labels(mr.target_project_id).inc()
        return True
    except gitlab.exceptions.GitlabMRRebaseError as e:
        logging.error(f"unable to rebase {mr.iid}: {e}")
        return False


def rebase_merge_requests(
    dry_run: bool,
    gl: GitLabApi,
    rebase_limit: int,
    state: State,
    pipeline_timeout: int | None = None,
    wait_for_pipeline: bool = False,
    users_allowed_to_label: Iterable[str] | None = None,
    strategy: RebaseStrategy = DEFAULT_REBASE_STRATEGY,
) -> None:
    dispatch = {
        RebaseStrategy.ACTIVE_CAP: _rebase_merge_requests_active_cap,
        RebaseStrategy.ACTIVE_CAP_MULTI_MERGE: _rebase_merge_requests_active_cap,
    }

    fn = dispatch[strategy]
    fn(
        dry_run=dry_run,
        gl=gl,
        rebase_limit=rebase_limit,
        state=state,
        pipeline_timeout=pipeline_timeout,
        wait_for_pipeline=wait_for_pipeline,
        users_allowed_to_label=users_allowed_to_label,
    )


def _cancel_timed_out_pipelines(
    dry_run: bool,
    gl: GitLabApi,
    mr: ProjectMergeRequest,
    pipelines: list,
    pipeline_timeout: int | None,
) -> None:
    """Cancel pipelines that have exceeded the timeout threshold."""
    if pipeline_timeout is None:
        return
    timed_out_pipelines = get_timed_out_pipelines(pipelines, pipeline_timeout)
    if timed_out_pipelines:
        clean_pipelines(
            dry_run=dry_run,
            gl=gl,
            fork_project_id=mr.source_project_id,
            pipelines=timed_out_pipelines,
        )


def _should_skip_for_running_pipeline(pipelines: list, wait_for_pipeline: bool) -> bool:
    """Return True if the MR should be skipped because a pipeline is still running."""
    if not wait_for_pipeline:
        return False
    if not pipelines:
        return True
    return any(p.status == PipelineStatus.RUNNING for p in pipelines)


def _sha_holds_rebase_slot(pipelines: list[ProjectMergeRequestPipeline]) -> bool:
    """True when the newest row's sha still occupies a rebase slot.

    The cap limits CI concurrency: only in-flight pipelines hold a slot.
    A terminal SUCCESS does not -- a green car waiting on merge tempo is
    the merge path's concern, not the rebase path's. Counting it conflates
    CI concurrency with merge-queue waiting: under sustained master tempo
    green-and-waiting is the steady state of every top-priority car, and
    that stock permanently saturates the cap, silently starving every car
    below the budget boundary (APPSRE-15879, the 2026-12-07 8h
    starvation of approved, green, mergeable MRs). A concluded failure
    holds no slot either -- that is the green-masks-red fix -- and
    push-shell rows at pipelines[0], not pre-filtered here, keep their
    pre-fix accounting via the ``or`` fallback.
    """
    if not pipelines:
        return False
    newest_sha = pipelines[0].sha
    if any(
        p.status in {PipelineStatus.RUNNING, PipelineStatus.PENDING}
        for p in pipelines
        if p.sha == newest_sha
    ):
        return True
    return (usable_sha_status(pipelines, newest_sha) or pipelines[0].status) in {
        PipelineStatus.RUNNING,
        PipelineStatus.PENDING,
    }


def _rebase_merge_requests_active_cap(
    dry_run: bool,
    gl: GitLabApi,
    rebase_limit: int,
    state: State,
    pipeline_timeout: int | None = None,
    wait_for_pipeline: bool = False,
    users_allowed_to_label: Iterable[str] | None = None,
) -> None:
    """Active-cap strategy: scan the full queue, count MRs with active
    pipelines, and only rebase up to (rebase_limit - already_active)
    additional MRs.  This treats rebase_limit as a per-repo concurrency cap
    on in-flight pipelines rather than a visibility window."""
    merge_requests = [
        item["mr"]
        for item in get_merge_requests(
            dry_run=dry_run,
            gl=gl,
            state=state,
            users_allowed_to_label=users_allowed_to_label,
            skip_unmergeable=False,
        )
        if not item["error"]
    ]

    # Single pass: classify MRs as already-active or needs-rebase.
    # rebase_limit is a per-repo concurrency cap -- "at most N MRs with
    # active pipelines" -- not a per-run burst.
    # Rebased MRs count as active with running/pending/success pipelines
    # (success = green and waiting to merge, still occupying a slot).
    already_active = 0
    needs_rebase: list[ProjectMergeRequest] = []
    for mr in merge_requests:
        pipelines = gl.get_merge_request_pipelines(mr)
        pipelines = [p for p in pipelines if p.status != PipelineStatus.SKIPPED]
        # Native GitLab pipelines must not hold rebase slots while Jenkins
        # owns the check (APPSRE-15890).
        pipelines = filter_authoritative_pipelines(pipelines, mr.target_project_id)
        fresh_mr = gl.get_merge_request(mr.iid)
        if is_rebased(fresh_mr, gl):
            # Worst status at the newest row's sha, but in-flight pipelines
            # always hold their slot: see _sha_holds_rebase_slot.
            if _sha_holds_rebase_slot(pipelines):
                already_active += 1
            continue

        # OMM pending MRs are managed by _process_omm_group which uses
        # skip-ci rebases. Don't re-rebase them here with CI enabled.
        if OMM_PENDING in fresh_mr.labels:
            logging.debug(["rebase", gl.project.name, mr.iid, "skip-omm-pending"])
            continue

        _cancel_timed_out_pipelines(dry_run, gl, mr, pipelines, pipeline_timeout)

        if _should_skip_for_running_pipeline(pipelines, wait_for_pipeline):
            continue

        needs_rebase.append(mr)

    remaining_budget = max(rebase_limit - already_active, 0)
    # Saturation signal: already_active counts the stock of slot-holding
    # cars, which the budget never controls -- only new rebases. Above the
    # limit it means the cap is captured by waiting cars, not CI load
    # (APPSRE-15879).
    rebase_cap_overload.labels(project_id=gl.project.id).set(
        max(already_active - rebase_limit, 0)
    )
    rebases = 0
    for mr in needs_rebase:
        if rebases < remaining_budget:
            if _try_rebase(dry_run, gl, mr):
                rebases += 1
        else:
            # Do not break: every car below the budget boundary stays
            # visible. The break made below-boundary starvation silent --
            # cars below it received no rebase, no log, and no error
            # (APPSRE-15879).
            logging.debug([
                "rebase",
                gl.project.name,
                mr.iid,
                f"rebase limit reached ({already_active + rebases} active/in-flight, limit {rebase_limit}). will try next time",
            ])
