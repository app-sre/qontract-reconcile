from __future__ import annotations

import logging
from collections import defaultdict
from typing import TYPE_CHECKING

import gitlab
from gitlab.const import PipelineStatus

from reconcile.gitlab_housekeeping.helpers import filter_out_native_ci_pipelines
from reconcile.gitlab_housekeeping.labels import is_good_to_merge
from reconcile.utils.datetime_util import from_utc_iso_format
from reconcile.utils.gitlab_api import MRStatus
from reconcile.utils.mr.labels import (
    MERGE_ERROR,
    PIPELINE_ERROR,
    REBASE_ERROR,
)

if TYPE_CHECKING:
    from gitlab.v4.objects import (
        ProjectMergeRequest,
        ProjectMergeRequestPipeline,
    )

    from reconcile.utils.gitlab_api import GitLabApi

PIPELINE_FAILURE_STATUSES = {PipelineStatus.FAILED}


def check_pipeline_health(
    pipelines: list[ProjectMergeRequestPipeline],
    consecutive_failure_limit: int = 3,
) -> bool:
    """Return True if MR is healthy (should stay in queue).

    Multiple CI sources can report for the same commit (e.g. a native
    GitLab CI pipeline next to an external Jenkins run), so failures are
    counted per SHA: a green pipeline from one source must not mask a
    failure from another source on the same SHA (APPSRE-15816).

    Return False if the `consecutive_failure_limit` most recent SHAs each
    had at least one pipeline end in FAILED.
    """
    # pipelines arrive newest-first; recent_shas keeps first-seen order,
    # so it is ordered newest SHA first.
    sha_failed: defaultdict[str, bool] = defaultdict(bool)
    recent_shas: list[str] = []
    for pipeline in pipelines:
        if pipeline.sha not in sha_failed:
            recent_shas.append(pipeline.sha)
        sha_failed[pipeline.sha] |= pipeline.status in PIPELINE_FAILURE_STATUSES

    failure_window = recent_shas[:consecutive_failure_limit]
    if len(failure_window) < consecutive_failure_limit:
        return True
    return not all(sha_failed[sha] for sha in failure_window)


def _without_empty_push_pipelines(
    pipelines: list[ProjectMergeRequestPipeline],
) -> list[ProjectMergeRequestPipeline]:
    """Drop empty push pipelines (status=skipped) from the streak rows.

    An empty push row is a shell created without a verdict (a
    CI-suppressed push or a bot rebase); its SHA must neither fail the
    streak nor take a window slot, or fresh shells mask standing
    Jenkins failures the same way native merge-ref rows do
    (APPSRE-15890, PR review round 2).
    """
    return [
        p
        for p in pipelines
        if not (
            getattr(p, "source", None) == "push" and p.status == PipelineStatus.SKIPPED
        )
    ]


def _apply_pipeline_error_state(
    dry_run: bool,
    gl: GitLabApi,
    mr: ProjectMergeRequest,
    *,
    streak_pipelines: list[ProjectMergeRequestPipeline],
    consecutive_failure_limit: int,
) -> None:
    """Add or remove the pipeline-error label based on the failure streak.

    No-op when the window carries no judgeable row — an OMM-active repo
    with no Jenkins-side row (external or push, or none terminal yet):
    judgment is deferred, the label is neither added nor removed.
    """
    terminal_pipelines = [
        p
        for p in streak_pipelines
        if p.status
        in {
            PipelineStatus.SUCCESS,
            PipelineStatus.FAILED,
            PipelineStatus.CANCELED,
            PipelineStatus.SKIPPED,
        }
    ]
    if not terminal_pipelines:
        return

    has_pipeline_error = PIPELINE_ERROR in mr.labels
    is_healthy = check_pipeline_health(terminal_pipelines, consecutive_failure_limit)

    if not is_healthy and not has_pipeline_error:
        logging.warning([
            "add_label",
            PIPELINE_ERROR,
            gl.project.name,
            mr.iid,
        ])
        if not dry_run:
            gl.add_label_to_merge_request(mr, PIPELINE_ERROR)
    elif is_healthy and has_pipeline_error:
        logging.info([
            "remove_label",
            PIPELINE_ERROR,
            gl.project.name,
            mr.iid,
        ])
        if not dry_run:
            gl.remove_label(mr, PIPELINE_ERROR)


