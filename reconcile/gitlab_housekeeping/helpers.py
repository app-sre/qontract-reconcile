from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any, cast

import gitlab
from gitlab.const import PipelineStatus
from prometheus_client import (
    Counter,
    Gauge,
    Histogram,
)

from reconcile.utils.datetime_util import from_utc_iso_format, utc_now
from reconcile.utils.gitlab_api import BRANCH_NAME_PREFIX

if TYPE_CHECKING:
    from gitlab.v4.objects import (
        ProjectCommit,
        ProjectMergeRequest,
        ProjectMergeRequestPipeline,
    )

    from reconcile.utils.gitlab_api import GitLabApi

merged_merge_requests = Counter(
    name="qontract_reconcile_merged_merge_requests",
    documentation="Number of merge requests that have been successfully merged in a repository",
    labelnames=["project_id", "self_service", "auto_merge", "app_sre", "onboarding"],
)

rebased_merge_requests = Counter(
    name="qontract_reconcile_rebased_merge_requests",
    documentation="Number of merge requests that have been successfully rebased in a repository",
    labelnames=["project_id"],
)

time_to_merge = Histogram(
    name="qontract_reconcile_time_to_merge_merge_request_minutes",
    documentation="The number of minutes it takes from when a merge request is mergeable until it is actually merged. This is an indicator of how busy the merge queue is.",
    labelnames=["project_id", "priority"],
    buckets=(5.0, 10.0, 20.0, 40.0, 60.0, float("inf")),
)

merge_requests_waiting = Gauge(
    name="qontract_reconcile_merge_requests_waiting",
    documentation="Number of merge requests that are in the queue waiting to be merged.",
    labelnames=["project_id"],
)

gitlab_token_expiration = Gauge(
    name="qontract_reconcile_gitlab_token_expiration_days",
    documentation="Time until personal access tokens expire",
    labelnames=["name"],
)

merge_requests_error = Gauge(
    name="qontract_reconcile_merge_requests_error",
    documentation="Number of merge requests stuck in an error state.",
    labelnames=["project_id"],
)

optimistic_merges = Counter(
    name="qontract_reconcile_optimistic_merges_total",
    documentation="MRs merged via the optimistic non-overlapping path",
    labelnames=["project_id"],
)

optimistic_merge_rejected = Counter(
    name="qontract_reconcile_optimistic_merge_rejected_total",
    documentation="MRs skipped during optimistic merge attempt",
    labelnames=["project_id", "reason"],
)

merge_batch_size_histogram = Histogram(
    name="qontract_reconcile_merge_batch_size",
    documentation="Number of MRs merged per loop iteration",
    labelnames=["project_id"],
    buckets=(1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, float("inf")),
)

omm_group_expanded = Counter(
    name="qontract_reconcile_omm_group_expanded_total",
    documentation="MRs added to an already-active OMM group after formation",
    labelnames=["project_id"],
)

skip_ci_bot_pipelines_ignored = Counter(
    name="qontract_reconcile_skip_ci_bot_pipelines_ignored_total",
    documentation=(
        "Skip-CI filter drop decisions "
        "(per pipeline row per filter pass; serial and OMM paths)"
    ),
    labelnames=["project_id", "status"],
)

skip_ci_filter_unavailable = Counter(
    name="qontract_reconcile_skip_ci_filter_unavailable_total",
    documentation=(
        "Skip-CI bot pipeline classification failed open and kept the pipelines. "
        "Units per stage: label_events and bot_email count once per filter pass; "
        "commit counts once per pipeline row (several rows can share one cached "
        "lookup failure). The alert only needs any increase per stage — stages "
        "are not summed."
    ),
    labelnames=["project_id", "stage"],
)

SQUASH_OPTION_ALWAYS = "always"

SKIP_CI_FILTER_UNAVAILABLE_STAGES = ("label_events", "bot_email", "commit")


