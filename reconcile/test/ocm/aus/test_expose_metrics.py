from __future__ import annotations

from datetime import (
    UTC,
    datetime,
    timedelta,
)
from typing import TYPE_CHECKING

import pytest

from reconcile.aus.advanced_upgrade_service import AdvancedUpgradeServiceIntegration
from reconcile.aus.base import (
    AdvancedUpgradeSchedulerBaseIntegrationParams,
    remaining_soak_day_metric_values_for_cluster,
)
from reconcile.aus.metrics import (
    UPGRADE_BLOCKED_METRIC_VALUE,
    UPGRADE_LONG_RUNNING_METRIC_VALUE,
    UPGRADE_SCHEDULED_METRIC_VALUE,
    UPGRADE_STARTED_METRIC_VALUE,
    AUSClusterUpgradePolicyInfoMetric,
    AUSControlPlaneUpgradePrecheckFailuresGauge,
    AUSControlPlaneUpgradePrecheckFailureTimestampGauge,
)
from reconcile.aus.models import NodePoolSpec, OrganizationUpgradeSpec
from reconcile.aus.ocm_upgrade_scheduler import control_plane_precheck_failures
from reconcile.test.ocm.aus.fixtures import (
    build_cluster_health,
    build_cluster_upgrade_policy,
    build_cluster_upgrade_spec,
    build_node_pool_upgrade_policy,
    build_organization,
    build_organization_upgrade_spec,
    build_upgrade_policy,
)
from reconcile.test.ocm.fixtures import build_ocm_cluster
from reconcile.utils.ocm.base import OCMClusterServiceLog, OCMServiceLogSeverity

if TYPE_CHECKING:
    from pytest_mock import MockFixture


def _control_plane_log(
    event: str, timestamp: datetime, description: str = "Upgrade failed"
) -> OCMClusterServiceLog:
    return OCMClusterServiceLog(
        id=f"{event}-{timestamp.isoformat()}",
        href=f"/{event}",
        event_stream_id=event,
        username="",
        cluster_id="cluster-id",
        cluster_uuid="cluster-uuid",
        service_name="ClusterService",
        summary=f"Control Plane upgrade maintenance {event}",
        description=description,
        severity=OCMServiceLogSeverity.Low,
        timestamp=timestamp,
    )


@pytest.mark.parametrize(
    ("outcome", "began", "expected_version"),
    [
        ("failed", False, "5.0.6"),
        ("failed", True, None),
        ("completed", True, None),
        ("cancelled", False, None),
    ],
)
def test_control_plane_precheck_failure(
    outcome: str, began: bool, expected_version: str | None
) -> None:
    window = datetime(2026, 12, 16, 14, tzinfo=UTC)
    finished_at = window + timedelta(minutes=3)
    logs = [
        _control_plane_log(outcome, finished_at),
        _control_plane_log(
            "scheduled",
            window - timedelta(hours=1),
            "Cluster is scheduled for control plane upgrade maintenance "
            "to version '5.0.6' on 2026-12-16 at 14:00 UTC",
        ),
    ]
    if began:
        logs.append(_control_plane_log("beginning", window + timedelta(minutes=1)))

    expected = [(finished_at, expected_version)] if expected_version else []
    assert control_plane_precheck_failures(logs, window) == expected
    assert control_plane_precheck_failures(logs, window + timedelta(hours=1)) == []


def test_control_plane_precheck_failure_missing_scheduling_log() -> None:
    window = datetime(2026, 12, 16, 14, tzinfo=UTC)
    failed_at = window + timedelta(minutes=3)
    assert control_plane_precheck_failures(
        [_control_plane_log("failed", failed_at)], window
    ) == [(failed_at, "unknown")]


