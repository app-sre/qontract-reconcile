from __future__ import annotations

from datetime import (
    UTC,
    datetime,
    timedelta,
)
from typing import TYPE_CHECKING, Any
from unittest.mock import (
    MagicMock,
    Mock,
    create_autospec,
    patch,
)

import pytest
from gitlab import Gitlab
from gitlab.const import PipelineStatus
from gitlab.exceptions import (
    GitlabDeleteError,
    GitlabGetError,
    GitlabMRClosedError,
    GitlabMRRebaseError,
)
from gitlab.v4.objects import (
    Project,
    ProjectCommit,
    ProjectCommitManager,
    ProjectIssue,
    ProjectMergeRequest,
    ProjectMergeRequestNoteManager,
    ProjectMergeRequestPipeline,
    ProjectMergeRequestResourceLabelEvent,
)
from prometheus_client import REGISTRY, CollectorRegistry, Counter
from UnleashClient import UnleashClient

import reconcile.gitlab_housekeeping.helpers as hk_helpers
import reconcile.gitlab_housekeeping.integration as gl_h
from reconcile.gitlab_housekeeping.healthcheck import (
    check_pipeline_health,
    run_error_healthcheck,
)
from reconcile.gitlab_housekeeping.helpers import (
    SKIP_CI_FILTER_UNAVAILABLE_STAGES,
    calculate_time_since_approval,
    clean_pipelines,
    filter_external_ci_pipelines,
    filter_out_native_ci_pipelines,
    get_timed_out_pipelines,
    init_optimistic_merge_rejection_metrics,
    init_skip_ci_metrics,
    is_rebased,
    merge_batch_size_histogram,
)
from reconcile.gitlab_housekeeping.labels import (
    ERROR_LABELS,
    get_tenant_labels,
    has_overlapping_labels,
    is_eligible_for_optimistic_merge,
    is_good_to_merge,
)
from reconcile.gitlab_housekeeping.omm import (
    _committed_during_label,
    _MemberResult,
    _without_skip_ci_bot_pipelines,
    apply_omm_pending,
    form_omm_group,
    process_omm_group,
)
from reconcile.gitlab_housekeeping.queue import (
    preprocess_merge_requests,
    verify_on_demand_tests,
)
from reconcile.gitlab_housekeeping.rebase import (
    RebaseStrategy,
    get_rebase_strategy,
    rebase_merge_requests,
)
from reconcile.test.fixtures import Fixtures
from reconcile.utils.gitlab_api import GitLabApi
from reconcile.utils.mr.labels import OMM_PENDING
from reconcile.utils.secret_reader import SecretReader
from reconcile.utils.state import State

if TYPE_CHECKING:
    from pytest_mock import MockerFixture

DATE_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"

fixture = Fixtures("gitlab_housekeeping").get_anymarkup("api.yml")


def get_mock(path: str, **kwargs: Any) -> dict:
    path = path[1:]
    data = fixture.get("gitlab").get(path)
    return data


class TestGitLabHousekeeping:
    @staticmethod
    @patch.object(SecretReader, "read")
    @patch.object(Gitlab, "http_get")
    @patch.object(Gitlab, "http_post")
    def test_clean_pipelines_happy_path(
        http_post: MagicMock, http_get: MagicMock, _: MagicMock
    ) -> None:
        http_get.side_effect = get_mock
        now = datetime.now(tz=UTC)

        ten_minutes_ago = now - timedelta(minutes=10)
        two_hours_ago = now - timedelta(minutes=120)

        pipelines = [
            create_autospec(
                ProjectMergeRequestPipeline,
                id=46,
                iid=11,
                project_id=1,
                status="canceled",
                ref="new-pipeline",
                sha="dddd9c1e5c9015edee04321e423429d2f8924609",
                web_url="https://example.com/foo/bar/pipelines/46",
                created_at=two_hours_ago.strftime(DATE_FORMAT),
                updated_at=two_hours_ago.strftime(DATE_FORMAT),
            ),
            create_autospec(
                ProjectMergeRequestPipeline,
                id=47,
                iid=12,
                project_id=1,
                status="pending",
                ref="new-pipeline",
                sha="a91957a858320c0e17f3a0eca7cfacbff50ea29a",
                web_url="https://example.com/foo/bar/pipelines/47",
                created_at=two_hours_ago.strftime(DATE_FORMAT),
                updated_at=two_hours_ago.strftime(DATE_FORMAT),
            ),
            create_autospec(
                ProjectMergeRequestPipeline,
                id=48,
                iid=13,
                project_id=1,
                status="running",
                ref="new-pipeline",
                sha="eb94b618fb5865b26e80fdd8ae531b7a63ad851a",
                web_url="https://example.com/foo/bar/pipelines/48",
                created_at=ten_minutes_ago.strftime(DATE_FORMAT),
                updated_at=ten_minutes_ago.strftime(DATE_FORMAT),
            ),
        ]
        gl = GitLabApi({
            "url": "http://localhost",
            "sslVerify": False,
            "token": "token",
        })

        dry_run = False
        timeout = 60

        timeout_pipelines = get_timed_out_pipelines(pipelines, timeout)
        clean_pipelines(dry_run, gl, 1, timeout_pipelines)

        # Test if mock have this exact calls
        http_post.assert_called_once_with("/projects/1/pipelines/47/cancel")


def test_calculate_time_since_approval() -> None:
    one_hour_ago = (datetime.now(tz=UTC) - timedelta(minutes=60)).strftime(DATE_FORMAT)

    time_since_merge = calculate_time_since_approval(one_hour_ago)

    assert round(time_since_merge) == 60


def test_is_rebase() -> None:
    expected_ref = "master"
    mr = create_autospec(ProjectMergeRequest)
    mr.target_branch = expected_ref
    expected_sha = "some-sha"
    mr.sha = expected_sha

    mocked_gitlab_api = create_autospec(GitLabApi)
    mocked_gitlab_api.project = create_autospec(Project)
    mocked_gitlab_api.project.commits = create_autospec(ProjectCommitManager)
    mocked_commit = create_autospec(ProjectCommit)
    expected_head = "some-id"
    mocked_commit.id = expected_head
    mocked_gitlab_api.project.commits.list.return_value = [mocked_commit]

    mocked_gitlab_api.project.repository_compare.return_value = {"commits": []}

    result = is_rebased(mr, mocked_gitlab_api)

    assert result is True
    mocked_gitlab_api.project.commits.list.assert_called_once_with(
        ref_name=expected_ref,
        per_page=1,
        page=1,
    )
    mocked_gitlab_api.project.repository_compare.assert_called_once_with(
        expected_sha,
        expected_head,
    )


@pytest.fixture
def repo_gitlab_housekeeping() -> dict:
    return {
        "url": "https://gitlab.com/org/repo",
        "housekeeping": {
            "enabled": True,
            "rebase": False,
            "enable_closing": True,
        },
    }


def test_dry_run(
    mocker: MockerFixture,
    repo_gitlab_housekeeping: dict,
) -> None:
    mocked_queries = mocker.patch("reconcile.gitlab_housekeeping.integration.queries")
    mocked_queries.get_repos_gitlab_housekeeping.return_value = [
        repo_gitlab_housekeeping,
    ]
    mocked_gitlab_api = mocker.patch(
        "reconcile.gitlab_housekeeping.integration.GitLabApi", autospec=True
    ).return_value.__enter__.return_value
    mocker.patch("reconcile.gitlab_housekeeping.integration.init_state", autospec=True)
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_app_interface_vault_settings"
    )

    gl_h.run(True, False)

    mocked_gitlab_api.get_issues.assert_called_once_with(state="opened")
    mocked_gitlab_api.get_merge_requests.assert_called_once_with(state="opened")
    mocked_gitlab_api.get_app_sre_group_users.assert_called_once_with()


@pytest.fixture
def project() -> Project:
    project = create_autospec(Project)
    project.id = "some-id"
    project.name = "some-name"
    return project


@pytest.fixture
def can_be_merged_merge_request() -> Mock:
    mr = create_autospec(ProjectMergeRequest)
    mr.merge_status = "can_be_merged"
    mr.draft = False
    mr.commits.return_value = [create_autospec(ProjectCommit)]
    mr.labels = ["lgtm"]
    mr.iid = 1
    mr.target_project_id = 3
    mr.squash = False
    mr.author = {"username": "user"}
    mr.sha = "head-sha"
    return mr


@pytest.fixture
def add_lgtm_merge_request_resource_label_event() -> (
    ProjectMergeRequestResourceLabelEvent
):
    event = create_autospec(ProjectMergeRequestResourceLabelEvent)
    event.action = "add"
    event.label = {"name": "lgtm"}
    event.user = {"username": "user"}
    event.created_at = "2023-01-01T00:00:00.0Z"
    return event


@pytest.fixture
def success_merge_request_pipeline() -> ProjectMergeRequestPipeline:
    pipeline = create_autospec(
        ProjectMergeRequestPipeline,
        status="success",
    )
    pipeline.sha = "head-sha"
    pipeline.source = "external"
    return pipeline


@pytest.mark.parametrize(
    ["project_squash_option", "merge_request_squash", "expected_squash"],
    [
        ("never", True, True),
        ("never", False, False),
        ("always", True, True),
        ("always", False, True),
        ("default_on", True, True),
        ("default_on", False, False),
        ("default_off", True, True),
        ("default_off", False, False),
    ],
)
def test_merge_merge_requests(
    mocker: MockerFixture,
    state: Mock,
    project: Project,
    can_be_merged_merge_request: Mock,
    add_lgtm_merge_request_resource_label_event: ProjectMergeRequestResourceLabelEvent,
    success_merge_request_pipeline: ProjectMergeRequestPipeline,
    project_squash_option: str,
    merge_request_squash: bool,
    expected_squash: bool,
) -> None:
    mocked_gl = create_autospec(GitLabApi)
    cleanup = mocker.patch.object(gl_h, "cleanup_merged_source_branch")
    project.squash_option = project_squash_option
    mocked_gl.project = project
    mocked_gl.get_merge_request_label_events.return_value = [
        add_lgtm_merge_request_resource_label_event
    ]
    mocked_gl.get_merge_request_pipelines.return_value = [
        success_merge_request_pipeline
    ]
    can_be_merged_merge_request.sha = "head-sha"
    can_be_merged_merge_request.squash = merge_request_squash
    mocked_gl.get_merge_request.return_value = can_be_merged_merge_request

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[can_be_merged_merge_request],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=1,
        rebase=False,
        app_sre_usernames=set(),
        state=state,
        pipeline_timeout=None,
        insist=True,
        wait_for_pipeline=False,
        users_allowed_to_label=None,
        pipeline_cache={},
    )

    can_be_merged_merge_request.merge.assert_called_once_with(
        squash=expected_squash, sha="head-sha"
    )
    cleanup.assert_called_once_with(
        mocked_gl, can_be_merged_merge_request.merge.return_value
    )


@pytest.fixture
def merged_bot_mr() -> dict[str, Any]:
    return {
        "state": "merged",
        "sha": "source-head",
        "merge_commit_sha": "target-head",
        "source_branch": "qontract-reconcile-SAPM-610a01",
        "target_branch": "master",
        "source_project_id": 13582,
        "target_project_id": 13582,
        "author": {"id": 42, "username": "AppSRE_Bot"},
        "force_remove_source_branch": True,
        "web_url": "https://gitlab.example/service/app-interface/-/merge_requests/1",
    }


@pytest.fixture
def cleanup_gl() -> Mock:
    gl = Mock()
    gl.project.id = 13582
    gl.project.path_with_namespace = "service/app-interface"
    gl.user.id = 42
    gl.project.default_branch = "master"
    gl.project.branches.get.return_value = Mock(
        protected=True, default=False, commit={"id": "source-head"}
    )
    return gl


@pytest.mark.parametrize(
    "name",
    [
        "qontract-reconcile-SAPM-610a01",
        "qontract-reconcile-create_clusters_updates_mr-4370dc",
        "qontract-reconcile-promote_qontract_reconcile-a47427",
        "qontract-api-02c129cb",
    ],
)
def test_cleanup_merged_branch(
    merged_bot_mr: dict, cleanup_gl: Mock, name: str
) -> None:
    merged_bot_mr["source_branch"] = name
    hk_helpers.cleanup_merged_source_branch(cleanup_gl, merged_bot_mr)
    cleanup_gl.project.branches.get.assert_called_once_with(name)
    cleanup_gl.delete_branch.assert_called_once_with(name)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("state", "opened"),
        ("source_project_id", 99),
        ("target_project_id", 99),
        ("author", {"username": "developer", "id": 42}),
        ("author", {"username": "AppSRE_Bot", "id": 99}),
        ("source_branch", "master"),
        ("source_branch", "qontract-reconcile-long-lived"),
        ("target_branch", "release"),
        ("force_remove_source_branch", False),
        ("sha", None),
    ],
)
def test_cleanup_ineligible_has_no_api_calls(
    merged_bot_mr: dict, cleanup_gl: Mock, field: str, value: object
) -> None:
    merged_bot_mr[field] = value
    hk_helpers.cleanup_merged_source_branch(cleanup_gl, merged_bot_mr)
    cleanup_gl.project.branches.get.assert_not_called()
    cleanup_gl.delete_branch.assert_not_called()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("commit", {"id": "advanced-tip"}),
        ("protected", False),
        ("default", True),
    ],
)
def test_cleanup_skips_changed_branch(
    merged_bot_mr: dict, cleanup_gl: Mock, field: str, value: object
) -> None:
    setattr(cleanup_gl.project.branches.get.return_value, field, value)
    hk_helpers.cleanup_merged_source_branch(cleanup_gl, merged_bot_mr)
    cleanup_gl.delete_branch.assert_not_called()


@pytest.mark.parametrize("status", [403, 404])
def test_cleanup_error_does_not_fail_merge(
    merged_bot_mr: dict, cleanup_gl: Mock, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    cleanup_gl.delete_branch.side_effect = GitlabDeleteError(response_code=status)
    hk_helpers.cleanup_merged_source_branch(cleanup_gl, merged_bot_mr)
    assert ("Post-merge cleanup failed" in caplog.text) == (status != 404)


@pytest.fixture
def running_merge_request_pipeline() -> ProjectMergeRequestPipeline:
    return create_autospec(
        ProjectMergeRequestPipeline,
        status="running",
    )


def test_merge_merge_requests_with_retry(
    mocker: MockerFixture,
    patch_sleep: MagicMock,
    state: Mock,
    project: Project,
    can_be_merged_merge_request: ProjectMergeRequest,
    add_lgtm_merge_request_resource_label_event: ProjectMergeRequestResourceLabelEvent,
    running_merge_request_pipeline: ProjectMergeRequestPipeline,
) -> None:
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_requests.return_value = [can_be_merged_merge_request]
    mocked_gl.get_merge_request_label_events.return_value = [
        add_lgtm_merge_request_resource_label_event
    ]
    mocked_gl.get_merge_request_pipelines.return_value = [
        running_merge_request_pipeline
    ]
    running_merge_request_pipeline.sha = "head-sha"
    running_merge_request_pipeline.source = "external"
    can_be_merged_merge_request.sha = "head-sha"
    can_be_merged_merge_request.source_project_id = 99
    mocked_gl.get_merge_request.return_value = can_be_merged_merge_request
    user = Mock()
    user.commit_email = "bot@example.com"
    user.email = "account@example.com"
    mocked_gl.user = user
    mocked_gl.get_commit.return_value = Mock(
        committer_email="human@example.com",
        committed_date="2025-12-31T23:00:00+00:00",
    )

    with pytest.raises(gl_h.InsistOnPipelineError) as e:
        gl_h.merge_merge_requests(
            False,
            mocked_gl,
            [can_be_merged_merge_request],
            gl_h.ReloadToggle(reload=False),
            1,
            False,
            app_sre_usernames=set(),
            state=state,
            pipeline_timeout=None,
            insist=True,
            wait_for_pipeline=True,
            users_allowed_to_label=None,
            pipeline_cache={},
        )

    assert (
        f"Pipelines for merge request in project 'some-name' have not completed yet: {can_be_merged_merge_request.iid}"
        == str(e.value)
    )

    assert mocked_gl.get_merge_requests.call_count == 9


def test_close_item_with_enable_closing(
    mocker: MockerFixture,
    project: Project,
) -> None:
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_logging = mocker.patch("reconcile.gitlab_housekeeping.integration.logging")
    mocked_issue = create_autospec(ProjectIssue)
    mocked_issue.attributes = {"iid": 1}

    gl_h.close_item(False, mocked_gl, True, "issue", mocked_issue)

    mocked_gl.close.assert_called_once_with(mocked_issue)
    mocked_logging.info.assert_called_once_with([
        "close_item",
        project.name,
        "issue",
        1,
    ])
    mocked_logging.debug.assert_not_called()


def test_close_item_without_enable_closing(
    mocker: MockerFixture,
    project: Project,
) -> None:
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_logging = mocker.patch("reconcile.gitlab_housekeeping.integration.logging")
    mocked_issue = create_autospec(ProjectIssue)
    mocked_issue.attributes = {"iid": 1}

    gl_h.close_item(False, mocked_gl, False, "issue", mocked_issue)

    mocked_gl.close.assert_not_called()
    mocked_logging.debug.assert_called_once_with([
        "'enable_closing' is not enabled to close item",
        project.name,
        "issue",
        1,
    ])
    mocked_logging.info.assert_not_called()


@pytest.fixture
def merge_request() -> Mock:
    mr = create_autospec(ProjectMergeRequest)
    commit = create_autospec(ProjectCommit)
    commit.id = "abc"
    commit.web_url = "a.b"
    mr.commits.return_value = iter([commit])
    mr.iid = 1
    mr.source_project_id = 4
    return mr


@pytest.fixture
def gitlab_api() -> Mock:
    gl = create_autospec(GitLabApi)
    project = create_autospec(Project)
    project.name = "b"
    project.path_with_namespace = "a/b"
    gl.project = project
    return gl


@pytest.fixture
def state() -> Mock:
    state = create_autospec(State)
    return state


class StatusMock:  # ruff: ignore[class-as-data-structure]
    def __init__(self, name: str, status: str) -> None:
        self.name = name
        self.status = status


def test_verify_ondemend_tests_running(
    merge_request: Mock,
    gitlab_api: Mock,
    state: Mock,
) -> None:
    must_pass = ["pr-check", "e2e"]
    state.get.return_value = {"pr-check": "success"}
    gitlab_api.get_merge_request_pipelines.return_value = [
        create_autospec(
            ProjectMergeRequestPipeline,
            status="running",
        )
    ]

    assert not verify_on_demand_tests(
        False, merge_request, must_pass, gitlab_api, state
    )
    state.get.assert_not_called()


def test_verify_ondemend_tests_state_fail(
    merge_request: Mock,
    gitlab_api: Mock,
    state: Mock,
) -> None:
    must_pass = ["pr-check", "e2e"]
    state.get.return_value = ["e2e"]
    gitlab_api.get_project_by_id.return_value.commits.get.return_value.statuses.list.return_value = [
        StatusMock("pr-check", "success")
    ]

    assert not verify_on_demand_tests(
        False, merge_request, must_pass, gitlab_api, state
    )
    state.add.assert_not_called()


def test_verify_ondemend_tests_state_pass(
    merge_request: Mock,
    gitlab_api: Mock,
    state: Mock,
) -> None:
    must_pass = ["pr-check", "e2e"]
    state.get.return_value = []
    gitlab_api.get_project_by_id.return_value.commits.get.return_value.statuses.list.return_value = [
        StatusMock("pr-check", "success"),
        StatusMock("e2e", "success"),
    ]

    assert verify_on_demand_tests(False, merge_request, must_pass, gitlab_api, state)
    state.add.assert_not_called()


def test_verify_ondemend_tests_fail(
    merge_request: Mock,
    gitlab_api: Mock,
    state: Mock,
) -> None:
    must_pass = ["pr-check", "e2e"]
    state.get.return_value = None
    gitlab_api.get_project_by_id.return_value.commits.get.return_value.statuses.list.return_value = [
        StatusMock("pr-check", "success")
    ]

    assert not verify_on_demand_tests(
        False, merge_request, must_pass, gitlab_api, state
    )
    state.add.assert_called_once_with("a/b/1/abc", ["e2e"], force=True)


def test_verify_ondemend_tests_pass(
    merge_request: Mock,
    gitlab_api: Mock,
    state: Mock,
) -> None:
    must_pass = ["pr-check", "e2e"]
    state.get.return_value = ["e2e"]
    gitlab_api.get_project_by_id.return_value.commits.get.return_value.statuses.list.return_value = [
        StatusMock("pr-check", "success"),
        StatusMock("e2e", "success"),
    ]

    assert verify_on_demand_tests(False, merge_request, must_pass, gitlab_api, state)
    state.add.assert_called_once_with("a/b/1/abc", [], force=True)


# --- rebase_merge_requests active-cap tests ---


def _call_rebase(
    mocker: MockerFixture,
    gitlab_api: Mock,
    state: Mock,
    merge_requests: list[Mock],
    rebase_limit: int,
    *,
    rebased_iids: set[int] | None = None,
    pipelines: dict[int, list] | None = None,
    dry_run: bool = False,
    pipeline_timeout: int | None = None,
    wait_for_pipeline: bool = False,
    strategy: RebaseStrategy = RebaseStrategy.ACTIVE_CAP,
    fresh_mrs: dict[int, Mock] | None = None,
) -> None:
    """Invoke rebase_merge_requests with standard patches.

    rebased_iids: iids for which is_rebased() returns True.
    pipelines: mapping of iid -> pipeline list for get_merge_request_pipelines().
    """
    rebased_set = rebased_iids or set()
    pipelines_map = pipelines or {}

    gitlab_api.get_merge_request_pipelines.side_effect = lambda mr: pipelines_map.get(
        mr.iid, []
    )
    mr_by_iid = {mr.iid: mr for mr in merge_requests}

    def _fresh(iid: int) -> Mock:
        if fresh_mrs is not None and iid in fresh_mrs:
            return fresh_mrs[iid]
        return mr_by_iid[iid]

    gitlab_api.get_merge_request.side_effect = _fresh
    mocker.patch(
        "reconcile.gitlab_housekeeping.rebase.get_merge_requests",
        return_value=[
            {"mr": mr, "error": any(label in ERROR_LABELS for label in mr.labels)}
            for mr in merge_requests
        ],
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.rebase.is_rebased",
        side_effect=lambda mr, gl: mr.iid in rebased_set,
    )

    rebase_merge_requests(
        dry_run=dry_run,
        gl=gitlab_api,
        rebase_limit=rebase_limit,
        state=state,
        pipeline_timeout=pipeline_timeout,
        wait_for_pipeline=wait_for_pipeline,
        strategy=strategy,
    )


def _make_rebase_mr(
    iid: int, project_id: int = 10, labels: list[str] | None = None
) -> Mock:
    """Create a minimal autospec MR for rebase tests."""
    mr = create_autospec(ProjectMergeRequest)
    mr.iid = iid
    mr.target_project_id = project_id
    mr.source_project_id = project_id
    mr.labels = labels or []
    return mr


def test_rebase_no_active_pipelines_full_budget(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """0 MRs have active pipelines, limit=2, 3 need rebase: exactly 2 rebased."""
    merge_requests = [_make_rebase_mr(i) for i in range(1, 4)]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
    )

    assert merge_requests[0].rebase.call_count == 1
    assert merge_requests[1].rebase.call_count == 1
    assert merge_requests[2].rebase.call_count == 0


def test_rebase_active_pipelines_reduce_budget(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """1 MR rebased with running pipeline, limit=2: only 1 additional rebase."""
    running_pipeline = create_autospec(
        ProjectMergeRequestPipeline, status="running", sha="sha-running"
    )
    merge_requests = [_make_rebase_mr(1), _make_rebase_mr(2), _make_rebase_mr(3)]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
        rebased_iids={1},
        pipelines={1: [running_pipeline]},
    )

    assert merge_requests[0].rebase.call_count == 0
    assert merge_requests[1].rebase.call_count == 1
    assert merge_requests[2].rebase.call_count == 0


def test_rebase_budget_exhausted(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """2 MRs with running pipelines, limit=2: 0 rebases."""
    running_pipeline = create_autospec(
        ProjectMergeRequestPipeline, status="running", sha="sha-running"
    )
    pending_pipeline = create_autospec(
        ProjectMergeRequestPipeline, status="pending", sha="sha-pending"
    )
    merge_requests = [_make_rebase_mr(1), _make_rebase_mr(2), _make_rebase_mr(3)]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
        rebased_iids={1, 2},
        pipelines={1: [running_pipeline], 2: [pending_pipeline]},
    )

    assert merge_requests[0].rebase.call_count == 0
    assert merge_requests[1].rebase.call_count == 0
    assert merge_requests[2].rebase.call_count == 0


def test_rebase_all_already_rebased(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """All MRs pass is_rebased(): 0 rebases needed."""
    success_pipeline = create_autospec(
        ProjectMergeRequestPipeline, status="success", sha="sha-success"
    )
    merge_requests = [_make_rebase_mr(1), _make_rebase_mr(2)]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
        rebased_iids={1, 2},
        pipelines={1: [success_pipeline], 2: [success_pipeline]},
    )

    for mr in merge_requests:
        assert mr.rebase.call_count == 0


def test_rebase_dry_run_no_rebases(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """In dry run, no actual rebases happen."""
    merge_requests = [_make_rebase_mr(i) for i in range(1, 3)]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
        dry_run=True,
    )

    for mr in merge_requests:
        assert mr.rebase.call_count == 0


def test_rebase_mixed_states(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """MR1 rebased+success holds no slot (APPSRE-15879); MR2
    rebased+running consumes 1 of limit 2; one of MR3/MR4 gets rebased."""
    success_pipeline = create_autospec(
        ProjectMergeRequestPipeline, status="success", sha="sha-success"
    )
    running_pipeline = create_autospec(
        ProjectMergeRequestPipeline, status="running", sha="sha-running"
    )
    merge_requests = [_make_rebase_mr(i) for i in range(1, 5)]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
        rebased_iids={1, 2},
        pipelines={1: [success_pipeline], 2: [running_pipeline]},
    )

    assert merge_requests[0].rebase.call_count == 0
    assert merge_requests[1].rebase.call_count == 0
    assert merge_requests[2].rebase.call_count == 1
    assert merge_requests[3].rebase.call_count == 0


def test_rebase_backward_compatible_zero_active(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """With 0 active pipelines, behaves identically to old per-run counter:
    rebase up to N MRs."""
    merge_requests = [_make_rebase_mr(i) for i in range(1, 6)]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=3,
    )

    rebased_count = sum(mr.rebase.call_count for mr in merge_requests)
    assert rebased_count == 3
    assert merge_requests[0].rebase.call_count == 1
    assert merge_requests[1].rebase.call_count == 1
    assert merge_requests[2].rebase.call_count == 1
    assert merge_requests[3].rebase.call_count == 0
    assert merge_requests[4].rebase.call_count == 0


@pytest.mark.parametrize(
    ("limit", "expected_rebased"),
    [(1, 1), (3, 3), (5, 5), (10, 7)],
)
def test_rebase_differing_limits(
    mocker: MockerFixture,
    gitlab_api: Mock,
    state: Mock,
    limit: int,
    expected_rebased: int,
) -> None:
    """Verify different limit values produce different rebase counts."""
    merge_requests = [_make_rebase_mr(i) for i in range(1, 8)]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=limit,
    )

    rebased_count = sum(mr.rebase.call_count for mr in merge_requests)
    assert rebased_count == expected_rebased, (
        f"limit={limit}: expected {expected_rebased} rebases, got {rebased_count}"
    )