def filter_external_ci_pipelines(pipelines: list[Any]) -> list[Any]:
    """Keep only Jenkins-verdict rows (source=external).

    The merge gates of OMM-active repos judge filtered rows: a green
    native GitLab CI pipeline (e.g. on the MR's merge ref, a SHA Jenkins
    never reports on) must not authorize a merge Jenkins would reject
    (APPSRE-15890, the 2026-12-07 red merge). Worst status among the
    kept rows is unchanged (APPSRE-15816). Repos without ``multi_merge``
    never call this, so native-CI-only repos keep gating on their own
    verdicts. The error-label healthcheck uses the broader
    ``filter_out_native_ci_pipelines`` instead: for a label, discarding
    a real failure is worse than counting a noisy one.
    """
    return [p for p in pipelines if getattr(p, "source", None) == "external"]


def filter_out_native_ci_pipelines(pipelines: list[Any]) -> list[Any]:
    """Drop only the native GitLab CI shadow rows (source=merge_request_event).

    The pipeline-error healthcheck streak of OMM-active repos judges
    filtered rows: the shadow pipeline reports on merge-ref SHAs Jenkins
    never runs on, so its green/skipped rows must not mask a Jenkins
    failure (APPSRE-15890). Every other row keeps counting: Jenkins
    verdicts land on external rows and on push rows -- and sometimes only
    on a push row, while the sibling external row stays pending/running
    (GitLab 19.2 source drift, APPSRE-15342; observed on app-interface
    !223128, where 12 of 48 CI-reported SHAs had their only verdict on
    a push row). For a label, dropping a standing failure is worse than
    counting a noisy row.
    """
    return [p for p in pipelines if getattr(p, "source", None) != "merge_request_event"]


def head_sha_pipeline_failure(
    pipelines: list[Any],
    sha: str | None,
    *,
    jenkins_only: bool,
) -> Any:
    """FAILED or CANCELED verdict at the sha being merged, else None.

    Judges the raw pipeline list, not a filtered one: the skip-ci bot drop
    and the push-source drop can both remove a FAILED row, and neither may
    hide a failure on the sha being merged (APPSRE-15956). SKIPPED
    placeholders never count. Push rows count: Jenkins verdicts sometimes
    land only there (APPSRE-15342). On OMM-active repos (jenkins_only) the
    native GitLab CI rows (source=merge_request_event) do not count, same
    scope as ``filter_external_ci_pipelines`` (APPSRE-15890).

    FAILED outranks CANCELED, matching ``usable_sha_status``.
    """
    if not isinstance(sha, str):
        return None
    statuses = [
        getattr(p, "status", None)
        for p in pipelines
        if getattr(p, "sha", None) == sha
        and getattr(p, "status", None) not in {None, PipelineStatus.SKIPPED}
        and not (jenkins_only and getattr(p, "source", None) == "merge_request_event")
    ]
    if PipelineStatus.FAILED in statuses:
        return PipelineStatus.FAILED
    if PipelineStatus.CANCELED in statuses:
        return PipelineStatus.CANCELED
    return None


def init_skip_ci_metrics(project_id: int | str) -> None:
    """Pre-create the skip-CI labeled counter series at zero.

    prometheus_client exports a labeled series only after ``.labels()`` first
    runs, which here happens together with ``.inc()``. Without pre-creation,
    the first scrape after a deploy sees the series missing and
    ``increase(...[30m])`` reports nothing — one-off events stay invisible.
    Called once per run per managed project; each shard initializes only its
    own projects.
    """
    for stage in SKIP_CI_FILTER_UNAVAILABLE_STAGES:
        skip_ci_filter_unavailable.labels(project_id=project_id, stage=stage)
    for status in PipelineStatus:
        skip_ci_bot_pipelines_ignored.labels(
            project_id=project_id,
            status=status.value,
        )
    # Defensive: _pipeline_status_label falls back to "unknown" for statuses
    # that are neither a PipelineStatus nor a str.
    skip_ci_bot_pipelines_ignored.labels(project_id=project_id, status="unknown")


def init_optimistic_merge_rejection_metrics(project_id: int | str) -> None:
    """Pre-create the pipeline_failed/pipeline_canceled rejection series at zero.

    Same cold-start hole as the skip-CI series; the alert and dashboard query
    these. Kept in a separate helper so it can be dropped independently.
    """
    for reason in ("pipeline_failed", "pipeline_canceled"):
        optimistic_merge_rejected.labels(project_id=project_id, reason=reason)


