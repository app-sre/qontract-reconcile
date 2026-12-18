from __future__ import annotations

import functools
import re
from abc import ABC
from datetime import datetime, timedelta
from itertools import groupby
from operator import attrgetter
from typing import TYPE_CHECKING

from croniter import croniter
from pydantic import ValidationError
from requests.exceptions import RequestException

from reconcile.aus import base as aus
from reconcile.aus.metrics import (
    AUSClusterVersionRemainingSoakDaysGauge,
    AUSControlPlaneUpgradePrecheckFailuresGauge,
    AUSControlPlaneUpgradePrecheckFailureTimestampGauge,
    AUSOrganizationVersionDataGauge,
)
from reconcile.utils import metrics
from reconcile.utils.datetime_util import utc_now
from reconcile.utils.ocm import (
    OCM_PRODUCT_OSD,
    OCM_PRODUCT_ROSA,
)
from reconcile.utils.ocm.search_filters import Filter
from reconcile.utils.ocm.service_log import get_service_logs_for_cluster_uuid
from reconcile.utils.ocm_base_client import init_ocm_base_client_for_org

if TYPE_CHECKING:
    from collections.abc import Iterable

    from reconcile.aus.cluster_version_data import VersionData
    from reconcile.aus.models import OrganizationUpgradeSpec
    from reconcile.utils.ocm.base import OCMClusterServiceLog
    from reconcile.utils.ocm_base_client import OCMBaseClient

QONTRACT_INTEGRATION = "ocm-upgrade-scheduler"
SUPPORTED_OCM_PRODUCTS = [OCM_PRODUCT_OSD, OCM_PRODUCT_ROSA]

CONTROL_PLANE_UPGRADE = "Control Plane upgrade maintenance"
CONTROL_PLANE_FAILURE = f"{CONTROL_PLANE_UPGRADE} failed"
CONTROL_PLANE_COMPLETE = f"{CONTROL_PLANE_UPGRADE} completed"
CONTROL_PLANE_TERMINAL_EVENTS = {
    CONTROL_PLANE_FAILURE,
    f"{CONTROL_PLANE_UPGRADE} cancelled",
    CONTROL_PLANE_COMPLETE,
}
CONTROL_PLANE_SCHEDULE_EVENTS = {
    f"{CONTROL_PLANE_UPGRADE} scheduled",
    f"{CONTROL_PLANE_UPGRADE} rescheduled",
}
CONTROL_PLANE_BEGIN = f"{CONTROL_PLANE_UPGRADE} beginning"
SCHEDULED_VERSION = re.compile(r"\bversion '([^']+)'")
PRECHECK_FAILURE_LOOKBACK = timedelta(days=7)


def control_plane_precheck_failures(
    logs: Iterable[OCMClusterServiceLog], since: datetime
) -> list[tuple[datetime, str]]:
    """Find distinct precheck failures since the latest successful upgrade."""
    ordered = sorted(
        {log.id: log for log in logs}.values(), key=attrgetter("timestamp", "id")
    )
    failures: list[tuple[datetime, str]] = []
    began = False
    target = "unknown"
    for timestamp, tied in groupby(ordered, key=attrgetter("timestamp")):
        events = list(tied)
        summaries = {log.summary for log in events}
        if schedule := next(
            (log for log in events if log.summary in CONTROL_PLANE_SCHEDULE_EVENTS),
            None,
        ):
            version = SCHEDULED_VERSION.search(schedule.description)
            target = version[1] if version else "unknown"
            began = False
        beginning = CONTROL_PLANE_BEGIN in summaries
        if CONTROL_PLANE_COMPLETE in summaries:
            failures.clear()
        if not (began or beginning) and timestamp >= since:
            failures.extend(
                (timestamp, target)
                for log in events
                if log.summary == CONTROL_PLANE_FAILURE
            )
        if summaries & CONTROL_PLANE_TERMINAL_EVENTS:
            began = False
            target = "unknown"
        # OCM timestamps are only second-granular. Keep a tied beginning for
        # later events, even when this group also ended another attempt.
        began |= beginning
    return failures