def test_rebase_failure_does_not_consume_budget(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """A failed rebase doesn't consume a budget slot; subsequent MRs still get tried."""
    merge_requests = [_make_rebase_mr(1), _make_rebase_mr(2), _make_rebase_mr(3)]
    merge_requests[0].rebase.side_effect = GitlabMRRebaseError

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
    )

    assert merge_requests[0].rebase.call_count == 1
    assert merge_requests[1].rebase.call_count == 1
    assert merge_requests[2].rebase.call_count == 1


def test_rebase_over_committed_clamps_to_zero(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """When already_active > limit, remaining_budget clamps to 0."""
    running_pipeline = create_autospec(
        ProjectMergeRequestPipeline, status="running", sha="sha-running"
    )
    pending_pipeline = create_autospec(
        ProjectMergeRequestPipeline, status="pending", sha="sha-pending"
    )
    merge_requests = [_make_rebase_mr(i) for i in range(1, 6)]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
        rebased_iids={1, 2, 3},
        pipelines={1: [running_pipeline], 2: [running_pipeline], 3: [pending_pipeline]},
    )

    assert merge_requests[3].rebase.call_count == 0
    assert merge_requests[4].rebase.call_count == 0


def test_rebase_skips_omm_pending_added_after_list(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """A label added after the queue snapshot must still skip the CI rebase."""
    listed = _make_rebase_mr(1)
    fresh = _make_rebase_mr(1, labels=["omm-pending"])
    other = _make_rebase_mr(2)

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        [listed, other],
        rebase_limit=2,
        fresh_mrs={1: fresh},
    )

    assert listed.rebase.call_count == 0
    assert other.rebase.call_count == 1


def test_rebase_mr_without_pipelines_not_counted_active(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """A rebased MR with no pipelines doesn't count toward already_active."""
    merge_requests = [_make_rebase_mr(1), _make_rebase_mr(2), _make_rebase_mr(3)]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
        rebased_iids={1},
    )

    assert merge_requests[0].rebase.call_count == 0
    assert merge_requests[1].rebase.call_count == 1
    assert merge_requests[2].rebase.call_count == 1


def test_rebase_masked_failure_does_not_consume_slot(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """A rebased MR whose newest sha has a green native pipeline masking a
    failed external one does not count toward already_active: the slot is
    free for MRs that still need a rebase (APPSRE-15816 sibling site)."""
    masked = [
        _pipeline(PipelineStatus.SUCCESS, "sha-1", source="merge_request_event"),
        _pipeline(PipelineStatus.FAILED, "sha-1", source="external"),
    ]
    merge_requests = [_make_rebase_mr(1), _make_rebase_mr(2), _make_rebase_mr(3)]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
        rebased_iids={1},
        pipelines={1: masked},
    )

    assert merge_requests[0].rebase.call_count == 0
    assert merge_requests[1].rebase.call_count == 1
    assert merge_requests[2].rebase.call_count == 1


def test_rebase_running_pipeline_holds_slot_despite_older_manual(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """A newest RUNNING pipeline keeps its active slot even when an older
    same-sha row is terminal-but-not-failed (manual): worst-status
    aggregation alone would release the slot while CI is still in flight."""
    pipelines = [
        _pipeline(PipelineStatus.RUNNING, "sha-1", source="external"),
        _pipeline("manual", "sha-1", source="merge_request_event"),
    ]
    merge_requests = [_make_rebase_mr(1), _make_rebase_mr(2), _make_rebase_mr(3)]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
        rebased_iids={1},
        pipelines={1: pipelines},
    )

    assert merge_requests[0].rebase.call_count == 0
    assert merge_requests[1].rebase.call_count == 1
    assert merge_requests[2].rebase.call_count == 0


def test_rebase_running_pipeline_holds_slot_despite_older_failure(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """An in-flight retry holds its slot even though an older same-sha
    pipeline already failed: the runner capacity is consumed either way."""
    pipelines = [
        _pipeline(PipelineStatus.RUNNING, "sha-1", source="external"),
        _pipeline(PipelineStatus.FAILED, "sha-1", source="merge_request_event"),
    ]
    merge_requests = [_make_rebase_mr(1), _make_rebase_mr(2), _make_rebase_mr(3)]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
        rebased_iids={1},
        pipelines={1: pipelines},
    )

    assert merge_requests[0].rebase.call_count == 0
    assert merge_requests[1].rebase.call_count == 1
    assert merge_requests[2].rebase.call_count == 0


def test_rebase_push_shell_does_not_hold_slot(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """A push shell's fallback status is not in the in-flight-only
    holding set (APPSRE-15879)."""
    push_shell = _pipeline(PipelineStatus.SUCCESS, "sha-1", source="push")
    merge_requests = [_make_rebase_mr(1), _make_rebase_mr(2), _make_rebase_mr(3)]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
        rebased_iids={1},
        pipelines={1: [push_shell]},
    )

    assert merge_requests[0].rebase.call_count == 0
    assert merge_requests[1].rebase.call_count == 1
    assert merge_requests[2].rebase.call_count == 1


def test_rebase_limit_independent_per_repo(mocker: MockerFixture, state: Mock) -> None:
    """rebase_limit applies independently per repo.

    Simulate 3 repos with varying states, each processed via a separate
    rebase_merge_requests call (mirroring how run() iterates repos).
    With limit=2 each repo should get its own budget of 2.

    Repo A (project_id=10): 1 active pipeline + 3 need rebase -> 1 rebased
    Repo B (project_id=20): 0 active pipelines + 4 need rebase -> 2 rebased
    Repo C (project_id=30): 2 active pipelines + 2 need rebase -> 0 rebased
    """
    running_pipeline = create_autospec(
        ProjectMergeRequestPipeline, status="running", sha="sha-running"
    )
    pending_pipeline = create_autospec(
        ProjectMergeRequestPipeline, status="pending", sha="sha-pending"
    )

    repo_a_merge_requests = [_make_rebase_mr(i, project_id=10) for i in range(1, 5)]
    repo_b_merge_requests = [_make_rebase_mr(i, project_id=20) for i in range(5, 9)]
    repo_c_merge_requests = [_make_rebase_mr(i, project_id=30) for i in range(9, 13)]

    repo_configs: list[tuple[list[Mock], set[int], dict[int, list]]] = [
        (repo_a_merge_requests, {1}, {1: [running_pipeline]}),
        (repo_b_merge_requests, set(), {}),
        (
            repo_c_merge_requests,
            {9, 10},
            {9: [running_pipeline], 10: [pending_pipeline]},
        ),
    ]
    for merge_requests, rebased_iids, pipelines in repo_configs:
        mocked_gl = create_autospec(GitLabApi)
        mocked_gl.project = create_autospec(Project)
        mocked_gl.project.name = "test-project"
        _call_rebase(
            mocker,
            mocked_gl,
            state,
            merge_requests,
            rebase_limit=2,
            rebased_iids=rebased_iids,
            pipelines=pipelines,
        )

    # Repo A: 1 active eats 1 slot -> 1 rebase
    assert repo_a_merge_requests[0].rebase.call_count == 0  # already rebased
    assert repo_a_merge_requests[1].rebase.call_count == 1
    assert repo_a_merge_requests[2].rebase.call_count == 0
    assert repo_a_merge_requests[3].rebase.call_count == 0

    # Repo B: 0 active -> full budget of 2
    assert repo_b_merge_requests[0].rebase.call_count == 1
    assert repo_b_merge_requests[1].rebase.call_count == 1
    assert repo_b_merge_requests[2].rebase.call_count == 0
    assert repo_b_merge_requests[3].rebase.call_count == 0

    # Repo C: 2 active exhaust budget -> 0 rebases
    assert repo_c_merge_requests[0].rebase.call_count == 0
    assert repo_c_merge_requests[1].rebase.call_count == 0
    assert repo_c_merge_requests[2].rebase.call_count == 0
    assert repo_c_merge_requests[3].rebase.call_count == 0


def test_rebase_stale_success_pipeline_does_not_block_rebase(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """A non-rebased MR whose previous pipeline succeeded should be eligible
    for rebase.  A stale SUCCESS pipeline is worthless — it ran against
    outdated code and should not permanently block the MR or consume budget."""
    success_pipeline = create_autospec(
        ProjectMergeRequestPipeline, status="success", sha="sha-success"
    )
    merge_requests = [_make_rebase_mr(1), _make_rebase_mr(2)]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
        rebased_iids=set(),
        pipelines={1: [success_pipeline]},
    )

    assert merge_requests[0].rebase.call_count == 1
    assert merge_requests[1].rebase.call_count == 1


def test_rebase_uses_refreshed_mr_not_stale_batch_object(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """Regression: is_rebased must receive the refreshed MR from
    get_merge_request, not the stale batch-fetched object.  The stale
    object has an old SHA that would make is_rebased return False
    (triggering a redundant rebase), but the fresh object is up-to-date."""
    stale_mr = _make_rebase_mr(1)
    fresh_mr = _make_rebase_mr(1)

    gitlab_api.get_merge_request_pipelines.return_value = []
    gitlab_api.get_merge_request.return_value = fresh_mr
    mocker.patch(
        "reconcile.gitlab_housekeeping.rebase.get_merge_requests",
        return_value=[{"mr": stale_mr, "error": False}],
    )

    def _is_rebased(mr: Mock, gl: Mock) -> bool:
        return mr is fresh_mr

    mocker.patch(
        "reconcile.gitlab_housekeeping.rebase.is_rebased",
        side_effect=_is_rebased,
    )

    rebase_merge_requests(
        dry_run=False,
        gl=gitlab_api,
        rebase_limit=2,
        state=state,
        pipeline_timeout=None,
        wait_for_pipeline=False,
        strategy=RebaseStrategy.ACTIVE_CAP,
    )

    gitlab_api.get_merge_request.assert_called_once_with(1)
    stale_mr.rebase.assert_not_called()


@pytest.mark.parametrize(
    "error_label",
    ["merge-error", "pipeline-error", "rebase-error"],
)
def test_error_mr_skipped_in_rebase(
    mocker: MockerFixture,
    gitlab_api: Mock,
    state: Mock,
    error_label: str,
) -> None:
    """An MR with an error label is never rebased."""
    error_mr = _make_rebase_mr(1, labels=[error_label])
    normal_mr = _make_rebase_mr(2)

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        [error_mr, normal_mr],
        rebase_limit=2,
    )

    assert error_mr.rebase.call_count == 0
    assert normal_mr.rebase.call_count == 1


def test_rebase_strategies_pass_skip_unmergeable_false(
    mocker: MockerFixture,
    gitlab_api: Mock,
    state: Mock,
) -> None:
    """Rebase must ask preprocessing to include MRs that are currently
    unmergeable -- otherwise a conflicting MR can never be picked up for a
    rebase attempt in the first place."""
    mocked_get_merge_requests = mocker.patch(
        "reconcile.gitlab_housekeeping.rebase.get_merge_requests",
        return_value=[],
    )

    rebase_merge_requests(
        dry_run=False,
        gl=gitlab_api,
        rebase_limit=2,
        state=state,
    )

    assert mocked_get_merge_requests.call_args.kwargs.get("skip_unmergeable") is False


# --- get_rebase_strategy tests ---


@pytest.fixture
def unleash_client(monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture) -> Mock:
    """Set Unleash env vars and patch _get_unleash_api_client, returning the mock client."""
    monkeypatch.setenv("UNLEASH_API_URL", "http://fake")
    monkeypatch.setenv("UNLEASH_CLIENT_ACCESS_TOKEN", "fake")
    mock_client = create_autospec(UnleashClient)
    mocker.patch(
        "reconcile.utils.unleash.client._get_unleash_api_client",
        return_value=mock_client,
    )
    return mock_client