@pytest.mark.parametrize("terminal", ["failed", "completed", "cancelled"])
def test_control_plane_precheck_failure_retains_tied_beginning(terminal: str) -> None:
    since = datetime(2026, 12, 16, 14, tzinfo=UTC)
    started_at = since + timedelta(minutes=3)
    logs = [
        _control_plane_log("scheduled", since, "To version '5.0.6'"),
        _control_plane_log(terminal, started_at),
        _control_plane_log("beginning", started_at),
        _control_plane_log("failed", started_at + timedelta(minutes=1)),
    ]
    assert control_plane_precheck_failures(logs, since) == []
    assert control_plane_precheck_failures(reversed(logs), since) == []


def test_control_plane_precheck_failures_deduplicate_and_reset_on_success() -> None:
    since = datetime(2026, 12, 12, 14, tzinfo=UTC)
    logs = [
        _control_plane_log("failed", since - timedelta(minutes=1)),
        _control_plane_log("failed", since),
        _control_plane_log("completed", since + timedelta(days=1)),
    ]
    expected = []
    for day, version in enumerate(("5.0.4", "5.0.5", "5.0.6"), start=2):
        failed_at = since + timedelta(days=day)
        failure = _control_plane_log("failed", failed_at)
        logs.extend([
            _control_plane_log(
                "scheduled", failed_at - timedelta(hours=1), f"To version '{version}'"
            ),
            failure,
            failure,
        ])
        expected.append((failed_at, version))
    assert control_plane_precheck_failures(logs, since) == expected


def test_expose_control_plane_precheck_failure(mocker: MockFixture) -> None:
    scheduler = "reconcile.aus.ocm_upgrade_scheduler"
    window = datetime(2026, 12, 16, 14, tzinfo=UTC)
    failed_at = window + timedelta(minutes=3)
    mocker.patch(f"{scheduler}.utc_now", return_value=window + timedelta(minutes=10))
    service_logs = mocker.patch(
        f"{scheduler}.get_service_logs_for_cluster_uuid",
        return_value=[
            _control_plane_log(
                "scheduled", window - timedelta(hours=1), "To version '5.0.6'"
            ),
            _control_plane_log("failed", failed_at),
        ],
    )
    set_gauge = mocker.patch(f"{scheduler}.metrics.set_gauge")
    org = build_organization()
    hcp = build_cluster_upgrade_spec(name="stage", org=org, hypershift=True)
    hcp.upgrade_policy.schedule = "0 14 * * 1-5"
    classic = build_cluster_upgrade_spec(name="classic", org=org)
    classic.upgrade_policy.schedule = hcp.upgrade_policy.schedule
    outside_window = build_cluster_upgrade_spec(name="later", org=org, hypershift=True)
    outside_window.upgrade_policy.schedule = "0 16 * * 1-5"
    ocm_api = mocker.Mock()
    integration = mocker.Mock(spec=AdvancedUpgradeServiceIntegration)
    integration.name = "advanced-upgrade-scheduler"
    AdvancedUpgradeServiceIntegration.expose_control_plane_precheck_failures(
        integration,
        ocm_api,
        OrganizationUpgradeSpec(org=org, specs=[classic, hcp, outside_window]),
    )
    service_logs.assert_called_once()
    assert service_logs.call_args.args[:2] == (ocm_api, hcp.cluster_uuid)
    assert (
        "Control Plane upgrade maintenance%" in service_logs.call_args.args[2].render()
    )
    assert set_gauge.call_count == 2
    set_gauge.assert_any_call(
        AUSControlPlaneUpgradePrecheckFailuresGauge(
            integration=integration.name,
            ocm_env=org.environment.name,
            org_id=org.org_id,
            cluster_uuid=hcp.cluster_uuid,
            cluster_name=hcp.name,
            subscription_id=hcp.cluster.subscription.id,
        ),
        1,
    )
    set_gauge.assert_any_call(
        AUSControlPlaneUpgradePrecheckFailureTimestampGauge(
            integration=integration.name,
            ocm_env=org.environment.name,
            org_id=org.org_id,
            cluster_uuid=hcp.cluster_uuid,
            cluster_name=hcp.name,
            subscription_id=hcp.cluster.subscription.id,
            target_version="5.0.6",
        ),
        failed_at.timestamp(),
    )