def run_error_healthcheck(
    dry_run: bool,
    gl: GitLabApi,
    project_merge_requests: list[ProjectMergeRequest],
    consecutive_failure_limit: int = 3,
    *,
    pipeline_cache: dict[int, list[ProjectMergeRequestPipeline]],
    multi_merge: bool = False,
) -> None:
    """Check error labels for queue-eligible MRs. Apply/remove
    rebase-error based on merge_error field from .get(),
    pipeline-error based on consecutive failure count, and remove
    merge-error if any new notes have been posted since the label was applied.

    On OMM-active repos (``multi_merge``) the pipeline-error streak is
    judged without the native GitLab CI shadow rows
    (source=merge_request_event), the companion rule to the merge gates
    (which keep only external rows, APPSRE-15890): native rows report on
    merge-ref SHAs Jenkins never runs on, so green or skipped shadow
    rows must not mask a Jenkins failure and keep a persistently red MR
    cycling outside the pipeline-error circuit. Unlike the gates, the
    streak also counts push rows: Jenkins verdicts land on both row
    kinds, and sometimes only on a push row while the sibling external
    row stays pending/running. Empty push rows (skipped shells) carry
    no verdict and are dropped like the native rows. When no judgeable
    row remains the streak defers; the ``merge-error`` note check runs
    for every queue-eligible MR regardless of the pipeline window.
    """
    for mr in project_merge_requests:
        if mr.draft:
            continue

        # Don't skip on cannot_be_merged/cannot_be_merged_recheck: that's
        # exactly the state a real merge conflict produces, and it's the case
        # the merge_error/rebase-error check below exists to catch. Skipping
        # here means a conflicting MR can never be flagged. No log at this
        # point though -- cannot_be_merged_recheck is a transient state that
        # GitLab sets for nearly every open MR on every reconcile cycle
        # before approval is even checked; logging here was tried in #5733
        # and reverted in #5742 for producing ~1,700 log lines/hour.

        if not is_good_to_merge(mr.labels):
            continue

        if mr.merge_status in {
            MRStatus.CANNOT_BE_MERGED,
            MRStatus.CANNOT_BE_MERGED_RECHECK,
        }:
            logging.debug([
                "error-healthcheck",
                "unmergeable",
                gl.project.name,
                mr.iid,
                f"merge_status={mr.merge_status}",
            ])

        labels = set(mr.labels)

        has_rebase_error = REBASE_ERROR in labels
        try:
            fresh = gl.get_merge_request(mr.iid)
        except gitlab.exceptions.GitlabGetError as e:
            logging.warning([
                "error-healthcheck",
                "rebase-status-refresh-failed",
                gl.project.name,
                mr.iid,
                str(e),
            ])
            rebase_failed = has_rebase_error
        else:
            fresh_merge_error = getattr(fresh, "merge_error", None)
            rebase_failed = bool(
                fresh_merge_error and "Rebase failed" in fresh_merge_error
            )

        if rebase_failed and not has_rebase_error:
            logging.warning([
                "add_label",
                REBASE_ERROR,
                gl.project.name,
                mr.iid,
                fresh_merge_error,
            ])
            if not dry_run:
                gl.add_label_to_merge_request(mr, REBASE_ERROR)
            continue
        elif not rebase_failed and has_rebase_error:
            logging.info([
                "remove_label",
                REBASE_ERROR,
                gl.project.name,
                mr.iid,
            ])
            if not dry_run:
                gl.remove_label(mr, REBASE_ERROR)

        pipelines = gl.get_merge_request_pipelines(mr)
        # The cache keeps raw rows; its consumers (merge gates) re-filter.
        pipeline_cache[mr.iid] = pipelines
        # The pipeline-error judgment is the only part that depends on
        # pipeline rows and defers when there is no judgeable row; the
        # merge-error note check below must stay reachable for every
        # queue-eligible MR regardless of the window.
        _apply_pipeline_error_state(
            dry_run,
            gl,
            mr,
            streak_pipelines=(
                _without_empty_push_pipelines(filter_out_native_ci_pipelines(pipelines))
                if multi_merge
                else pipelines
            ),
            consecutive_failure_limit=consecutive_failure_limit,
        )

        if MERGE_ERROR in labels:
            label_events = gl.get_merge_request_label_events(mr)
            merge_error_added_at = None
            for event in reversed(label_events):
                if (
                    event.action == "add"
                    and event.label
                    and event.label["name"] == MERGE_ERROR
                ):
                    merge_error_added_at = event.created_at
                    break

            if merge_error_added_at:
                latest_notes = mr.notes.list(
                    order_by="created_at", sort="desc", per_page=1
                )
                if any(
                    from_utc_iso_format(note.created_at)
                    > from_utc_iso_format(merge_error_added_at)
                    for note in latest_notes
                ):
                    logging.info([
                        "remove_label",
                        MERGE_ERROR,
                        gl.project.name,
                        mr.iid,
                        "new notes after merge-error label",
                    ])
                    if not dry_run:
                        gl.remove_label(mr, MERGE_ERROR)