def test_get_rebase_strategy_no_unleash_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without UNLEASH_API_URL / UNLEASH_CLIENT_ACCESS_TOKEN, falls back to ACTIVE_CAP."""
    monkeypatch.delenv("UNLEASH_API_URL", raising=False)
    monkeypatch.delenv("UNLEASH_CLIENT_ACCESS_TOKEN", raising=False)
    assert get_rebase_strategy() == RebaseStrategy.ACTIVE_CAP


def test_get_rebase_strategy_toggle_enabled_no_variant(
    unleash_client: Mock,
) -> None:
    """Toggle enabled but no variant configured → no payload → falls back to ACTIVE_CAP."""
    unleash_client.get_variant.return_value = {"name": "disabled", "enabled": True}
    assert get_rebase_strategy() == RebaseStrategy.ACTIVE_CAP


def test_get_rebase_strategy_toggle_enabled_unknown_variant(
    unleash_client: Mock,
) -> None:
    """Toggle enabled with unrecognized variant value → logs warning, falls back to ACTIVE_CAP."""
    unleash_client.get_variant.return_value = {
        "name": "bogus",
        "enabled": True,
        "payload": {"type": "string", "value": "bogus-strategy"},
    }
    assert get_rebase_strategy() == RebaseStrategy.ACTIVE_CAP


@pytest.mark.parametrize(
    ("variant_value", "expected_strategy"),
    [
        ("active-cap", RebaseStrategy.ACTIVE_CAP),
        ("active-cap-multi-merge", RebaseStrategy.ACTIVE_CAP_MULTI_MERGE),
    ],
)
def test_get_rebase_strategy_toggle_enabled_valid_variant(
    unleash_client: Mock,
    variant_value: str,
    expected_strategy: RebaseStrategy,
) -> None:
    """Toggle enabled with a valid variant value → returns matching RebaseStrategy."""
    unleash_client.get_variant.return_value = {
        "name": variant_value,
        "enabled": True,
        "payload": {"type": "string", "value": variant_value},
    }
    assert get_rebase_strategy() == expected_strategy


def test_merge_applies_merge_error_label_on_closed_error(
    state: Mock,
    project: Project,
    can_be_merged_merge_request: Mock,
    add_lgtm_merge_request_resource_label_event: ProjectMergeRequestResourceLabelEvent,
    success_merge_request_pipeline: ProjectMergeRequestPipeline,
) -> None:
    """GitlabMRClosedError on merge applies merge-error label silently (no note)."""
    mocked_gl = create_autospec(GitLabApi)
    project.squash_option = "never"
    mocked_gl.project = project
    mocked_gl.get_merge_request_label_events.return_value = [
        add_lgtm_merge_request_resource_label_event
    ]
    mocked_gl.get_merge_request_pipelines.return_value = [
        success_merge_request_pipeline
    ]
    mocked_gl.get_merge_request.return_value = can_be_merged_merge_request
    can_be_merged_merge_request.merge.side_effect = GitlabMRClosedError("MR closed")

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[can_be_merged_merge_request],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=1,
        rebase=False,
        app_sre_usernames=set(),
        state=state,
        pipeline_timeout=None,
        insist=False,
        wait_for_pipeline=False,
        users_allowed_to_label=None,
        pipeline_cache={},
    )

    mocked_gl.add_label_to_merge_request.assert_called_once_with(
        can_be_merged_merge_request, "merge-error"
    )


def test_merge_sha_mismatch_does_not_apply_merge_error(
    state: Mock,
    project: Project,
    can_be_merged_merge_request: Mock,
    add_lgtm_merge_request_resource_label_event: ProjectMergeRequestResourceLabelEvent,
    success_merge_request_pipeline: ProjectMergeRequestPipeline,
) -> None:
    """HTTP 409 from merge(sha=) is a lost race. Retry next loop; no merge-error."""
    mocked_gl = create_autospec(GitLabApi)
    project.squash_option = "never"
    mocked_gl.project = project
    mocked_gl.get_merge_request_label_events.return_value = [
        add_lgtm_merge_request_resource_label_event
    ]
    mocked_gl.get_merge_request_pipelines.return_value = [
        success_merge_request_pipeline
    ]
    can_be_merged_merge_request.sha = "head-sha"
    mocked_gl.get_merge_request.return_value = can_be_merged_merge_request
    can_be_merged_merge_request.merge.side_effect = GitlabMRClosedError(
        "SHA does not match HEAD of source", 409
    )

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[can_be_merged_merge_request],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=1,
        rebase=False,
        app_sre_usernames=set(),
        state=state,
        pipeline_timeout=None,
        insist=False,
        wait_for_pipeline=False,
        users_allowed_to_label=None,
        pipeline_cache={},
    )

    mocked_gl.add_label_to_merge_request.assert_not_called()
    can_be_merged_merge_request.merge.assert_called_once()


def test_merge_error_label_not_applied_in_dry_run(
    state: Mock,
    project: Project,
    can_be_merged_merge_request: Mock,
    add_lgtm_merge_request_resource_label_event: ProjectMergeRequestResourceLabelEvent,
    success_merge_request_pipeline: ProjectMergeRequestPipeline,
) -> None:
    """Dry-run mode does not attempt merge or apply any labels."""
    mocked_gl = create_autospec(GitLabApi)
    project.squash_option = "never"
    mocked_gl.project = project
    mocked_gl.get_merge_request_label_events.return_value = [
        add_lgtm_merge_request_resource_label_event
    ]
    mocked_gl.get_merge_request_pipelines.return_value = [
        success_merge_request_pipeline
    ]

    gl_h.merge_merge_requests(
        dry_run=True,
        gl=mocked_gl,
        project_merge_requests=[can_be_merged_merge_request],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=1,
        rebase=False,
        app_sre_usernames=set(),
        state=state,
        pipeline_timeout=None,
        insist=False,
        wait_for_pipeline=False,
        users_allowed_to_label=None,
        pipeline_cache={},
    )

    can_be_merged_merge_request.merge.assert_not_called()
    mocked_gl.add_label_to_merge_request.assert_not_called()


def _make_pipelines(statuses: list[str]) -> list[ProjectMergeRequestPipeline]:
    """Create a list of mock pipelines from status strings, one sha per row."""
    return [
        create_autospec(ProjectMergeRequestPipeline, status=s, sha=f"sha{i}")
        for i, s in enumerate(statuses)
    ]


def _make_sha_pipelines(
    rows: list[tuple[str, str]],
) -> list[ProjectMergeRequestPipeline]:
    """Create a list of mock pipelines from (status, sha) pairs, newest first."""
    return [
        create_autospec(ProjectMergeRequestPipeline, status=status, sha=sha)
        for status, sha in rows
    ]


def test_check_pipeline_health_all_failures() -> None:
    """Three consecutive failed pipelines marks MR as unhealthy."""
    pipelines = _make_pipelines(["failed", "failed", "failed"])
    assert check_pipeline_health(pipelines) is False


def test_check_pipeline_health_all_canceled_is_healthy() -> None:
    """Canceled pipelines are not counted as failures."""
    pipelines = _make_pipelines(["canceled", "canceled", "canceled"])
    assert check_pipeline_health(pipelines) is True


def test_check_pipeline_health_canceled_and_skipped_not_counted() -> None:
    """A mix of failed, canceled, and skipped is still considered healthy."""
    pipelines = _make_pipelines(["failed", "canceled", "skipped"])
    assert check_pipeline_health(pipelines) is True


def test_check_pipeline_health_mixed_with_success() -> None:
    """A successful pipeline in the window breaks the failure streak."""
    pipelines = _make_pipelines(["failed", "failed", "success"])
    assert check_pipeline_health(pipelines) is True


def test_check_pipeline_health_insufficient_history() -> None:
    """Fewer pipelines than the limit is treated as healthy."""
    pipelines = _make_pipelines(["failed", "failed"])
    assert check_pipeline_health(pipelines) is True


def test_check_pipeline_health_green_pipeline_does_not_mask_failure_at_same_sha() -> (
    None
):
    """A green pipeline from one CI source must not mask a failure from
    another source at the same sha (APPSRE-15816). Three shas that each
    failed on one source are three consecutive failures."""
    pipelines = _make_sha_pipelines([
        ("success", "sha3"),
        ("failed", "sha3"),
        ("success", "sha2"),
        ("failed", "sha2"),
        ("success", "sha1"),
        ("failed", "sha1"),
    ])
    assert check_pipeline_health(pipelines) is False


def test_check_pipeline_health_masked_failure_is_order_independent() -> None:
    """Same dual-source history with the failed rows listed first: the
    result must not depend on which pipeline the API happened to list first."""
    pipelines = _make_sha_pipelines([
        ("failed", "sha3"),
        ("success", "sha3"),
        ("failed", "sha2"),
        ("success", "sha2"),
        ("failed", "sha1"),
        ("success", "sha1"),
    ])
    assert check_pipeline_health(pipelines) is False


def test_check_pipeline_health_healthy_sha_breaks_streak() -> None:
    """A sha where every source is green breaks the failure streak."""
    pipelines = _make_sha_pipelines([
        ("success", "sha3"),
        ("success", "sha3"),
        ("failed", "sha2"),
        ("success", "sha2"),
        ("failed", "sha1"),
        ("failed", "sha1"),
    ])
    assert check_pipeline_health(pipelines) is True


def test_check_pipeline_health_running_pipeline_at_failed_sha() -> None:
    """A still-running source at a sha does not defer a terminal failure
    from another source at the same sha."""
    pipelines = _make_sha_pipelines([
        ("running", "sha3"),
        ("failed", "sha3"),
        ("failed", "sha2"),
        ("failed", "sha1"),
    ])
    assert check_pipeline_health(pipelines) is False


def test_check_pipeline_health_canceled_sha_breaks_streak() -> None:
    """A sha whose worst terminal status is canceled is not a failure."""
    pipelines = _make_sha_pipelines([
        ("canceled", "sha3"),
        ("failed", "sha2"),
        ("failed", "sha1"),
    ])
    assert check_pipeline_health(pipelines) is True


def test_check_pipeline_health_skipped_sha_breaks_streak() -> None:
    """A skipped pipeline at the newest sha is not a failure."""
    pipelines = _make_sha_pipelines([
        ("skipped", "sha3"),
        ("failed", "sha2"),
        ("failed", "sha1"),
    ])
    assert check_pipeline_health(pipelines) is True


def test_check_pipeline_health_counts_shas_not_pipeline_rows() -> None:
    """Five failed pipeline rows across only two shas are two consecutive
    failures, not five: the window counts test cycles, not pipelines."""
    pipelines = _make_sha_pipelines([
        ("failed", "sha2"),
        ("failed", "sha2"),
        ("failed", "sha2"),
        ("failed", "sha1"),
        ("failed", "sha1"),
    ])
    assert check_pipeline_health(pipelines) is True


def test_check_pipeline_health_successful_retry_does_not_unfail_sha() -> None:
    """A completed successful retry at a sha does not un-fail that sha: a
    sha is failed when ANY of its pipelines failed, the same
    every-pipeline-must-agree rule the #5880 merge gate applies. The
    healthcheck must not call a sha healthy that the merge gate refuses to
    merge - that gap is the wedge this PR fixes. The label clears again
    once a new, fully green sha enters the window."""
    pipelines = _make_sha_pipelines([
        ("success", "sha3"),
        ("failed", "sha3"),
        ("failed", "sha2"),
        ("failed", "sha1"),
    ])
    assert check_pipeline_health(pipelines) is False


def _make_healthcheck_mr(
    labels: list[str],
    merge_status: str = "can_be_merged",
    draft: bool = False,
    merge_error: str | None = None,
    detailed_merge_status: str | None = None,
) -> Mock:
    """Create a minimal mock MR for healthcheck tests."""
    mr = create_autospec(ProjectMergeRequest)
    mr.labels = labels
    mr.merge_status = merge_status
    mr.draft = draft
    mr.iid = 1
    mr.target_project_id = 1
    mr.merge_error = merge_error
    mr.detailed_merge_status = detailed_merge_status
    return mr


def test_pipeline_error_label_applied_on_consecutive_failures(
    project: Project,
) -> None:
    """Consecutive pipeline failures apply pipeline-error label, even with a running pipeline."""
    mr = _make_healthcheck_mr(labels=["lgtm"])
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = _make_pipelines([
        "running",
        "failed",
        "failed",
        "failed",
    ])

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
    )

    mocked_gl.add_label_to_merge_request.assert_called_once_with(mr, "pipeline-error")
    mocked_gl.remove_label.assert_not_called()


def test_pipeline_error_label_auto_removed_on_recovery(
    project: Project,
) -> None:
    """A successful terminal pipeline removes the pipeline-error label, even with a running pipeline."""
    mr = _make_healthcheck_mr(labels=["lgtm", "pipeline-error"])
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = _make_pipelines([
        "running",
        "success",
        "failed",
        "failed",
    ])

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
    )

    mocked_gl.remove_label.assert_called_once_with(mr, "pipeline-error")
    mocked_gl.add_label_to_merge_request.assert_not_called()


def test_pipeline_error_label_applied_when_green_pipeline_masks_failure(
    project: Project,
) -> None:
    """Green native CI pipelines must not mask failed external (Jenkins)
    runs at the same sha: three failed shas still apply pipeline-error
    (APPSRE-15816)."""
    mr = _make_healthcheck_mr(labels=["lgtm"])
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = _make_sha_pipelines([
        ("success", "sha3"),
        ("failed", "sha3"),
        ("success", "sha2"),
        ("failed", "sha2"),
        ("success", "sha1"),
        ("failed", "sha1"),
    ])

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
    )

    mocked_gl.add_label_to_merge_request.assert_called_once_with(mr, "pipeline-error")
    mocked_gl.remove_label.assert_not_called()


def test_pipeline_error_label_masked_failure_dry_run(
    project: Project,
) -> None:
    """Dry-run logs the masked-failure label but does not apply it."""
    mr = _make_healthcheck_mr(labels=["lgtm"])
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = _make_sha_pipelines([
        ("success", "sha3"),
        ("failed", "sha3"),
        ("success", "sha2"),
        ("failed", "sha2"),
        ("success", "sha1"),
        ("failed", "sha1"),
    ])

    run_error_healthcheck(
        dry_run=True,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
    )

    mocked_gl.add_label_to_merge_request.assert_not_called()
    mocked_gl.remove_label.assert_not_called()


def test_pipeline_error_label_auto_removed_on_multi_source_recovery(
    project: Project,
) -> None:
    """A labeled MR whose newest sha is green across every source recovers."""
    mr = _make_healthcheck_mr(labels=["lgtm", "pipeline-error"])
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = _make_sha_pipelines([
        ("success", "sha3"),
        ("success", "sha3"),
        ("failed", "sha2"),
        ("success", "sha2"),
        ("failed", "sha1"),
        ("failed", "sha1"),
    ])

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
    )

    mocked_gl.remove_label.assert_called_once_with(mr, "pipeline-error")
    mocked_gl.add_label_to_merge_request.assert_not_called()


def test_pipeline_error_not_removed_while_pipeline_running(
    project: Project,
) -> None:
    """A running pipeline alone does not clear the label; terminal failures still dominate."""
    mr = _make_healthcheck_mr(labels=["lgtm", "pipeline-error"])
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = _make_pipelines([
        "running",
        "failed",
        "failed",
        "failed",
    ])

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
    )

    mocked_gl.remove_label.assert_not_called()
    mocked_gl.add_label_to_merge_request.assert_not_called()


def test_pipeline_error_label_applied_when_native_rows_mask_jenkins_streak(
    project: Project,
) -> None:
    """The 2026-12-10 MR shape: native GitLab CI rows (green, or skipped
    by an OMM skip-ci rebase, on merge-ref SHAs Jenkins never reports
    on) hold the newest window positions while every Jenkins verdict
    row failed. On OMM-active repos the native shadow rows are dropped
    from the streak, so the label still applies (APPSRE-15890); the
    cache keeps raw rows for consumers that re-filter."""
    mr = _make_healthcheck_mr(labels=["lgtm"])
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    rows = [
        _pipeline(PipelineStatus.SKIPPED, "mergeref-3", source="merge_request_event"),
        _pipeline(PipelineStatus.SKIPPED, "mergeref-2", source="merge_request_event"),
        _pipeline(PipelineStatus.FAILED, "branch-4", source="push"),
        _pipeline(PipelineStatus.SUCCESS, "mergeref-1", source="merge_request_event"),
        _pipeline(PipelineStatus.FAILED, "branch-3", source="push"),
        _pipeline(PipelineStatus.FAILED, "branch-2", source="external"),
        _pipeline(PipelineStatus.FAILED, "branch-1", source="external"),
        _pipeline(PipelineStatus.FAILED, "branch-0", source="external"),
    ]
    mocked_gl.get_merge_request_pipelines.return_value = rows
    pipeline_cache: dict[int, list[ProjectMergeRequestPipeline]] = {}

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache=pipeline_cache,
        multi_merge=True,
    )

    mocked_gl.add_label_to_merge_request.assert_called_once_with(mr, "pipeline-error")
    mocked_gl.remove_label.assert_not_called()
    assert pipeline_cache[1] == rows


def test_pipeline_error_native_rows_still_mask_streak_without_multi_merge(
    project: Project,
) -> None:
    """Same rows on a non-OMM repo: the raw streak keeps counting native
    merge-ref SHAs alongside Jenkins branch SHAs, so the label is not
    applied. Repos without multi_merge are untouched by the filter --
    native-CI-only repos keep gating on their own verdicts."""
    mr = _make_healthcheck_mr(labels=["lgtm"])
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SKIPPED, "mergeref-3", source="merge_request_event"),
        _pipeline(PipelineStatus.SKIPPED, "mergeref-2", source="merge_request_event"),
        _pipeline(PipelineStatus.FAILED, "branch-4", source="push"),
        _pipeline(PipelineStatus.SUCCESS, "mergeref-1", source="merge_request_event"),
        _pipeline(PipelineStatus.FAILED, "branch-3", source="push"),
        _pipeline(PipelineStatus.FAILED, "branch-2", source="external"),
        _pipeline(PipelineStatus.FAILED, "branch-1", source="external"),
        _pipeline(PipelineStatus.FAILED, "branch-0", source="external"),
    ]

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
    )

    mocked_gl.add_label_to_merge_request.assert_not_called()
    mocked_gl.remove_label.assert_not_called()


def test_pipeline_error_label_applied_when_verdicts_only_on_push_rows(
    project: Project,
) -> None:
    """The !223128 stuck-external shape: the gitlab plugin leaves the
    external row in running while the real Jenkins verdict lands on the
    push row. SHAs whose only verdict exists on a push row must count:
    an external-only filter would defer forever and a persistently red
    MR would never be parked."""
    mr = _make_healthcheck_mr(labels=["lgtm"])
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.RUNNING, "branch-2", source="external"),
        _pipeline(PipelineStatus.FAILED, "branch-2", source="push"),
        _pipeline(PipelineStatus.SUCCESS, "mergeref-2", source="merge_request_event"),
        _pipeline(PipelineStatus.RUNNING, "branch-1", source="external"),
        _pipeline(PipelineStatus.FAILED, "branch-1", source="push"),
        _pipeline(PipelineStatus.SKIPPED, "mergeref-1", source="merge_request_event"),
        _pipeline(PipelineStatus.RUNNING, "branch-0", source="external"),
        _pipeline(PipelineStatus.FAILED, "branch-0", source="push"),
    ]

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
        multi_merge=True,
    )

    mocked_gl.add_label_to_merge_request.assert_called_once_with(mr, "pipeline-error")
    mocked_gl.remove_label.assert_not_called()


def test_pipeline_error_empty_push_shells_do_not_mask_streak(
    project: Project,
) -> None:
    """An empty push pipeline (skipped shell from a CI-suppressed push
    or bot rebase) carries no verdict; its SHA must neither fail the
    streak nor take a window slot. With the shell ignored, three
    standing Jenkins failures apply the label (PR review round 2)."""
    mr = _make_healthcheck_mr(labels=["lgtm"])
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SKIPPED, "branch-4", source="push"),
        _pipeline(PipelineStatus.SUCCESS, "mergeref-2", source="merge_request_event"),
        _pipeline(PipelineStatus.FAILED, "branch-2", source="push"),
        _pipeline(PipelineStatus.FAILED, "branch-1", source="external"),
        _pipeline(PipelineStatus.FAILED, "branch-0", source="external"),
    ]

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
        multi_merge=True,
    )

    mocked_gl.add_label_to_merge_request.assert_called_once_with(mr, "pipeline-error")
    mocked_gl.remove_label.assert_not_called()


def test_pipeline_error_deferred_when_only_empty_push_shells(
    project: Project,
) -> None:
    """A window of only empty push shells and native rows carries no
    verdict: defer. The pre-fix code called such a window healthy and
    cleared a standing pipeline-error label."""
    mr = _make_healthcheck_mr(labels=["lgtm", "pipeline-error"])
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SKIPPED, "branch-2", source="push"),
        _pipeline(PipelineStatus.SUCCESS, "mergeref-2", source="merge_request_event"),
        _pipeline(PipelineStatus.SKIPPED, "branch-1", source="push"),
        _pipeline(PipelineStatus.SKIPPED, "branch-0", source="push"),
    ]

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
        multi_merge=True,
    )

    mocked_gl.add_label_to_merge_request.assert_not_called()
    mocked_gl.remove_label.assert_not_called()


def test_pipeline_error_removed_on_jenkins_recovery_omm_active(
    project: Project,
) -> None:
    """On an OMM-active repo the label is removed once the 3 most recent
    Jenkins-verdict SHAs are green, while a fresh external run is still
    in flight and native rows carry no signal."""
    mr = _make_healthcheck_mr(labels=["lgtm", "pipeline-error"])
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.RUNNING, "branch-3", source="external"),
        _pipeline(PipelineStatus.SUCCESS, "mergeref-2", source="merge_request_event"),
        _pipeline(PipelineStatus.SKIPPED, "mergeref-1", source="merge_request_event"),
        _pipeline(PipelineStatus.SUCCESS, "branch-2", source="external"),
        _pipeline(PipelineStatus.SUCCESS, "branch-1", source="external"),
        _pipeline(PipelineStatus.SUCCESS, "branch-0", source="external"),
    ]

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
        multi_merge=True,
    )

    mocked_gl.remove_label.assert_called_once_with(mr, "pipeline-error")
    mocked_gl.add_label_to_merge_request.assert_not_called()


def test_pipeline_error_deferred_without_external_rows_omm_active(
    project: Project,
) -> None:
    """No external rows in the window: the raw streak would look green
    and remove the label -- instead judgment is deferred and the label
    stays until a Jenkins verdict exists."""
    mr = _make_healthcheck_mr(labels=["lgtm", "pipeline-error"])
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SUCCESS, "mergeref-2", source="merge_request_event"),
        _pipeline(PipelineStatus.SUCCESS, "mergeref-1", source="merge_request_event"),
    ]

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
        multi_merge=True,
    )

    mocked_gl.add_label_to_merge_request.assert_not_called()
    mocked_gl.remove_label.assert_not_called()


def _make_merge_error_recovery_mr() -> tuple[Mock, Mock]:
    """An MR labeled merge-error with a note posted after the label."""
    mr = _make_healthcheck_mr(labels=["lgtm", "merge-error"])
    label_event = create_autospec(ProjectMergeRequestResourceLabelEvent)
    label_event.action = "add"
    label_event.label = {"name": "merge-error"}
    label_event.created_at = "2025-06-01T12:00:00.0Z"

    note = Mock()
    note.created_at = "2025-06-01T13:00:00.0Z"
    mr.notes = create_autospec(ProjectMergeRequestNoteManager)
    mr.notes.list.return_value = [note]
    return mr, label_event


def test_merge_error_recovered_when_external_window_empty_omm_active(
    project: Project,
) -> None:
    """merge-error note recovery is not skipped when the deferred streak
    sees no external row at all (only native rows): the pipeline-error
    judgment defers, the note check still removes merge-error."""
    mr, label_event = _make_merge_error_recovery_mr()
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_label_events.return_value = [label_event]
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SUCCESS, "mergeref-2", source="merge_request_event"),
        _pipeline(PipelineStatus.FAILED, "mergeref-1", source="merge_request_event"),
    ]

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
        multi_merge=True,
    )

    mocked_gl.remove_label.assert_called_once_with(mr, "merge-error")
    mocked_gl.add_label_to_merge_request.assert_not_called()


def test_merge_error_recovered_when_external_rows_still_running_omm_active(
    project: Project,
) -> None:
    """Same with external rows that have no terminal status yet: a native
    failure must not reach the streak, and the note check still runs."""
    mr, label_event = _make_merge_error_recovery_mr()
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_label_events.return_value = [label_event]
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.RUNNING, "branch-1", source="external"),
        _pipeline(PipelineStatus.FAILED, "mergeref-1", source="merge_request_event"),
    ]

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
        multi_merge=True,
    )

    mocked_gl.remove_label.assert_called_once_with(mr, "merge-error")
    mocked_gl.add_label_to_merge_request.assert_not_called()


def test_merge_error_label_not_removed_without_new_notes(
    project: Project,
) -> None:
    """merge-error stays when no notes have been posted since the label."""
    mr = _make_healthcheck_mr(labels=["lgtm", "merge-error"])
    label_event = create_autospec(ProjectMergeRequestResourceLabelEvent)
    label_event.action = "add"
    label_event.label = {"name": "merge-error"}
    label_event.created_at = "2025-06-01T12:00:00.0Z"

    note = Mock()
    note.created_at = "2025-06-01T11:00:00.0Z"
    mr.notes = create_autospec(ProjectMergeRequestNoteManager)
    mr.notes.list.return_value = [note]

    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_label_events.return_value = [label_event]
    mocked_gl.get_merge_request_pipelines.return_value = _make_pipelines([
        "success",
        "success",
        "success",
    ])

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
    )

    mocked_gl.remove_label.assert_not_called()
    mocked_gl.add_label_to_merge_request.assert_not_called()


def test_merge_error_label_removed_on_new_notes(
    project: Project,
) -> None:
    """merge-error is removed when new notes are posted after the label."""
    mr = _make_healthcheck_mr(labels=["lgtm", "merge-error"])
    label_event = create_autospec(ProjectMergeRequestResourceLabelEvent)
    label_event.action = "add"
    label_event.label = {"name": "merge-error"}
    label_event.created_at = "2025-06-01T12:00:00.0Z"

    note = Mock()
    note.created_at = "2025-06-01T13:00:00.0Z"
    mr.notes = create_autospec(ProjectMergeRequestNoteManager)
    mr.notes.list.return_value = [note]

    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_label_events.return_value = [label_event]
    mocked_gl.get_merge_request_pipelines.return_value = _make_pipelines([
        "success",
        "success",
        "success",
    ])

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
    )

    mocked_gl.remove_label.assert_called_once_with(mr, "merge-error")
    mocked_gl.add_label_to_merge_request.assert_not_called()


def test_configurable_failure_limit(
    project: Project,
) -> None:
    """The consecutive failure threshold is respected when set to a custom value."""
    mr_3_failures = _make_healthcheck_mr(labels=["lgtm"])
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = _make_pipelines([
        "failed",
        "failed",
        "failed",
        "success",
        "success",
    ])

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr_3_failures],
        consecutive_failure_limit=5,
        pipeline_cache={},
    )

    mocked_gl.add_label_to_merge_request.assert_not_called()

    mr_5_failures = _make_healthcheck_mr(labels=["lgtm"])
    mocked_gl.reset_mock()
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = _make_pipelines([
        "failed",
        "failed",
        "failed",
        "failed",
        "failed",
    ])

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr_5_failures],
        consecutive_failure_limit=5,
        pipeline_cache={},
    )

    mocked_gl.add_label_to_merge_request.assert_called_once_with(
        mr_5_failures, "pipeline-error"
    )


def test_already_labeled_mr_with_ongoing_failures_no_api_calls(
    project: Project,
) -> None:
    """An MR that already has pipeline-error and is still failing
    should not trigger any label mutations on a subsequent healthcheck run."""
    mr = _make_healthcheck_mr(labels=["lgtm", "pipeline-error"])
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = _make_pipelines([
        "failed",
        "failed",
        "failed",
    ])

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        consecutive_failure_limit=3,
        pipeline_cache={},
    )

    mocked_gl.add_label_to_merge_request.assert_not_called()
    mocked_gl.remove_label.assert_not_called()


def test_healthcheck_skips_non_queue_eligible_mrs(project: Project) -> None:
    """MRs that fail is_good_to_merge are skipped by the healthcheck."""
    mrs: list[ProjectMergeRequest] = [
        _make_healthcheck_mr(labels=[]),
        _make_healthcheck_mr(labels=["lgtm", "do-not-merge/hold"]),
    ]
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = _make_pipelines([
        "failed",
        "failed",
        "failed",
    ])
    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=mrs,
        consecutive_failure_limit=3,
        pipeline_cache={},
    )
    mocked_gl.get_merge_request_pipelines.assert_not_called()
    mocked_gl.add_label_to_merge_request.assert_not_called()
    mocked_gl.remove_label.assert_not_called()


@pytest.mark.parametrize(
    "list_status",
    ["need_rebase", "ci_must_pass", "unchecked"],
)
def test_healthcheck_applies_rebase_error_on_merge_error_field(
    project: Project,
    list_status: str,
) -> None:
    """.get() confirms merge_error regardless of detailed_merge_status from .list()."""
    mr = _make_healthcheck_mr(
        labels=["lgtm"],
        detailed_merge_status=list_status,
    )
    fresh_mr = create_autospec(ProjectMergeRequest)
    fresh_mr.merge_error = (
        "Rebase failed: Rebase locally, resolve all conflicts, then push the branch."
    )

    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request.return_value = fresh_mr

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        pipeline_cache={},
    )

    mocked_gl.get_merge_request.assert_called_once_with(mr.iid)
    mocked_gl.add_label_to_merge_request.assert_called_once_with(mr, "rebase-error")
    mocked_gl.get_merge_request_pipelines.assert_not_called()


def test_healthcheck_applies_rebase_error_when_currently_unmergeable(
    project: Project,
) -> None:
    """The rebase-error label is the mechanism that's supposed to make a
    broken MR visible in the review queue. It must still fire while GitLab
    currently reports the MR as unmergeable -- that's exactly the state a
    real merge conflict produces, and it's the case this healthcheck exists
    to catch."""
    mr = _make_healthcheck_mr(
        labels=["lgtm"],
        merge_status="cannot_be_merged",
    )
    fresh_mr = create_autospec(ProjectMergeRequest)
    fresh_mr.merge_error = (
        "Rebase failed: Rebase locally, resolve all conflicts, then push the branch."
    )

    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request.return_value = fresh_mr

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        pipeline_cache={},
    )

    mocked_gl.get_merge_request.assert_called_once_with(mr.iid)
    mocked_gl.add_label_to_merge_request.assert_called_once_with(mr, "rebase-error")


@pytest.mark.parametrize(
    "resolved_status",
    ["mergeable", "ci_must_pass"],
)
def test_healthcheck_removes_rebase_error_when_merge_error_cleared(
    project: Project,
    resolved_status: str,
) -> None:
    """rebase-error is removed when .get() confirms merge_error is cleared."""
    mr = _make_healthcheck_mr(
        labels=["lgtm", "rebase-error"],
        detailed_merge_status=resolved_status,
    )
    fresh_mr = create_autospec(ProjectMergeRequest)
    fresh_mr.merge_error = None

    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request.return_value = fresh_mr
    mocked_gl.get_merge_request_pipelines.return_value = _make_pipelines(["success"])

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        pipeline_cache={},
    )

    mocked_gl.get_merge_request.assert_called_once_with(mr.iid)
    mocked_gl.remove_label.assert_called_once_with(mr, "rebase-error")
    mocked_gl.add_label_to_merge_request.assert_not_called()


def test_healthcheck_skips_rebase_error_if_already_labeled(
    project: Project,
) -> None:
    """No duplicate add_label when rebase-error is already present."""
    mr = _make_healthcheck_mr(
        labels=["lgtm", "rebase-error"],
        detailed_merge_status="need_rebase",
    )
    fresh_mr = create_autospec(ProjectMergeRequest)
    fresh_mr.merge_error = "Rebase failed: conflict"

    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request.return_value = fresh_mr
    mocked_gl.get_merge_request_pipelines.return_value = _make_pipelines(["success"])

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        pipeline_cache={},
    )

    mocked_gl.add_label_to_merge_request.assert_not_called()
    mocked_gl.remove_label.assert_not_called()


def test_healthcheck_no_rebase_error_when_resolved_despite_stale_detailed_status(
    project: Project,
) -> None:
    """detailed_merge_status='need_rebase' is stale but .get() shows merge_error cleared."""
    mr = _make_healthcheck_mr(
        labels=["lgtm"],
        detailed_merge_status="need_rebase",
    )
    fresh_mr = create_autospec(ProjectMergeRequest)
    fresh_mr.merge_error = None

    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request.return_value = fresh_mr
    mocked_gl.get_merge_request_pipelines.return_value = _make_pipelines(["success"])

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        pipeline_cache={},
    )

    mocked_gl.get_merge_request.assert_called_once_with(mr.iid)
    mocked_gl.add_label_to_merge_request.assert_not_called()


def test_apply_omm_pending_rebase_error_applies_label(
    project: Project,
) -> None:
    """GitlabMRRebaseError at formation applies rebase-error label."""
    mr = create_autospec(ProjectMergeRequest)
    mr.iid = 100
    mr.target_project_id = 1
    mr.rebase.side_effect = GitlabMRRebaseError

    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project

    apply_omm_pending(dry_run=False, gl=mocked_gl, mrs=[mr])

    mocked_gl.add_label_to_merge_request.assert_any_call(mr, "omm-pending")
    mocked_gl.remove_label.assert_called_once_with(mr, "omm-pending")
    mocked_gl.add_label_to_merge_request.assert_any_call(mr, "rebase-error")


def test_healthcheck_ignores_non_rebase_merge_error(
    project: Project,
) -> None:
    """detailed_merge_status='need_rebase' but .get() merge_error is not a rebase failure."""
    mr = _make_healthcheck_mr(
        labels=["lgtm"],
        detailed_merge_status="need_rebase",
    )
    fresh_mr = create_autospec(ProjectMergeRequest)
    fresh_mr.merge_error = "Merge failed"

    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request.return_value = fresh_mr
    mocked_gl.get_merge_request_pipelines.return_value = _make_pipelines(["success"])

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        pipeline_cache={},
    )

    mocked_gl.get_merge_request.assert_called_once_with(mr.iid)
    mocked_gl.add_label_to_merge_request.assert_not_called()


@pytest.mark.parametrize(
    "list_status",
    ["unchecked", "need_rebase"],
)
def test_healthcheck_preserves_rebase_error_on_api_failure(
    project: Project,
    list_status: str,
) -> None:
    """rebase-error label is preserved when fresh .get() raises GitlabGetError."""
    mr = _make_healthcheck_mr(
        labels=["lgtm", "rebase-error"],
        detailed_merge_status=list_status,
    )
    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.project.name = "test-project"
    mocked_gl.get_merge_request.side_effect = GitlabGetError("500 Server Error")
    mocked_gl.get_merge_request_pipelines.return_value = _make_pipelines(["success"])

    run_error_healthcheck(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        pipeline_cache={},
    )

    mocked_gl.add_label_to_merge_request.assert_not_called()
    mocked_gl.remove_label.assert_not_called()
    mocked_gl.get_merge_request_pipelines.assert_called_once()


def test_pipeline_cache_success_refetches_before_merge(
    state: Mock,
    project: Project,
    can_be_merged_merge_request: Mock,
    add_lgtm_merge_request_resource_label_event: ProjectMergeRequestResourceLabelEvent,
    success_merge_request_pipeline: ProjectMergeRequestPipeline,
) -> None:
    """Cached SUCCESS is the merge decision; refetch so a newer failure is seen."""
    mocked_gl = create_autospec(GitLabApi)
    project.squash_option = "never"
    mocked_gl.project = project
    mocked_gl.get_merge_request_label_events.return_value = [
        add_lgtm_merge_request_resource_label_event
    ]
    mocked_gl.get_merge_request_pipelines.return_value = _make_pipelines(["failed"])
    cache = {can_be_merged_merge_request.iid: [success_merge_request_pipeline]}

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[can_be_merged_merge_request],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=1,
        rebase=False,
        app_sre_usernames=set(),
        state=state,
        pipeline_timeout=None,
        insist=False,
        wait_for_pipeline=False,
        users_allowed_to_label=None,
        pipeline_cache=cache,
    )

    mocked_gl.get_merge_request_pipelines.assert_called_once()
    can_be_merged_merge_request.merge.assert_not_called()


def test_pipeline_cache_empty_list_is_hit_not_miss(
    state: Mock,
    project: Project,
    can_be_merged_merge_request: Mock,
    add_lgtm_merge_request_resource_label_event: ProjectMergeRequestResourceLabelEvent,
) -> None:
    """Empty [] is a valid cached result; using `or` would refetch."""
    mocked_gl = create_autospec(GitLabApi)
    project.squash_option = "never"
    mocked_gl.project = project
    mocked_gl.get_merge_request_label_events.return_value = [
        add_lgtm_merge_request_resource_label_event
    ]
    cache: dict[int, list] = {can_be_merged_merge_request.iid: []}

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[can_be_merged_merge_request],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=1,
        rebase=False,
        app_sre_usernames=set(),
        state=state,
        pipeline_timeout=None,
        insist=False,
        wait_for_pipeline=False,
        users_allowed_to_label=None,
        pipeline_cache=cache,
    )

    mocked_gl.get_merge_request_pipelines.assert_not_called()
    can_be_merged_merge_request.merge.assert_not_called()


def test_pipeline_cache_invalidated_on_reload(
    state: Mock,
    project: Project,
    can_be_merged_merge_request: Mock,
    add_lgtm_merge_request_resource_label_event: ProjectMergeRequestResourceLabelEvent,
    success_merge_request_pipeline: ProjectMergeRequestPipeline,
) -> None:
    """reload_toggle.reload clears cache so stale lists are not reused."""
    mocked_gl = create_autospec(GitLabApi)
    project.squash_option = "never"
    mocked_gl.project = project
    mocked_gl.get_merge_request_label_events.return_value = [
        add_lgtm_merge_request_resource_label_event
    ]
    mocked_gl.get_merge_requests.return_value = [can_be_merged_merge_request]
    mocked_gl.get_merge_request.return_value = can_be_merged_merge_request
    mocked_gl.get_merge_request_pipelines.return_value = [
        success_merge_request_pipeline
    ]
    cache: dict[int, list] = {
        can_be_merged_merge_request.iid: _make_pipelines(["failed"])
    }

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[can_be_merged_merge_request],
        reload_toggle=gl_h.ReloadToggle(reload=True),
        merge_limit=1,
        rebase=False,
        app_sre_usernames=set(),
        state=state,
        pipeline_timeout=None,
        insist=False,
        wait_for_pipeline=False,
        users_allowed_to_label=None,
        pipeline_cache=cache,
    )

    mocked_gl.get_merge_request_pipelines.assert_called_once()
    can_be_merged_merge_request.merge.assert_called_once()
    assert can_be_merged_merge_request.iid not in cache


@pytest.mark.parametrize(
    "error_label",
    ["merge-error", "pipeline-error", "rebase-error"],
)
def test_error_mr_skipped_cleanly_with_no_side_effects(
    state: Mock,
    project: Project,
    can_be_merged_merge_request: Mock,
    add_lgtm_merge_request_resource_label_event: ProjectMergeRequestResourceLabelEvent,
    success_merge_request_pipeline: ProjectMergeRequestPipeline,
    error_label: str,
) -> None:
    """An MR with an error label should pass through the merge loop
    without any merge attempts, label mutations, or pipeline fetches."""
    can_be_merged_merge_request.labels = ["lgtm", error_label]
    mocked_gl = create_autospec(GitLabApi)
    project.squash_option = "never"
    mocked_gl.project = project
    mocked_gl.get_merge_request_label_events.return_value = [
        add_lgtm_merge_request_resource_label_event
    ]
    mocked_gl.get_merge_request_pipelines.return_value = [
        success_merge_request_pipeline
    ]

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[can_be_merged_merge_request],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=1,
        rebase=False,
        app_sre_usernames=set(),
        state=state,
        pipeline_timeout=None,
        insist=False,
        wait_for_pipeline=False,
        users_allowed_to_label=None,
        pipeline_cache={},
    )

    can_be_merged_merge_request.merge.assert_not_called()
    mocked_gl.add_label_to_merge_request.assert_not_called()
    mocked_gl.remove_label.assert_not_called()


@pytest.mark.parametrize(
    "error_label",
    ["merge-error", "pipeline-error", "rebase-error"],
)
def test_error_labels_visible_in_queue(
    state: Mock,
    project: Project,
    add_lgtm_merge_request_resource_label_event: ProjectMergeRequestResourceLabelEvent,
    error_label: str,
) -> None:
    """MRs with error labels pass through preprocessing with error=True."""
    mr = create_autospec(ProjectMergeRequest)
    mr.merge_status = "can_be_merged"
    mr.draft = False
    mr.commits.return_value = [create_autospec(ProjectCommit)]
    mr.labels = ["lgtm", error_label]
    mr.iid = 1

    assert is_good_to_merge(mr.labels) is True

    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_label_events.return_value = [
        add_lgtm_merge_request_resource_label_event
    ]

    results = preprocess_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        state=state,
        users_allowed_to_label=None,
    )

    assert len(results) == 1
    assert results[0]["mr"] is mr
    assert results[0]["error"] is True


def test_preprocess_merge_requests_skips_unmergeable_by_default(
    state: Mock,
    project: Project,
    add_lgtm_merge_request_resource_label_event: ProjectMergeRequestResourceLabelEvent,
) -> None:
    """An MR that GitLab reports as unmergeable (real conflict with the
    target branch) is excluded from the results by default -- this is what
    keeps the merge-queue report from listing something that can't actually
    be merged."""
    mr = create_autospec(ProjectMergeRequest)
    mr.merge_status = "cannot_be_merged"
    mr.draft = False
    mr.commits.return_value = [create_autospec(ProjectCommit)]
    mr.labels = ["lgtm"]
    mr.iid = 1

    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_label_events.return_value = [
        add_lgtm_merge_request_resource_label_event
    ]

    results = preprocess_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        state=state,
        users_allowed_to_label=None,
    )

    assert results == []


def test_preprocess_merge_requests_includes_unmergeable_when_flag_set(
    state: Mock,
    project: Project,
    add_lgtm_merge_request_resource_label_event: ProjectMergeRequestResourceLabelEvent,
) -> None:
    """With skip_unmergeable=False, an otherwise-approved MR that is
    currently unmergeable still comes back as a candidate -- this is what
    lets the rebase strategies pick it up and attempt to fix it, instead of
    it being silently abandoned forever."""
    mr = create_autospec(ProjectMergeRequest)
    mr.merge_status = "cannot_be_merged"
    mr.draft = False
    mr.commits.return_value = [create_autospec(ProjectCommit)]
    mr.labels = ["lgtm"]
    mr.iid = 1

    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.project = project
    mocked_gl.get_merge_request_label_events.return_value = [
        add_lgtm_merge_request_resource_label_event
    ]

    results = preprocess_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[mr],
        state=state,
        users_allowed_to_label=None,
        skip_unmergeable=False,
    )

    assert len(results) == 1
    assert results[0]["mr"] is mr


class TestMergeErrorCycleEndToEnd:
    """End-to-end test for the silent merge-error label flow.

    Validates the full cycle:
      1. MR fails to merge (GitlabMRClosedError) → merge-error applied silently
      2. MR with merge-error is skipped by merge queue
      3. Human comments on MR
      4. Healthcheck detects new note → removes merge-error
      5. MR re-enters merge queue → fails again → merge-error re-applied
      6. Human comments again → healthcheck removes → merge succeeds
    """

    @pytest.fixture
    def gl(self, project: Project) -> Mock:
        mocked_gl = create_autospec(GitLabApi)
        project.squash_option = "never"
        project.id = "some-id"
        mocked_gl.project = project
        mocked_gl.user = Mock(username="bot-user")
        return mocked_gl

    @pytest.fixture
    def mr(self) -> Mock:
        mr = create_autospec(ProjectMergeRequest)
        mr.merge_status = "can_be_merged"
        mr.draft = False
        mr.commits.return_value = [create_autospec(ProjectCommit)]
        mr.labels = ["lgtm"]
        mr.iid = 42
        mr.target_project_id = 3
        mr.source_project_id = 3
        mr.squash = False
        mr.author = {"username": "developer"}
        mr.state = "opened"
        mr.notes = create_autospec(ProjectMergeRequestNoteManager)
        return mr

    @pytest.fixture
    def lgtm_label_event(self) -> ProjectMergeRequestResourceLabelEvent:
        event = create_autospec(ProjectMergeRequestResourceLabelEvent)
        event.action = "add"
        event.label = {"name": "lgtm"}
        event.user = {"username": "reviewer"}
        event.created_at = "2025-06-01T10:00:00.0Z"
        return event

    @pytest.fixture
    def success_pipeline(self) -> ProjectMergeRequestPipeline:
        pipeline = create_autospec(ProjectMergeRequestPipeline, status="success")
        pipeline.sha = "head-sha"
        pipeline.source = "external"
        return pipeline

    def test_full_merge_error_cycle(
        self,
        state: Mock,
        gl: Mock,
        mr: Mock,
        lgtm_label_event: ProjectMergeRequestResourceLabelEvent,
        success_pipeline: ProjectMergeRequestPipeline,
    ) -> None:
        """Simulate the complete merge-error lifecycle through 6 steps."""
        gl.get_merge_request_label_events.return_value = [lgtm_label_event]
        gl.get_merge_request_pipelines.return_value = [success_pipeline]
        mr.sha = "head-sha"
        gl.get_merge_request.return_value = mr

        # --- Step 1: MR fails to merge → merge-error applied silently ---
        mr.merge.side_effect = GitlabMRClosedError("MR was closed")

        gl_h.merge_merge_requests(
            dry_run=False,
            gl=gl,
            project_merge_requests=[mr],
            reload_toggle=gl_h.ReloadToggle(reload=False),
            merge_limit=1,
            rebase=False,
            app_sre_usernames=set(),
            state=state,
            pipeline_timeout=None,
            insist=False,
            wait_for_pipeline=False,
            users_allowed_to_label=None,
            pipeline_cache={},
        )

        gl.add_label_to_merge_request.assert_called_once_with(mr, "merge-error")
        gl.add_comment_to_merge_request.assert_not_called()
        gl.reset_mock()
        mr.merge.reset_mock()

        # --- Step 2: MR with merge-error is skipped by merge queue ---
        mr.labels = ["lgtm", "merge-error"]
        gl.get_merge_request_label_events.return_value = [lgtm_label_event]
        gl.get_merge_request_pipelines.return_value = [success_pipeline]

        gl_h.merge_merge_requests(
            dry_run=False,
            gl=gl,
            project_merge_requests=[mr],
            reload_toggle=gl_h.ReloadToggle(reload=False),
            merge_limit=1,
            rebase=False,
            app_sre_usernames=set(),
            state=state,
            pipeline_timeout=None,
            insist=False,
            wait_for_pipeline=False,
            users_allowed_to_label=None,
            pipeline_cache={},
        )

        mr.merge.assert_not_called()
        gl.reset_mock()

        # --- Step 3 & 4: Human comments → healthcheck removes merge-error ---
        merge_error_label_event = create_autospec(ProjectMergeRequestResourceLabelEvent)
        merge_error_label_event.action = "add"
        merge_error_label_event.label = {"name": "merge-error"}
        merge_error_label_event.created_at = "2025-06-01T11:00:00.0Z"

        gl.get_merge_request_label_events.return_value = [merge_error_label_event]
        gl.get_merge_request_pipelines.return_value = [success_pipeline]

        human_note = Mock()
        human_note.created_at = "2025-06-01T12:00:00.0Z"
        human_note.system = False
        human_note.body = "I fixed the approval, please retry"
        human_note.author = {"username": "developer"}
        mr.notes.list.return_value = [human_note]

        run_error_healthcheck(
            dry_run=False,
            gl=gl,
            project_merge_requests=[mr],
            consecutive_failure_limit=3,
            pipeline_cache={},
        )

        gl.remove_label.assert_called_once_with(mr, "merge-error")
        gl.reset_mock()

        # --- Step 5: MR re-enters queue, fails again → merge-error re-applied ---
        mr.labels = ["lgtm"]
        mr.merge.reset_mock()
        mr.merge.side_effect = GitlabMRClosedError("MR was closed again")
        gl.get_merge_request_label_events.return_value = [lgtm_label_event]
        gl.get_merge_request_pipelines.return_value = [success_pipeline]

        gl_h.merge_merge_requests(
            dry_run=False,
            gl=gl,
            project_merge_requests=[mr],
            reload_toggle=gl_h.ReloadToggle(reload=False),
            merge_limit=1,
            rebase=False,
            app_sre_usernames=set(),
            state=state,
            pipeline_timeout=None,
            insist=False,
            wait_for_pipeline=False,
            users_allowed_to_label=None,
            pipeline_cache={},
        )

        gl.add_label_to_merge_request.assert_called_once_with(mr, "merge-error")
        gl.add_comment_to_merge_request.assert_not_called()
        gl.reset_mock()

        # --- Step 6: Human comments again → healthcheck removes → merge succeeds ---
        mr.labels = ["lgtm", "merge-error"]

        merge_error_label_event_2 = create_autospec(
            ProjectMergeRequestResourceLabelEvent
        )
        merge_error_label_event_2.action = "add"
        merge_error_label_event_2.label = {"name": "merge-error"}
        merge_error_label_event_2.created_at = "2025-06-01T14:00:00.0Z"

        gl.get_merge_request_label_events.return_value = [merge_error_label_event_2]
        gl.get_merge_request_pipelines.return_value = [success_pipeline]

        human_note_2 = Mock()
        human_note_2.created_at = "2025-06-01T15:00:00.0Z"
        human_note_2.system = False
        human_note_2.body = "Fixed for real this time"
        human_note_2.author = {"username": "developer"}
        mr.notes.list.return_value = [human_note_2]

        run_error_healthcheck(
            dry_run=False,
            gl=gl,
            project_merge_requests=[mr],
            consecutive_failure_limit=3,
            pipeline_cache={},
        )

        gl.remove_label.assert_called_once_with(mr, "merge-error")
        gl.reset_mock()

        # MR re-enters queue and merges successfully
        mr.labels = ["lgtm"]
        mr.merge.reset_mock()
        mr.merge.side_effect = None
        gl.get_merge_request_label_events.return_value = [lgtm_label_event]
        gl.get_merge_request_pipelines.return_value = [success_pipeline]

        gl_h.merge_merge_requests(
            dry_run=False,
            gl=gl,
            project_merge_requests=[mr],
            reload_toggle=gl_h.ReloadToggle(reload=False),
            merge_limit=1,
            rebase=False,
            app_sre_usernames=set(),
            state=state,
            pipeline_timeout=None,
            insist=False,
            wait_for_pipeline=False,
            users_allowed_to_label=None,
            pipeline_cache={},
        )

        mr.merge.assert_called_once_with(squash=False, sha="head-sha")
        gl.add_label_to_merge_request.assert_not_called()

    def test_no_loop_risk_bot_never_creates_notes(
        self,
        state: Mock,
        gl: Mock,
        mr: Mock,
        lgtm_label_event: ProjectMergeRequestResourceLabelEvent,
        success_pipeline: ProjectMergeRequestPipeline,
    ) -> None:
        """Verify the bot never creates notes during the merge-error flow,
        ensuring no infinite loop is possible."""
        gl.get_merge_request_label_events.return_value = [lgtm_label_event]
        gl.get_merge_request_pipelines.return_value = [success_pipeline]
        mr.merge.side_effect = GitlabMRClosedError("MR was closed")

        gl_h.merge_merge_requests(
            dry_run=False,
            gl=gl,
            project_merge_requests=[mr],
            reload_toggle=gl_h.ReloadToggle(reload=False),
            merge_limit=1,
            rebase=False,
            app_sre_usernames=set(),
            state=state,
            pipeline_timeout=None,
            insist=False,
            wait_for_pipeline=False,
            users_allowed_to_label=None,
            pipeline_cache={},
        )

        gl.add_comment_to_merge_request.assert_not_called()
        mr.notes.create.assert_not_called()


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        (["lgtm", "tenant-foo", "tenant-bar"], {"tenant-foo", "tenant-bar"}),
        (["lgtm"], set()),
        ([], set()),
        (["tenant-a"], {"tenant-a"}),
        (["tenant-foo", "tenant-foo"], {"tenant-foo"}),
    ],
)
def test_get_tenant_labels(labels: list[str], expected: set[str]) -> None:
    mr = create_autospec(ProjectMergeRequest)
    mr.labels = labels
    assert get_tenant_labels(mr) == expected


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        (["tenant-foo"], True),
        (["lgtm", "tenant-bar"], True),
        (["lgtm"], False),
        ([], False),
    ],
)
def test_is_eligible_for_optimistic_merge(labels: list[str], expected: bool) -> None:
    mr = create_autospec(ProjectMergeRequest)
    mr.labels = labels
    assert is_eligible_for_optimistic_merge(mr) is expected


@pytest.mark.parametrize(
    ("mr_labels", "merged_labels", "expected"),
    [
        ({"tenant-foo"}, {"tenant-foo"}, True),
        ({"tenant-foo"}, {"tenant-bar"}, False),
        ({"tenant-foo", "tenant-bar"}, {"tenant-bar"}, True),
        (set(), {"tenant-foo"}, False),
        ({"tenant-foo"}, set(), False),
        (set(), set(), False),
    ],
)
def test_has_overlapping_labels(
    mr_labels: set[str], merged_labels: set[str], expected: bool
) -> None:
    assert has_overlapping_labels(mr_labels, merged_labels) is expected


# --- multi-merge integration tests ---


def _make_merge_mr(
    iid: int,
    labels: list[str],
    *,
    target_project_id: int = 3,
    source_project_id: int = 3,
    squash: bool = False,
    author: str = "user",
    sha: str | None = None,
) -> Mock:
    mr = create_autospec(ProjectMergeRequest)
    mr.iid = iid
    mr.labels = labels
    mr.target_project_id = target_project_id
    mr.source_project_id = source_project_id
    mr.squash = squash
    mr.author = {"username": author}
    mr.merge_status = "can_be_merged"
    mr.draft = False
    mr.commits.return_value = [create_autospec(ProjectCommit)]
    mr.sha = sha if sha is not None else "pipeline-sha"
    mr.target_branch = "master"
    return mr


def _make_merge_item(
    mr: Mock,
    *,
    error: bool = False,
) -> dict:
    return {
        "mr": mr,
        "label_priority": 0,
        "priority": "0 - approved",
        "approved_at": "2025-01-01T00:00:00.0Z",
        "approved_by": "user",
        "error": error,
    }


def _call_merge(
    mocker: MockerFixture,
    items: list[dict],
    *,
    rebase: bool = True,
    merge_limit: int = 10,
    insist: bool = False,
    wait_for_pipeline: bool = False,
    pipeline_timeout: int | None = None,
    pipelines_by_iid: dict[int, list] | None = None,
    rebased_iids: set[int] | None = None,
    dry_run: bool = False,
    multi_merge: bool = True,
) -> Mock:
    """Call merge_merge_requests with mocked preprocessing and is_rebased."""
    rebased_set = rebased_iids or set()
    pipelines_map = pipelines_by_iid or {}

    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.preprocess_merge_requests",
        return_value=items,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.is_rebased",
        side_effect=lambda mr, gl: mr.iid in rebased_set,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_group_lead",
        return_value=None,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_pending_mrs",
        return_value=[],
    )

    mocked_gl = create_autospec(GitLabApi)
    project = create_autospec(Project)
    project.id = "proj-1"
    project.name = "test-project"
    project.squash_option = "never"
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.side_effect = lambda mr: pipelines_map.get(
        mr.iid, []
    )
    mrs = {item["mr"].iid: item["mr"] for item in items}
    mocked_gl.get_merge_request.side_effect = lambda iid, **_kwargs: mrs[iid]
    user = Mock()
    user.commit_email = "bot@example.com"
    user.email = "account@example.com"
    mocked_gl.user = user
    mocked_gl.get_commit.side_effect = lambda _project_id, _sha: _commit(
        "human@example.com", "2025-12-31T23:00:00+00:00"
    )
    mocked_gl.get_merge_request_label_events.return_value = []

    state = create_autospec(State)

    gl_h.merge_merge_requests(
        dry_run=dry_run,
        gl=mocked_gl,
        project_merge_requests=[],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=merge_limit,
        rebase=rebase,
        app_sre_usernames=set(),
        state=state,
        pipeline_timeout=pipeline_timeout,
        insist=insist,
        wait_for_pipeline=wait_for_pipeline,
        users_allowed_to_label=None,
        multi_merge=multi_merge,
        pipeline_cache={},
    )

    return mocked_gl


def _success_pipeline(
    project_id: int = 1, sha: str = "pipeline-sha", source: str = "external"
) -> Mock:
    p = create_autospec(ProjectMergeRequestPipeline, status="success")
    p.project_id = project_id
    p.sha = sha
    p.source = source
    return p


def _running_pipeline(
    project_id: int = 1, sha: str = "pipeline-sha", source: str = "external"
) -> Mock:
    p = create_autospec(ProjectMergeRequestPipeline, status="running")
    p.project_id = project_id
    p.sha = sha
    p.source = source
    return p


def test_multi_merge_two_non_overlapping_tenants(
    mocker: MockerFixture,
) -> None:
    mr1 = _make_merge_mr(10, ["approved", "tenant-foo"])
    mr2 = _make_merge_mr(11, ["approved", "tenant-bar"])
    mr3 = _make_merge_mr(12, ["approved", "tenant-baz"])
    items = [_make_merge_item(mr1), _make_merge_item(mr2), _make_merge_item(mr3)]

    _call_merge(
        mocker,
        items,
        rebase=True,
        rebased_iids={10},
        pipelines_by_iid={
            10: [_success_pipeline()],
            11: [_success_pipeline()],
            12: [_success_pipeline()],
        },
    )

    mr1.merge.assert_called_once()
    mr2.merge.assert_not_called()
    mr2.rebase.assert_called_once_with(skip_ci=True)
    mr3.merge.assert_not_called()
    mr3.rebase.assert_called_once_with(skip_ci=True)


def test_multi_merge_overlapping_tenants_serialized(
    mocker: MockerFixture,
) -> None:
    mr1 = _make_merge_mr(10, ["approved", "tenant-foo"])
    mr2 = _make_merge_mr(11, ["approved", "tenant-foo"])
    items = [_make_merge_item(mr1), _make_merge_item(mr2)]

    _call_merge(
        mocker,
        items,
        rebase=True,
        rebased_iids={10},
        pipelines_by_iid={
            10: [_success_pipeline()],
            11: [_success_pipeline()],
        },
    )

    mr1.merge.assert_called_once()
    mr2.merge.assert_not_called()


def test_multi_merge_no_tenant_labels_falls_back_serial(
    mocker: MockerFixture,
) -> None:
    # Lead has no tenant labels → ineligible for OMM, falls back to serial merge.
    # Candidate has a tenant label but must not be rebased or merged.
    mr1 = _make_merge_mr(10, ["approved"])
    mr2 = _make_merge_mr(11, ["approved", "tenant-bar"])
    items = [_make_merge_item(mr1), _make_merge_item(mr2)]

    _call_merge(
        mocker,
        items,
        rebase=True,
        rebased_iids={10},
        pipelines_by_iid={
            10: [_success_pipeline()],
            11: [_success_pipeline()],
        },
    )

    mr1.merge.assert_called_once()
    mr2.merge.assert_not_called()
    mr2.rebase.assert_not_called()


def test_multi_merge_candidate_no_tenant_labels_excluded(
    mocker: MockerFixture,
) -> None:
    """Candidate without tenant labels is skipped by _form_omm_group's eligibility filter."""
    mr1 = _make_merge_mr(10, ["approved", "tenant-foo"])
    mr2 = _make_merge_mr(11, ["approved"])
    mr3 = _make_merge_mr(12, ["approved", "tenant-bar"])
    items = [_make_merge_item(mr1), _make_merge_item(mr2), _make_merge_item(mr3)]

    _call_merge(
        mocker,
        items,
        rebase=True,
        rebased_iids={10},
        pipelines_by_iid={
            10: [_success_pipeline()],
            11: [_success_pipeline()],
            12: [_success_pipeline()],
        },
    )

    mr1.merge.assert_called_once()
    # mr2 has no tenant labels — excluded from OMM group, not rebased
    mr2.merge.assert_not_called()
    mr2.rebase.assert_not_called()
    # mr3 is eligible and non-overlapping — included in OMM group
    mr3.merge.assert_not_called()
    mr3.rebase.assert_called_once_with(skip_ci=True)