def test_remaining_soak_day_metric_values_for_cluster_skip_early_ready() -> None:
    """
    Test that ready versions are skipped in metric reporting if there is a later
    version that is not ready.
    """
    assert remaining_soak_day_metric_values_for_cluster(
        spec=build_cluster_upgrade_spec(
            name="cluster1",
            current_version="4.13.0",
            available_upgrades=["4.13.10", "4.13.11"],
            soak_days=0,
        ),
        soaked_versions={},
        current_upgrade=None,
    ) == {"4.13.11": 0.0}


def test_remaining_soak_day_metric_values_for_cluster_skip_early_non_ready() -> None:
    """
    Test that still soaking versions are skipped in metric reporting if there is
    a later version that is not ready.
    """
    assert remaining_soak_day_metric_values_for_cluster(
        spec=build_cluster_upgrade_spec(
            name="cluster1",
            current_version="4.13.0",
            available_upgrades=["4.13.10", "4.13.11"],
            soak_days=2,
        ),
        soaked_versions={"4.13.10": 1.8, "4.13.11": 2.0},
        current_upgrade=None,
    ) == {"4.13.11": 0.0}


def test_remaining_soak_day_metric_values_for_cluster_skip_early_mixed() -> None:
    """
    Test that still soaking versions and soakey versions are skipped in metric
    reporting if there is a later version that is not ready.
    """
    assert remaining_soak_day_metric_values_for_cluster(
        spec=build_cluster_upgrade_spec(
            name="cluster1",
            current_version="4.13.0",
            available_upgrades=["4.13.9", "4.13.10", "4.13.11"],
            soak_days=2,
        ),
        soaked_versions={"4.13.9": 2.0, "4.13.10": 1.8, "4.13.11": 2.0},
        current_upgrade=None,
    ) == {"4.13.11": 0.0}


def test_remaining_soak_day_metric_values_for_cluster_blocked_versions() -> None:
    """
    Test that blocked versions are reported as blocked
    """
    assert remaining_soak_day_metric_values_for_cluster(
        spec=build_cluster_upgrade_spec(
            name="cluster1",
            current_version="4.13.0",
            available_upgrades=["4.14.0-rc.1", "4.14.0"],
            soak_days=0,
            blocked_versions=[r"^.*-rc\..*$"],
        ),
        soaked_versions={},
        current_upgrade=None,
    ) == {
        "4.14.0-rc.1": UPGRADE_BLOCKED_METRIC_VALUE,
        "4.14.0": 0.0,
    }


def test_remaining_soak_day_metric_values_for_cluster_blocked_versions_and_skip_early_ready() -> (
    None
):
    """
    Test that blocked versions are reported as blocked and do not interfere with
    skipping ready early versions.
    """
    assert remaining_soak_day_metric_values_for_cluster(
        spec=build_cluster_upgrade_spec(
            name="cluster1",
            current_version="4.13.0",
            available_upgrades=["4.13.11", "4.14.0-rc.1", "4.14.0"],
            soak_days=0,
            blocked_versions=[r"^.*-rc\..*$"],
        ),
        soaked_versions={},
        current_upgrade=None,
    ) == {
        "4.14.0-rc.1": UPGRADE_BLOCKED_METRIC_VALUE,
        "4.14.0": 0.0,
    }


