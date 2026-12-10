from __future__ import annotations

import logging
from enum import StrEnum
from typing import TYPE_CHECKING

import gitlab
from gitlab.const import PipelineStatus

from reconcile.gitlab_housekeeping.helpers import (
    clean_pipelines,
    filter_external_ci_pipelines,
    get_timed_out_pipelines,
    is_rebased,
    rebased_merge_requests,
)
from reconcile.gitlab_housekeeping.labels import is_eligible_for_optimistic_merge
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
    multi_merge: bool = False,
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
        multi_merge=multi_merge,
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

    The cap limits CI concurrency, so only in-flight rows hold a slot: a
    terminal SUCCESS is a car waiting on merge tempo -- the merge path's
    concern, not the rebase path's (APPSRE-15879) -- and a concluded
    failure holds no slot either. Push-shell rows at pipelines[0], not
    pre-filtered here, fall back to their own status.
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


def _sha_blocks_non_omm_rebase(
    pipelines: list[ProjectMergeRequestPipeline],
) -> bool:
    """True when an already-rebased MR has authoritative external CI that is
    in-flight or green and waiting to merge.

    Used on ``multi_merge`` repos to defer speculative rebases of non-OMM
    (0-tenant) MRs behind higher-priority MRs that are expected to advance
    master and invalidate them (APPSRE-15879). Authoritative external verdicts
    only (APPSRE-15890), so a green shadow pipeline on a Jenkins-failed MR
    never blocks a non-OMM MR behind it.
    """
    external = filter_external_ci_pipelines(pipelines)
    if not external:
        return False
    newest_sha = external[0].sha
    if any(
        p.status in {PipelineStatus.RUNNING, PipelineStatus.PENDING}
        for p in external
        if p.sha == newest_sha
    ):
        return True
    return (usable_sha_status(external, newest_sha) or external[0].status) in {
        PipelineStatus.RUNNING,
        PipelineStatus.PENDING,
        PipelineStatus.SUCCESS,
    }


def _rebase_merge_requests_active_cap(
    dry_run: bool,
    gl: GitLabApi,
    rebase_limit: int,
    state: State,
    pipeline_timeout: int | None = None,
    wait_for_pipeline: bool = False,
    users_allowed_to_label: Iterable[str] | None = None,
    multi_merge: bool = False,
) -> None:
    """Active-cap strategy: scan the full queue, count MRs with active
    pipelines, and only rebase up to (rebase_limit - already_active)
    additional MRs.  This treats rebase_limit as a per-repo concurrency cap
    on in-flight pipelines rather than a visibility window.

    When ``multi_merge`` is enabled, non-OMM (0-tenant) MRs cannot merge in
    a batch, so their rebase is deferred while a higher-priority MR is active
    or an OMM group is actively draining.
    """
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
    already_active = 0
    active_ahead = False
    has_omm_pending = False
    needs_rebase: list[tuple[ProjectMergeRequest, ProjectMergeRequest, bool]] = []
    for mr in merge_requests:
        pipelines = gl.get_merge_request_pipelines(mr)
        pipelines = [p for p in pipelines if p.status != PipelineStatus.SKIPPED]
        fresh_mr = gl.get_merge_request(mr.iid)
        if multi_merge and OMM_PENDING in fresh_mr.labels:
            has_omm_pending = True
        if is_rebased(fresh_mr, gl):
            # Worst status at the newest row's sha, but in-flight pipelines
            # always hold their slot: see _sha_holds_rebase_slot.
            if _sha_holds_rebase_slot(pipelines):
                already_active += 1
            if multi_merge and _sha_blocks_non_omm_rebase(pipelines):
                active_ahead = True
            continue

        # OMM pending MRs are managed by _process_omm_group which uses
        # skip-ci rebases. Don't re-rebase them here with CI enabled.
        if OMM_PENDING in fresh_mr.labels:
            logging.debug(["rebase", gl.project.name, mr.iid, "skip-omm-pending"])
            continue

        _cancel_timed_out_pipelines(dry_run, gl, mr, pipelines, pipeline_timeout)

        if _should_skip_for_running_pipeline(pipelines, wait_for_pipeline):
            continue

        needs_rebase.append((mr, fresh_mr, active_ahead))

    remaining_budget = max(rebase_limit - already_active, 0)
    rebases = 0
    rebased_ahead = False
    for mr, fresh_mr, had_active_ahead in needs_rebase:
        if rebases < remaining_budget:
            if (
                multi_merge
                and not is_eligible_for_optimistic_merge(fresh_mr)
                and (had_active_ahead or rebased_ahead or has_omm_pending)
            ):
                logging.debug([
                    "rebase",
                    gl.project.name,
                    mr.iid,
                    "deferring non-OMM rebase while higher-priority MR or OMM group is active",
                ])
                continue
            if _try_rebase(dry_run, gl, mr):
                rebases += 1
                rebased_ahead = True
        else:
            # Continue, not break: below-boundary cars stay visible
            # instead of being silently starved (APPSRE-15879).
            logging.debug([
                "rebase",
                gl.project.name,
                mr.iid,
                f"rebase limit reached ({already_active + rebases} active/in-flight, limit {rebase_limit}). will try next time",
            ])