def test_multi_merge_three_mrs_partial_overlap(
    mocker: MockerFixture,
) -> None:
    mr1 = _make_merge_mr(10, ["approved", "tenant-foo"])
    mr2 = _make_merge_mr(11, ["approved", "tenant-bar"])
    mr3 = _make_merge_mr(12, ["approved", "tenant-foo"])
    items = [_make_merge_item(mr1), _make_merge_item(mr2), _make_merge_item(mr3)]

    _call_merge(
        mocker,
        items,
        rebase=True,
        rebased_iids={10},
        pipelines_by_iid={
            10: [_success_pipeline()],
            11: [_success_pipeline()],
            12: [_success_pipeline()],
        },
    )

    mr1.merge.assert_called_once()
    mr2.merge.assert_not_called()
    mr3.merge.assert_not_called()


def test_multi_merge_respects_merge_limit(
    mocker: MockerFixture,
) -> None:
    mr1 = _make_merge_mr(10, ["approved", "tenant-foo"])
    mr2 = _make_merge_mr(11, ["approved", "tenant-bar"])
    mr3 = _make_merge_mr(12, ["approved", "tenant-baz"])
    items = [_make_merge_item(mr1), _make_merge_item(mr2), _make_merge_item(mr3)]

    _call_merge(
        mocker,
        items,
        rebase=True,
        merge_limit=2,
        rebased_iids={10},
        pipelines_by_iid={
            10: [_success_pipeline()],
            11: [_success_pipeline()],
            12: [_success_pipeline()],
        },
    )

    mr1.merge.assert_called_once()
    mr2.merge.assert_not_called()
    mr3.merge.assert_not_called()