def calculate_time_since_approval(approved_at: str) -> float:
    """
    Returns the number of minutes since a MR has been approved.
    :param approved_at: the datetime the MR was approved in format %Y-%m-%dT%H:%M:%S.%fZ
    """
    time_since_approval = utc_now() - from_utc_iso_format(approved_at)
    return time_since_approval.total_seconds() / 60


def get_timed_out_pipelines(
    pipelines: list[ProjectMergeRequestPipeline],
    pipeline_timeout: int = 60,
) -> list[ProjectMergeRequestPipeline]:
    now = utc_now()

    pending_pipelines = [
        p
        for p in pipelines
        if p.status in {PipelineStatus.PENDING, PipelineStatus.RUNNING}
    ]

    if not pending_pipelines:
        return []

    timed_out_pipelines = []

    for p in pending_pipelines:
        update_time = from_utc_iso_format(p.updated_at)

        elapsed = (now - update_time).total_seconds()

        # pipeline_timeout converted in seconds
        if elapsed > pipeline_timeout * 60:
            timed_out_pipelines.append(p)

    return timed_out_pipelines


def clean_pipelines(
    dry_run: bool,
    gl: GitLabApi,
    fork_project_id: int,
    pipelines: list[ProjectMergeRequestPipeline],
) -> None:
    if not dry_run:
        gl_piplelines = gl.get_project_by_id(fork_project_id).pipelines

    for p in pipelines:
        logging.info(["canceling", p.web_url])
        if not dry_run:
            try:
                gl_piplelines.get(p.id, lazy=True).cancel()
            except gitlab.exceptions.GitlabPipelineCancelError as err:
                logging.error(
                    f"unable to cancel {p.web_url} - error message {err.error_message}"
                )


def is_rebased(mr: ProjectMergeRequest, gl: GitLabApi) -> bool:
    target_branch = mr.target_branch
    head = cast(
        "list[ProjectCommit]",
        gl.project.commits.list(
            ref_name=target_branch,
            per_page=1,
            page=1,
        ),
    )[0].id
    result = cast("dict", gl.project.repository_compare(mr.sha, head))
    return len(result["commits"]) == 0


# Temporary names generated by MergeRequestBase and the qontract-api GitLab client.
_BOT_SOURCE_BRANCH = re.compile(
    rf"(?:{re.escape(BRANCH_NAME_PREFIX)}.+-[0-9a-f]{{6}}|qontract-api-[0-9a-f]{{8}})"
)


def cleanup_merged_source_branch(gl: GitLabApi, merged: dict[str, Any]) -> None:
    """Best effort: use the merge response, not the pre-merge MR or squash SHA."""
    if merged.get("state") != "merged":
        return
    name = merged.get("source_branch")
    sha = merged.get("sha")
    author = merged.get("author") or {}
    if not (
        gl.project.path_with_namespace == "service/app-interface"
        and merged.get("source_project_id")
        == merged.get("target_project_id")
        == gl.project.id
        and author.get("username") == "AppSRE_Bot"
        and author.get("id") == gl.user.id
        and merged.get("force_remove_source_branch") is True
        and merged.get("target_branch") == gl.project.default_branch
        and name != gl.project.default_branch
        and isinstance(name, str)
        and _BOT_SOURCE_BRANCH.fullmatch(name)
        and sha
    ):
        return

    try:
        branch = gl.project.branches.get(name)
        if branch.default or not branch.protected or branch.commit["id"] != sha:
            return
        gl.delete_branch(name)
        logging.info(
            "Deleted protected source branch %s for %s", name, merged.get("web_url")
        )
    except Exception as exc:
        # The merge already succeeded. A cleanup/transport error must not retry it.
        if isinstance(exc, gitlab.exceptions.GitlabError) and exc.response_code == 404:
            return
        logging.exception(
            "Post-merge cleanup failed for %s (%s)", name, merged.get("web_url")
        )
