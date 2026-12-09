from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

import gitlab
from gitlab.const import PipelineStatus
from prometheus_client import (
    Counter,
    Gauge,
    Histogram,
)

from reconcile.utils.datetime_util import from_utc_iso_format, utc_now
from reconcile.utils.unleash import get_feature_variant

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

rebase_cap_overload = Gauge(
    name="qontract_reconcile_rebase_cap_overload",
    documentation=(
        "Active cars above the rebase cap (already_active - rebase_limit, "
        "clamped at 0). Non-zero is the signature of the cap being held by "
        "waiting cars rather than in-flight CI (APPSRE-15879)."
    ),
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

AUTHORITATIVE_PIPELINE_SOURCES_TOGGLE = (
    "gitlab-housekeeping-authoritative-pipeline-sources"
)


def get_authoritative_pipeline_sources(
    project_id: int | str,
) -> frozenset[str] | None:
    """Resolve the CI sources the merge queue gates on for one project.

    Reads the Unleash variant ``gitlab-housekeeping-authoritative-pipeline-
    sources``: a CSV of ``project_id=source;source`` entries, e.g.
    ``13582=external`` (Jenkins reports through external commit statuses).
    Projects without an entry -- and any lookup failure, empty or unparsable
    variant -- get ``None``: no filtering, exactly today's behavior. That is
    the safe default: the filter removes CI signal, and repos that run
    native GitLab CI as their only check must keep it (APPSRE-15890). The
    GitLab CI migration Phase 3 cutover widens an entry (e.g.
    ``13582=external;merge_request_event``) instead of changing code.
    """
    value = get_feature_variant(
        AUTHORITATIVE_PIPELINE_SOURCES_TOGGLE, default_variant=""
    )
    for entry in value.split(","):
        pid, _, sources = entry.partition("=")
        if pid.strip() == str(project_id):
            parsed = frozenset(s.strip() for s in sources.split(";") if s.strip())
            if not parsed:
                logging.warning(
                    f"Invalid {AUTHORITATIVE_PIPELINE_SOURCES_TOGGLE} entry "
                    f"'{entry}' for project {project_id}; not filtering."
                )
                return None
            return parsed
    return None


def filter_authoritative_pipelines(
    pipelines: list[Any],
    project_id: int | str,
) -> list[Any]:
    """Keep only pipelines from the project's authoritative CI sources.

    Returns the list unchanged when the project has no authoritative set
    configured (the default). When configured, non-authoritative rows --
    native GitLab CI next to Jenkins (merge-request and merge-ref
    pipelines), empty push shells, manual or scheduled runs -- must not
    gate merges, hold rebase slots, count toward pipeline-error streaks,
    or cancel OMM groups via post-merge CI. Worst-status aggregation
    within the authoritative set is unchanged: a FAILED from any
    authoritative source at a SHA still blocks (APPSRE-15816).

    The 2026-12-07 red merge (APPSRE-15872) was authorized by a
    non-authoritative green: the GitLab CI pipeline on the MR's merge ref
    reported SUCCESS at a SHA Jenkins never checked (Jenkins reports on
    the fork's branch SHAs), so the per-SHA rules could never pair the
    green with the real failures. Source scoping is what prevents that
    class (APPSRE-15890).
    """
    sources = get_authoritative_pipeline_sources(project_id)
    if sources is None:
        return pipelines
    return [p for p in pipelines if getattr(p, "source", None) in sources]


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