def test_multi_merge_skip_ci_rebase_failure_handled(
    mocker: MockerFixture,
) -> None:
    mr1 = _make_merge_mr(10, ["approved", "tenant-foo"])
    mr2 = _make_merge_mr(11, ["approved", "tenant-bar"])
    mr3 = _make_merge_mr(12, ["approved", "tenant-baz"])
    mr2.rebase.side_effect = GitlabMRRebaseError("rebase conflict")
    items = [_make_merge_item(mr1), _make_merge_item(mr2), _make_merge_item(mr3)]

    mocked_gl = _call_merge(
        mocker,
        items,
        rebase=True,
        rebased_iids={10},
        pipelines_by_iid={
            10: [_success_pipeline()],
            11: [_success_pipeline()],
            12: [_success_pipeline()],
        },
    )

    mr1.merge.assert_called_once()
    mr2.merge.assert_not_called()
    for call in mocked_gl.add_label_to_merge_request.call_args_list:
        assert call.args[1] != "merge-error"
    mocked_gl.remove_label.assert_called_once_with(mr2, "omm-pending")


def _setup_omm_group_mocks(
    mocker: MockerFixture,
    *,
    window_open: bool = True,
    ci_healthy: bool = True,
) -> None:
    """Shared setup for _process_omm_group tests."""
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_max_interval",
        return_value=timedelta(minutes=10),
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm._is_omm_window_open",
        return_value=window_open,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm._check_post_merge_ci",
        return_value=ci_healthy,
    )


def _make_omm_gl(
    *,
    head_sha: str = "abc123",
    merge_request: Mock | None = None,
) -> Mock:
    """Create a mocked GitLabApi for OMM group tests.

    ``head_sha`` controls what ``project.branches.get().commit["id"]``
    returns, allowing tests to simulate head-drift.
    """
    mocked_gl = create_autospec(GitLabApi)
    project = Mock()
    project.id = 1
    project.name = "test-project"
    project.squash_option = "never"
    branch_mock = Mock()
    branch_mock.commit = {"id": head_sha}
    project.branches.get.return_value = branch_mock
    mocked_gl.project = project
    user = Mock()
    user.commit_email = "bot@example.com"
    user.email = "account@example.com"
    mocked_gl.user = user
    mocked_gl.get_commit.return_value = Mock(
        committer_email="human@example.com",
        committed_date="2025-12-31T23:00:00+00:00",
    )
    if merge_request is not None:
        mocked_gl.get_merge_request.return_value = merge_request
    return mocked_gl


@pytest.mark.parametrize(
    "error_label",
    ["pipeline-error", "merge-error", "rebase-error"],
)
def test_omm_group_ejects_error_labeled_mr(
    mocker: MockerFixture,
    error_label: str,
) -> None:
    """MRs with any error label are ejected from OMM groups without
    pipeline fetches or rebase attempts."""
    _setup_omm_group_mocks(mocker)
    mocker.patch("reconcile.gitlab_housekeeping.omm.clear_omm_group")

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = "abc123"
    lead.squash_commit_sha = None
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending", error_label])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mocked_gl.remove_label.assert_called_once_with(mr, "omm-pending")
    mocked_gl.get_merge_request_pipelines.assert_not_called()
    mr.merge.assert_not_called()
    mr.rebase.assert_not_called()


@pytest.mark.parametrize(
    "hold_label",
    [
        "awaiting-approval",
        "blocked/bot-access",
        "changes-requested",
        "do-not-merge/hold",
        "do-not-merge/pending-review",
        "bot/hold",
        "needs-rebase",
    ],
)
def test_omm_group_ejects_hold_labeled_mr(
    mocker: MockerFixture,
    hold_label: str,
) -> None:
    """MRs with any hold label added after group formation are ejected
    from OMM groups without pipeline fetches or merge attempts."""
    _setup_omm_group_mocks(mocker)
    mocker.patch("reconcile.gitlab_housekeeping.omm.clear_omm_group")

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = "abc123"
    lead.squash_commit_sha = None
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending", hold_label])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mocked_gl.remove_label.assert_called_once_with(mr, "omm-pending")
    mocked_gl.get_merge_request_pipelines.assert_not_called()
    mr.merge.assert_not_called()
    mr.rebase.assert_not_called()


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_merge_rejected_applies_merge_error(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """When a pending MR's merge raises GitlabMRClosedError during OMM
    group processing, merge-error is applied and omm-pending is retained."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])
    mr.merge.side_effect = GitlabMRClosedError("MR was closed")

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [_success_pipeline()]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mr.merge.assert_called_once()
    mocked_gl.add_label_to_merge_request.assert_called_once_with(mr, "merge-error")
    mocked_gl.remove_label.assert_not_called()


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_head_drift_invalidates_group(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """When target branch HEAD differs from the lead's resolved SHA the
    group is invalidated immediately."""
    _setup_omm_group_mocks(mocker)
    clear_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    mocked_gl = _make_omm_gl(head_sha="different-sha")
    mocked_gl.project.repository_compare.return_value = {"commits": ["x"]}

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    clear_mock.assert_called_once_with(False, mocked_gl, lead=lead)


def test_omm_group_lead_missing_merge_commit_sha(
    mocker: MockerFixture,
) -> None:
    """When both merge_commit_sha and squash_commit_sha are None,
    return 0 without crashing and leave the group intact for the next loop."""
    _setup_omm_group_mocks(mocker)
    clear_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = None
    lead.squash_commit_sha = None
    lead.target_branch = "master"
    lead.labels = []
    lead.iid = 99999

    mocked_gl = _make_omm_gl(head_sha="some-sha")

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    clear_mock.assert_not_called()
    mocked_gl.project.branches.get.assert_not_called()
    mocked_gl.project.repository_compare.assert_not_called()


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_head_advanced_but_reachable_continues(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """When HEAD advanced because a pending member merged (lead commit
    still reachable), the group stays valid and processing continues."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="advanced-sha", merge_request=mr)
    mocked_gl.project.repository_compare.return_value = {"commits": []}
    mocked_gl.get_merge_request_pipelines.return_value = [_success_pipeline()]

    merged_member = Mock()
    merged_member.iid = 99
    mocked_gl.project.mergerequests.list.return_value = [merged_member]

    def _get_mr(iid: int, **_kwargs: object) -> Mock:
        if iid == mr.iid:
            return mr
        fresh_mr = Mock()
        fresh_mr.merge_commit_sha = "advanced-sha"
        fresh_mr.squash_commit_sha = None
        return fresh_mr

    mocked_gl.get_merge_request.side_effect = _get_mr

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 1
    mr.merge.assert_called_once()
    mocked_gl.project.repository_compare.assert_called_once_with(
        "advanced-sha", "abc123"
    )


def test_omm_group_external_merge_dissolves_group(
    mocker: MockerFixture,
) -> None:
    """When HEAD advanced to a SHA that doesn't match any OMM member's
    merge commit, the group is dissolved (external merge detected)."""
    _setup_omm_group_mocks(mocker)
    clear_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = "lead-sha"
    lead.squash_commit_sha = None
    lead.target_branch = "master"
    lead.labels = []

    mocked_gl = _make_omm_gl(head_sha="external-sha")
    mocked_gl.project.repository_compare.return_value = {"commits": []}

    merged_member = Mock()
    merged_member.iid = 50
    mocked_gl.project.mergerequests.list.return_value = [merged_member]
    fresh_mr = Mock()
    fresh_mr.merge_commit_sha = "omm-member-sha"
    fresh_mr.squash_commit_sha = None
    mocked_gl.get_merge_request.return_value = fresh_mr

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    clear_mock.assert_called_once_with(False, mocked_gl, lead=lead)


@pytest.mark.parametrize(
    "member_merge_sha, member_squash_sha, head_sha",
    [
        ("member-merge-sha", None, "member-merge-sha"),
        ("merge-sha-abc", "squash-sha-abc", "squash-sha-abc"),
    ],
    ids=["merge-commit-only", "both-shas-head-matches-squash"],
)
def test_omm_group_omm_member_merge_does_not_dissolve(
    mocker: MockerFixture,
    member_merge_sha: str,
    member_squash_sha: str | None,
    head_sha: str,
) -> None:
    """When HEAD matches a merged OMM member's merge_commit_sha or
    squash_commit_sha, the group continues (no external merge)."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = "lead-sha"
    lead.squash_commit_sha = None
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha=head_sha, merge_request=mr)
    mocked_gl.project.repository_compare.return_value = {"commits": []}
    mocked_gl.get_merge_request_pipelines.return_value = [_success_pipeline()]

    merged_member = Mock()
    merged_member.iid = 50
    mocked_gl.project.mergerequests.list.return_value = [merged_member]

    def _get_mr(iid: int, **_kwargs: object) -> Mock:
        if iid == mr.iid:
            return mr
        fresh_mr = Mock()
        fresh_mr.merge_commit_sha = member_merge_sha
        fresh_mr.squash_commit_sha = member_squash_sha
        return fresh_mr

    mocked_gl.get_merge_request.side_effect = _get_mr

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 1
    mr.merge.assert_called_once()


def test_omm_group_multiple_members_sha_match(
    mocker: MockerFixture,
) -> None:
    """When multiple OMM members have merged, HEAD matching any of their
    SHAs means the group is safe."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = "lead-sha"
    lead.squash_commit_sha = None
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="second-member-sha", merge_request=mr)
    mocked_gl.project.repository_compare.return_value = {"commits": []}
    mocked_gl.get_merge_request_pipelines.return_value = [_success_pipeline()]

    merged_1 = Mock()
    merged_1.iid = 50
    merged_2 = Mock()
    merged_2.iid = 51
    mocked_gl.project.mergerequests.list.return_value = [merged_1, merged_2]

    def _fresh_mr(iid: int, **_kwargs: object) -> Mock:
        if iid == mr.iid:
            return mr
        m = Mock()
        if iid == 50:
            m.merge_commit_sha = "first-member-sha"
            m.squash_commit_sha = None
        else:
            m.merge_commit_sha = "second-member-sha"
            m.squash_commit_sha = None
        return m

    mocked_gl.get_merge_request.side_effect = _fresh_mr

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 1
    mr.merge.assert_called_once()


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_skip_ci_rebase_on_success_not_rebased(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """A pending MR with SUCCESS pipeline that is not rebased (HEAD moved)
    gets a skip_ci rebase and keeps the group active."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=False,
    )
    clear_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [_success_pipeline()]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mr.rebase.assert_called_once_with(skip_ci=True)
    mr.merge.assert_not_called()
    clear_mock.assert_not_called()


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_member_refreshes_mr_before_rebased_check(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """The stale list-API sha makes is_rebased return False (commits
    behind target), but after refreshing from the detail API the
    correct sha is used and the member merges instead of triggering
    another skip-ci-rebase.  repository_compare returns non-empty for
    the stale sha so the test would fail if the refresh were removed."""
    _setup_omm_group_mocks(mocker)
    clear_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    stale_mr = _make_merge_mr(
        11, ["approved", "tenant-bar", "omm-pending"], sha="stale-sha-old"
    )
    fresh_mr = _make_merge_mr(
        11, ["approved", "tenant-bar", "omm-pending"], sha="fresh-sha-rebased"
    )

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[stale_mr],
    )

    head_sha = "abc123"
    mocked_gl = _make_omm_gl(head_sha=head_sha)
    mocked_gl.get_merge_request_pipelines.return_value = [
        _success_pipeline(sha="fresh-sha-rebased")
    ]
    mocked_gl.get_merge_request.return_value = fresh_mr

    head_commit = Mock()
    head_commit.id = head_sha
    mocked_gl.project.commits.list.return_value = [head_commit]

    def _compare(from_sha: str, to_sha: str) -> dict:
        if from_sha == "stale-sha-old":
            return {"commits": ["x"]}
        return {"commits": []}

    mocked_gl.project.repository_compare.side_effect = _compare

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 1
    mocked_gl.get_merge_request.assert_called_once_with(11)
    stale_mr.merge.assert_called_once()
    stale_mr.rebase.assert_not_called()
    clear_mock.assert_called_once()


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_skip_ci_rebase_failure_ejects_member(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """When skip_ci rebase fails during group processing, the MR is
    ejected (omm-pending removed) and counted as a rejection."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=False,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])
    mr.rebase.side_effect = GitlabMRRebaseError("rebase conflict")

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [_success_pipeline()]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mr.merge.assert_not_called()
    mocked_gl.remove_label.assert_called_once_with(mr, "omm-pending")


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_ref_not_found_ejects_member(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """When is_rebased raises GitlabGetError 404 the member is ejected
    without a rebase attempt and the group can adaptive-close."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        side_effect=GitlabGetError("404 Ref Not Found", 404),
    )
    clear_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [_success_pipeline()]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mr.merge.assert_not_called()
    mr.rebase.assert_not_called()
    mocked_gl.remove_label.assert_called_once_with(mr, "omm-pending")
    clear_mock.assert_called_once()


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_merge_limit_enforced(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """When merge_limit is reached during OMM group processing the group
    is cleared and processing stops."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    clear_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    mr1 = _make_merge_mr(10, ["approved", "tenant-foo", "omm-pending"])
    mr2 = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr1, mr2],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123")
    mocked_gl.get_merge_request.side_effect = lambda iid, **_kwargs: {
        mr1.iid: mr1,
        mr2.iid: mr2,
    }[iid]
    mocked_gl.get_merge_request_pipelines.return_value = [_success_pipeline()]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
        merge_limit=1,
    )

    assert merges == 1
    mr1.merge.assert_called_once()
    mr2.merge.assert_not_called()
    clear_mock.assert_called_once()


def test_multi_merge_running_pipeline_skipped_after_first_merge(
    mocker: MockerFixture,
) -> None:
    mr1 = _make_merge_mr(10, ["approved", "tenant-foo"])
    mr2 = _make_merge_mr(11, ["approved", "tenant-bar"])
    items = [_make_merge_item(mr1), _make_merge_item(mr2)]

    _call_merge(
        mocker,
        items,
        rebase=True,
        wait_for_pipeline=True,
        rebased_iids={10},
        pipelines_by_iid={
            10: [_success_pipeline()],
            11: [_running_pipeline()],
        },
    )

    mr1.merge.assert_called_once()
    mr2.merge.assert_not_called()


def test_multi_merge_insist_only_before_first_merge(
    mocker: MockerFixture,
    patch_sleep: MagicMock,
) -> None:
    mr1 = _make_merge_mr(10, ["approved", "tenant-foo"])
    items = [_make_merge_item(mr1)]

    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.preprocess_merge_requests",
        return_value=items,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_group_lead",
        return_value=None,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_pending_mrs",
        return_value=[],
    )

    mocked_gl = create_autospec(GitLabApi)
    project = create_autospec(Project)
    project.id = "proj-1"
    project.name = "test-project"
    project.squash_option = "never"
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = [_running_pipeline()]

    with pytest.raises(gl_h.InsistOnPipelineError):
        gl_h.merge_merge_requests(
            dry_run=False,
            gl=mocked_gl,
            project_merge_requests=[],
            reload_toggle=gl_h.ReloadToggle(reload=False),
            merge_limit=10,
            rebase=True,
            app_sre_usernames=set(),
            state=create_autospec(State),
            pipeline_timeout=None,
            insist=True,
            wait_for_pipeline=True,
            users_allowed_to_label=None,
            multi_merge=True,
            pipeline_cache={},
        )

    mr1.merge.assert_not_called()


def test_multi_merge_multi_tenant_mr_naturally_serialized(
    mocker: MockerFixture,
) -> None:
    mr1 = _make_merge_mr(10, ["approved", "tenant-foo"])
    mr2 = _make_merge_mr(11, ["approved", "tenant-foo", "tenant-bar", "tenant-baz"])
    items = [_make_merge_item(mr1), _make_merge_item(mr2)]

    _call_merge(
        mocker,
        items,
        rebase=True,
        rebased_iids={10},
        pipelines_by_iid={
            10: [_success_pipeline()],
            11: [_success_pipeline()],
        },
    )

    mr1.merge.assert_called_once()
    mr2.merge.assert_not_called()


def test_multi_merge_error_mr_skipped(
    mocker: MockerFixture,
) -> None:
    mr1 = _make_merge_mr(10, ["approved", "tenant-foo", "merge-error"])
    mr2 = _make_merge_mr(11, ["approved", "tenant-bar"])
    items = [_make_merge_item(mr1, error=True), _make_merge_item(mr2)]

    _call_merge(
        mocker,
        items,
        rebase=True,
        rebased_iids={11},
        pipelines_by_iid={
            10: [_success_pipeline()],
            11: [_success_pipeline()],
        },
    )

    mr1.merge.assert_not_called()
    mr2.merge.assert_called_once()
    mr2.rebase.assert_not_called()


def test_multi_merge_batch_size_histogram_observed(
    mocker: MockerFixture,
) -> None:
    mr1 = _make_merge_mr(10, ["approved", "tenant-foo"])
    mr2 = _make_merge_mr(11, ["approved", "tenant-bar"])
    mr3 = _make_merge_mr(12, ["approved", "tenant-baz"])
    items = [_make_merge_item(mr1), _make_merge_item(mr2), _make_merge_item(mr3)]

    observe_mock = mocker.patch.object(
        merge_batch_size_histogram, "labels", return_value=Mock()
    )

    _call_merge(
        mocker,
        items,
        rebase=True,
        rebased_iids={10},
        pipelines_by_iid={
            10: [_success_pipeline()],
            11: [_success_pipeline()],
            12: [_success_pipeline()],
        },
    )

    observe_mock.assert_called_once_with(project_id="proj-1")
    observe_mock.return_value.observe.assert_called_once_with(1)


def test_multi_merge_rebase_false_unchanged(
    mocker: MockerFixture,
) -> None:
    mr1 = _make_merge_mr(10, ["approved", "tenant-foo"])
    mr2 = _make_merge_mr(11, ["approved", "tenant-bar"])
    mr3 = _make_merge_mr(12, ["approved"])
    items = [_make_merge_item(mr1), _make_merge_item(mr2), _make_merge_item(mr3)]

    _call_merge(
        mocker,
        items,
        rebase=False,
        pipelines_by_iid={
            10: [_success_pipeline()],
            11: [_success_pipeline()],
            12: [_success_pipeline()],
        },
    )

    mr1.merge.assert_called_once()
    mr2.merge.assert_called_once()
    mr3.merge.assert_called_once()
    mr1.rebase.assert_not_called()
    mr2.rebase.assert_not_called()
    mr3.rebase.assert_not_called()


def test_multi_merge_disabled_single_merge_on_rebase(
    mocker: MockerFixture,
) -> None:
    """When multi_merge=False and rebase=True, only the first MR merges."""
    mr1 = _make_merge_mr(10, ["approved", "tenant-foo"])
    mr2 = _make_merge_mr(11, ["approved", "tenant-bar"])
    items = [_make_merge_item(mr1), _make_merge_item(mr2)]

    _call_merge(
        mocker,
        items,
        rebase=True,
        multi_merge=False,
        rebased_iids={10},
        pipelines_by_iid={
            10: [_success_pipeline()],
            11: [_success_pipeline()],
        },
    )

    mr1.merge.assert_called_once()
    mr2.merge.assert_not_called()
    mr2.rebase.assert_not_called()


# --- OMM skipped pipeline handling tests ---