def test_remaining_soak_day_metric_values_for_cluster_blocked_version_currently_upgrading() -> (
    None
):
    """
    Test that blocked versions are still reporting as currently upgrading if an upgrade
    has been scheduled
    """
    spec = build_cluster_upgrade_spec(
        name="cluster1",
        current_version="4.13.0",
        available_upgrades=["4.13.11", "4.14.0-rc.1", "4.14.0"],
        soak_days=0,
        blocked_versions=[r"^.*-rc\..*$"],
    )
    assert remaining_soak_day_metric_values_for_cluster(
        spec=spec,
        soaked_versions={},
        current_upgrade=build_cluster_upgrade_policy(
            cluster=spec.cluster,
            version="4.14.0-rc.1",
            state="scheduled",
        ),
    ) == {
        "4.14.0-rc.1": UPGRADE_SCHEDULED_METRIC_VALUE,
        "4.14.0": 0.0,
    }


def test_remaining_soak_day_metric_values_for_cluster_currently_upgrading() -> None:
    """
    Test that a version that is currently being target of an upgrade, is reported correctly together with upcoming
    upgrades.
    """
    spec = build_cluster_upgrade_spec(
        name="cluster1",
        current_version="4.13.0",
        available_upgrades=["4.13.11", "4.14.0"],
        soak_days=0,
    )
    assert remaining_soak_day_metric_values_for_cluster(
        spec=spec,
        soaked_versions={},
        current_upgrade=build_cluster_upgrade_policy(
            cluster=spec.cluster,
            version="4.13.11",
            state="started",
        ),
    ) == {
        "4.13.11": UPGRADE_STARTED_METRIC_VALUE,
        "4.14.0": 0.0,
    }


def test_remaining_soak_day_metric_values_for_cluster_currently_scheduled() -> None:
    """
    Test that a version that is currently being scheduled for upgrade, is reported correctly together with
    other ready future versions.
    """
    spec = build_cluster_upgrade_spec(
        name="cluster1",
        current_version="4.13.0",
        available_upgrades=["4.13.11", "4.14.0"],
        soak_days=0,
    )
    assert remaining_soak_day_metric_values_for_cluster(
        spec=spec,
        soaked_versions={},
        current_upgrade=build_cluster_upgrade_policy(
            cluster=spec.cluster,
            version="4.13.11",
            state="scheduled",
        ),
    ) == {
        "4.13.11": UPGRADE_SCHEDULED_METRIC_VALUE,
        "4.14.0": 0.0,
    }


def test_remaining_soak_day_metric_values_for_cluster_currently_scheduled_skip_earlier() -> (
    None
):
    """
    Test that earlier versions from the one that is currently target of a scheduled
    upgrade, are skipped in metric reporting.
    """
    spec = build_cluster_upgrade_spec(
        name="cluster1",
        current_version="4.13.0",
        available_upgrades=["4.13.11", "4.14.0"],
        soak_days=0,
    )
    assert remaining_soak_day_metric_values_for_cluster(
        spec=spec,
        soaked_versions={},
        current_upgrade=build_cluster_upgrade_policy(
            cluster=spec.cluster,
            version="4.14.0",
            state="scheduled",
        ),
    ) == {"4.14.0": UPGRADE_SCHEDULED_METRIC_VALUE}


def test_remaining_soak_day_metric_values_for_cluster_currently_upgrading_skip_earlier() -> (
    None
):
    """
    Test that earlier versions from the one that is currently target of an
    upgrade, are skipped in metric reporting.
    """
    spec = build_cluster_upgrade_spec(
        name="cluster1",
        current_version="4.13.0",
        available_upgrades=["4.13.11", "4.14.0"],
        soak_days=0,
    )
    assert remaining_soak_day_metric_values_for_cluster(
        spec=spec,
        soaked_versions={},
        current_upgrade=build_cluster_upgrade_policy(
            cluster=spec.cluster,
            version="4.14.0",
            state="started",
        ),
    ) == {"4.14.0": UPGRADE_STARTED_METRIC_VALUE}