class OCMClusterUpgradeSchedulerIntegration(
    aus.AdvancedUpgradeSchedulerBaseIntegration, ABC
):
    """
    This flavor of upgrade scheduler has been made abstract to indicate that it
    should not be used directly anymore until its code is removed.
    """

    @property
    def name(self) -> str:
        return QONTRACT_INTEGRATION

    def process_upgrade_policies_in_org(
        self, dry_run: bool, org_upgrade_spec: OrganizationUpgradeSpec
    ) -> None:
        with init_ocm_base_client_for_org(
            org_upgrade_spec.org, self.secret_reader
        ) as ocm_api:
            current_state = aus.fetch_current_state(
                ocm_api=ocm_api,
                org_upgrade_spec=org_upgrade_spec,
            )

            # expose version data metrics for the current organization
            # this does not include inherited version data from other
            # organizations, so that aggregations in prometheus can be more
            # flexible
            self.expose_version_data_metrics(
                ocm_env=org_upgrade_spec.org.environment.name,
                org_id=org_upgrade_spec.org.org_id,
                version_data=aus.get_version_data_map(
                    dry_run=True,
                    org_upgrade_spec=org_upgrade_spec,
                    integration=self.name,
                    inherit_version_data=False,
                ).get(
                    org_upgrade_spec.org.environment.name, org_upgrade_spec.org.org_id
                ),
            )

            version_data = aus.get_version_data_map(
                dry_run=dry_run,
                org_upgrade_spec=org_upgrade_spec,
                integration=self.name,
            ).get(org_upgrade_spec.org.environment.name, org_upgrade_spec.org.org_id)
            self.expose_remaining_soak_day_metrics(
                org_upgrade_spec=org_upgrade_spec,
                version_data=version_data,
                current_state=current_state,
                metrics_builder=functools.partial(
                    AUSClusterVersionRemainingSoakDaysGauge,
                    integration=self.name,
                    ocm_env=org_upgrade_spec.org.environment.name,
                ),
            )

            diff_result = aus.calculate_diff(
                current_state,
                org_upgrade_spec,
                ocm_api,
                version_data,
                integration=self.name,
            )

            aus.act(
                dry_run,
                diff_result.upgrade_policies,
                ocm_api,
                self.params.rosa_role_upgrade_handler_params,
                self.secret_reader,
            )

            aus.act_channel_switches(
                dry_run,
                diff_result.channel_switches,
                ocm_api,
                ocm_env=org_upgrade_spec.org.environment.name,
                integration=self.name,
            )

            self.expose_control_plane_precheck_failures(ocm_api, org_upgrade_spec)

    def expose_control_plane_precheck_failures(
        self, ocm_api: OCMBaseClient, org_upgrade_spec: OrganizationUpgradeSpec
    ) -> None:
        now = utc_now()
        since = now - PRECHECK_FAILURE_LOOKBACK
        errors = []
        for spec in org_upgrade_spec.specs:
            if not spec.cluster.is_rosa_hypershift():
                continue
            maintenance_window = croniter(
                spec.upgrade_policy.schedule, now, day_or=False
            ).get_prev(datetime)
            # Prechecks run at the scheduled start. Limit history reads to
            # clusters whose maintenance window has recently opened.
            if now - maintenance_window > aus.UPGRADE_SCHEDULING_WINDOW:
                continue
            try:
                failures = control_plane_precheck_failures(
                    get_service_logs_for_cluster_uuid(
                        ocm_api,
                        spec.cluster_uuid,
                        Filter()
                        .eq("service_name", "ClusterService")
                        .like("summary", f"{CONTROL_PLANE_UPGRADE}%")
                        .after(
                            "created_at",
                            since - aus.UPGRADE_SCHEDULING_WINDOW,
                        ),
                    ),
                    since,
                )
            except (RequestException, ValidationError) as exc:
                errors.append(f"Reading upgrade history for {spec.name}: {exc}")
                continue
            failure_count = AUSControlPlaneUpgradePrecheckFailuresGauge(
                integration=self.name,
                ocm_env=org_upgrade_spec.org.environment.name,
                org_id=org_upgrade_spec.org.org_id,
                cluster_uuid=spec.cluster_uuid,
                cluster_name=spec.name,
                subscription_id=spec.cluster.subscription.id,
            )
            metrics.set_gauge(failure_count, len(failures))
            if failures:
                timestamp, version = failures[-1]
                metrics.set_gauge(
                    AUSControlPlaneUpgradePrecheckFailureTimestampGauge(
                        **failure_count.model_dump(),
                        target_version=version,
                    ),
                    timestamp.timestamp(),
                )
        if errors:
            raise aus.ReconcileError(errors)

    def expose_version_data_metrics(
        self,
        ocm_env: str,
        org_id: str,
        version_data: VersionData,
    ) -> None:
        for version, version_history in version_data.versions.items():
            for workload, workload_history in version_history.workloads.items():
                metrics.set_gauge(
                    AUSOrganizationVersionDataGauge(
                        integration=self.name,
                        ocm_env=ocm_env,
                        org_id=org_id,
                        version=version,
                        workload=workload,
                    ),
                    workload_history.soak_days,
                )