def _skipped_pipeline(
    project_id: int = 1, sha: str = "pipeline-sha", source: str = "external"
) -> Mock:
    p = create_autospec(ProjectMergeRequestPipeline, status="skipped")
    p.project_id = project_id
    p.sha = sha
    p.source = source
    return p


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_skipped_pipeline_filtered_merges_on_pre_rebase_success(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """After skip-ci rebase, GitLab creates a 'skipped' pipeline. The code
    should filter it out and use the pre-rebase SUCCESS pipeline to merge."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [
        _skipped_pipeline(),
        _success_pipeline(),
    ]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 1
    mr.merge.assert_called_once()


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_all_skipped_pipelines_rebased_stays_active(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """When all pipelines are 'skipped' and the MR is rebased, the group
    should stay active (any_active=True) rather than triggering adaptive-close."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    clear_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [_skipped_pipeline()]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mr.merge.assert_not_called()
    clear_mock.assert_not_called()


def _canceled_pipeline(
    project_id: int = 1, sha: str = "pipeline-sha", source: str = "external"
) -> Mock:
    p = create_autospec(ProjectMergeRequestPipeline, status=PipelineStatus.CANCELED)
    p.project_id = project_id
    p.sha = sha
    p.source = source
    return p


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_canceled_pipeline_ejects_member(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """A canceled pipeline ejects the member (same as failed). With no
    active members remaining, adaptive-close fires."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    clear_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [_canceled_pipeline()]

    before = _counter_value(
        _OPTIMISTIC_MERGE_REJECTED_METRIC, project_id="3", reason="pipeline_canceled"
    )
    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )
    after = _counter_value(
        _OPTIMISTIC_MERGE_REJECTED_METRIC, project_id="3", reason="pipeline_canceled"
    )

    assert merges == 0
    mr.merge.assert_not_called()
    mocked_gl.remove_label.assert_called_once_with(mr, OMM_PENDING)
    clear_mock.assert_called_once()
    # The dashboard queries pipeline_*; the enum must not leak into the label.
    assert after - before == 1


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_failed_pipeline_eject_reason_label(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """A failed pipeline ejects the member with reason=pipeline_failed,
    the value the rejection dashboard series filters on."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.FAILED, "pipeline-sha")
    ]

    before = _counter_value(
        _OPTIMISTIC_MERGE_REJECTED_METRIC, project_id="3", reason="pipeline_failed"
    )
    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )
    after = _counter_value(
        _OPTIMISTIC_MERGE_REJECTED_METRIC, project_id="3", reason="pipeline_failed"
    )

    assert merges == 0
    mr.merge.assert_not_called()
    mocked_gl.remove_label.assert_called_once_with(mr, OMM_PENDING)
    assert after - before == 1


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_masked_failure_ejects_member(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """A green native GitLab CI pipeline at the same sha must not mask a
    failed external (Jenkins) pipeline: the member is ejected instead of
    lingering in the group as active (APPSRE-15816)."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    clear_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SUCCESS, "pipeline-sha", source="merge_request_event"),
        _pipeline(PipelineStatus.FAILED, "pipeline-sha", source="external"),
    ]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mr.merge.assert_not_called()
    mocked_gl.remove_label.assert_called_once_with(mr, OMM_PENDING)
    clear_mock.assert_called_once()


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_masked_failure_ejects_member_reversed_order(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """Same dual-source history with the failed row listed first: the
    eject decision must not depend on API row order."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    clear_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.FAILED, "pipeline-sha", source="external"),
        _pipeline(PipelineStatus.SUCCESS, "pipeline-sha", source="merge_request_event"),
    ]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mr.merge.assert_not_called()
    mocked_gl.remove_label.assert_called_once_with(mr, OMM_PENDING)
    clear_mock.assert_called_once()


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_green_dual_source_member_merges(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """Regression guard: dual-source all-green at the member head sha still
    merges - the worst status is SUCCESS."""
    cleanup = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.cleanup_merged_source_branch"
    )
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    clear_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SUCCESS, "pipeline-sha", source="merge_request_event"),
        _pipeline(PipelineStatus.SUCCESS, "pipeline-sha", source="external"),
    ]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 1
    mr.merge.assert_called_once()
    cleanup.assert_called_once_with(mocked_gl, mr.merge.return_value)
    mocked_gl.remove_label.assert_not_called()
    clear_mock.assert_called_once()


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_unhandled_status_rebased_stays_active(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """An unexpected pipeline status (e.g. 'manual') on a rebased MR
    should keep the group active rather than triggering adaptive-close."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    clear_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(11, ["approved", "tenant-bar", "omm-pending"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    unhandled = create_autospec(ProjectMergeRequestPipeline, status="manual")
    unhandled.project_id = 1
    unhandled.sha = "pipeline-sha"
    unhandled.source = "external"
    mocked_gl.get_merge_request_pipelines.return_value = [unhandled]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mr.merge.assert_not_called()
    mocked_gl.remove_label.assert_not_called()
    clear_mock.assert_not_called()


# --- Push pipeline filtering in OMM group ---


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_push_pipeline_filtered_even_at_different_sha(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """Push pipelines from a prior skip-ci rebase (sha != mr.sha) must still
    be filtered.  This covers stale list-API sha and cascading rebases where
    push pipelines accumulate at old shas."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    fork_id = 99
    current_sha = "current-sha"
    prior_rebase_sha = "prior-rebase-sha"

    mr = _make_merge_mr(
        11,
        ["approved", "tenant-bar", "omm-pending"],
        source_project_id=fork_id,
        sha=current_sha,
    )

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [
        _running_pipeline(project_id=fork_id, sha=prior_rebase_sha, source="push"),
        _success_pipeline(project_id=fork_id, sha=current_sha, source="external"),
    ]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 1
    mr.merge.assert_called_once()


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_fork_pipeline_not_rebased_triggers_skip_ci(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """A non-rebased fork MR whose current-HEAD fork pipeline is SUCCESS
    should trigger a skip-ci rebase.  The fork SHA filter must NOT discard
    the pipeline when the MR is not yet rebased."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=False,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    fork_id = 99
    current_sha = "current-head-sha"

    mr = _make_merge_mr(
        11,
        ["approved", "tenant-bar", "omm-pending"],
        source_project_id=fork_id,
        sha=current_sha,
    )

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [
        _success_pipeline(project_id=fork_id, sha=current_sha),
    ]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mr.merge.assert_not_called()
    mr.rebase.assert_called_once_with(skip_ci=True)


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_fork_pipeline_running_old_sha_waits(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """A rebased fork MR whose real CI (old SHA) is still RUNNING should
    wait.  The running fork pipeline is kept because its SHA differs from
    mr.sha."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    clear_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    fork_id = 99
    new_sha = "rebased-sha"
    old_sha = "pre-rebase-sha"

    mr = _make_merge_mr(
        11,
        ["approved", "tenant-bar", "omm-pending"],
        source_project_id=fork_id,
        sha=new_sha,
    )

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [
        _running_pipeline(project_id=fork_id, sha=old_sha),
    ]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mr.merge.assert_not_called()
    mr.rebase.assert_not_called()
    clear_mock.assert_not_called()


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_fork_push_pipeline_filtered_when_not_rebased(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """Defect A: a non-rebased fork MR has a push pipeline at mr.sha (noise
    from fork CI firing on the new commit) alongside the real external SUCCESS
    pipeline.  The push pipeline must be filtered regardless of rebased state,
    leaving the external SUCCESS to drive skip-ci rebase."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=False,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    fork_id = 99
    current_sha = "current-head-sha"

    mr = _make_merge_mr(
        11,
        ["approved", "tenant-bar", "omm-pending"],
        source_project_id=fork_id,
        sha=current_sha,
    )

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [
        _running_pipeline(project_id=fork_id, sha=current_sha, source="push"),
        _success_pipeline(project_id=fork_id, sha=current_sha, source="external"),
    ]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mr.merge.assert_not_called()
    mr.rebase.assert_called_once_with(skip_ci=True)


@pytest.mark.parametrize(
    "merge_sha, squash_sha",
    [("abc123", None), (None, "abc123")],
    ids=["merge-commit", "squash-commit"],
)
def test_omm_group_fork_external_pipeline_preserved_at_current_sha(
    mocker: MockerFixture,
    merge_sha: str | None,
    squash_sha: str | None,
) -> None:
    """Regression guard: a fork MR whose only pipeline at mr.sha has
    source='external' (the real Jenkins/Konflux CI) must NOT be filtered.
    The external pipeline should drive the merge or rebase decision normally."""
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=False,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.clear_omm_group",
    )

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = merge_sha
    lead.squash_commit_sha = squash_sha
    lead.target_branch = "master"
    lead.labels = []

    fork_id = 99
    current_sha = "current-head-sha"

    mr = _make_merge_mr(
        11,
        ["approved", "tenant-bar", "omm-pending"],
        source_project_id=fork_id,
        sha=current_sha,
    )

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123", merge_request=mr)
    mocked_gl.get_merge_request_pipelines.return_value = [
        _success_pipeline(project_id=fork_id, sha=current_sha, source="external"),
    ]

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mr.merge.assert_not_called()
    mr.rebase.assert_called_once_with(skip_ci=True)


# --- Skipped pipeline filtering in serial merge and _form_omm_group ---


def test_serial_merge_skipped_pipeline_filtered_merges_on_success(
    mocker: MockerFixture,
) -> None:
    """After an OMM skip-ci rebase, the SKIPPED pipeline lands at pipelines[0].
    The serial merge path should filter it out and merge on the SUCCESS pipeline."""
    mr = _make_merge_mr(10, ["approved", "tenant-foo"])
    items = [_make_merge_item(mr)]

    _call_merge(
        mocker,
        items,
        rebase=True,
        rebased_iids={10},
        pipelines_by_iid={
            10: [_skipped_pipeline(), _success_pipeline()],
        },
    )

    mr.merge.assert_called_once()


def test_serial_merge_all_skipped_pipelines_skips_mr(
    mocker: MockerFixture,
) -> None:
    """When all pipelines are SKIPPED, the serial merge path should skip the MR
    (no merge, no crash) rather than blocking on the SKIPPED status."""
    mr = _make_merge_mr(10, ["approved", "tenant-foo"])
    items = [_make_merge_item(mr)]

    _call_merge(
        mocker,
        items,
        rebase=True,
        rebased_iids={10},
        pipelines_by_iid={
            10: [_skipped_pipeline(), _skipped_pipeline()],
        },
    )

    mr.merge.assert_not_called()


def test_form_omm_group_skipped_pipeline_filtered_includes_candidate(
    mocker: MockerFixture,
) -> None:
    """_form_omm_group should filter SKIPPED pipelines and include an MR
    whose underlying pipeline is SUCCESS."""
    mr = _make_merge_mr(10, ["approved", "tenant-foo"])
    items = [_make_merge_item(mr)]

    mocked_gl = create_autospec(GitLabApi)
    mocked_gl.get_merge_request_pipelines.return_value = [
        _skipped_pipeline(),
        _success_pipeline(),
    ]
    fresh = Mock()
    fresh.rebase_in_progress = False
    fresh.sha = "pipeline-sha"
    fresh.source_project_id = 3
    mocked_gl.get_merge_request.return_value = fresh

    candidates = form_omm_group(mocked_gl, items, set())

    assert candidates == [mr]


# --- OMM dynamic group expansion tests ---


def _make_omm_lead(
    *,
    sha: str = "abc123",
    labels: list[str] | None = None,
) -> Mock:
    """Create a lead MR mock for expansion tests."""
    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = sha
    lead.squash_commit_sha = None
    lead.target_branch = "master"
    lead.labels = labels or ["tenant-lead"]
    return lead


def test_omm_expansion_adds_newcomer_skips_existing(
    mocker: MockerFixture,
) -> None:
    """Expansion adds a new non-overlapping MR but does not re-add an MR
    that is already pending in the group."""
    _setup_omm_group_mocks(mocker)
    mocker.patch("reconcile.gitlab_housekeeping.omm.clear_omm_group")
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm._process_omm_member",
        return_value=_MemberResult(merged=False, active=True),
    )
    lead = _make_omm_lead(sha="abc123", labels=["tenant-lead"])

    existing = _make_merge_mr(10, ["approved", "tenant-foo", "omm-pending"])
    newcomer = _make_merge_mr(20, ["approved", "tenant-bar"])

    apply_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm.apply_omm_pending",
        return_value=[newcomer],
    )

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[existing],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123")
    mocked_gl.get_merge_request_pipelines.return_value = [_success_pipeline()]
    fresh = Mock()
    fresh.rebase_in_progress = False
    fresh.sha = "pipeline-sha"
    fresh.source_project_id = 3
    mocked_gl.get_merge_request.return_value = fresh

    # existing is in both pending and queue — must not be re-added
    queue = [_make_merge_item(existing), _make_merge_item(newcomer)]

    process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
        merge_requests=queue,
    )

    apply_mock.assert_called_once_with(False, mocked_gl, [newcomer])


def test_omm_expansion_overlapping_candidate_not_added(
    mocker: MockerFixture,
) -> None:
    """A new MR whose tenant label overlaps with a current pending member
    is not added to the group during expansion."""
    _setup_omm_group_mocks(mocker)
    mocker.patch("reconcile.gitlab_housekeeping.omm.clear_omm_group")
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm._process_omm_member",
        return_value=_MemberResult(merged=False, active=True),
    )
    apply_mock = mocker.patch("reconcile.gitlab_housekeeping.omm.apply_omm_pending")

    lead = _make_omm_lead(sha="abc123", labels=["tenant-lead"])

    existing = _make_merge_mr(10, ["approved", "tenant-foo", "omm-pending"])
    overlapping = _make_merge_mr(20, ["approved", "tenant-foo"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[existing],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123")
    mocked_gl.get_merge_request_pipelines.return_value = [_success_pipeline()]

    queue = [_make_merge_item(existing), _make_merge_item(overlapping)]

    process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
        merge_requests=queue,
    )

    apply_mock.assert_not_called()


def test_omm_expansion_ejects_pending_mr_with_overlapping_labels(
    mocker: MockerFixture,
) -> None:
    """A pending MR whose tenant label now conflicts with another pending MR
    (e.g. due to manual label edit) is ejected from the group."""
    _setup_omm_group_mocks(mocker)
    mocker.patch("reconcile.gitlab_housekeeping.omm.clear_omm_group")
    process_member_mock = mocker.patch(
        "reconcile.gitlab_housekeeping.omm._process_omm_member",
        return_value=_MemberResult(merged=False, active=True),
    )

    lead = _make_omm_lead(sha="abc123", labels=["tenant-lead"])

    mr1 = _make_merge_mr(10, ["approved", "tenant-foo", "omm-pending"])
    mr2 = _make_merge_mr(11, ["approved", "tenant-foo", "omm-pending"])

    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr1, mr2],
    )

    mocked_gl = _make_omm_gl(head_sha="abc123")

    process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
        merge_requests=[],
    )

    mocked_gl.remove_label.assert_called_once_with(mr2, "omm-pending")
    processed_mrs = [call.args[2] for call in process_member_mock.call_args_list]
    assert mr2 not in processed_mrs


# --- Skip-ci bot commit filter ---

_BOT_EMAIL = "bot@example.com"
_HUMAN_EMAIL = "person@example.com"
_LABEL_ON = "2026-01-01T00:00:00+00:00"
_LABEL_ON_FRACTIONAL = "2026-01-01T00:00:00.344000+00:00"
_LABEL_OFF = "2026-01-01T00:10:00+00:00"
_BEFORE_LABEL = "2025-12-31T23:00:00+00:00"
_DURING_LABEL = "2026-01-01T00:05:00+00:00"
_GROUP2_ON = "2026-01-01T00:20:00+00:00"
_DURING_GROUP2 = "2026-01-01T00:25:00+00:00"


def _pipeline(
    status: str,
    sha: str,
    *,
    project_id: int = 99,
    source: str = "external",
) -> Mock:
    pipeline = create_autospec(ProjectMergeRequestPipeline, status=status)
    pipeline.project_id = project_id
    pipeline.sha = sha
    pipeline.source = source
    return pipeline


def _label_event(action: str, created_at: str) -> Mock:
    event = Mock()
    event.action = action
    event.created_at = created_at
    event.label = {"name": "omm-pending"}
    return event


def _commit(email: str, committed_date: str) -> Mock:
    commit = Mock()
    commit.committer_email = email
    commit.committed_date = committed_date
    commit.authored_date = committed_date
    commit.author_email = email
    return commit


def _arm_skip_ci_lookups(
    gl: Mock,
    commits_by_sha: dict[str, Mock],
    events: list[Mock],
) -> None:
    user = Mock()
    user.commit_email = _BOT_EMAIL
    user.email = "account@example.com"
    gl.user = user
    gl.get_merge_request_label_events.return_value = events
    gl.get_commit.side_effect = lambda _project_id, sha: commits_by_sha[sha]


def _one_group_events() -> list[Mock]:
    return [_label_event("add", _LABEL_ON)]


def _run_pending_member(
    mocker: MockerFixture,
    pipelines: list[Mock],
    commits_by_sha: dict[str, Mock],
    events: list[Mock],
    *,
    rebased: bool = True,
    sha: str = "a1",
) -> tuple[int, Mock, Mock]:
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=rebased,
    )
    mocker.patch("reconcile.gitlab_housekeeping.omm.clear_omm_group")

    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = "abc123"
    lead.squash_commit_sha = None
    lead.target_branch = "master"
    lead.labels = []

    mr = _make_merge_mr(
        11,
        ["approved", "tenant-bar", "omm-pending"],
        source_project_id=99,
        sha=sha,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )
    mocked_gl = _make_omm_gl()
    mocked_gl.get_merge_request_pipelines.return_value = pipelines
    mocked_gl.get_merge_request.return_value = mr
    _arm_skip_ci_lookups(mocked_gl, commits_by_sha, events)

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )
    return merges, mr, mocked_gl


def test_omm_normal_bot_rebase_failure_ejects_despite_later_skip_ci(
    mocker: MockerFixture,
) -> None:
    """A normal bot rebase that failed stays. A later skip-ci pipeline is ignored."""
    merges, mr, gl = _run_pending_member(
        mocker,
        [
            _pipeline(PipelineStatus.RUNNING, "skip-sha"),
            _pipeline(PipelineStatus.FAILED, "normal-sha"),
        ],
        {
            "skip-sha": _commit(_BOT_EMAIL, _DURING_LABEL),
            "normal-sha": _commit(_BOT_EMAIL, _BEFORE_LABEL),
        },
        _one_group_events(),
        sha="skip-sha",
    )

    assert merges == 0
    mr.merge.assert_not_called()
    gl.remove_label.assert_called_once_with(mr, "omm-pending")


def test_omm_head_skip_ci_failure_ejects_not_merges_older_success(
    mocker: MockerFixture,
) -> None:
    """A FAILED verdict at the sha being merged blocks regardless of older
    success (APPSRE-15956). The skip-ci bot drop must never hide a failure
    on the head."""
    merges, mr, gl = _run_pending_member(
        mocker,
        [
            _pipeline(PipelineStatus.FAILED, "skip-sha"),
            _pipeline(PipelineStatus.SUCCESS, "normal-sha"),
        ],
        {
            "skip-sha": _commit(_BOT_EMAIL, _DURING_LABEL),
            "normal-sha": _commit(_BOT_EMAIL, _BEFORE_LABEL),
        },
        _one_group_events(),
        sha="skip-sha",
    )

    assert merges == 0
    mr.merge.assert_not_called()
    gl.remove_label.assert_called_once_with(mr, "omm-pending")


@pytest.mark.parametrize(
    ("tested_status", "should_merge"),
    [
        (PipelineStatus.SUCCESS, True),
        (PipelineStatus.RUNNING, False),
        (PipelineStatus.FAILED, False),
    ],
)
def test_omm_member_skip_ci_head_follows_pre_rebase_revision(
    mocker: MockerFixture,
    tested_status: str,
    should_merge: bool,
) -> None:
    """After formation skip-ci rebase, merge follows the admitted SHA's CI.

    The head carries a RUNNING row (a shell the skip-ci drop removes), so
    the pre-rebase revision decides: it must be green to merge. Older
    SUCCESS can sit at pipelines[0] by created_at. That must not merge
    while the pre-rebase revision is still running or has failed. A FAILED
    row at the head is a real verdict and ejects instead (APPSRE-15956,
    see test_omm_head_skip_ci_failure_ejects_not_merges_older_success).
    """
    skip_ci = _pipeline(PipelineStatus.RUNNING, "skip-ci-head")
    old_success = _pipeline(PipelineStatus.SUCCESS, "older-revision")
    tested = _pipeline(tested_status, "tested-head")
    merges, mr, gl = _run_pending_member(
        mocker,
        [skip_ci, old_success, tested],
        {
            "skip-ci-head": _commit(_BOT_EMAIL, _DURING_LABEL),
            "tested-head": _commit(_BOT_EMAIL, _BEFORE_LABEL),
            "older-revision": _commit(_HUMAN_EMAIL, "2025-12-31T22:00:00+00:00"),
        },
        _one_group_events(),
        sha="skip-ci-head",
    )

    if should_merge:
        assert merges == 1
        mr.merge.assert_called_once()
        gl.remove_label.assert_not_called()
    else:
        assert merges == 0
        mr.merge.assert_not_called()
        gl.remove_label.assert_not_called()


def test_omm_member_tied_commit_time_does_not_merge_on_older_success(
    mocker: MockerFixture,
) -> None:
    """Same commit second cannot prefer the first SHA. That SHA can be an
    older SUCCESS. The head row is a RUNNING shell (dropped as skip-ci
    noise) so the tie branch itself decides: it waits, no ejection."""
    merges, mr, gl = _run_pending_member(
        mocker,
        [
            _pipeline(PipelineStatus.RUNNING, "skip-ci-head"),
            _pipeline(PipelineStatus.SUCCESS, "older-revision"),
            _pipeline(PipelineStatus.FAILED, "tested-head"),
        ],
        {
            "skip-ci-head": _commit(_BOT_EMAIL, _DURING_LABEL),
            "tested-head": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
            "older-revision": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        _one_group_events(),
        sha="skip-ci-head",
    )

    assert merges == 0
    mr.merge.assert_not_called()
    gl.remove_label.assert_not_called()


def test_omm_member_tied_commit_time_merges_when_every_sha_succeeded(
    mocker: MockerFixture,
) -> None:
    """A tied second where every SHA succeeded is still safe to merge.

    The head carries a RUNNING shell row (dropped as skip-ci noise); a
    FAILED row at the head would eject instead (APPSRE-15956)."""
    merges, mr, gl = _run_pending_member(
        mocker,
        [
            _pipeline(PipelineStatus.RUNNING, "skip-ci-head"),
            _pipeline(PipelineStatus.SUCCESS, "older-revision"),
            _pipeline(PipelineStatus.SUCCESS, "tested-head"),
        ],
        {
            "skip-ci-head": _commit(_BOT_EMAIL, _DURING_LABEL),
            "tested-head": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
            "older-revision": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        _one_group_events(),
        sha="skip-ci-head",
    )

    assert merges == 1
    mr.merge.assert_called_once()
    gl.remove_label.assert_not_called()


def test_omm_member_skips_merge_when_human_head_has_no_pipeline(
    mocker: MockerFixture,
) -> None:
    """A person's new tip with no CI must not merge on an older SUCCESS."""
    merges, mr, gl = _run_pending_member(
        mocker,
        [_pipeline(PipelineStatus.SUCCESS, "old")],
        {
            "human-head": _commit(_HUMAN_EMAIL, _DURING_LABEL),
            "old": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        _one_group_events(),
        sha="human-head",
    )

    assert merges == 0
    mr.merge.assert_not_called()
    gl.remove_label.assert_not_called()


def test_omm_member_skips_merge_when_head_changed_with_only_older_success(
    mocker: MockerFixture,
) -> None:
    """Live head is a post-label bot commit with no CI. Do not merge on older SUCCESS."""
    merges, mr, gl = _run_pending_member(
        mocker,
        [_pipeline(PipelineStatus.SUCCESS, "old")],
        {
            "bot-head": _commit(_BOT_EMAIL, _BEFORE_LABEL),
            "old": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        [
            _label_event("add", _LABEL_ON),
            _label_event("remove", _LABEL_OFF),
        ],
        sha="bot-head",
    )

    assert merges == 0
    mr.merge.assert_not_called()
    gl.remove_label.assert_not_called()


def test_omm_push_and_bot_committer_filters_both_apply(
    mocker: MockerFixture,
) -> None:
    """source=push is dropped first. A skip-ci external on a prior bot SHA
    is dropped next. Neither drop may touch the head-sha failure check
    (APPSRE-15956), exercised separately."""
    merges, mr, _gl = _run_pending_member(
        mocker,
        [
            _pipeline(PipelineStatus.RUNNING, "skip-sha", source="push"),
            _pipeline(PipelineStatus.FAILED, "skip-1"),
            _pipeline(PipelineStatus.SUCCESS, "human-sha"),
        ],
        {
            "skip-sha": _commit(_BOT_EMAIL, _DURING_LABEL),
            "skip-1": _commit(_BOT_EMAIL, _DURING_LABEL),
            "human-sha": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        _one_group_events(),
        sha="skip-sha",
    )

    assert merges == 1
    mr.merge.assert_called_once()


def test_omm_commit_lookup_failure_keeps_running_pipeline(
    mocker: MockerFixture,
) -> None:
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    mocker.patch("reconcile.gitlab_housekeeping.omm.clear_omm_group")
    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = "abc123"
    lead.squash_commit_sha = None
    lead.target_branch = "master"
    lead.labels = []
    mr = _make_merge_mr(
        11,
        ["approved", "tenant-bar", "omm-pending"],
        source_project_id=99,
        sha="head",
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )
    mocked_gl = _make_omm_gl()
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.RUNNING, "head"),
    ]
    mocked_gl.get_merge_request.return_value = mr
    user = Mock()
    user.commit_email = _BOT_EMAIL
    user.email = "account@example.com"
    mocked_gl.user = user
    mocked_gl.get_merge_request_label_events.return_value = _one_group_events()
    mocked_gl.get_commit.side_effect = GitlabGetError(response_code=403)

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mr.merge.assert_not_called()
    mocked_gl.remove_label.assert_not_called()


def test_omm_human_amend_failure_ejects(mocker: MockerFixture) -> None:
    """A human amend is kept even though it was written while the label was on."""
    merges, mr, gl = _run_pending_member(
        mocker,
        [
            _pipeline(PipelineStatus.FAILED, "amend-sha"),
            _pipeline(PipelineStatus.SUCCESS, "original-sha"),
        ],
        {
            "amend-sha": _commit(_HUMAN_EMAIL, _DURING_LABEL),
            "original-sha": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        _one_group_events(),
        sha="amend-sha",
    )

    assert merges == 0
    mr.merge.assert_not_called()
    gl.remove_label.assert_called_once_with(mr, "omm-pending")


def test_omm_human_amend_running_stays_active(mocker: MockerFixture) -> None:
    merges, mr, gl = _run_pending_member(
        mocker,
        [_pipeline(PipelineStatus.RUNNING, "amend-sha")],
        {"amend-sha": _commit(_HUMAN_EMAIL, _DURING_LABEL)},
        _one_group_events(),
        sha="amend-sha",
    )

    assert merges == 0
    mr.merge.assert_not_called()
    gl.remove_label.assert_not_called()


def test_omm_two_skip_ci_shas_merge_on_human_success(
    mocker: MockerFixture,
) -> None:
    merges, mr, _gl = _run_pending_member(
        mocker,
        [
            _pipeline(PipelineStatus.RUNNING, "skip-2"),
            _pipeline(PipelineStatus.FAILED, "skip-1"),
            _pipeline(PipelineStatus.SUCCESS, "human-sha"),
        ],
        {
            "skip-2": _commit(_BOT_EMAIL, _DURING_LABEL),
            "skip-1": _commit(_BOT_EMAIL, _DURING_LABEL),
            "human-sha": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        _one_group_events(),
        sha="skip-2",
    )

    assert merges == 1
    mr.merge.assert_called_once()


def test_omm_second_group_drops_both_skip_ci_failures(
    mocker: MockerFixture,
) -> None:
    """a1 from group 1 and a2 from group 2 are both ignored. a0 still merges."""
    merges, mr, gl = _run_pending_member(
        mocker,
        [
            _pipeline(PipelineStatus.RUNNING, "a2"),
            _pipeline(PipelineStatus.FAILED, "a1"),
            _pipeline(PipelineStatus.SUCCESS, "a0"),
        ],
        {
            "a2": _commit(_BOT_EMAIL, _DURING_GROUP2),
            "a1": _commit(_BOT_EMAIL, _DURING_LABEL),
            "a0": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        [
            _label_event("add", _LABEL_ON),
            _label_event("remove", _LABEL_OFF),
            _label_event("add", _GROUP2_ON),
        ],
        sha="a2",
    )

    assert merges == 1
    mr.merge.assert_called_once()
    gl.remove_label.assert_not_called()


def test_omm_later_pipeline_on_normal_bot_sha_still_ejects(
    mocker: MockerFixture,
) -> None:
    """A second Jenkins run on a pre-label bot commit is real CI."""
    merges, mr, gl = _run_pending_member(
        mocker,
        [
            _pipeline(PipelineStatus.FAILED, "b0"),
            _pipeline(PipelineStatus.SUCCESS, "b0"),
        ],
        {"b0": _commit(_BOT_EMAIL, _BEFORE_LABEL)},
        _one_group_events(),
        sha="b0",
    )

    assert merges == 0
    mr.merge.assert_not_called()
    gl.remove_label.assert_called_once_with(mr, "omm-pending")


def test_omm_skip_ci_pipeline_created_after_label_removed_still_dropped(
    mocker: MockerFixture,
) -> None:
    """Jenkins may post after the label comes off. The commit time still
    counts. The head row here is a RUNNING shell; a FAILED row at the head
    would eject instead (APPSRE-15956)."""
    merges, mr, _gl = _run_pending_member(
        mocker,
        [
            _pipeline(PipelineStatus.RUNNING, "skip-sha"),
            _pipeline(PipelineStatus.SUCCESS, "a0"),
        ],
        {
            "skip-sha": _commit(_BOT_EMAIL, _DURING_LABEL),
            "a0": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        [
            _label_event("add", _LABEL_ON),
            _label_event("remove", _LABEL_OFF),
        ],
        sha="skip-sha",
    )

    assert merges == 1
    mr.merge.assert_called_once()


def test_omm_member_skip_ci_same_second_as_fractional_label_add_merges(
    mocker: MockerFixture,
) -> None:
    """Incident 2026-10-12: label add at X.344, skip-ci rebase stored at X.000.

    pipelines[0] is RUNNING on the skip-ci head. Flooring the add drops that
    pipeline so the member merges on the older SUCCESS instead of waiting.
    """
    merges, mr, gl = _run_pending_member(
        mocker,
        [
            _pipeline(PipelineStatus.RUNNING, "skip-ci-head"),
            _pipeline(PipelineStatus.SUCCESS, "older-revision"),
        ],
        {
            "skip-ci-head": _commit(_BOT_EMAIL, _LABEL_ON),
            "older-revision": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        [_label_event("add", _LABEL_ON_FRACTIONAL)],
        sha="skip-ci-head",
    )

    assert merges == 1
    mr.merge.assert_called_once()
    gl.remove_label.assert_not_called()
    gl.get_commit.assert_any_call(99, "skip-ci-head")


def test_committed_during_label_ignores_fractional_remove_second() -> None:
    """Git stores 00:10:00.900 as 00:10:00. That must not fall inside a
    remove at 00:10:00.500, or a post-label bot failure is dropped."""
    start = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    end = datetime(2026, 1, 1, 0, 10, 0, 500000, tzinfo=UTC)
    commit = datetime(2026, 1, 1, 0, 10, 0, tzinfo=UTC)
    assert not _committed_during_label(commit, [(start, end)])
    still_inside = datetime(2026, 1, 1, 0, 9, 59, tzinfo=UTC)
    assert _committed_during_label(still_inside, [(start, end)])


def test_committed_during_label_ignores_fractional_add_second() -> None:
    """Git stores 00:00:00.900 as 00:00:00. That must fall inside an add at
    00:00:00.500, or the formation skip-ci pipeline is kept and OMM waits."""
    start = datetime(2026, 1, 1, 0, 0, 0, 500000, tzinfo=UTC)
    end = datetime(2026, 1, 1, 0, 10, 0, tzinfo=UTC)
    commit = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    assert _committed_during_label(commit, [(start, end)])
    still_outside = datetime(2025, 12, 31, 23, 59, 59, tzinfo=UTC)
    assert not _committed_during_label(still_outside, [(start, end)])


def test_omm_label_event_failure_does_not_drop_running_pipeline(
    mocker: MockerFixture,
) -> None:
    _setup_omm_group_mocks(mocker)
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.is_rebased",
        return_value=True,
    )
    mocker.patch("reconcile.gitlab_housekeeping.omm.clear_omm_group")
    lead = create_autospec(ProjectMergeRequest)
    lead.merge_commit_sha = "abc123"
    lead.squash_commit_sha = None
    lead.target_branch = "master"
    lead.labels = []
    mr = _make_merge_mr(
        11,
        ["approved", "tenant-bar", "omm-pending"],
        source_project_id=99,
        sha="head",
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.omm.get_omm_pending_mrs",
        return_value=[mr],
    )
    mocked_gl = _make_omm_gl()
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.RUNNING, "head"),
    ]
    mocked_gl.get_merge_request.return_value = mr
    mocked_gl.get_merge_request_label_events.side_effect = GitlabGetError(
        response_code=500
    )

    merges = process_omm_group(
        dry_run=False,
        gl=mocked_gl,
        lead=lead,
        app_sre_usernames=set(),
    )

    assert merges == 0
    mr.merge.assert_not_called()
    mocked_gl.remove_label.assert_not_called()


@pytest.mark.parametrize(
    ("remove_action", "remove_created_at"),
    [
        (None, _LABEL_OFF),
        ("update", _LABEL_OFF),
        ("remove", None),
        ("remove", 123),
    ],
)
def test_omm_malformed_label_removal_does_not_drop_later_normal_bot_failure(
    mocker: MockerFixture,
    remove_action: object,
    remove_created_at: object,
) -> None:
    """A skipped malformed removal must not leave the add interval open."""
    bad_remove = Mock()
    bad_remove.action = remove_action
    bad_remove.created_at = remove_created_at
    bad_remove.label = {"name": "omm-pending"}
    merges, mr, gl = _run_pending_member(
        mocker,
        [
            _pipeline(PipelineStatus.FAILED, "normal-sha"),
            _pipeline(PipelineStatus.SUCCESS, "older-sha"),
        ],
        {
            "normal-sha": _commit(_BOT_EMAIL, _DURING_GROUP2),
            "older-sha": _commit(_BOT_EMAIL, _BEFORE_LABEL),
        },
        [_label_event("add", _LABEL_ON), bad_remove],
        sha="normal-sha",
    )

    assert merges == 0
    mr.merge.assert_not_called()
    gl.remove_label.assert_called_once_with(mr, "omm-pending")


# Base metric names (as registered by the Counter, without the "_total" suffix).
_OPTIMISTIC_MERGE_REJECTED_METRIC = "qontract_reconcile_optimistic_merge_rejected"
_SKIP_CI_FILTER_UNAVAILABLE_METRIC = "qontract_reconcile_skip_ci_filter_unavailable"
_SKIP_CI_BOT_IGNORED_METRIC = "qontract_reconcile_skip_ci_bot_pipelines_ignored"


def _counter_value(metric_name: str, **labels: str) -> float:
    """Read a labeled counter sample through the public registry API."""
    value = REGISTRY.get_sample_value(f"{metric_name}_total", labels)
    return value if value is not None else 0.0


def _counter_total(metric_name: str) -> float:
    """Sum a counter across every label set through the public registry API."""
    return sum(
        sample.value
        for metric in REGISTRY.collect()
        if metric.name == metric_name
        for sample in metric.samples
        if sample.name == f"{metric_name}_total"
    )


def _fail_open_pipelines(stage: str) -> list[Mock]:
    if stage == "commit":
        return [
            _pipeline(PipelineStatus.FAILED, "sha-1"),
            _pipeline(PipelineStatus.SUCCESS, "sha-2"),
        ]
    return [_pipeline(PipelineStatus.RUNNING, "head")]


def _arm_fail_open(gl: Mock, stage: str) -> None:
    """Break one classification lookup so the filter fails open."""
    if stage == "label_events":
        gl.get_merge_request_label_events.side_effect = GitlabGetError(
            response_code=500
        )
        return
    gl.get_merge_request_label_events.return_value = _one_group_events()
    if stage == "bot_email":
        gl.user = Mock()
    else:
        gl.get_commit.side_effect = GitlabGetError(response_code=500)


@pytest.mark.parametrize(
    "stage,expected_increment",
    [
        pytest.param("label_events", 1, id="label-events"),
        pytest.param("bot_email", 1, id="bot-email"),
        pytest.param("commit", 2, id="commit"),
    ],
)
def test_skip_ci_filter_fail_open_increments_counter(
    stage: str,
    expected_increment: int,
) -> None:
    """An unreadable lookup keeps the pipelines and counts once per pipeline.

    The stage label names the lookup that failed open; the commit arm has two.
    """
    mr = _make_merge_mr(11, ["approved", "omm-pending"], sha="head")
    gl = _make_omm_gl()
    _arm_fail_open(gl, stage)
    pipelines = _fail_open_pipelines(stage)

    before = _counter_value(
        _SKIP_CI_FILTER_UNAVAILABLE_METRIC, project_id="3", stage=stage
    )
    kept = _without_skip_ci_bot_pipelines(gl, mr, pipelines)
    after = _counter_value(
        _SKIP_CI_FILTER_UNAVAILABLE_METRIC, project_id="3", stage=stage
    )

    assert kept == pipelines
    assert after - before == expected_increment


def test_skip_ci_filter_label_never_on_is_not_fail_open() -> None:
    """Events without omm-pending parse to an empty interval list.

    That is a healthy lookup, not a fail-open, and must not increment.
    """
    mr = _make_merge_mr(11, ["approved", "omm-pending"], sha="head")
    gl = _make_omm_gl()
    other_event = _label_event("add", _LABEL_ON)
    other_event.label = {"name": "other-label"}
    gl.get_merge_request_label_events.return_value = [other_event]
    pipelines = [_pipeline(PipelineStatus.RUNNING, "head")]

    before = _counter_value(
        _SKIP_CI_FILTER_UNAVAILABLE_METRIC, project_id="3", stage="label_events"
    )
    kept = _without_skip_ci_bot_pipelines(gl, mr, pipelines)
    after = _counter_value(
        _SKIP_CI_FILTER_UNAVAILABLE_METRIC, project_id="3", stage="label_events"
    )

    assert kept == pipelines
    assert after == before


def test_skip_ci_dropped_pipeline_increments_ignored_counter() -> None:
    """Each dropped bot pipeline counts once with its pipeline status."""
    mr = _make_merge_mr(11, ["approved", "omm-pending"], sha="skip-sha")
    gl = _make_omm_gl()
    _arm_skip_ci_lookups(
        gl,
        {
            "skip-sha": _commit(_BOT_EMAIL, _DURING_LABEL),
            "skip-running": _commit(_BOT_EMAIL, _DURING_LABEL),
            "normal-sha": _commit(_HUMAN_EMAIL, _DURING_LABEL),
        },
        _one_group_events(),
    )
    pipelines = [
        _pipeline(PipelineStatus.FAILED, "skip-sha"),
        _pipeline(PipelineStatus.RUNNING, "skip-running"),
        _pipeline(PipelineStatus.SUCCESS, "normal-sha"),
    ]

    def _status_counts() -> dict[str, float]:
        return {
            status: _counter_value(
                _SKIP_CI_BOT_IGNORED_METRIC, project_id="3", status=status
            )
            for status in ("failed", "running", "success")
        }

    before = _status_counts()
    fail_open_before = _counter_total(_SKIP_CI_FILTER_UNAVAILABLE_METRIC)
    kept = _without_skip_ci_bot_pipelines(gl, mr, pipelines)
    after = _status_counts()
    fail_open_after = _counter_total(_SKIP_CI_FILTER_UNAVAILABLE_METRIC)

    assert [p.sha for p in kept] == ["normal-sha"]
    assert after["failed"] - before["failed"] == 1
    assert after["running"] - before["running"] == 1
    assert after["success"] == before["success"]
    # A successful classification must not look like a fail-open.
    assert fail_open_after == fail_open_before


def _form_gl() -> Mock:
    mocked_gl = create_autospec(GitLabApi)
    project = Mock()
    project.name = "test-project"
    mocked_gl.project = project
    return mocked_gl


def test_form_omm_group_skips_rebase_in_progress() -> None:
    mr = _make_merge_mr(11, ["approved", "tenant-bar"], sha="head")
    fresh = Mock()
    fresh.rebase_in_progress = True
    fresh.sha = "head"
    fresh.source_project_id = 99
    mocked_gl = _form_gl()
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SUCCESS, "old"),
    ]
    mocked_gl.get_merge_request.return_value = fresh

    candidates = form_omm_group(mocked_gl, [_make_merge_item(mr)], set())

    assert candidates == []


def test_form_omm_group_skips_bot_head_without_pipeline() -> None:
    mr = _make_merge_mr(11, ["approved", "tenant-bar"], sha="old", source_project_id=99)
    fresh = Mock()
    fresh.rebase_in_progress = False
    fresh.sha = "bot-head"
    fresh.source_project_id = 99
    mocked_gl = _form_gl()
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SUCCESS, "old"),
    ]
    mocked_gl.get_merge_request.return_value = fresh
    _arm_skip_ci_lookups(
        mocked_gl,
        {
            "bot-head": _commit(_BOT_EMAIL, _BEFORE_LABEL),
            "old": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        _one_group_events(),
    )

    candidates = form_omm_group(mocked_gl, [_make_merge_item(mr)], set())

    assert candidates == []


def test_form_omm_group_skips_when_older_success_outranks_head_failure() -> None:
    """Newest created_at can be an older SHA. Head FAILED must still wait."""
    mr = _make_merge_mr(11, ["approved", "tenant-bar"], sha="old", source_project_id=99)
    fresh = Mock()
    fresh.rebase_in_progress = False
    fresh.sha = "bot-head"
    fresh.source_project_id = 99
    mocked_gl = _form_gl()
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SUCCESS, "old"),
        _pipeline(PipelineStatus.FAILED, "bot-head"),
    ]
    mocked_gl.get_merge_request.return_value = fresh
    _arm_skip_ci_lookups(
        mocked_gl,
        {
            "bot-head": _commit(_BOT_EMAIL, _BEFORE_LABEL),
            "old": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        _one_group_events(),
    )

    candidates = form_omm_group(mocked_gl, [_make_merge_item(mr)], set())

    assert candidates == []


def test_form_omm_group_admits_when_older_success_outranks_head_running() -> None:
    """A running live head may join even if an older SHA's SUCCESS is newest."""
    mr = _make_merge_mr(11, ["approved", "tenant-bar"], sha="old", source_project_id=99)
    fresh = Mock()
    fresh.rebase_in_progress = False
    fresh.sha = "bot-head"
    fresh.source_project_id = 99
    mocked_gl = _form_gl()
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SUCCESS, "old"),
        _pipeline(PipelineStatus.RUNNING, "bot-head"),
    ]
    mocked_gl.get_merge_request.return_value = fresh
    _arm_skip_ci_lookups(
        mocked_gl,
        {
            "bot-head": _commit(_BOT_EMAIL, _BEFORE_LABEL),
            "old": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        _one_group_events(),
    )

    candidates = form_omm_group(mocked_gl, [_make_merge_item(mr)], set())

    assert candidates == [mr]


def test_form_omm_group_skips_bot_head_with_only_skipped_pipeline() -> None:
    """A SKIPPED row on the head is not CI. Wait even if an older SUCCESS remains."""
    mr = _make_merge_mr(11, ["approved", "tenant-bar"], sha="old", source_project_id=99)
    fresh = Mock()
    fresh.rebase_in_progress = False
    fresh.sha = "bot-head"
    fresh.source_project_id = 99
    mocked_gl = _form_gl()
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SKIPPED, "bot-head"),
        _pipeline(PipelineStatus.SUCCESS, "old"),
    ]
    mocked_gl.get_merge_request.return_value = fresh
    _arm_skip_ci_lookups(
        mocked_gl,
        {
            "bot-head": _commit(_BOT_EMAIL, _BEFORE_LABEL),
            "old": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        _one_group_events(),
    )

    candidates = form_omm_group(mocked_gl, [_make_merge_item(mr)], set())

    assert candidates == []


def test_form_omm_group_admits_skip_ci_head_with_only_skipped_pipeline() -> None:
    """In-window skip-ci head may join on older SUCCESS; a SKIPPED row is not a wait."""
    mr = _make_merge_mr(11, ["approved", "tenant-bar"], sha="a1", source_project_id=99)
    fresh = Mock()
    fresh.rebase_in_progress = False
    fresh.sha = "a1"
    fresh.source_project_id = 99
    mocked_gl = _form_gl()
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SKIPPED, "a1"),
        _pipeline(PipelineStatus.SUCCESS, "a0"),
    ]
    mocked_gl.get_merge_request.return_value = fresh
    _arm_skip_ci_lookups(
        mocked_gl,
        {
            "a1": _commit(_BOT_EMAIL, _DURING_LABEL),
            "a0": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        [
            _label_event("add", _LABEL_ON),
            _label_event("remove", _LABEL_OFF),
        ],
    )

    candidates = form_omm_group(mocked_gl, [_make_merge_item(mr)], set())

    assert candidates == [mr]


def test_form_omm_group_admits_once_normal_bot_pipeline_exists() -> None:
    mr = _make_merge_mr(
        11, ["approved", "tenant-bar"], sha="bot-head", source_project_id=99
    )
    fresh = Mock()
    fresh.rebase_in_progress = False
    fresh.sha = "bot-head"
    fresh.source_project_id = 99
    mocked_gl = _form_gl()
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SUCCESS, "bot-head"),
    ]
    mocked_gl.get_merge_request.return_value = fresh
    _arm_skip_ci_lookups(
        mocked_gl,
        {"bot-head": _commit(_BOT_EMAIL, _BEFORE_LABEL)},
        _one_group_events(),
    )

    candidates = form_omm_group(mocked_gl, [_make_merge_item(mr)], set())

    assert candidates == [mr]