def test_remaining_soak_day_metric_values_for_cluster_long_running_upgrade() -> None:
    """
    Test that an upgrade running for more than 6h is reported as a long running upgrade.
    """
    spec = build_cluster_upgrade_spec(
        name="cluster1",
        current_version="4.13.0",
        available_upgrades=["4.13.11"],
        soak_days=0,
    )
    assert remaining_soak_day_metric_values_for_cluster(
        spec=spec,
        soaked_versions={},
        current_upgrade=build_cluster_upgrade_policy(
            cluster=spec.cluster,
            version="4.13.11",
            state="started",
            next_run=datetime.now(tz=UTC) - timedelta(hours=7),
        ),
    ) == {"4.13.11": UPGRADE_LONG_RUNNING_METRIC_VALUE}


def test_remaining_soak_day_metric_values_for_cluster_not_filtering() -> None:
    spec = build_cluster_upgrade_spec(
        name="cluster1",
        current_version="4.13.0",
        available_upgrades=["4.13.11", "4.13.12", "4.14.1"],
        soak_days=2,
        blocked_versions=[r"^4\.14\..*$"],
    )
    assert remaining_soak_day_metric_values_for_cluster(
        spec=spec,
        soaked_versions={"4.13.11": 2.0},
        current_upgrade=None,
    ) == {
        "4.13.11": 0.0,
        "4.13.12": 2.0,
        "4.14.1": UPGRADE_BLOCKED_METRIC_VALUE,
    }


def test_remaining_soak_day_metric_values_for_hypershift_node_pool() -> None:
    spec = build_cluster_upgrade_spec(
        name="cluster1",
        current_version="4.13.0",
        available_upgrades=[],
        soak_days=0,
        hypershift=True,
        node_pools=[NodePoolSpec(id="np1", version="4.12.0")],
    )
    node_pool_upgrade = build_node_pool_upgrade_policy(
        cluster=spec.cluster,
        node_pool_id="np1",
        version="4.13.0",
        state="scheduled",
    )
    assert remaining_soak_day_metric_values_for_cluster(
        spec=spec,
        soaked_versions={"4.13.0": 0},
        current_upgrade=node_pool_upgrade,
    ) == {
        "4.13.0": UPGRADE_SCHEDULED_METRIC_VALUE,
    }


def test_expose_org_upgrade_spec_metrics_for_hypershift_node_pool(
    mocker: MockFixture,
) -> None:
    mock_metrics = mocker.patch("reconcile.aus.base.metrics")
    org_id = "org-1"
    org = build_organization(org_id=org_id)
    ocm_env = "env"
    integration = AdvancedUpgradeServiceIntegration(
        AdvancedUpgradeSchedulerBaseIntegrationParams(
            ocm_environment=ocm_env,
            ocm_organization_ids={org_id},
        )
    )
    cluster_name = "cluster-1"
    cluster = build_ocm_cluster(
        name=cluster_name,
        version="4.12.17",
        available_upgrades=["4.12.19"],
        hypershift=True,
    )
    upgrade_policy = build_upgrade_policy(
        workloads=["workload1"], soak_days=0, mutexes=["mutex1"]
    )
    health = build_cluster_health()
    node_pool = NodePoolSpec(id="np", version="4.12.16")
    upgrade_spec = build_organization_upgrade_spec(
        specs=[(cluster, upgrade_policy, health, [node_pool])],
        org=org,
    )
    expected_aus_cluster_upgrade_policy_info_metric = AUSClusterUpgradePolicyInfoMetric(
        integration="advanced-upgrade-scheduler",
        ocm_env=ocm_env,
        cluster_uuid=cluster.external_id,
        org_id=org_id,
        org_name=org.name,
        channel=cluster.channel,
        current_version="4.12.16",
        cluster_name=cluster_name,
        schedule=upgrade_policy.schedule,
        sector="",
        mutexes=",".join(upgrade_policy.conditions.mutexes or []),
        soak_days="0",
        workloads="workload1",
        product=cluster.product.id,
        hypershift=True,
    )

    integration.expose_org_upgrade_spec_metrics(ocm_env, upgrade_spec)

    mock_metrics.set_info.assert_called_once_with(
        expected_aus_cluster_upgrade_policy_info_metric
    )