def test_form_omm_group_skips_admission_on_head_skip_ci_failure() -> None:
    """A FAILED verdict at the live head keeps the MR out of the group,
    even when an older SUCCESS survives the filters (APPSRE-15956)."""
    mr = _make_merge_mr(11, ["approved", "tenant-bar"], sha="a1", source_project_id=99)
    fresh = Mock()
    fresh.rebase_in_progress = False
    fresh.sha = "a1"
    fresh.source_project_id = 99
    mocked_gl = _form_gl()
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.FAILED, "a1"),
        _pipeline(PipelineStatus.SUCCESS, "a0"),
    ]
    mocked_gl.get_merge_request.return_value = fresh
    _arm_skip_ci_lookups(
        mocked_gl,
        {
            "a1": _commit(_BOT_EMAIL, _DURING_LABEL),
            "a0": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        [
            _label_event("add", _LABEL_ON),
            _label_event("remove", _LABEL_OFF),
        ],
    )

    candidates = form_omm_group(mocked_gl, [_make_merge_item(mr)], set())

    assert candidates == []


def test_form_omm_group_admits_skip_ci_same_second_as_fractional_label_add() -> None:
    """Running skip-ci head at X.000 plus older SUCCESS admits when the
    label was added at X.344. Without the floor, formation waits."""
    mr = _make_merge_mr(
        11, ["approved", "tenant-bar"], sha="skip-ci-head", source_project_id=99
    )
    fresh = Mock()
    fresh.rebase_in_progress = False
    fresh.sha = "skip-ci-head"
    fresh.source_project_id = 99
    mocked_gl = _form_gl()
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.RUNNING, "skip-ci-head"),
        _pipeline(PipelineStatus.SUCCESS, "older-revision"),
    ]
    mocked_gl.get_merge_request.return_value = fresh
    _arm_skip_ci_lookups(
        mocked_gl,
        {
            "skip-ci-head": _commit(_BOT_EMAIL, _LABEL_ON),
            "older-revision": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        [_label_event("add", _LABEL_ON_FRACTIONAL)],
    )

    candidates = form_omm_group(mocked_gl, [_make_merge_item(mr)], set())

    assert candidates == [mr]


def test_form_omm_group_skips_when_head_commit_lookup_fails() -> None:
    """An unreadable tip is not proof it is safe to join on older SUCCESS."""
    mr = _make_merge_mr(11, ["approved", "tenant-bar"], sha="old", source_project_id=99)
    fresh = Mock()
    fresh.rebase_in_progress = False
    fresh.sha = "bot-head"
    fresh.source_project_id = 99
    mocked_gl = _form_gl()
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SUCCESS, "old"),
    ]
    mocked_gl.get_merge_request.return_value = fresh
    _arm_skip_ci_lookups(
        mocked_gl,
        {"old": _commit(_HUMAN_EMAIL, _BEFORE_LABEL)},
        _one_group_events(),
    )
    mocked_gl.get_commit.side_effect = GitlabGetError(response_code=403)

    candidates = form_omm_group(mocked_gl, [_make_merge_item(mr)], set())

    assert candidates == []


def test_form_omm_group_skips_when_bot_email_unconfigured() -> None:
    """Missing token emails cannot classify the tip. Do not admit."""
    mr = _make_merge_mr(11, ["approved", "tenant-bar"], sha="old", source_project_id=99)
    fresh = Mock()
    fresh.rebase_in_progress = False
    fresh.sha = "bot-head"
    fresh.source_project_id = 99
    mocked_gl = _form_gl()
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SUCCESS, "old"),
    ]
    mocked_gl.get_merge_request.return_value = fresh
    user = Mock()
    user.commit_email = ""
    user.email = ""
    mocked_gl.user = user

    candidates = form_omm_group(mocked_gl, [_make_merge_item(mr)], set())

    assert candidates == []


def test_serial_merge_skips_when_bot_email_unconfigured(
    mocker: MockerFixture,
) -> None:
    """Missing token emails cannot classify the tip. Do not merge on older SUCCESS."""
    listed = _make_merge_mr(
        10, ["approved", "tenant-foo"], sha="old", source_project_id=99
    )
    fresh = _make_merge_mr(
        10, ["approved", "tenant-foo"], sha="bot-head", source_project_id=99
    )
    fresh.rebase_in_progress = False
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.preprocess_merge_requests",
        return_value=[_make_merge_item(listed)],
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_group_lead",
        return_value=None,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_pending_mrs",
        return_value=[],
    )
    mocked_gl = create_autospec(GitLabApi)
    project = create_autospec(Project)
    project.id = "proj-1"
    project.name = "test-project"
    project.squash_option = "never"
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SUCCESS, "old"),
    ]
    mocked_gl.get_merge_request.return_value = fresh
    user = Mock()
    user.commit_email = ""
    user.email = ""
    mocked_gl.user = user

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=10,
        rebase=True,
        app_sre_usernames=set(),
        state=create_autospec(State),
        multi_merge=False,
        pipeline_cache={},
    )

    listed.merge.assert_not_called()
    fresh.merge.assert_not_called()


def test_serial_merge_blocks_head_skip_ci_failure_despite_older_success(
    mocker: MockerFixture,
) -> None:
    """A FAILED verdict at the sha being merged blocks the serial merge,
    even though the skip-ci drop removes the row from the filtered list
    (APPSRE-15956)."""
    mr = _make_merge_mr(10, ["approved", "tenant-foo"], sha="a1", source_project_id=99)
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.preprocess_merge_requests",
        return_value=[_make_merge_item(mr)],
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_group_lead",
        return_value=None,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_pending_mrs",
        return_value=[],
    )
    mocked_gl = create_autospec(GitLabApi)
    project = create_autospec(Project)
    project.id = "proj-1"
    project.name = "test-project"
    project.squash_option = "never"
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.FAILED, "a1"),
        _pipeline(PipelineStatus.SUCCESS, "a0"),
    ]
    mocked_gl.get_merge_request.return_value = mr
    _arm_skip_ci_lookups(
        mocked_gl,
        {
            "a1": _commit(_BOT_EMAIL, _DURING_LABEL),
            "a0": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        [
            _label_event("add", _LABEL_ON),
            _label_event("remove", _LABEL_OFF),
        ],
    )

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=10,
        rebase=True,
        app_sre_usernames=set(),
        state=create_autospec(State),
        multi_merge=False,
        pipeline_cache={},
    )

    mr.merge.assert_not_called()


def test_serial_merge_skips_stale_list_sha_after_bot_rebase(
    mocker: MockerFixture,
) -> None:
    """List SHA is old SUCCESS. Live head is a post-label bot rebase with no CI."""
    listed = _make_merge_mr(
        10, ["approved", "tenant-foo"], sha="aaa", source_project_id=99
    )
    fresh = _make_merge_mr(
        10, ["approved", "tenant-foo"], sha="bbb", source_project_id=99
    )
    fresh.rebase_in_progress = False
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.preprocess_merge_requests",
        return_value=[_make_merge_item(listed)],
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_group_lead",
        return_value=None,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_pending_mrs",
        return_value=[],
    )
    mocked_gl = create_autospec(GitLabApi)
    project = create_autospec(Project)
    project.id = "proj-1"
    project.name = "test-project"
    project.squash_option = "never"
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SUCCESS, "aaa"),
    ]
    mocked_gl.get_merge_request.return_value = fresh
    _arm_skip_ci_lookups(
        mocked_gl,
        {
            "bbb": _commit(_BOT_EMAIL, _BEFORE_LABEL),
            "aaa": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        [
            _label_event("add", _LABEL_ON),
            _label_event("remove", _LABEL_OFF),
        ],
    )

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=10,
        rebase=True,
        app_sre_usernames=set(),
        state=create_autospec(State),
        multi_merge=False,
        pipeline_cache={},
    )

    listed.merge.assert_not_called()
    fresh.merge.assert_not_called()


def test_serial_merge_skips_when_older_success_outranks_head_failure(
    mocker: MockerFixture,
) -> None:
    """Newest created_at can be an older SHA. Head FAILED must not merge."""
    listed = _make_merge_mr(
        10, ["approved", "tenant-foo"], sha="old", source_project_id=99
    )
    fresh = _make_merge_mr(
        10, ["approved", "tenant-foo"], sha="bot-head", source_project_id=99
    )
    fresh.rebase_in_progress = False
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.preprocess_merge_requests",
        return_value=[_make_merge_item(listed)],
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_group_lead",
        return_value=None,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_pending_mrs",
        return_value=[],
    )
    mocked_gl = create_autospec(GitLabApi)
    project = create_autospec(Project)
    project.id = "proj-1"
    project.name = "test-project"
    project.squash_option = "never"
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SUCCESS, "old"),
        _pipeline(PipelineStatus.FAILED, "bot-head"),
    ]
    mocked_gl.get_merge_request.return_value = fresh
    _arm_skip_ci_lookups(
        mocked_gl,
        {
            "bot-head": _commit(_BOT_EMAIL, _BEFORE_LABEL),
            "old": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        [
            _label_event("add", _LABEL_ON),
            _label_event("remove", _LABEL_OFF),
        ],
    )

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=10,
        rebase=True,
        app_sre_usernames=set(),
        state=create_autospec(State),
        multi_merge=False,
        pipeline_cache={},
    )

    listed.merge.assert_not_called()
    fresh.merge.assert_not_called()


def test_serial_merge_skips_when_second_pipeline_at_head_sha_failed(
    mocker: MockerFixture,
) -> None:
    """Gate 1 (pipelines[0].status) only fast-paths; gate 2 re-checks every
    usable pipeline at the live head sha before merge. A native GitLab
    pipeline reporting SUCCESS first in API order must not hide a same-sha
    external (Jenkins) pipeline that FAILED.
    """
    mr = _make_merge_mr(10, ["approved", "tenant-foo"], sha="head-sha")
    _call_merge(
        mocker,
        [_make_merge_item(mr)],
        rebased_iids={10},
        multi_merge=False,
        pipelines_by_iid={
            10: [
                _pipeline(
                    PipelineStatus.SUCCESS, "head-sha", source="merge_request_event"
                ),
                _pipeline(PipelineStatus.FAILED, "head-sha", source="external"),
            ]
        },
    )

    mr.merge.assert_not_called()


def test_serial_merge_pins_sha_from_fresh_mr(mocker: MockerFixture) -> None:
    """merge() must send the live head SHA, not the pre-healthcheck snapshot."""
    listed = _make_merge_mr(
        10, ["approved", "tenant-foo"], sha="aaa", source_project_id=99
    )
    fresh = _make_merge_mr(
        10, ["approved", "tenant-foo"], sha="bbb", source_project_id=99
    )
    fresh.rebase_in_progress = False
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.preprocess_merge_requests",
        return_value=[_make_merge_item(listed)],
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_group_lead",
        return_value=None,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_pending_mrs",
        return_value=[],
    )
    mocked_gl = create_autospec(GitLabApi)
    project = create_autospec(Project)
    project.id = "proj-1"
    project.name = "test-project"
    project.squash_option = "never"
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.SUCCESS, "bbb"),
    ]
    mocked_gl.get_merge_request.return_value = fresh
    _arm_skip_ci_lookups(
        mocked_gl,
        {
            "bbb": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        [
            _label_event("add", _LABEL_ON),
            _label_event("remove", _LABEL_OFF),
        ],
    )

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=10,
        rebase=True,
        app_sre_usernames=set(),
        state=create_autospec(State),
        multi_merge=False,
        pipeline_cache={},
    )

    listed.merge.assert_called_once_with(squash=False, sha="bbb")
    fresh.merge.assert_not_called()


def test_serial_merge_refetches_cache_when_skip_ci_filter_exposes_success(
    mocker: MockerFixture,
) -> None:
    """Cached skip-ci failure plus older SUCCESS must refetch before merge."""
    mr = _make_merge_mr(10, ["approved", "tenant-foo"], sha="a1", source_project_id=99)
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.preprocess_merge_requests",
        return_value=[_make_merge_item(mr)],
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_group_lead",
        return_value=None,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_pending_mrs",
        return_value=[],
    )
    mocked_gl = create_autospec(GitLabApi)
    project = create_autospec(Project)
    project.id = "proj-1"
    project.name = "test-project"
    project.squash_option = "never"
    mocked_gl.project = project
    cached = [
        _pipeline(PipelineStatus.FAILED, "a1"),
        _pipeline(PipelineStatus.SUCCESS, "a0"),
    ]
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.FAILED, "real-fail"),
        _pipeline(PipelineStatus.SUCCESS, "a0"),
    ]
    mocked_gl.get_merge_request.return_value = mr
    _arm_skip_ci_lookups(
        mocked_gl,
        {
            "a1": _commit(_BOT_EMAIL, _DURING_LABEL),
            "a0": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
            "real-fail": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        [
            _label_event("add", _LABEL_ON),
            _label_event("remove", _LABEL_OFF),
        ],
    )

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=10,
        rebase=True,
        app_sre_usernames=set(),
        state=create_autospec(State),
        multi_merge=False,
        pipeline_cache={10: cached},  # type: ignore[dict-item]
    )

    mocked_gl.get_merge_request_pipelines.assert_called_once()
    mr.merge.assert_not_called()


def test_serial_merge_head_push_failure_blocks_when_omm_active(
    mocker: MockerFixture,
) -> None:
    """multi_merge: the external-only filter drops the head's push row
    (APPSRE-15890) and the head is an in-window bot commit, so the older
    external SUCCESS would authorize the merge. The head-sha check judges
    the raw list and blocks (APPSRE-15956; push rows carry Jenkins
    verdicts, APPSRE-15342)."""
    mr = _make_merge_mr(
        10, ["approved", "tenant-foo"], sha="head-sha", source_project_id=99
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.preprocess_merge_requests",
        return_value=[_make_merge_item(mr)],
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_group_lead",
        return_value=None,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_pending_mrs",
        return_value=[],
    )
    mocked_gl = create_autospec(GitLabApi)
    project = create_autospec(Project)
    project.id = "proj-1"
    project.name = "test-project"
    project.squash_option = "never"
    mocked_gl.project = project
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.FAILED, "head-sha", source="push"),
        _pipeline(PipelineStatus.SUCCESS, "a0", source="external"),
    ]
    mocked_gl.get_merge_request.return_value = mr
    _arm_skip_ci_lookups(
        mocked_gl,
        {
            "head-sha": _commit(_BOT_EMAIL, _DURING_LABEL),
            "a0": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        [
            _label_event("add", _LABEL_ON),
            _label_event("remove", _LABEL_OFF),
        ],
    )

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=10,
        rebase=True,
        app_sre_usernames=set(),
        state=create_autospec(State),
        multi_merge=True,
        pipeline_cache={},
    )

    mr.merge.assert_not_called()


def test_serial_merge_cached_stale_success_does_not_merge_head_failure(
    mocker: MockerFixture,
) -> None:
    """The cache holds a stale head SUCCESS. The refetch shows the head's
    real verdict FAILED. The skip-ci drop removes that row from the
    filtered list; the head-sha check on the raw refetched list still
    blocks the merge (APPSRE-15956)."""
    mr = _make_merge_mr(10, ["approved", "tenant-foo"], sha="a1", source_project_id=99)
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.preprocess_merge_requests",
        return_value=[_make_merge_item(mr)],
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_group_lead",
        return_value=None,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_pending_mrs",
        return_value=[],
    )
    mocked_gl = create_autospec(GitLabApi)
    project = create_autospec(Project)
    project.id = "proj-1"
    project.name = "test-project"
    project.squash_option = "never"
    mocked_gl.project = project
    cached = [
        _pipeline(PipelineStatus.SUCCESS, "a1"),
    ]
    mocked_gl.get_merge_request_pipelines.return_value = [
        _pipeline(PipelineStatus.FAILED, "a1"),
        _pipeline(PipelineStatus.SUCCESS, "a0"),
    ]
    mocked_gl.get_merge_request.return_value = mr
    _arm_skip_ci_lookups(
        mocked_gl,
        {
            "a1": _commit(_BOT_EMAIL, _DURING_LABEL),
            "a0": _commit(_HUMAN_EMAIL, _BEFORE_LABEL),
        },
        [
            _label_event("add", _LABEL_ON),
            _label_event("remove", _LABEL_OFF),
        ],
    )

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=10,
        rebase=True,
        app_sre_usernames=set(),
        state=create_autospec(State),
        multi_merge=False,
        pipeline_cache={10: cached},  # type: ignore[dict-item]
    )

    mocked_gl.get_merge_request_pipelines.assert_called_once()
    mr.merge.assert_not_called()


# --- Jenkins-only merge gating for OMM-active repos (APPSRE-15890) ---
#
# The 2026-12-07 red merge (APPSRE-15872) was authorized by a green GitLab
# CI pipeline on the MR's merge ref -- a SHA Jenkins never reported on, so
# per-SHA worst status could never pair it with the real failures. OMM-
# active repos (multi_merge, app-interface today) therefore gate merge
# decisions on Jenkins verdicts only.


def test_filter_external_ci_pipelines_keeps_jenkins_verdicts() -> None:
    pipelines = [
        _pipeline(PipelineStatus.SUCCESS, "sha-native", source="merge_request_event"),
        _pipeline(PipelineStatus.FAILED, "sha-ext", source="external"),
        _pipeline(PipelineStatus.SUCCESS, "sha-push", source="push"),
        _pipeline(PipelineStatus.SUCCESS, "sha-web", source="web"),
    ]

    kept = filter_external_ci_pipelines(pipelines)

    assert [p.sha for p in kept] == ["sha-ext"]


def test_filter_out_native_ci_pipelines_keeps_every_other_row() -> None:
    """The healthcheck complement of the external-only gate filter:
    only the native shadow rows are dropped -- push and web rows keep
    counting, because a real Jenkins verdict can land on a push row."""
    pipelines = [
        _pipeline(PipelineStatus.SUCCESS, "sha-native", source="merge_request_event"),
        _pipeline(PipelineStatus.FAILED, "sha-ext", source="external"),
        _pipeline(PipelineStatus.SUCCESS, "sha-push", source="push"),
        _pipeline(PipelineStatus.SUCCESS, "sha-web", source="web"),
    ]

    kept = filter_out_native_ci_pipelines(pipelines)

    assert [p.sha for p in kept] == ["sha-ext", "sha-push", "sha-web"]


def test_head_sha_pipeline_failure_ignores_skipped_and_other_shas() -> None:
    pipelines = [
        _pipeline(PipelineStatus.SKIPPED, "head", source="push"),
        _pipeline(PipelineStatus.FAILED, "other", source="external"),
        _pipeline(PipelineStatus.SUCCESS, "head", source="external"),
    ]

    assert (
        hk_helpers.head_sha_pipeline_failure(pipelines, "head", jenkins_only=True)
        is None
    )


def test_head_sha_pipeline_failure_counts_push_rows() -> None:
    """Jenkins verdicts sometimes land only on push rows (APPSRE-15342)."""
    pipelines = [_pipeline(PipelineStatus.FAILED, "head", source="push")]

    assert (
        hk_helpers.head_sha_pipeline_failure(pipelines, "head", jenkins_only=True)
        == PipelineStatus.FAILED
    )


def test_head_sha_pipeline_failure_failed_outranks_canceled() -> None:
    pipelines = [
        _pipeline(PipelineStatus.CANCELED, "head", source="external"),
        _pipeline(PipelineStatus.FAILED, "head", source="push"),
    ]

    assert (
        hk_helpers.head_sha_pipeline_failure(pipelines, "head", jenkins_only=True)
        == PipelineStatus.FAILED
    )


def test_head_sha_pipeline_failure_native_rows_only_count_without_omm() -> None:
    """On OMM-active repos native GitLab CI rows do not count (APPSRE-15890).
    Repos without multi_merge judge their own verdicts."""
    pipelines = [_pipeline(PipelineStatus.FAILED, "head", source="merge_request_event")]

    assert (
        hk_helpers.head_sha_pipeline_failure(pipelines, "head", jenkins_only=True)
        is None
    )
    assert (
        hk_helpers.head_sha_pipeline_failure(pipelines, "head", jenkins_only=False)
        == PipelineStatus.FAILED
    )


def test_head_sha_pipeline_failure_no_sha_returns_none() -> None:
    assert (
        hk_helpers.head_sha_pipeline_failure(
            [_pipeline(PipelineStatus.FAILED, "head")], None, jenkins_only=True
        )
        is None
    )


def _incident_pipelines(*, with_head_failure: bool = True) -> list[Mock]:
    pipelines = [
        # Newest row: the GitLab CI pipeline on the merge ref -- green.
        _pipeline(PipelineStatus.SUCCESS, "mergeref-sha", source="merge_request_event"),
        # Older row: Jenkins's verdict on the last serial rebase SHA -- red.
        _pipeline(PipelineStatus.FAILED, "rebase-sha", source="external"),
        # The head's row: the fork's push pipeline carrying Jenkins's now
        # terminal verdict (it flipped FAILED 24 seconds before the merge)
        # -- dropped by the push pre-filter.
        _pipeline(PipelineStatus.FAILED, "head-sha", source="push"),
    ]
    if not with_head_failure:
        pipelines = pipelines[:-1]
    return pipelines


def _incident_commits() -> dict[str, Mock]:
    return {
        "head-sha": _commit(_BOT_EMAIL, _DURING_LABEL),
        "mergeref-sha": _commit(_HUMAN_EMAIL, "2025-12-31T23:30:00+00:00"),
        "rebase-sha": _commit(_BOT_EMAIL, _BEFORE_LABEL),
    }


def test_omm_member_incident_shape_ejects(mocker: MockerFixture) -> None:
    """The APPSRE-15872 shape with the head's failed push row: the raw
    head-sha veto (APPSRE-15956) drives the ejection. The filter-driven
    variant is covered separately below."""
    merges, mr, gl = _run_pending_member(
        mocker,
        _incident_pipelines(),
        _incident_commits(),
        _one_group_events(),
        sha="head-sha",
    )

    assert merges == 0
    mr.merge.assert_not_called()
    gl.remove_label.assert_called_once_with(mr, "omm-pending")


def test_omm_member_incident_shape_ejects_without_head_failure(
    mocker: MockerFixture,
) -> None:
    """Same incident shape, no failed row at the head: the merge-ref green
    must be filtered out so the external FAILED on the serial-rebase SHA
    drives the ejection (APPSRE-15890). Guards the member's external-only
    filter; the variant above guards the head veto."""
    merges, mr, gl = _run_pending_member(
        mocker,
        _incident_pipelines(with_head_failure=False),
        _incident_commits(),
        _one_group_events(),
        sha="head-sha",
    )

    assert merges == 0
    mr.merge.assert_not_called()
    gl.remove_label.assert_called_once_with(mr, "omm-pending")


def test_omm_member_head_push_failure_ejects(mocker: MockerFixture) -> None:
    """The head's push row carries a real Jenkins verdict (APPSRE-15342
    source drift). A FAILED verdict at the sha being merged ejects; no red
    merge, no stall (APPSRE-15956)."""
    merges, mr, gl = _run_pending_member(
        mocker,
        [
            _pipeline(
                PipelineStatus.SUCCESS, "mergeref-sha", source="merge_request_event"
            ),
            _pipeline(PipelineStatus.FAILED, "head-sha", source="push"),
        ],
        {},
        _one_group_events(),
        sha="head-sha",
    )

    assert merges == 0
    mr.merge.assert_not_called()
    gl.remove_label.assert_called_once_with(mr, "omm-pending")


def _run_serial_incident(
    mocker: MockerFixture,
    multi_merge: bool,
    *,
    with_head_failure: bool = True,
) -> tuple[Mock, Mock]:
    """Serial lane, post-group-expiry shape: stale in-window head with
    no usable rows; the merge-ref green is the newest revision."""
    listed = _make_merge_mr(
        10, ["approved", "tenant-foo"], sha="old", target_project_id=10
    )
    fresh = _make_merge_mr(
        10, ["approved", "tenant-foo"], sha="head-sha", target_project_id=10
    )
    fresh.rebase_in_progress = False
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.preprocess_merge_requests",
        return_value=[_make_merge_item(listed)],
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.is_rebased",
        return_value=True,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_group_lead",
        return_value=None,
    )
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_omm_pending_mrs",
        return_value=[],
    )
    mocked_gl = create_autospec(GitLabApi)
    project = create_autospec(Project)
    project.id = "proj-1"
    project.name = "test-project"
    project.squash_option = "never"
    mocked_gl.project = project
    pipelines = _incident_pipelines(with_head_failure=with_head_failure)
    mocked_gl.get_merge_request_pipelines.return_value = pipelines
    mocked_gl.get_merge_request.return_value = fresh
    _arm_skip_ci_lookups(
        mocked_gl,
        _incident_commits(),
        [
            _label_event("add", _LABEL_ON),
            _label_event("remove", _LABEL_OFF),
        ],
    )

    gl_h.merge_merge_requests(
        dry_run=False,
        gl=mocked_gl,
        project_merge_requests=[],
        reload_toggle=gl_h.ReloadToggle(reload=False),
        merge_limit=10,
        rebase=True,
        app_sre_usernames=set(),
        state=create_autospec(State),
        multi_merge=multi_merge,
        pipeline_cache={},
    )
    return listed, fresh


def test_serial_merge_mergeref_green_merges_when_omm_disabled(
    mocker: MockerFixture,
) -> None:
    """Repos without multi_merge keep today's semantics -- including
    native-CI-only repos, whose verdicts are their only check."""
    listed, fresh = _run_serial_incident(
        mocker, multi_merge=False, with_head_failure=False
    )
    listed.merge.assert_called_once()
    fresh.merge.assert_not_called()


def test_serial_merge_head_push_failure_blocks_when_omm_disabled(
    mocker: MockerFixture,
) -> None:
    """A FAILED push-row verdict at the sha being merged blocks the serial
    merge on non-OMM repos too (APPSRE-15956)."""
    listed, fresh = _run_serial_incident(mocker, multi_merge=False)
    listed.merge.assert_not_called()
    fresh.merge.assert_not_called()


def test_serial_merge_external_only_blocks_when_omm_active(
    mocker: MockerFixture,
) -> None:
    """The expired-member fallback lane cannot be authorized by the
    merge-ref green. The head-failure veto is off here so the
    external-only filter itself is under test (APPSRE-15890)."""
    listed, fresh = _run_serial_incident(
        mocker, multi_merge=True, with_head_failure=False
    )
    listed.merge.assert_not_called()
    fresh.merge.assert_not_called()


# --- rebase-slot starvation fix (APPSRE-15879) ---


def test_rebase_green_waiting_car_does_not_hold_slot(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """The core APPSRE-15879 fix: a green, rebased car holds no slot --
    waiting on merge tempo is the merge path's concern."""
    success_pipeline = create_autospec(
        ProjectMergeRequestPipeline, status="success", sha="sha-success"
    )
    merge_requests = [
        _make_rebase_mr(1),
        _make_rebase_mr(2),
        _make_rebase_mr(3),
        _make_rebase_mr(4),
    ]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
        rebased_iids={1},
        pipelines={1: [success_pipeline]},
    )

    assert merge_requests[0].rebase.call_count == 0
    assert merge_requests[1].rebase.call_count == 1
    assert merge_requests[2].rebase.call_count == 1
    assert merge_requests[3].rebase.call_count == 0


def test_rebase_green_omm_member_does_not_hold_serial_budget(
    mocker: MockerFixture, gitlab_api: Mock, state: Mock
) -> None:
    """A green OMM member no longer consumes serial-lane budget."""
    success_pipeline = create_autospec(
        ProjectMergeRequestPipeline, status="success", sha="sha-success"
    )
    merge_requests = [
        _make_rebase_mr(1, labels=["omm-pending"]),
        _make_rebase_mr(2),
        _make_rebase_mr(3),
    ]

    _call_rebase(
        mocker,
        gitlab_api,
        state,
        merge_requests,
        rebase_limit=2,
        rebased_iids={1},
        pipelines={1: [success_pipeline]},
    )

    assert merge_requests[0].rebase.call_count == 0
    assert merge_requests[1].rebase.call_count == 1
    assert merge_requests[2].rebase.call_count == 1


def test_init_skip_ci_metrics_precreates_zero_series(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After only the init helper runs, every known labeled series exists at 0.

    Uses a fresh registry and fresh counters so the default registry's state
    cannot mask a missing init.
    """
    fresh_registry = CollectorRegistry()
    filter_counter = Counter(
        name="qontract_reconcile_skip_ci_filter_unavailable_total",
        documentation="test",
        labelnames=["project_id", "stage"],
        registry=fresh_registry,
    )
    ignored_counter = Counter(
        name="qontract_reconcile_skip_ci_bot_pipelines_ignored_total",
        documentation="test",
        labelnames=["project_id", "status"],
        registry=fresh_registry,
    )
    monkeypatch.setattr(hk_helpers, "skip_ci_filter_unavailable", filter_counter)
    monkeypatch.setattr(hk_helpers, "skip_ci_bot_pipelines_ignored", ignored_counter)

    init_skip_ci_metrics(123)

    for stage in SKIP_CI_FILTER_UNAVAILABLE_STAGES:
        assert (
            fresh_registry.get_sample_value(
                "qontract_reconcile_skip_ci_filter_unavailable_total",
                {"project_id": "123", "stage": stage},
            )
            == 0
        )
    for status in PipelineStatus:
        assert (
            fresh_registry.get_sample_value(
                "qontract_reconcile_skip_ci_bot_pipelines_ignored_total",
                {"project_id": "123", "status": status.value},
            )
            == 0
        )
    assert (
        fresh_registry.get_sample_value(
            "qontract_reconcile_skip_ci_bot_pipelines_ignored_total",
            {"project_id": "123", "status": "unknown"},
        )
        == 0
    )


def test_init_optimistic_merge_rejection_metrics_precreates_zero_series(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Optional pre-existing-metric init: pipeline_failed/canceled exist at 0."""
    fresh_registry = CollectorRegistry()
    rejection_counter = Counter(
        name="qontract_reconcile_optimistic_merge_rejected_total",
        documentation="test",
        labelnames=["project_id", "reason"],
        registry=fresh_registry,
    )
    monkeypatch.setattr(hk_helpers, "optimistic_merge_rejected", rejection_counter)

    init_optimistic_merge_rejection_metrics(123)

    for reason in ("pipeline_failed", "pipeline_canceled"):
        assert (
            fresh_registry.get_sample_value(
                "qontract_reconcile_optimistic_merge_rejected_total",
                {"project_id": "123", "reason": reason},
            )
            == 0
        )


def test_run_initializes_zero_baseline_metrics(
    mocker: MockerFixture,
    repo_gitlab_housekeeping: dict,
) -> None:
    """run() wires the per-project zero-baseline init helpers into the repo loop."""
    mocked_queries = mocker.patch("reconcile.gitlab_housekeeping.integration.queries")
    mocked_queries.get_repos_gitlab_housekeeping.return_value = [
        repo_gitlab_housekeeping,
    ]
    mocked_gitlab_api = mocker.patch(
        "reconcile.gitlab_housekeeping.integration.GitLabApi", autospec=True
    ).return_value.__enter__.return_value
    mocker.patch("reconcile.gitlab_housekeeping.integration.init_state", autospec=True)
    mocker.patch(
        "reconcile.gitlab_housekeeping.integration.get_app_interface_vault_settings"
    )
    init_skip_ci = mocker.patch(
        "reconcile.gitlab_housekeeping.integration.init_skip_ci_metrics"
    )
    init_rejections = mocker.patch(
        "reconcile.gitlab_housekeeping.integration.init_optimistic_merge_rejection_metrics"
    )

    gl_h.run(True, False)

    init_skip_ci.assert_called_once_with(mocked_gitlab_api.project.id)
    init_rejections.assert_called_once_with(mocked_gitlab_api.project.id)
