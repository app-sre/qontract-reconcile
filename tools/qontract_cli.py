#!/usr/bin/env python3
# ruff: file-ignore[import-outside-top-level] - `import` should be at the top-level of a file

from __future__ import annotations

import base64
import json
import logging
import os
import re
import sys
import tempfile
import textwrap
from collections import defaultdict
from datetime import (
    timedelta,
)
from operator import itemgetter
from pathlib import Path
from textwrap import dedent
from typing import TYPE_CHECKING, Any, Literal, cast

import boto3
import click
import click.core
import requests
import yaml
from botocore.exceptions import ClientError
from gitlab.const import PipelineStatus
from pydantic import ValidationError
from rich import box
from rich import print as rich_print
from rich.console import Console, Group
from rich.prompt import Confirm
from rich.table import Table
from rich.tree import Tree

import reconcile.aus.base as aus
import reconcile.change_owners.change_log_tracking as cl
import reconcile.openshift_base as ob
import reconcile.openshift_resources_base as orb
import reconcile.prometheus_rules_tester.integration as ptr
import reconcile.terraform_resources as tfr
import reconcile.terraform_users as tfu
import reconcile.terraform_vpc_peerings as tfvpc
from reconcile import queries
from reconcile.aus.base import (
    AbstractUpgradePolicy,
    AdvancedUpgradeSchedulerBaseIntegration,
    AdvancedUpgradeSchedulerBaseIntegrationParams,
    addon_upgrade_policy_soonest_next_run,
    init_addon_service_version,
)
from reconcile.aus.models import OrganizationUpgradeSpec
from reconcile.change_owners.bundle import NoOpFileDiffResolver
from reconcile.change_owners.change_log_tracking import (
    BUNDLE_DIFFS_OBJ,
    ChangeLog,
)
from reconcile.change_owners.change_owners import (
    fetch_change_type_processors,
    fetch_self_service_roles,
)
from reconcile.checkpoint import report_invalid_metadata
from reconcile.cli import (
    TERRAFORM_VERSION,
    TERRAFORM_VERSION_REGEX,
    cluster_name,
    config_file,
    namespace_name,
)
from reconcile.cli import (
    threaded as thread_pool_size,
)
from reconcile.gql_definitions.advanced_upgrade_service.aus_clusters import (
    query as aus_clusters_query,
)
from reconcile.gql_definitions.app_sre_tekton_access_revalidation.roles import (
    query as app_sre_tekton_access_revalidation_roles_query,
)
from reconcile.gql_definitions.common.clusters import ClusterSpecROSAV1
from reconcile.gql_definitions.external_resources.aws_accounts import (
    query as aws_accounts_query,
)
from reconcile.gql_definitions.glitchtip.glitchtip_instance import (
    query as glitchtip_instance_query,
)
from reconcile.gql_definitions.glitchtip.glitchtip_project import (
    query as glitchtip_project_query,
)
from reconcile.gql_definitions.integrations import integrations as integrations_gql
from reconcile.gql_definitions.qontract_cli.roles import (
    PermissionGithubOrgTeamV1 as QontractCliPermissionGithubOrgTeam,
)
from reconcile.gql_definitions.qontract_cli.roles import (
    PermissionQuayOrgTeamV1 as QontractCliPermissionQuayOrgTeam,
)
from reconcile.gql_definitions.qontract_cli.roles import (
    RoleV1_UserV1 as QontractCliRoleUser,
)
from reconcile.gql_definitions.qontract_cli.roles import (
    SaasFileV2 as QontractCliSaasFile,
)
from reconcile.gql_definitions.qontract_cli.roles import (
    query as qontract_cli_roles_query,
)
from reconcile.jenkins_job_builder import init_jjb
from reconcile.slack_base import slackapi_from_queries
from reconcile.status_board import StatusBoardExporterIntegration
from reconcile.typed_queries.alerting_services_settings import get_alerting_services
from reconcile.typed_queries.app_interface_repo_url import get_app_interface_repo_url
from reconcile.typed_queries.app_interface_settings import get_app_interface_settings
from reconcile.typed_queries.app_interface_vault_settings import (
    get_app_interface_vault_settings,
)
from reconcile.typed_queries.app_quay_repos_escalation_policies import (
    get_apps_quay_repos_escalation_policies,
)
from reconcile.typed_queries.clusters import get_clusters
from reconcile.typed_queries.external_resources import get_settings as get_er_settings
from reconcile.typed_queries.openshift_resources import get_openshift_resources_settings
from reconcile.typed_queries.saas_files import get_saas_files
from reconcile.typed_queries.slo_documents import get_slo_documents
from reconcile.typed_queries.status_board import get_status_board
from reconcile.typed_queries.tekton_pipeline_providers import (
    get_tekton_pipeline_providers,
)
from reconcile.utils import (
    amtool,
    config,
    dnsutils,
    gql,
    promtool,
)
from reconcile.utils.aws_api import AWSApi
from reconcile.utils.aws_helper import get_account_uid_from_arn
from reconcile.utils.binary import (
    binary,
    binary_version,
)
from reconcile.utils.datetime_util import from_utc_iso_format, utc_now
from reconcile.utils.early_exit_cache import (
    CacheKey,
    CacheKeyWithDigest,
    CacheValue,
    EarlyExitCache,
)
from reconcile.utils.environ import environ
from reconcile.utils.external_resources import (
    PROVIDER_AWS,
    get_external_resource_specs,
    managed_external_resources,
)
from reconcile.utils.gitlab_api import (
    GitLabApi,
    MRState,
    MRStatus,
)
from reconcile.utils.glitchtip.client import GlitchtipClient
from reconcile.utils.gql import GqlApiSingleton
from reconcile.utils.jinja2.utils import Jinja2TemplateCache
from reconcile.utils.membershipsources.resolver import resolve_role_members
from reconcile.utils.mr.labels import (
    AVS,
    HOLD,
    PENDING_SELF_SERVICE_APPROVAL,
    SAAS_FILE_UPDATE,
    SELF_SERVICEABLE,
    SHOW_SELF_SERVICEABLE_IN_REVIEW_QUEUE,
    change_owner_label,
)
from reconcile.utils.oc import (
    OC_Map,
    OCLogMsg,
    find_active_list_token_dict,
)
from reconcile.utils.oc_connection_parameters import (
    resolve_automation_token,
)
from reconcile.utils.oc_map import (
    init_oc_map_from_clusters,
)
from reconcile.utils.ocm import OCM_PRODUCT_ROSA, OCMMap
from reconcile.utils.ocm.upgrades import get_upgrade_policies
from reconcile.utils.ocm_base_client import init_ocm_base_client
from reconcile.utils.output import print_output
from reconcile.utils.rest_api_base import BearerTokenAuth
from reconcile.utils.saasherder.models import TargetSpec
from reconcile.utils.saasherder.saasherder import SaasHerder
from reconcile.utils.secret_reader import (
    SecretReader,
    SecretReaderBase,
    create_secret_reader,
)
from reconcile.utils.semver_helper import parse_semver
from reconcile.utils.state import StateInaccessibleError, init_state
from reconcile.utils.terraform_client import TerraformClient as Terraform
from tools import rotate_erv2_cloudwatch_keys as cloudwatch_rotation
from tools.app_sre_tekton_access_reporter import TektonRole, TektonUser
from tools.cli_commands.cost_report.aws import AwsCostReportCommand
from tools.cli_commands.cost_report.openshift import OpenShiftCostReportCommand
from tools.cli_commands.cost_report.openshift_cost_optimization import (
    OpenShiftCostOptimizationReportCommand,
)
from tools.cli_commands.erv2 import (
    Erv2Cli,
    TerraformCli,
    progress_spinner,
    task,
)
from tools.cli_commands.gpg_encrypt import (
    GPGEncryptCommand,
    GPGEncryptCommandData,
)
from tools.cli_commands.rds_eol import (
    DEFAULT_RDS_EOL_URL,
    build_eol_lookup,
    build_next_version_lookup,
    load_rds_eol_data,
    rds_version_fields,
)
from tools.cli_commands.slack_webhooks import (
    SlackWebhookSyncCommand,
    SlackWebhookSyncError,
)
from tools.cli_commands.systems_and_tools import get_systems_and_tools_inventory
from tools.sre_checkpoints import (
    full_name,
    get_latest_sre_checkpoints,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from mypy_boto3_s3.type_defs import CopySourceTypeDef

    from reconcile.gql_definitions.fragments.aus_organization import AUSOCMOrganization
    from reconcile.utils.external_resource_spec import ExternalResourceSpec
    from reconcile.utils.glitchtip.models import Project, ProjectStatistics
    from reconcile.utils.jjb_client import JJB


def output(function: Callable) -> Callable:
    function = click.option(
        "--output",
        "-o",
        help="output type",
        default="table",
        type=click.Choice(["table", "md", "json", "yaml"]),
    )(function)
    return function


def sort(function: Callable) -> Callable:
    function = click.option(
        "--sort", "-s", help="sort output", default=True, type=bool
    )(function)
    return function


def to_string(function: Callable) -> Callable:
    function = click.option(
        "--to-string", help="stringify output", default=False, type=bool
    )(function)
    return function


@click.group()
@config_file
@click.pass_context
def root(ctx: click.Context, configfile: str) -> None:
    ctx.ensure_object(dict)
    config.init_from_toml(configfile)
    gql.init_from_config()


@root.result_callback()
def exit_cli(ctx: click.Context, configfile: str) -> None:
    GqlApiSingleton.close()


@root.group()
@output
@sort
@to_string
@click.pass_context
def get(ctx: click.Context, output: str, sort: bool, to_string: bool) -> None:
    ctx.obj["options"] = {
        "output": output,
        "sort": sort,
        "to_string": to_string,
    }


@root.group()
@output
@click.pass_context
def describe(ctx: click.Context, output: str) -> None:
    ctx.obj["options"] = {
        "output": output,
    }


@root.command("sync-slack-webhooks")
@click.argument(
    "dump_file",
    type=click.Path(exists=True, dir_okay=False),
)
@click.option(
    "--workspace",
    required=True,
    help="Slack workspace name from app-interface.",
)
@click.option(
    "--dry-run/--no-dry-run",
    default=True,
    help="Plan or synchronize every configured incoming-webhook target.",
)
def sync_slack_webhooks(dump_file: str, workspace: str, dry_run: bool) -> None:
    """Synchronize Slack incoming-webhook URLs from a private browser dump."""
    try:
        SlackWebhookSyncCommand(
            workspace=workspace,
            query_func=gql.get_api().query,
            vault_address=config.get_config()["vault"]["server"],
        ).execute(dump_file=Path(dump_file), dry_run=dry_run)
    except SlackWebhookSyncError as e:
        print(e)
        raise SystemExit(1) from e


@get.command()
@click.pass_context
def settings(ctx: click.Context) -> None:
    settings = get_app_interface_settings().model_dump(by_alias=True)
    columns = ["vault", "kubeBinary", "mergeRequestGateway"]
    print_output(ctx.obj["options"], [settings], columns)


@get.command()
@click.argument("name", default="")
@click.pass_context
def aws_accounts(ctx: click.Context, name: str) -> None:
    accounts = queries.get_aws_accounts(name=name)
    if not accounts:
        print("no aws accounts found")
        sys.exit(1)
    columns = ["name", "consoleUrl"]
    print_output(ctx.obj["options"], accounts, columns)


@get.command()
@click.argument("name", default="")
@click.pass_context
def clusters(ctx: click.Context, name: str) -> None:
    clusters = queries.get_clusters()
    if name:
        clusters = [c for c in clusters if c["name"] == name]

    for c in clusters:
        jh = c.get("jumpHost")
        if jh:
            c["sshuttle"] = f"sshuttle -r {jh['hostname']} {c['network']['vpc']}"
        prometheus_url = c.get("prometheusUrl")
        if prometheus_url:
            c["thanosQuerierUrl"] = prometheus_url.replace(
                "prometheus", "thanos-querier", 1
            )

    columns = ["name", "consoleUrl", "prometheusUrl", "thanosQuerierUrl", "sshuttle"]
    print_output(ctx.obj["options"], clusters, columns)


@get.command()
@click.argument("name", default="")
@click.pass_context
def cluster_upgrades(ctx: click.Context, name: str) -> None:
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)

    clusters = queries.get_clusters()

    clusters_ocm = [c for c in clusters if c.get("ocm") is not None and c.get("auth")]

    ocm_map = OCMMap(clusters=clusters_ocm, secret_reader=secret_reader)

    clusters_data = []
    for c in clusters:
        if name and c["name"] != name:
            continue

        if not c.get("spec"):
            continue

        data = {
            "name": c["name"],
            "id": c["spec"]["id"],
            "external_id": c["spec"].get("external_id"),
        }

        upgrade_policy = c["upgradePolicy"]

        if upgrade_policy:
            data["upgradePolicy"] = upgrade_policy.get("schedule_type")

        if data.get("upgradePolicy") == "automatic":
            data["schedule"] = c["upgradePolicy"]["schedule"]
            ocm = ocm_map.get(c["name"])
            upgrade_policy = get_upgrade_policies(ocm.ocm_api, c["spec"]["id"])
            if upgrade_policy and len(upgrade_policy) > 0:
                next_run = upgrade_policy[0].get("next_run")
                if next_run:
                    data["next_run"] = next_run
        else:
            data["upgradePolicy"] = "manual"

        clusters_data.append(data)

    columns = ["name", "upgradePolicy", "schedule", "next_run"]

    print_output(ctx.obj["options"], clusters_data, columns)


@get.command()
@environ(["APP_INTERFACE_STATE_BUCKET", "APP_INTERFACE_STATE_BUCKET_ACCOUNT"])
@click.pass_context
def version_history(ctx: click.Context) -> None:
    import reconcile.aus.ocm_upgrade_scheduler as ous

    clusters = aus_clusters_query(query_func=gql.get_api().query).clusters or []
    orgs = {
        c.ocm.org_id: OrganizationUpgradeSpec(org=c.ocm, specs=[])
        for c in clusters
        if c.ocm and c.upgrade_policy
    }

    results = []
    for org_spec in orgs.values():
        version_data = aus.get_version_data_map(
            dry_run=True,
            org_upgrade_spec=org_spec,
            integration=ous.QONTRACT_INTEGRATION,
        ).get(org_spec.org.environment.name, org_spec.org.org_id)
        for version, version_history in version_data.versions.items():
            if not version:
                continue
            for workload, workload_data in version_history.workloads.items():
                item = {
                    "ocm": f"{org_spec.org.environment.name}/{org_spec.org.org_id}",
                    "version": parse_semver(version),
                    "workload": workload,
                    "soak_days": round(workload_data.soak_days, 2),
                    "clusters": ", ".join(workload_data.reporting),
                }
                results.append(item)
    columns = ["ocm", "version", "workload", "soak_days", "clusters"]
    ctx.obj["options"]["to_string"] = True
    print_output(ctx.obj["options"], results, columns)


def get_upgrade_policies_data(
    org_upgrade_specs: list[OrganizationUpgradeSpec],
    md_output: bool,
    integration: str,
    workload: str | None = None,
    show_only_soaking_upgrades: bool = False,
    by_workload: bool = False,
) -> list:
    if not org_upgrade_specs:
        return []

    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)

    results = []

    def soaking_str(
        soaking: dict[str, Any],
        upgrade_policy: AbstractUpgradePolicy | None,
        upgradeable_version: str | None,
    ) -> str:
        if upgrade_policy:
            upgrade_version = upgrade_policy.version
            upgrade_next_run = upgrade_policy.next_run
        else:
            upgrade_version = None
            upgrade_next_run = None
        upgrade_emoji = "💫"
        if upgrade_next_run:
            dt = from_utc_iso_format(upgrade_next_run)
            now = utc_now()
            if dt > now:
                upgrade_emoji = "⏰"
            hours_ago = (now - dt).total_seconds() / 3600
            if hours_ago > 6:  # 6 hours
                upgrade_emoji = f"💫 - started {hours_ago:.1f}h ago❗️"
        sorted_soaking = sorted(soaking.items(), key=lambda x: parse_semver(x[0]))
        if md_output:
            for i, data in enumerate(sorted_soaking):
                v, s = data
                if v == upgrade_version:
                    sorted_soaking[i] = (v, f"{s} {upgrade_emoji}")
                elif v == upgradeable_version:
                    sorted_soaking[i] = (v, f"{s} 🎉")
        return ", ".join([f"{v} ({s})" for v, s in sorted_soaking])

    for org_spec in org_upgrade_specs:
        ocm_api = init_ocm_base_client(org_spec.org.environment, secret_reader)
        current_state = aus.fetch_current_state(ocm_api, org_spec)

        version_data = aus.get_version_data_map(
            dry_run=True,
            org_upgrade_spec=org_spec,
            integration=integration,
        ).get(org_spec.org.environment.name, org_spec.org.org_id)

        for upgrade_spec in org_spec.specs:
            cluster = upgrade_spec.cluster
            item = {
                "ocm": org_spec.org.name,
                "cluster": cluster.name,
                "id": cluster.id,
                "api": cluster.api_url,
                "console": cluster.console_url,
                "domain": cluster.base_domain,
                "version": cluster.version.raw_id,
                "channel": cluster.version.channel_group,
                "schedule": upgrade_spec.upgrade_policy.schedule,
                "sector": upgrade_spec.upgrade_policy.conditions.sector or "",
                "soak_days": upgrade_spec.upgrade_policy.conditions.soak_days,
                "mutexes": ", ".join(
                    upgrade_spec.upgrade_policy.conditions.mutexes or []
                ),
            }

            if not upgrade_spec.upgrade_policy.workloads:
                results.append(item)
                continue

            upgrades = [
                u
                for u in cluster.available_upgrades()
                if not upgrade_spec.version_blocked(u)
            ]

            current = [c for c in current_state if c.cluster.name == cluster.name]
            upgrade_policy = None
            if current and current[0].schedule_type == "manual":
                upgrade_policy = current[0]

            sector = (
                org_spec.sectors.get(upgrade_spec.upgrade_policy.conditions.sector)
                if upgrade_spec.upgrade_policy.conditions.sector
                else None
            )
            upgradeable_version = aus.upgradeable_version(
                upgrade_spec, version_data, sector
            )

            workload_soaking_upgrades = {}
            for w in upgrade_spec.upgrade_policy.workloads:
                if not workload or workload == w:
                    s = aus.soaking_days(
                        version_data,
                        upgrades,
                        w,
                        show_only_soaking_upgrades,
                    )
                    workload_soaking_upgrades[w] = s

            if by_workload:
                for w, soaking in workload_soaking_upgrades.items():
                    i = item.copy()
                    i.update({
                        "workload": w,
                        "soaking_upgrades": soaking_str(
                            soaking, upgrade_policy, upgradeable_version
                        ),
                    })
                    results.append(i)
            else:
                workloads = sorted(upgrade_spec.upgrade_policy.workloads)
                w = ", ".join(workloads)
                soaking = {}
                for v in upgrades:
                    soaks = [s.get(v, 0) for s in workload_soaking_upgrades.values()]
                    min_soaks = min(soaks)
                    if not show_only_soaking_upgrades or min_soaks > 0:
                        soaking[v] = min_soaks
                item.update({
                    "workload": w,
                    "soaking_upgrades": soaking_str(
                        soaking, upgrade_policy, upgradeable_version
                    ),
                })
                results.append(item)

    return results


upgrade_policies_output_description = """
The data below shows upgrade information for each clusters:
* `version` is the current openshift version on the cluster
* `channel` is the OCM upgrade channel being tracked by the cluster
* `schedule` is the cron-formatted schedule for cluster upgrades
* `mutexes` are named locks a cluster needs to acquire in order to get upgraded.
Only one cluster can acquire a given mutex at a given time. A cluster needs to
acquire all its mutexes in order to get upgraded. Mutexes are held for the full
duration of the cluster upgrade.
* `soak_days` is the minimum number of days a given version must have been
running on other clusters with the same workload to be considered for an
upgrade.
* `workload` is a list of workload names that are running on the cluster
* `sector` is the name of the OCM sector the cluster is part of. Sector
dependencies are defined per OCM organization. A cluster can be upgraded to a
version only if all clusters running the same workloads in previous sectors
already run at least that version.
* `soaking_upgrades` lists all available upgrades available on the OCM channel
for that cluster. The number in parenthesis shows the number of days this
version has been running on other clusters with the same workloads. By
comparing with the `soak_days` columns, you can see when a version is close to
be upgraded to.
  * A 🎉 is displayed for versions which have soaked enough and are ready to be
upgraded to.
  * A ⏰ is displayed for versions scheduled to be upgraded to.
  * A 💫 is displayed for versions which are being upgraded to. Upgrades taking
more than 6 hours will be highlighted.
"""


@get.command()
@environ(["APP_INTERFACE_STATE_BUCKET", "APP_INTERFACE_STATE_BUCKET_ACCOUNT"])
@click.option("--cluster", default=None, help="cluster to display.")
@click.option("--workload", default=None, help="workload to display.")
@click.option(
    "--show-only-soaking-upgrades/--no-show-only-soaking-upgrades",
    default=False,
    help="show upgrades which are not currently soaking.",
)
@click.option(
    "--by-workload/--no-by-workload",
    default=False,
    help="show upgrades for each workload individually "
    "rather than grouping them for the whole cluster",
)
@click.pass_context
def cluster_upgrade_policies(
    ctx: click.Context,
    cluster: str | None = None,
    workload: str | None = None,
    show_only_soaking_upgrades: bool = False,
    by_workload: bool = False,
) -> None:
    print(
        "https://grafana.app-sre.devshift.net/d/ukLXCSwVz/aus-cluster-upgrade-overview"
    )


def inherit_version_data_text(org: AUSOCMOrganization) -> str:
    if not org.inherit_version_data:
        return ""
    inherited_orgs = [f"[{o.name}](#{o.name})" for o in org.inherit_version_data]
    return f"inheriting version data from {', '.join(inherited_orgs)}"


@get.command()
@click.pass_context
def ocm_fleet_upgrade_policies(ctx: click.Context) -> None:
    from reconcile.aus.ocm_upgrade_scheduler_org import (
        OCMClusterUpgradeSchedulerOrgIntegration,
    )

    generate_fleet_upgrade_policices_report(
        ctx,
        OCMClusterUpgradeSchedulerOrgIntegration(
            AdvancedUpgradeSchedulerBaseIntegrationParams()
        ),
    )


@get.command()
@click.option(
    "--ocm-env",
    help="The OCM environment AUS should operator on. If none is specified, all environments will be operated on.",
    required=False,
    envvar="AUS_OCM_ENV",
)
@click.option(
    "--ocm-org-ids",
    help="A comma seperated list of OCM organization IDs AUS should operator on. If none is specified, all organizations are considered.",
    required=False,
    envvar="AUS_OCM_ORG_IDS",
)
@click.option(
    "--ignore-sts-clusters",
    is_flag=True,
    default=bool(os.environ.get("IGNORE_STS_CLUSTERS")),
    help="Ignore STS clusters",
)
@click.pass_context
def aus_fleet_upgrade_policies(
    ctx: click.Context,
    ocm_env: str | None,
    ocm_org_ids: str | None,
    ignore_sts_clusters: bool,
) -> None:
    from reconcile.aus.advanced_upgrade_service import AdvancedUpgradeServiceIntegration

    parsed_ocm_org_ids = set(ocm_org_ids.split(",")) if ocm_org_ids else None
    generate_fleet_upgrade_policices_report(
        ctx,
        AdvancedUpgradeServiceIntegration(
            AdvancedUpgradeSchedulerBaseIntegrationParams(
                ocm_environment=ocm_env,
                ocm_organization_ids=parsed_ocm_org_ids,
                ignore_sts_clusters=ignore_sts_clusters,
            )
        ),
    )


def generate_fleet_upgrade_policices_report(
    ctx: click.Context, aus_integration: AdvancedUpgradeSchedulerBaseIntegration
) -> None:
    md_output = ctx.obj["options"]["output"] == "md"

    org_upgrade_specs: dict[str, OrganizationUpgradeSpec] = {}
    for orgs in aus_integration.get_upgrade_specs().values():
        for org_spec in orgs.values():
            if org_spec.specs:
                org_upgrade_specs[org_spec.org.name] = org_spec

    results = get_upgrade_policies_data(
        list(org_upgrade_specs.values()),
        md_output,
        aus_integration.name,
    )

    if md_output:
        print(upgrade_policies_output_description)
        fields = [
            {"key": "cluster", "sortable": True},
            {"key": "version", "sortable": True},
            {"key": "channel", "sortable": True},
            {"key": "schedule"},
            {"key": "sector", "sortable": True},
            {"key": "mutexes", "sortable": True},
            {"key": "soak_days", "sortable": True},
            {"key": "workload"},
            {"key": "soaking_upgrades"},
        ]
        ocm_orgs = sorted({o["ocm"] for o in results})
        ocm_org_section = """
# {}
{}
```json:table
{}
```
        """
        for ocm_org in ocm_orgs:
            data = [o for o in results if o["ocm"] == ocm_org]
            json_data = json.dumps(
                {"fields": fields, "items": data, "filter": True, "caption": ""},
                indent=1,
            )
            print(
                ocm_org_section.format(
                    ocm_org,
                    inherit_version_data_text(org_upgrade_specs[ocm_org].org),
                    json_data,
                )
            )

    else:
        columns = [
            "ocm",
            "cluster",
            "version",
            "channel",
            "schedule",
            "sector",
            "mutexes",
            "soak_days",
            "workload",
            "soaking_upgrades",
        ]
        ctx.obj["options"]["to_string"] = True
        print_output(ctx.obj["options"], results, columns)


@get.command()
@click.pass_context
def ocm_addon_upgrade_policies(ctx: click.core.Context) -> None:
    import reconcile.aus.ocm_addons_upgrade_scheduler_org as oauso
    from reconcile.aus.models import ClusterAddonUpgradeSpec

    integration = oauso.OCMAddonsUpgradeSchedulerOrgIntegration(
        AdvancedUpgradeSchedulerBaseIntegrationParams()
    )

    md_output = ctx.obj["options"]["output"] == "md"
    if not md_output:
        print("We only support md output for now")
        sys.exit(1)

    org_upgrade_specs: dict[str, OrganizationUpgradeSpec] = {}
    for orgs in integration.get_upgrade_specs().values():
        for org_spec in orgs.values():
            if org_spec.specs:
                org_upgrade_specs[org_spec.org.name] = org_spec

    output: dict[str, list] = {}

    for org_upgrade_spec in org_upgrade_specs.values():
        ocm_output = output.setdefault(org_upgrade_spec.org.name, [])
        for spec in org_upgrade_spec.specs:
            if isinstance(spec, ClusterAddonUpgradeSpec):
                available_upgrades = spec.get_available_upgrades()
                next_version = (
                    available_upgrades[-1] if len(available_upgrades) > 0 else ""
                )
                ocm_output.append({
                    "cluster": spec.cluster.name,
                    "addon_id": spec.addon.id,
                    "current_version": spec.current_version,
                    "schedule": spec.upgrade_policy.schedule,
                    "sector": spec.upgrade_policy.conditions.sector,
                    "mutexes": ", ".join(spec.upgrade_policy.conditions.mutexes or []),
                    "soak_days": spec.upgrade_policy.conditions.soak_days,
                    "workloads": ", ".join(spec.upgrade_policy.workloads),
                    "next_version": next_version
                    if next_version != spec.current_version
                    else "",
                })

    fields = [
        {"key": "cluster", "sortable": True},
        {"key": "addon_id", "sortable": True},
        {"key": "current_version", "sortable": True},
        {"key": "schedule"},
        {"key": "sector", "sortable": True},
        {"key": "mutexes", "sortable": True},
        {"key": "soak_days", "sortable": True},
        {"key": "workloads"},
        {"key": "next_version", "sortable": True},
    ]
    section = """
# {}
{}
```json:table
{}
```
    """
    for ocm_name in sorted(output.keys()):
        json_data = json.dumps(
            {
                "fields": fields,
                "items": output[ocm_name],
                "filter": True,
                "caption": "",
            },
            indent=1,
        )
        print(
            section.format(
                ocm_name,
                inherit_version_data_text(org_upgrade_specs[ocm_name].org),
                json_data,
            )
        )


@root.command()
@click.argument("ocm-org")
@click.argument("cluster")
@click.argument("addon")
@click.option(
    "--dry-run/--no-dry-run", help="Do not/do create an upgrade policy", default=False
)
@click.option(
    "--force/--no-force",
    help="Create an upgrade policy even if the cluster is already running the desired version of the addon",
    default=False,
)
def upgrade_cluster_addon(
    ocm_org: str, cluster: str, addon: str, dry_run: bool, force: bool
) -> None:
    import reconcile.aus.ocm_addons_upgrade_scheduler_org as oauso

    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    ocms = queries.get_openshift_cluster_managers()
    ocms = [o for o in ocms if o["name"] == ocm_org]
    if not ocms:
        print(f"OCM organization {ocm_org} not found")
        sys.exit(1)
    ocm_info = ocms[0]
    upgrade_policy_clusters = ocm_info.get("upgradePolicyClusters")
    if not upgrade_policy_clusters:
        print(f"upgradePolicyClusters not found in {ocm_org}")
        sys.exit(1)
    upgrade_policy_clusters = [
        c for c in upgrade_policy_clusters if c["name"] == cluster
    ]
    if not upgrade_policy_clusters:
        print(f"cluster {cluster} not found in {ocm_org} upgradePolicyClusters")
        sys.exit(1)
    upgrade_policy_cluster = upgrade_policy_clusters[0]
    upgrade_policy_cluster["ocm"] = ocm_info
    ocm_map = OCMMap(
        clusters=upgrade_policy_clusters,
        integration=oauso.QONTRACT_INTEGRATION,
        secret_reader=secret_reader,
        init_version_gates=True,
        init_addons=True,
    )
    ocm = ocm_map.get(cluster)
    ocm_addons = [a for a in ocm.addons if a["id"] == addon]
    if not ocm_addons:
        print(f"addon {addon} not found in OCM org {ocm_org}")
        sys.exit(1)
    ocm_addon = ocm_addons[0]
    ocm_addon_version = ocm_addon["version"]["id"]
    cluster_addons = ocm.get_cluster_addons(cluster, with_version=True)
    if addon not in [a["id"] for a in cluster_addons]:
        print(f"addon {addon} not installed on {cluster} in OCM org {ocm_org}")
        sys.exit(1)
    current_version = cluster_addons[0]["version"]
    if current_version == ocm_addon_version:
        print(
            f"{ocm_org}/{cluster} is already running addon {addon} version {current_version}"
        )
        if not force:
            sys.exit(0)
    else:
        print(
            f"{ocm_org}/{cluster} is currently running addon {addon} version {current_version}"
        )
    print(["create", ocm_org, cluster, addon, ocm_addon_version])
    if not dry_run:
        # detection addon service version
        ocm_env_labels = json.loads(ocm_info["environment"].get("labels") or "{}")
        addon_service_version = (
            ocm_env_labels.get("feature_flag_addon_service_version") or "v2"
        )
        addon_service = init_addon_service_version(addon_service_version)

        addon_service.create_addon_upgrade_policy(
            ocm_api=ocm._ocm_client,
            cluster_id=ocm.cluster_ids[cluster],
            addon_id=ocm_addon["id"],
            schedule_type="manual",
            version=ocm_addon_version,
            next_run=addon_upgrade_policy_soonest_next_run(),
        )


def has_cluster_account_access(cluster: dict[str, Any]) -> bool:
    spec = cluster.get("spec") or {}
    account = spec.get("account")
    return account or cluster.get("awsInfrastructureManagementAccounts") is not None


@get.command()
@click.argument("name", default="")
@click.pass_context
def clusters_network(ctx: click.Context, name: str) -> None:
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    clusters = [
        c
        for c in queries.get_clusters()
        if c.get("ocm") is not None and has_cluster_account_access(c)
    ]
    if name:
        clusters = [c for c in clusters if c["name"] == name]

    columns = [
        "name",
        "aws_account_id",
        "vpc_id",
        "network.vpc",
        "network.service",
        "network.pod",
        "availability_zone_ids",
        "egress_ips",
    ]
    ocm_map = OCMMap(clusters=clusters, secret_reader=secret_reader)

    for cluster in clusters:
        cluster_name = cluster["name"]
        product = cluster.get("spec", {}).get("product", "")
        management_account = tfvpc._get_default_management_account(cluster)

        # we shouldn't need to check if cluster product is ROSA, but currently to make
        # accepter side work in a cluster-vpc peering we need to define the
        # awsInfrastructureManagementAccounts, that make management_account not None
        # See https://issues.redhat.com/browse/APPSRE-8224
        if management_account is None or product == "rosa":
            # This is a CCS/ROSA cluster.
            # We can access the account directly, without assuming a network-mgmt role
            account = cluster["spec"]["account"]
            account.update({
                "assume_role": "",
                "assume_region": cluster["spec"]["region"],
                "assume_cidr": cluster["network"]["vpc"],
            })
            cluster["aws_account_id"] = account["uid"]
        else:
            account = tfvpc._build_infrastructure_assume_role(
                management_account,
                cluster,
                ocm_map.get(cluster_name),
                provided_assume_role=None,
            )
            assert account is not None, (
                f"Failed to build assume role for cluster {cluster_name} in account {management_account['name']}"
            )
            account["resourcesDefaultRegion"] = management_account[
                "resourcesDefaultRegion"
            ]
            cluster["aws_account_id"] = get_account_uid_from_arn(account["assume_role"])
        with AWSApi(1, [account], secret_reader=secret_reader) as aws_api:
            vpc_id, _, subnets_id_az, _ = aws_api.get_cluster_vpc_details(
                account, subnets=True
            )
            assert vpc_id
            cluster["vpc_id"] = vpc_id
            az_ids = sorted({s["az_id"] for s in subnets_id_az or [] if s["az_id"]})
            cluster["availability_zone_ids"] = ", ".join(az_ids)
            egress_ips = aws_api.get_cluster_nat_gateways_egress_ips(account, vpc_id)
            cluster["egress_ips"] = ", ".join(sorted(egress_ips))

    # TODO(mafriedm): fix this
    # do not sort
    ctx.obj["options"]["sort"] = False
    print_output(ctx.obj["options"], clusters, columns)


@get.command()
@click.pass_context
def network_reservations(ctx: click.Context) -> None:
    from reconcile.typed_queries.reserved_networks import get_networks

    columns = [
        "name",
        "network Address",
        "parent Network",
        "Account Name",
        "Account UID",
        "Console Login URL",
    ]
    network_table = []

    def md_link(url: str) -> str:
        if ctx.obj["options"]["output"] == "md":
            return f"[{url}]({url})"
        return url

    for network in get_networks():
        parent_address = "none"
        if network.parent_network:
            parent_address = network.parent_network.network_address
        if network.in_use_by and network.in_use_by.vpc:
            network_table.append({
                "name": network.name,
                "network Address": network.network_address,
                "parent Network": parent_address,
                "Account Name": network.in_use_by.vpc.account.name,
                "Account UID": network.in_use_by.vpc.account.uid,
                "Console Login URL": md_link(network.in_use_by.vpc.account.console_url),
            })
        else:
            network_table.append({
                "name": network.name,
                "network Address": network.network_address,
                "parent Network": parent_address,
                "Account Name": "Unclaimed network",
                "Account UID": "Unclaimed network",
                "Console Login URL": "Unclaimed network",
            })
    print_output(ctx.obj["options"], network_table, columns)


@get.command()
@click.option(
    "--for-cluster",
    help="If it is for getting cidr block for a cluster.",
    type=bool,
    default=False,
)
@click.option(
    "--mask",
    help="Mask for the latest available CIDR block for AWS resources. A decimal number between 1~32.",
    type=int,
    default=24,
)
@click.option(
    "--within",
    help="Parent CIDR block to find the first available sub-block within (e.g. 10.0.0.0/8).",
    type=str,
    default=None,
)
@click.pass_context
def cidr_blocks(
    ctx: click.Context,
    for_cluster: int,
    mask: int,
    within: str | None,
) -> None:
    import ipaddress

    from reconcile.typed_queries.aws_vpcs import get_aws_vpcs

    columns = ["type", "name", "account", "cidr", "from", "to", "hosts", "overlaps"]

    clusters = [c for c in queries.get_clusters() if c.get("network")]
    cidrs = [
        {
            "type": "cluster",
            "name": c["name"],
            "account": ((c.get("spec") or {}).get("account") or {}).get("name"),
            "cidr": c["network"]["vpc"],
            "from": str(ipaddress.ip_network(c["network"]["vpc"])[0]),
            "to": str(ipaddress.ip_network(c["network"]["vpc"])[-1]),
            "hosts": str(ipaddress.ip_network(c["network"]["vpc"]).num_addresses),
            "description": c.get("description"),
        }
        for c in clusters
    ]

    tgw_cidrs = [
        {
            "type": "account-tgw",
            "name": connection["account"]["name"],
            "account": connection["account"]["name"],
            "cidr": cidr,
            "from": str(ipaddress.ip_network(cidr)[0]),
            "to": str(ipaddress.ip_network(cidr)[-1]),
            "hosts": str(ipaddress.ip_network(cidr).num_addresses),
            "description": f"CIDR {cidr} routed through account {connection['account']['name']} transit gateways",
        }
        for c in clusters
        for connection in (c["peering"] or {}).get("connections") or []
        if connection["provider"] == "account-tgw"
        for cidr in [connection["cidrBlock"]] + (connection["cidrBlocks"] or [])
        if cidr is not None
    ]
    # removing dupes using a set of tuple (since dicts are not hashable)
    unique_tgw_cidrs = [dict(t) for t in {tuple(d.items()) for d in tgw_cidrs}]
    cidrs.extend(unique_tgw_cidrs)

    vpcs = get_aws_vpcs()
    cidrs.extend(
        {
            "type": "vpc",
            "name": vpc.name,
            "account": vpc.account.name,
            "cidr": vpc.cidr_block,
            "from": str(ipaddress.ip_network(vpc.cidr_block)[0]),
            "to": str(ipaddress.ip_network(vpc.cidr_block)[-1]),
            "hosts": str(ipaddress.ip_network(vpc.cidr_block).num_addresses),
            "description": vpc.description,
        }
        for vpc in vpcs
    )

    for index, cidr in enumerate(cidrs):
        network = ipaddress.ip_network(cidr["cidr"])
        overlaps = [
            f"{c['type']}/{c['name']}"
            for i, c in enumerate(cidrs)
            if i != index and network.overlaps(ipaddress.ip_network(c["cidr"]))
        ]
        cidr["overlaps"] = ", ".join(overlaps)

    cidrs.sort(key=lambda item: ipaddress.ip_network(item["cidr"]))

    if for_cluster:
        parent_network: ipaddress.IPv4Network | None = None
        if within:
            try:
                parent_network = ipaddress.IPv4Network(within)
            except ValueError:
                print(f"ERROR: Invalid CIDR block: {within}")
                sys.exit(1)

        latest_cluster_cidr = next(
            (
                item
                for item in reversed(cidrs)
                if item["type"] == "cluster"
                and (
                    parent_network is None
                    or ipaddress.IPv4Network(item["cidr"]).subnet_of(parent_network)
                )
            ),
            None,
        )

        if latest_cluster_cidr:
            avail_addr = ipaddress.ip_address(latest_cluster_cidr["to"]) + 1
        elif parent_network is not None:
            avail_addr = parent_network.network_address
        else:
            print("ERROR: Unable to find any existing cluster CIDR block.")
            sys.exit(1)

        print(f"INFO: Latest available network address: {avail_addr!s}")
        try:
            result_cidr_block = ipaddress.IPv4Network((avail_addr, mask))
        except ValueError:
            print(f"ERROR: Invalid CIDR Mask {mask} Provided.")
            sys.exit(1)

        if parent_network is not None and not result_cidr_block.subnet_of(
            parent_network
        ):
            print(f"ERROR: No available /{mask} block within {within}.")
            sys.exit(1)

        print(f"INFO: You are reserving {2 ** (32 - mask)!s} network addresses.")
        print(f"\nYou can use: {result_cidr_block!s}")
    else:
        ctx.obj["options"]["sort"] = False
        print_output(ctx.obj["options"], cidrs, columns)


def ocm_aws_infrastructure_access_switch_role_links_data() -> list[dict]:
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    clusters = queries.get_clusters()
    clusters = [c for c in clusters if c.get("ocm") is not None]
    accounts = {a["uid"]: a["name"] for a in queries.get_aws_accounts()}
    ocm_map = OCMMap(clusters=clusters, secret_reader=secret_reader)

    results = []
    for cluster in clusters:
        cluster_name = cluster["name"]
        ocm = ocm_map.get(cluster_name)
        role_grants = ocm.get_aws_infrastructure_access_role_grants(cluster_name)
        for user_arn, access_level, _, switch_role_link in role_grants:
            user = user_arn.split("/")[1]
            account_id = user_arn.split(":")[4]
            account_name = accounts.get(account_id, "")
            src_login = f"{user} @ [{account_id} ({account_name})](https://{account_id}.signin.aws.amazon.com/console)"
            item = {
                "cluster": cluster_name,
                "user": user,
                "user_arn": user_arn,
                "source_login": src_login,
                "access_level": access_level,
                "switch_role_link": switch_role_link,
            }
            results.append(item)

    return results


@get.command()
@click.pass_context
def ocm_aws_infrastructure_access_switch_role_links_flat(ctx: click.Context) -> None:
    results = ocm_aws_infrastructure_access_switch_role_links_data()
    columns = ["cluster", "user_arn", "access_level", "switch_role_link"]
    print_output(ctx.obj["options"], results, columns)


@get.command()
@click.pass_context
def ocm_aws_infrastructure_access_switch_role_links(ctx: click.Context) -> None:
    if ctx.obj["options"]["output"] != "md":
        raise Exception(f"Unupported output: {ctx.obj['options']['output']}")
    results = ocm_aws_infrastructure_access_switch_role_links_data()
    by_user: dict = {}
    for r in results:
        by_user.setdefault(r["user"], []).append(r)
    columns = ["cluster", "source_login", "access_level", "switch_role_link"]
    for user in sorted(by_user.keys()):
        print(f"- [{user}](#{user})")
    for user in sorted(by_user.keys()):
        print()
        print(f"# {user}")
        print_output(ctx.obj["options"], by_user[user], columns)


@get.command()
@click.pass_context
def clusters_aws_account_ids(ctx: click.Context) -> None:
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    clusters = [c for c in queries.get_clusters() if c.get("ocm") is not None]
    ocm_map = OCMMap(clusters=clusters, secret_reader=secret_reader)

    results = []
    for cluster in clusters:
        cluster_name = cluster["name"]
        if cluster["spec"].get("account"):
            item = {
                "cluster": cluster_name,
                "aws_account_id": cluster["spec"]["account"]["uid"],
            }
            results.append(item)
            continue
        ocm = ocm_map.get(cluster_name)
        aws_account_id = ocm.get_cluster_aws_account_id(cluster_name)
        item = {
            "cluster": cluster_name,
            "aws_account_id": aws_account_id,
        }
        results.append(item)

    columns = ["cluster", "aws_account_id"]
    print_output(ctx.obj["options"], results, columns)


@root.command()
@click.argument("account_name")
@click.pass_context
def user_credentials_migrate_output(ctx: click.Context, account_name: str) -> None:
    accounts = queries.get_state_aws_accounts()
    state = init_state(integration="account-notifier")
    skip_accounts, appsre_pgp_key, _ = tfu.get_reencrypt_settings()

    accounts, working_dirs, _, aws_api = tfu.setup(
        None,
        1,
        skip_accounts,
        account_name=account_name,
        appsre_pgp_key=appsre_pgp_key,
    )

    tf = Terraform(
        tfu.QONTRACT_INTEGRATION,
        tfu.QONTRACT_INTEGRATION_VERSION,
        tfu.QONTRACT_TF_PREFIX,
        accounts,
        working_dirs,
        10,
        aws_api,
        init_users=True,
    )
    credentials = []
    for account, output in tf.outputs.items():
        user_passwords = tf.format_output(output, tf.OUTPUT_TYPE_PASSWORDS)
        console_urls = tf.format_output(output, tf.OUTPUT_TYPE_CONSOLEURLS)
        for user_name, enc_password in user_passwords.items():
            item = {
                "account": account,
                "console_url": console_urls[account],
                "user_name": user_name,
                "encrypted_password": enc_password,
            }
            credentials.append(item)

    for cred in credentials:
        state.add(f"output/{cred['account']}/{cred['user_name']}", cred)


@get.command()
@click.pass_context
def aws_route53_zones(ctx: click.Context) -> None:
    zones = queries.get_dns_zones()

    results = []
    for zone in zones:
        zone_name = zone["name"]
        zone_records = zone["records"]
        zone_nameservers = dnsutils.get_nameservers(zone_name)
        item = {
            "domain": zone_name,
            "records": len(zone_records),
            "nameservers": zone_nameservers,
        }
        results.append(item)

    columns = ["domain", "records", "nameservers"]
    print_output(ctx.obj["options"], results, columns)


@get.command()
@click.argument("cluster_name")
@click.option("--cluster-admin/--no-cluster-admin", default=False)
@click.pass_context
def bot_login(ctx: click.Context, cluster_name: str, cluster_admin: bool) -> None:
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    clusters = queries.get_clusters()
    clusters = [c for c in clusters if c["name"] == cluster_name]
    if len(clusters) == 0:
        print(f"{cluster_name} not found.")
        sys.exit(1)

    cluster = clusters[0]
    server = cluster["serverUrl"]
    if cluster_admin:
        token_secret = find_active_list_token_dict(
            cluster.get("clusterAdminAutomationTokens")
        ) or cluster.get("clusterAdminAutomationToken")
    else:
        token_secret = find_active_list_token_dict(
            cluster.get("automationTokens")
        ) or cluster.get("automationToken")
    if token_secret is None:
        print(f"{cluster_name} has no automation token set.")
        sys.exit(1)
    token = secret_reader.read(token_secret)
    print(f"oc login --server {server} --token {token}")


@get.command(
    short_help="obtain automation credentials for ocm organization by org name"
)
@click.argument("org_name")
@click.pass_context
def ocm_login(ctx: click.Context, org_name: str) -> None:
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    ocms = [
        o for o in queries.get_openshift_cluster_managers() if o["name"] == org_name
    ]
    try:
        ocm = ocms[0]
    except IndexError:
        print(f"{org_name} not found.")
        sys.exit(1)

    client_secret = secret_reader.read(ocm["accessTokenClientSecret"])
    access_token_command = f'curl -s -X POST {ocm["accessTokenUrl"]} -d "grant_type=client_credentials" -d "client_id={ocm["accessTokenClientId"]}" -d "client_secret={client_secret}" | jq -r .access_token'
    print(
        f"ocm login --url {ocm['environment']['url']} --token $({access_token_command})"
    )


@get.command(
    short_help="obtain automation credentials for "
    "aws account by name. executing this "
    "command will set up the environment: "
    "$(aws get aws-creds --account-name foo)"
)
@click.argument("account_name")
@click.pass_context
def aws_creds(ctx: click.Context, account_name: str) -> None:
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    accounts = queries.get_aws_accounts(name=account_name)
    if not accounts:
        print(f"{account_name} not found.")
        sys.exit(1)

    account = accounts[0]
    secret = secret_reader.read_all(account["automationToken"])
    print(f"export AWS_REGION={account['resourcesDefaultRegion']}")
    print(f"export AWS_ACCESS_KEY_ID={secret['aws_access_key_id']}")
    print(f"export AWS_SECRET_ACCESS_KEY={secret['aws_secret_access_key']}")


@root.command()
@click.option(
    "--account-uid",
    help="account UID of the account that owns the bucket",
    required=True,
)
@click.option(
    "--source-bucket",
    help="aws bucket where the source statefile is stored",
    required=True,
)
@click.option(
    "--source-object-path",
    help="path in the bucket where the statefile is stored",
    required=True,
)
@click.option(
    "--rename",
    help="optionally rename the destination repo, otherwise keep the same name for the new location",
)
@click.option("--region", help="AWS region")
@click.option(
    "--force/--no-force",
    help="Force the copy even if a statefile already exists at the destination",
    default=False,
)
@click.pass_context
def copy_tfstate(
    ctx: click.Context,
    source_bucket: str,
    source_object_path: str,
    account_uid: str,
    rename: str | None,
    region: str | None,
    force: bool,
) -> None:
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    accounts = queries.get_aws_accounts(uid=account_uid, terraform_state=True)
    if not accounts:
        print(f"{account_uid} not found in App-Interface.")
        sys.exit(1)
    account = accounts[0]

    # terraform repo stores its statefiles within a "folder" in AWS S3 which is defined in App-Interface
    dest_folder = [
        i
        for i in account["terraformState"]["integrations"]
        if i["integration"] == "terraform-repo"
    ]
    if not dest_folder:
        logging.error(
            "terraform-repo is missing a section in this account's '/dependencies/terraform-state-1.yml' file, please add one using the docs in https://gitlab.cee.redhat.com/service/app-interface/-/blob/master/docs/platform-users/external-resources/terraform-repo/getting-started.md?ref_type=heads#step-1-setup-aws-account and then try again"
        )
        return

    if rename:
        dest_filename = rename.removesuffix(".tfstate")
    else:
        dest_filename = source_object_path.removesuffix(".tfstate")

    dest_key = f"{dest_folder[0]['key']}/{dest_filename}-tf-repo.tfstate"
    dest_bucket = account["terraformState"]["bucket"]

    with AWSApi(1, accounts, secret_reader=secret_reader) as aws:
        session = aws.get_session(account["name"])
        s3_client = aws.get_session_client(session, "s3", region)
        copy_source = cast(
            "CopySourceTypeDef",
            {
                "Bucket": source_bucket,
                "Key": source_object_path,
            },
        )

        dest_pretty_path = f"s3://{dest_bucket}/{dest_key}"
        # check if dest already exists
        response = s3_client.list_objects_v2(
            Bucket=dest_bucket, Prefix=dest_key, MaxKeys=1
        )

        if "Contents" in response:
            if force:
                logging.warning(
                    f"Existing object at '{dest_pretty_path}' will be overwritten as --force is set"
                )
            else:
                logging.error(
                    f"Will not overwrite existing object at '{dest_pretty_path}'. Use --force to overwrite the destination object"
                )
                return

        prompt_text = f"Are you sure you want to copy 's3://{source_bucket}/{source_object_path}' to '{dest_pretty_path}'?"
        if click.confirm(prompt_text):
            s3_client.copy(copy_source, dest_bucket, dest_key)
            print(
                textwrap.dedent(f"""
                            Nicely done! Your tfstate file has been migrated. Now you can create a repo definition in App-Interface like so:

                            ---
                            $schema: /aws/terraform-repo-1.yml

                            account:
                                $ref: {account["path"]}

                            name: {dest_filename}
                            repository: <FILL_IN>
                            projectPath: <FILL_IN>
                            tfVersion: <FILL_IN>
                            ref: <FILL_IN>""")
            )


@get.command(short_help='obtain "rosa create cluster" command by cluster name')
@click.argument("cluster_name")
@click.pass_context
def rosa_create_cluster_command(ctx: click.Context, cluster_name: str) -> None:
    clusters = [c for c in get_clusters() if c.name == cluster_name]
    if not clusters:
        print(f"{cluster_name} not found.")
        sys.exit(1)
    cluster = clusters[0]

    if (
        not cluster.spec
        or cluster.spec.product != OCM_PRODUCT_ROSA
        or not isinstance(cluster.spec, ClusterSpecROSAV1)
    ):
        print("must be a rosa cluster.")
        sys.exit(1)

    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    account = cluster.spec.account
    if not account:
        print("account not found.")
        sys.exit(1)

    if account.billing_account:
        billing_account = account.billing_account.uid
    else:
        with AWSApi(
            1, [account.model_dump(by_alias=True)], secret_reader=secret_reader
        ) as aws_api:
            billing_account = aws_api.get_organization_billing_account(account.name)

    if not cluster.spec.oidc_endpoint_url:
        print("oidc_endpoint_url not set.")
        sys.exit(1)
    if not cluster.spec.subnet_ids:
        print("subnet_ids not set.")
        sys.exit(1)
    if not cluster.network:
        print("network not set.")
        sys.exit(1)
    if not cluster.machine_pools:
        print("machine_pools not set.")
        sys.exit(1)

    print(
        " ".join([
            "rosa create cluster",
            f"--billing-account {billing_account}",
            f"--cluster-name {cluster.name}",
            "--sts",
            ("--hosted-cp" if cluster.spec.hypershift else ""),
            ("--private" if cluster.spec.private else ""),
            (
                "--private-link"
                if cluster.spec.private and not cluster.spec.hypershift
                else ""
            ),
            (
                "--default-ingress-private"
                if cluster.spec.private and cluster.spec.hypershift
                else ""
            ),
            (
                "--multi-az"
                if cluster.spec.multi_az and not cluster.spec.hypershift
                else ""
            ),
            f"--operator-roles-prefix {cluster.name}",
            f"--oidc-config-id {cluster.spec.oidc_endpoint_url.split('/')[-1]}",
            f"--subnet-ids {','.join(cluster.spec.subnet_ids)}",
            f"--region {cluster.spec.region}",
            f"--version {cluster.spec.initial_version}",
            f"--machine-cidr {cluster.network.vpc}",
            f"--service-cidr {cluster.network.service}",
            f"--pod-cidr {cluster.network.pod}",
            "--host-prefix 23",
            "--replicas 3",
            f"--compute-machine-type {cluster.machine_pools[0].instance_type}",
            (
                "--disable-workload-monitoring"
                if cluster.spec.disable_user_workload_monitoring
                else ""
            ),
            f"--channel-group {cluster.spec.channel}",
            (
                f"--properties provision_shard_id:{cluster.spec.provision_shard_id}"
                if cluster.spec.provision_shard_id
                else ""
            ),
        ])
    )


@get.command(
    short_help="obtain sshuttle command for "
    "connecting to private clusters via a jump host. "
    "executing this command will set up the tunnel: "
    "$(qontract-cli get sshuttle-command bastion.example.com)"
)
@click.argument("jumphost_hostname", required=False)
@click.argument("cluster_name", required=False)
@click.pass_context
def sshuttle_command(
    ctx: click.Context, jumphost_hostname: str | None, cluster_name: str | None
) -> None:
    jumphosts_query_data = queries.get_jumphosts(hostname=jumphost_hostname)
    jumphosts = jumphosts_query_data.jumphosts or []
    for jh in jumphosts:
        jh_clusters = jh.clusters or []
        if cluster_name:
            jh_clusters = [c for c in jh_clusters if c.name == cluster_name]

        vpc_cidr_blocks = [c.network.vpc for c in jh_clusters if c.network]
        cmd = f"sshuttle -r {jh.hostname} {' '.join(vpc_cidr_blocks)}"
        print(cmd)


@get.command(
    short_help="obtain vault secrets for "
    "jenkins job by instance and name. executing this "
    "command will set up the environment: "
    "$(qontract-cli get jenkins-job-vault-secrets --instance-name ci --job-name job)"
)
@click.argument("instance_name")
@click.argument("job_name")
@click.pass_context
def jenkins_job_vault_secrets(
    ctx: click.Context, instance_name: str, job_name: str
) -> None:
    secret_reader = SecretReader(queries.get_secret_reader_settings())
    jjb: JJB = init_jjb(secret_reader, instance_name, config_name=None, print_only=True)
    jobs = jjb.get_all_jobs([job_name], instance_name)[instance_name]
    if not jobs:
        print(f"{instance_name}/{job_name} not found.")
        sys.exit(1)
    job = jobs[0]
    for w in job["wrappers"]:
        vault_secrets = w.get("vault-secrets")
        if vault_secrets:
            vault_url = vault_secrets.get("vault-url")
            secrets = vault_secrets.get("secrets")
            for s in secrets:
                secret_path = s["secret-path"]
                secret_values = s["secret-values"]
                for sv in secret_values:
                    print(
                        f'export {sv["env-var"]}="$(vault read -address={vault_url} -field={sv["vault-key"]} {secret_path})"'
                    )


@get.command()
@click.argument("name", default="")
@click.pass_context
def namespaces(ctx: click.Context, name: str) -> None:
    namespaces = queries.get_namespaces()
    if name:
        namespaces = [ns for ns in namespaces if ns["name"] == name]

    columns = ["name", "cluster.name", "app.name"]
    # TODO(mafriedm): fix this
    # do not sort
    ctx.obj["options"]["sort"] = False
    print_output(ctx.obj["options"], namespaces, columns)


def add_resource(item: dict, resource: Mapping, columns: list[str]) -> None:
    provider = resource["provider"]
    if provider not in columns:
        columns.append(provider)
    item.setdefault(provider, 0)
    item[provider] += 1
    item["total"] += 1


@get.command
@click.pass_context
def cluster_openshift_resources(ctx: click.Context) -> None:
    gqlapi = gql.get_api()
    data = gqlapi.query(orb.NAMESPACES_QUERY)
    if not data:
        raise ValueError("no namespaces found")
    namespaces = data.get("namespaces", [])
    columns = ["name", "total"]
    results: dict = {}
    for ns_info in namespaces:
        cluster_name = ns_info["cluster"]["name"]
        item = {"name": cluster_name, "total": 0}
        item = results.setdefault(cluster_name, item)
        total = {"name": "total", "total": 0}
        total = results.setdefault("total", total)
        ob.aggregate_shared_resources(ns_info, "openshiftResources")
        openshift_resources = ns_info.get("openshiftResources") or []
        for r in openshift_resources:
            add_resource(item, r, columns)
            add_resource(total, r, columns)

    # TODO(mafriedm): fix this
    # do not sort
    ctx.obj["options"]["sort"] = False
    print_output(ctx.obj["options"], results.values(), columns)


@get.command
@click.pass_context
def aws_terraform_resources(ctx: click.Context) -> None:
    namespaces = tfr.get_namespaces()
    columns = ["name", "total"]
    results: dict = {}
    for ns_info in namespaces:
        specs = (
            get_external_resource_specs(
                ns_info.model_dump(by_alias=True), provision_provider=PROVIDER_AWS
            )
            or []
        )
        for spec in specs:
            account = spec.provisioner_name
            item = {"name": account, "total": 0}
            item = results.setdefault(account, item)
            total = {"name": "total", "total": 0}
            total = results.setdefault("total", total)
            add_resource(item, spec.resource, columns)
            add_resource(total, spec.resource, columns)

    # TODO(mafriedm): fix this
    # do not sort
    ctx.obj["options"]["sort"] = False
    print_output(ctx.obj["options"], results.values(), columns)


def rds_attr(
    attr: str, overrides: dict[str, Any], defaults: dict[str, Any]
) -> Any | None:
    """Return the override value if the key is present, otherwise the default.

    Uses key membership (not truthiness) so falsey values like False or 0 are
    preserved when explicitly set in overrides.
    """
    if attr in overrides:
        return overrides[attr]
    return defaults.get(attr)


def region_from_az(az: str | None) -> str | None:
    if not az:
        return None
    return az[:-1]


def rds_region(
    spec: ExternalResourceSpec,
    overrides: dict[str, Any],
    defaults: dict[str, Any],
    accounts: dict[str, Any],
) -> str | None:
    return (
        spec.resource.get("region")
        or rds_attr("region", overrides, defaults)
        or region_from_az(spec.resource.get("availability_zone"))
        or region_from_az(rds_attr("availability_zone", overrides, defaults))
        or accounts[spec.provisioner_name].get("resourcesDefaultRegion")
    )


@get.command
@click.option(
    "--eol-url",
    default=DEFAULT_RDS_EOL_URL,
    show_default=True,
    help="URL to the RDS EOL calendar YAML dataset.",
)
@click.pass_context
def rds(ctx: click.Context, eol_url: str) -> None:
    namespaces = tfr.get_namespaces()
    accounts = {a["name"]: a for a in queries.get_aws_accounts()}

    eol_data = load_rds_eol_data(eol_url)
    eol_lookup = build_eol_lookup(eol_data)
    next_version_lookup = build_next_version_lookup(eol_data)

    results = []
    for namespace in namespaces:
        if namespace.delete:
            continue
        specs = [
            s
            for s in get_external_resource_specs(
                namespace.model_dump(by_alias=True), provision_provider=PROVIDER_AWS
            )
            if s.provider == "rds"
        ]
        for spec in specs:
            defaults = yaml.safe_load(
                gql.get_resource(spec.resource["defaults"])["content"]
            )
            overrides = json.loads(spec.resource.get("overrides") or "{}")
            engine = rds_attr("engine", overrides, defaults)
            engine_version = rds_attr("engine_version", overrides, defaults)
            eol_date, next_version = rds_version_fields(
                engine, engine_version, eol_lookup, next_version_lookup
            )
            amvu = rds_attr("auto_minor_version_upgrade", overrides, defaults)
            item = {
                "identifier": spec.identifier,
                "account": spec.provisioner_name,
                "account_uid": accounts[spec.provisioner_name]["uid"],
                "region": rds_region(spec, overrides, defaults, accounts),
                "engine": engine,
                "engine_version": engine_version,
                "instance_class": rds_attr("instance_class", overrides, defaults),
                "auto_minor_version_upgrade": "" if amvu is None else str(amvu),
                "eol_date": eol_date,
                "next_version": next_version,
            }
            results.append(item)

    columns = [
        "identifier",
        "account",
        "account_uid",
        "region",
        "engine",
        "engine_version",
        "instance_class",
        "auto_minor_version_upgrade",
        "eol_date",
        "next_version",
    ]
    rds_fields = [{"key": c, "sortable": True} for c in columns]

    if ctx.obj["options"]["output"] == "md":
        json_table = {
            "filter": True,
            "fields": rds_fields,
            "items": results,
        }

        print(
            f"""
You can view the source of this Markdown to extract the JSON data.

{len(results)} RDS instances found.

```json:table
{json.dumps(json_table)}
```
            """
        )
    else:
        ctx.obj["options"]["sort"] = False
        print_output(ctx.obj["options"], results, columns)


@get.command
@click.pass_context
def rds_recommendations(ctx: click.Context) -> None:
    ignored_statuses = ("resolved",)
    ignored_severities = ("informational",)

    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)

    # Only check AWS accounts for which we have RDS resources defined
    targetted_accounts = []
    namespaces = queries.get_namespaces()
    for namespace_info in namespaces:
        if not managed_external_resources(namespace_info):
            continue
        for spec in get_external_resource_specs(namespace_info):
            if spec.provider == "rds":
                targetted_accounts.append(spec.provisioner_name)  # ruff: ignore[manual-list-comprehension]

    accounts = [
        a for a in queries.get_aws_accounts() if a["name"] in targetted_accounts
    ]
    accounts.sort(key=itemgetter("name"))

    columns = [
        # 'RecommendationId',
        # 'TypeId',
        # 'ResourceArn',
        "ResourceName",  # Non-AWS field
        "Severity",
        "Category",
        "Impact",
        "Status",
        "Detection",
        "Recommendation",
        "Description",
        # 'Source',
        # 'TypeDetection',
        # 'TypeRecommendation',
        # 'AdditionalInfo'
    ]

    ctx.obj["options"]["sort"] = False

    print("[TOC]")
    for account in accounts:
        account_name = account.get("name")
        assert account_name is not None  # make mypy happy
        account_deployment_regions = account.get("supportedDeploymentRegions")
        for region in account_deployment_regions or []:
            with AWSApi(1, [account], secret_reader=secret_reader) as aws:
                try:
                    data = aws.describe_rds_recommendations(account_name, region)
                    db_recommendations = data.get("DBRecommendations", [])
                except Exception as e:
                    logging.error(f"Error describing RDS recommendations: {e}")
                    continue

                # Add field ResourceName infered from ResourceArn
                recommendations = [
                    {
                        **rec,
                        "ResourceName": rec.get("ResourceArn", "").split(":")[-1],
                        # The Description field has \n that are causing issues with the markdown table
                        "Description": rec.get("Description", "").replace("\n", " "),
                    }
                    for rec in db_recommendations
                    if rec.get("Status") not in ignored_statuses
                    and rec.get("Severity") not in ignored_severities
                ]
                # If we have no recommendations to show, skip
                if not recommendations:
                    continue
                # Sort by ResourceName
                recommendations.sort(key=itemgetter("ResourceName"))

                print(f"# {account_name} - {region}")
                print("Note: Severity informational is not shown.")
                print_output(ctx.obj["options"], recommendations, columns)


@get.command()
@click.pass_context
def products(ctx: click.Context) -> None:
    products = queries.get_products()
    columns = ["name", "description"]
    print_output(ctx.obj["options"], products, columns)


@describe.command()
@click.argument("name")
@click.pass_context
def product(ctx: click.Context, name: str) -> None:
    products = queries.get_products()
    products = [p for p in products if p["name"].lower() == name.lower()]
    if len(products) != 1:
        print(f"{name} error")
        sys.exit(1)

    product = products[0]
    environments = product["environments"]
    columns = ["name", "description"]
    print_output(ctx.obj["options"], environments, columns)


@get.command()
@click.pass_context
def environments(ctx: click.Context) -> None:
    environments = queries.get_environments()
    columns = ["name", "description", "product.name"]
    # TODO(mafriedm): fix this
    # do not sort
    ctx.obj["options"]["sort"] = False
    print_output(ctx.obj["options"], environments, columns)


@describe.command()
@click.argument("name")
@click.pass_context
def environment(ctx: click.Context, name: str) -> None:
    environments = queries.get_environments()
    environments = [e for e in environments if e["name"].lower() == name.lower()]
    if len(environments) != 1:
        print(f"{name} error")
        sys.exit(1)

    environment = environments[0]
    namespaces = environment["namespaces"]
    columns = ["name", "cluster.name", "app.name"]
    # TODO(mafriedm): fix this
    # do not sort
    ctx.obj["options"]["sort"] = False
    print_output(ctx.obj["options"], namespaces, columns)


@get.command()
@click.pass_context
def services(ctx: click.Context) -> None:
    apps = queries.get_apps()
    columns = ["name", "path", "onboardingStatus"]
    print_output(ctx.obj["options"], apps, columns)


@get.command()
@click.pass_context
def repos(ctx: click.Context) -> None:
    repos = queries.get_repos()
    print_output(ctx.obj["options"], [{"url": r} for r in repos], ["url"])


@get.command()
@click.argument("org_username")
@click.pass_context
def roles(ctx: click.Context, org_username: str) -> None:
    query_func = gql.get_api().query
    query_data = qontract_cli_roles_query(query_func=query_func)
    resolved_roles = resolve_role_members(
        query_data.roles or [], user_cls=QontractCliRoleUser, query_func=query_func
    )
    user_roles = [
        role
        for role in resolved_roles
        if any(user.org_username == org_username for user in role.users)
    ]

    if not user_roles:
        user_exists = any(
            user.org_username == org_username for user in query_data.users or []
        )
        if not user_exists:
            print("User not found")
            return

    # type, name, resource, [ref]
    roles: dict[tuple[str, str, str], set[str]] = defaultdict(set)

    for role in user_roles:
        role_name = role.path

        for p in role.permissions or []:
            r_name = p.service

            if isinstance(p, QontractCliPermissionGithubOrgTeam):
                r_name = f"{r_name.split('-')[0]}/{p.org}/{p.team}"
            elif isinstance(p, QontractCliPermissionQuayOrgTeam):
                r_name = f"{r_name.split('-')[0]}/{p.team}"

            roles["permission", p.name, r_name].add(role_name)

        for aws in role.aws_groups or []:
            for policy in aws.policies or []:
                roles["aws", policy, aws.account.name].add(aws.path)

        for a in role.access or []:
            if a.cluster:
                roles["cluster", a.cluster_role or "", a.cluster.name].add(role_name)
            elif a.namespace:
                roles["namespace", a.role or "", a.namespace.name].add(role_name)

        for s in role.self_service or []:
            for d in s.datafiles or []:
                if isinstance(d, QontractCliSaasFile):
                    roles["saas_file", "owner", d.name].add(role_name)

    columns = ["type", "name", "resource", "ref"]
    rows = [
        {
            "type": k[0],
            "name": k[1],
            "resource": k[2],
            "ref": ref,
        }
        for k, v in roles.items()
        for ref in v
    ]
    print_output(ctx.obj["options"], rows, columns)


@get.command()
@click.argument("org_username", default="")
@click.pass_context
def users(ctx: click.Context, org_username: str) -> None:
    users = queries.get_users()
    if org_username:
        users = [u for u in users if u["org_username"] == org_username]

    columns = ["org_username", "github_username", "name"]
    print_output(ctx.obj["options"], users, columns)


@get.command()
@click.pass_context
def integrations(ctx: click.Context) -> None:
    environments = queries.get_integrations()
    columns = ["name", "description"]
    print_output(ctx.obj["options"], environments, columns)


@get.command()
@click.pass_context
def quay_mirrors(ctx: click.Context) -> None:
    apps = queries.get_quay_repos()

    mirrors = []
    for app in apps:
        quay_repos = app["quayRepos"]

        if quay_repos is None:
            continue

        for qr in quay_repos:
            org_name = qr["org"]["name"]
            for item in qr["items"]:
                mirror = item["mirror"]

                if mirror is None:
                    continue

                name = item["name"]
                url = item["mirror"]["url"]
                public = item["public"]

                mirrors.append({
                    "repo": f"quay.io/{org_name}/{name}",
                    "upstream": url,
                    "public": public,
                })

    if ctx.obj["options"]["output"] == "md":
        json_table = {
            "filter": True,
            "fields": [
                {"key": "repo", "sortable": True},
                {"key": "upstream", "sortable": True},
                {"key": "public", "sortable": True},
            ],
            "items": mirrors,
        }

        print(
            f"""
You can view the source of this Markdown to extract the JSON data.

{len(mirrors)} mirror images found.

```json:table
{json.dumps(json_table)}
```
            """
        )
    else:
        columns = [
            "repo",
            "upstream",
            "public",
        ]
        ctx.obj["options"]["sort"] = False
        print_output(ctx.obj["options"], mirrors, columns)


@get.command()
@click.argument("cluster")
@click.argument("namespace")
@click.argument("kind")
@click.argument("name")
@click.pass_context
def root_owner(
    ctx: click.Context, cluster: str, namespace: str, kind: str, name: str
) -> None:
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    clusters = [c for c in queries.get_clusters(minimal=True) if c["name"] == cluster]
    oc_map = OC_Map(
        clusters=clusters,
        integration="qontract-cli",
        thread_pool_size=1,
        secret_reader=secret_reader,
        init_api_resources=True,
    )
    oc = oc_map.get(cluster)
    if isinstance(oc, OCLogMsg):
        raise oc
    obj = oc.get(namespace, kind, name)
    root_owner = oc.get_obj_root_owner(
        namespace, obj, allow_not_found=True, allow_not_controller=True
    )

    # TODO(mafriedm): fix this
    # do not sort
    ctx.obj["options"]["sort"] = False
    # a bit hacky, but ¯\_(ツ)_/¯
    if ctx.obj["options"]["output"] != "json":
        ctx.obj["options"]["output"] = "yaml"

    print_output(ctx.obj["options"], root_owner)  # type: ignore


@get.command()
@click.argument("aws_account")
@click.argument("identifier")
@click.pass_context
def service_owners_for_rds_instance(
    ctx: click.Context, aws_account: str, identifier: str
) -> None:
    namespaces = queries.get_namespaces()
    service_owners = []
    for namespace_info in namespaces:
        if not managed_external_resources(namespace_info):
            continue

        for spec in get_external_resource_specs(namespace_info):
            if (
                spec.provider == "rds"
                and spec.provisioner_name == aws_account
                and spec.identifier == identifier
            ):
                service_owners = namespace_info["app"]["serviceOwners"]
                break

    columns = ["name", "email"]
    print_output(ctx.obj["options"], service_owners, columns)


@get.command()
@click.pass_context
def sre_checkpoints(ctx: click.Context) -> None:
    apps = queries.get_apps()

    parent_apps = {app["parentApp"]["path"] for app in apps if app.get("parentApp")}

    latest_sre_checkpoints = get_latest_sre_checkpoints()

    checkpoints_data = [
        {
            "name": full_name(app),
            "latest": latest_sre_checkpoints.get(full_name(app), ""),
        }
        for app in apps
        if (app["path"] not in parent_apps and app["onboardingStatus"] == "OnBoarded")
    ]

    checkpoints_data.sort(key=itemgetter("latest"), reverse=True)

    columns = ["name", "latest"]
    print_output(ctx.obj["options"], checkpoints_data, columns)


@get.command()
@click.pass_context
def app_interface_merge_queue(ctx: click.Context) -> None:
    from reconcile.gitlab_housekeeping.integration import QONTRACT_INTEGRATION
    from reconcile.gitlab_housekeeping.queue import get_merge_requests

    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    instance = queries.get_gitlab_instance()
    gl = GitLabApi(
        instance, project_url=get_app_interface_repo_url(), secret_reader=secret_reader
    )
    state = init_state(integration=QONTRACT_INTEGRATION)
    merge_requests = get_merge_requests(True, gl, state=state)

    columns = [
        "id",
        "title",
        "label_priority",
        "approved_at",
        "approved_span_minutes",
        "approved_by",
        "error",
        "labels",
    ]
    merge_queue_data = []
    now = utc_now()
    for mr in merge_requests:
        item = {
            "id": f"[{mr['mr'].iid}]({mr['mr'].web_url})",
            "title": mr["mr"].title,
            "label_priority": mr["label_priority"]
            + 1,  # adding 1 for human readability
            "approved_at": mr["approved_at"],
            "approved_span_minutes": (
                now - from_utc_iso_format(mr["approved_at"])
            ).total_seconds()
            / 60,
            "approved_by": mr["approved_by"],
            "error": mr["error"],
            "labels": ", ".join(mr["mr"].labels),
        }
        merge_queue_data.append(item)

    ctx.obj["options"]["sort"] = False  # do not sort
    print_output(ctx.obj["options"], merge_queue_data, columns)


@get.command()
@click.pass_context
def app_interface_review_queue(ctx: click.Context) -> None:
    from reconcile.gitlab_housekeeping.labels import (
        ERROR_LABELS,
        HOLD_LABELS,
        is_good_to_merge,
    )

    vault_settings = get_app_interface_vault_settings()
    instance = queries.get_gitlab_instance()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    jjb: JJB = init_jjb(secret_reader)
    columns = [
        "id",
        "repo",
        "title",
        "onboarding",
        "author",
        "updated_at",
        "labels",
    ]

    def get_mrs(repo: str, url: str) -> list[dict[str, str]]:
        gl = GitLabApi(instance, project_url=url, secret_reader=secret_reader)
        merge_requests = gl.get_merge_requests(state=MRState.OPENED)
        try:
            job = jjb.get_job_by_repo_url(url, job_type="gl-pr-check")
            trigger_phrases_regex = jjb.get_trigger_phrases_regex(job)
        except ValueError:
            trigger_phrases_regex = None

        queue_data = []
        for mr in merge_requests:
            if mr.draft:
                continue
            if len(mr.commits()) == 0:
                continue
            if mr.merge_status in {
                MRStatus.CANNOT_BE_MERGED,
                MRStatus.CANNOT_BE_MERGED_RECHECK,
            }:
                continue

            labels = mr.attributes.get("labels") or []
            good_to_merge = is_good_to_merge(labels)
            has_error_label = any(l in ERROR_LABELS for l in labels)
            if good_to_merge and not has_error_label:
                continue
            if "stale" in labels:
                continue
            if SAAS_FILE_UPDATE in labels and not has_error_label:
                continue
            if HOLD in labels:
                continue
            if PENDING_SELF_SERVICE_APPROVAL in labels and not has_error_label:
                continue
            if (
                SELF_SERVICEABLE in labels
                and SHOW_SELF_SERVICEABLE_IN_REVIEW_QUEUE not in labels
                # SHOW_SELF_SERVICEABLE_IN_REVIEW_QUEUE sourced from a role's
                # change-owners-labels config is bundle-derived, so change-owners
                # correctly wraps it with the "change-owner/" prefix (see
                # rebuild_change_owner_labels()) - unlike the unprefixed form set
                # directly by github-username-sync/ldap-users-api.
                and change_owner_label(SHOW_SELF_SERVICEABLE_IN_REVIEW_QUEUE)
                not in labels
                and AVS not in labels
                and not has_error_label
            ):
                continue

            pipelines = gl.get_merge_request_pipelines(mr)
            pipelines = [p for p in pipelines if p.status != PipelineStatus.SKIPPED]
            if not pipelines:
                continue
            running_pipelines = [
                p for p in pipelines if p.status == PipelineStatus.RUNNING
            ]
            if running_pipelines:
                continue
            last_pipeline_result = pipelines[0].status
            if last_pipeline_result != PipelineStatus.SUCCESS and not (
                good_to_merge and has_error_label
            ):
                continue

            author = mr.author["username"]
            app_sre_team_members = {u.username for u in gl.get_app_sre_group_users()}
            if author in app_sre_team_members and not (
                good_to_merge and has_error_label
            ):
                continue

            is_assigned_by_app_sre = gl.is_assigned_by_team(mr, app_sre_team_members)
            if is_assigned_by_app_sre:
                continue

            is_last_action_by_app_sre = gl.is_last_action_by_team(
                mr, app_sre_team_members, HOLD_LABELS
            )

            if is_last_action_by_app_sre and not (good_to_merge and has_error_label):
                last_comment = gl.last_comment(mr, exclude_bot=True)
                # skip only if the last comment isn't a trigger phrase
                if (
                    last_comment
                    and trigger_phrases_regex
                    and not re.fullmatch(trigger_phrases_regex, last_comment.body)
                ):
                    continue

            item = {
                "id": f"[{mr.iid}]({mr.web_url})",
                "repo": repo,
                "title": mr.title,
                "onboarding": "onboarding" in labels,
                "updated_at": mr.updated_at,
                "author": author,
                "labels": ", ".join(labels),
            }
            queue_data.append(item)
        return queue_data

    queue_data = []

    for repo in queries.get_review_repos():
        queue_data.extend(get_mrs(repo["name"], repo["url"]))

    queue_data.sort(key=itemgetter("updated_at"))
    ctx.obj["options"]["sort"] = False  # do not sort
    text = print_output(ctx.obj["options"], queue_data, columns)
    if text:
        # Slack notification is best effort; the queue output remains authoritative.
        try:
            slack = slackapi_from_queries("app-interface-review-queue")
            slack.chat_post_message("```\n" + text + "\n```")
        except Exception as error:
            logging.warning(
                "Unable to send app-interface review queue to Slack: %s", error
            )


@get.command()
@click.pass_context
def app_interface_open_selfserviceable_mr_queue(ctx: click.Context) -> None:
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    instance = queries.get_gitlab_instance()
    gl = GitLabApi(
        instance, project_url=get_app_interface_repo_url(), secret_reader=secret_reader
    )
    merge_requests = gl.get_merge_requests(state=MRState.OPENED)

    columns = [
        "id",
        "title",
        "author",
        "updated_at",
        "labels",
    ]
    queue_data = []
    for mr in merge_requests:
        if mr.draft:
            continue
        if len(mr.commits()) == 0:
            continue

        # skip stale or non self serviceable MRs
        labels = mr.attributes.get("labels", [])
        if "stale" in labels:
            continue
        if SELF_SERVICEABLE not in labels and SAAS_FILE_UPDATE not in labels:
            continue

        # skip MRs where AppSRE is involved already (author or assignee)
        author = mr.author["username"]
        app_sre_team_members = {u.username for u in gl.get_app_sre_group_users()}
        if author in app_sre_team_members:
            continue
        is_assigned_by_app_sre = gl.is_assigned_by_team(mr, app_sre_team_members)
        if is_assigned_by_app_sre:
            continue

        # skip MRs where the pipeline is still running or where it failed
        pipelines = gl.get_merge_request_pipelines(mr)
        if not pipelines:
            continue
        running_pipelines = [p for p in pipelines if p.status == PipelineStatus.RUNNING]
        if running_pipelines:
            continue
        last_pipeline_result = pipelines[0].status
        if last_pipeline_result != PipelineStatus.SUCCESS:
            continue

        item = {
            "id": f"[{mr.iid}]({mr.web_url})",
            "title": mr.title,
            "updated_at": mr.updated_at,
            "author": author,
            "labels": ", ".join(labels),
        }
        queue_data.append(item)

    queue_data.sort(key=itemgetter("updated_at"))
    ctx.obj["options"]["sort"] = False  # do not sort
    print_output(ctx.obj["options"], queue_data, columns)


@get.command()
@click.pass_context
def change_types(ctx: click.Context) -> None:
    """List all change types."""
    change_types = fetch_change_type_processors(gql.get_api(), NoOpFileDiffResolver())

    usage_statistics: dict[str, int] = defaultdict(int)
    roles = fetch_self_service_roles(gql.get_api())
    for r in roles:
        for ss in r.self_service or []:
            nr_files = len(ss.datafiles or []) + len(ss.resources or [])
            usage_statistics[ss.change_type.name] += nr_files
    data = [
        {
            "name": ct.name,
            "description": ct.description,
            "applicable to": f"{ct.context_type.value} {ct.context_schema or ''}",
            "# usages": usage_statistics[ct.name],
        }
        for ct in change_types
    ]
    columns = ["name", "description", "applicable to", "# usages"]
    print_output(ctx.obj["options"], data, columns)


@get.command()
@click.pass_context
def app_interface_merge_history(ctx: click.Context) -> None:
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    instance = queries.get_gitlab_instance()
    gl = GitLabApi(
        instance, project_url=get_app_interface_repo_url(), secret_reader=secret_reader
    )
    merge_requests = gl.project.mergerequests.list(
        state=MRState.MERGED,
        per_page=100,
        get_all=False,
    )

    columns = [
        "id",
        "title",
        "merged_at",
        "labels",
    ]
    merge_queue_data = []
    for mr in merge_requests:
        item = {
            "id": f"[{mr.iid}]({mr.web_url})",
            "title": mr.title,
            "merged_at": mr.merged_at,
            "labels": ", ".join(mr.attributes.get("labels", [])),
        }
        merge_queue_data.append(item)

    merge_queue_data.sort(key=itemgetter("merged_at"), reverse=True)
    ctx.obj["options"]["sort"] = False  # do not sort
    print_output(ctx.obj["options"], merge_queue_data, columns)


@get.command(
    short_help="obtain a list of all resources that are managed "
    "on a customer cluster via a Hive SelectorSyncSet."
)
@click.pass_context
def selectorsyncset_managed_resources(ctx: click.Context) -> None:
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    clusters = get_clusters()
    oc_map = init_oc_map_from_clusters(
        clusters=clusters,
        secret_reader=secret_reader,
        integration="qontract-cli",
        thread_pool_size=1,
        init_api_resources=True,
    )
    columns = [
        "cluster",
        "SelectorSyncSet_name",
        "SaaSFile_name",
        "kind",
        "namespace",
        "name",
    ]
    data = []
    for c in clusters:
        c_name = c.name
        oc = oc_map.get(c_name)
        if not oc or isinstance(oc, OCLogMsg):
            continue
        if "SelectorSyncSet" not in (oc.api_resources or []):
            continue
        selectorsyncsets = oc.get_all("SelectorSyncSet")["items"]
        for sss in selectorsyncsets:
            try:
                for resource in sss["spec"]["resources"]:
                    kind = resource["kind"]
                    namespace = resource["metadata"].get("namespace", "")
                    name = resource["metadata"]["name"]
                    item = {
                        "cluster": c_name,
                        "SelectorSyncSet_name": sss["metadata"]["name"],
                        "SaaSFile_name": sss["metadata"]["annotations"][
                            "qontract.caller_name"
                        ],
                        "kind": kind,
                        "namespace": namespace,
                        "name": name,
                    }
                    data.append(item)
            except KeyError:
                pass

    print_output(ctx.obj["options"], data, columns)


@get.command(
    short_help="obtain a list of all resources that are managed "
    "on a customer cluster via an ACM Policy via a Hive SelectorSyncSet."
)
@click.pass_context
def selectorsyncset_managed_hypershift_resources(ctx: click.Context) -> None:
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    clusters = get_clusters()
    oc_map = init_oc_map_from_clusters(
        clusters=clusters,
        secret_reader=secret_reader,
        integration="qontract-cli",
        thread_pool_size=1,
        init_api_resources=True,
    )
    columns = [
        "cluster",
        "SaaSFile_name",
        "SelectorSyncSet_name",
        "Policy_name",
        "kind",
        "namespace",
        "name",
    ]
    data = []
    for c in clusters:
        c_name = c.name
        oc = oc_map.get(c_name)
        if not oc or isinstance(oc, OCLogMsg):
            continue
        if "SelectorSyncSet" not in (oc.api_resources or []):
            continue
        selectorsyncsets = oc.get_all("SelectorSyncSet")["items"]
        for sss in selectorsyncsets:
            try:
                for policy_resource in sss["spec"]["resources"]:
                    if policy_resource["kind"] != "Policy":
                        continue
                    for pt in policy_resource["spec"]["policy-templates"]:
                        for ot in pt["objectDefinition"]["spec"]["object-templates"]:
                            resource = ot["objectDefinition"]
                            kind = resource["kind"]
                            namespace = resource["metadata"].get("namespace")
                            name = resource["metadata"]["name"]
                            item = {
                                "cluster": c_name,
                                "SaaSFile_name": sss["metadata"]["annotations"][
                                    "qontract.caller_name"
                                ],
                                "SelectorSyncSet_name": sss["metadata"]["name"],
                                "Policy_name": policy_resource["metadata"]["name"],
                                "kind": kind,
                                "namespace": namespace,
                                "name": name,
                            }
                            data.append(item)
            except KeyError:
                pass

    print_output(ctx.obj["options"], data, columns)


@get.command()
@click.option(
    "--aws-access-key-id",
    help="AWS access key id",
    default=os.environ.get("QONTRACT_CLI_EC2_JENKINS_WORKER_AWS_ACCESS_KEY_ID", None),
)
@click.option(
    "--aws-secret-access-key",
    help="AWS secret access key",
    default=os.environ.get(
        "QONTRACT_CLI_EC2_JENKINS_WORKER_AWS_SECRET_ACCESS_KEY", None
    ),
)
@click.option(
    "--aws-region",
    help="AWS region",
    default=os.environ.get("QONTRACT_CLI_EC2_JENKINS_WORKER_AWS_REGION", "us-east-1"),
)
@click.pass_context
def ec2_jenkins_workers(
    ctx: click.Context,
    aws_access_key_id: str,
    aws_secret_access_key: str,
    aws_region: str,
) -> None:
    """Prints a list of jenkins workers and their status."""
    if not aws_access_key_id or not aws_secret_access_key:
        raise click.ClickException(
            "AWS credentials not provided. Either set them in the environment "
            "QONTRACT_CLI_EC2_JENKINS_WORKER_AWS_ACCESS_KEY_ID "
            "and QONTRACT_CLI_EC2_JENKINS_WORKER_AWS_SECRET_ACCESS_KEY "
            "or pass them as arguments."
        )

    boto3.setup_default_session(
        aws_access_key_id=aws_access_key_id,
        aws_secret_access_key=aws_secret_access_key,
        region_name=aws_region,
    )
    client = boto3.client("autoscaling")
    ec2 = boto3.resource("ec2")
    results = []
    now = utc_now()
    columns = [
        "type",
        "id",
        "IP",
        "instance type",
        "launch time (utc)",
        "OS",
        "AMI",
    ]

    auto_scaling_groups = client.describe_auto_scaling_groups()["AutoScalingGroups"]
    for a in auto_scaling_groups:
        for i in a["Instances"]:
            lifecycle_state = i["LifecycleState"]
            if lifecycle_state != "InService":
                logging.info(
                    f"instance is in lifecycle state {lifecycle_state} - ignoring instance"
                )
                continue
            instance = ec2.Instance(i["InstanceId"])
            state = instance.state.get("Name")
            if state != "running":
                continue
            os = ""
            url = ""
            for t in instance.tags:
                if t.get("Key") == "os":
                    os = t.get("Value", "")
                if t.get("Key") == "jenkins_controller":
                    url = f"https://{t.get('Value', '').replace('-', '.')}.devshift.net/computer/{instance.id}"
            image = ec2.Image(instance.image_id)
            commit_url = ""
            for t in image.tags:
                if t.get("Key") == "infra_commit":
                    commit_url = f"https://gitlab.cee.redhat.com/app-sre/infra/-/tree/{t.get('Value')}"
            launch_emoji = "💫"
            launch_hours = (now - instance.launch_time).total_seconds() / 3600
            if launch_hours > 24:
                launch_emoji = "⏰"
            item = {
                "type": a["AutoScalingGroupName"],
                "id": f"[{instance.id}]({url})",
                "IP": instance.private_ip_address,
                "instance type": instance.instance_type,
                "launch time (utc)": f"{instance.launch_time.strftime('%Y-%m-%d %H:%M:%S')} {launch_emoji}",
                "OS": os,
                "AMI": f"[{image.name}]({commit_url})",
            }
            results.append(item)

    print_output(ctx.obj["options"], results, columns)


@get.command()
@click.argument("status-board-instance")
@click.pass_context
def slo_document_services(ctx: click.Context, status_board_instance: str) -> None:
    """Print SLO Documents Services"""
    columns = [
        "slo_doc_name",
        "product",
        "app",
        "slo",
        "sli_type",
        "sli_specification",
        "slo_details",
        "target",
        "target_unit",
        "window",
        "statusBoardEnabled",
    ]

    try:
        [sb] = [sb for sb in get_status_board() if sb.name == status_board_instance]
    except ValueError:
        print(f"Status-board instance '{status_board_instance}' not found.")
        sys.exit(1)

    desired_product_apps: dict[str, set[str]] = (
        StatusBoardExporterIntegration.get_product_apps(sb)
    )

    slodocs = []
    for slodoc in get_slo_documents():
        products = [ns.namespace.environment.product.name for ns in slodoc.namespaces]
        for slo in slodoc.slos or []:
            for product in products:
                if slodoc.app.parent_app:
                    app = f"{slodoc.app.parent_app.name}-{slodoc.app.name}"
                else:
                    app = slodoc.app.name

                # Skip if the (product, app) is not being generated by the status-board inventory
                if (
                    product not in desired_product_apps
                    or app not in desired_product_apps[product]
                ):
                    continue

                item = {
                    "slo_doc_name": slodoc.name,
                    "product": product,
                    "app": app,
                    "slo": slo.name,
                    "sli_type": slo.sli_type,
                    "sli_specification": slo.sli_specification,
                    "slo_details": slo.slo_details,
                    "target": slo.slo_target,
                    "target_unit": slo.slo_target_unit,
                    "window": slo.slo_parameters.window,
                    "statusBoardService": f"{product}/{slodoc.app.name}/{slo.name}",
                    "statusBoardEnabled": "statusBoard" in (slodoc.labels or {}),
                }
                slodocs.append(item)

    print_output(ctx.obj["options"], slodocs, columns)


@get.command()
@click.argument("file_path")
@click.pass_context
def alerts(ctx: click.Context, file_path: str) -> None:
    big_number = 10

    def sort_by_threshold(item: dict[str, str]) -> int:
        threshold = item["threshold"]
        if not threshold:
            return big_number * 60 * 24
        value = int(threshold[:-1])
        unit = threshold[-1]
        match unit:
            case "m":
                return value
            case "h":
                return value * 60
            case "d":
                return value * 60 * 24
            case _:
                return big_number * 60 * 24

    def sort_by_severity(item: dict[str, str]) -> int:
        match item["severity"].lower():
            case "critical":
                return 0
            case "warning":
                return 1
            case "info":
                return 2
            case _:
                return big_number

    with open(file_path, encoding="locale") as f:
        content = json.loads(f.read())

    columns = [
        "name",
        "summary",
        "severity",
        "threshold",
        "description",
    ]
    data = []
    prometheus_rules = content["items"]
    for prom_rule in prometheus_rules:
        groups = prom_rule["spec"]["groups"]
        for group in groups:
            rules = group["rules"]
            for rule in rules:
                name = rule.get("alert")
                summary = rule.get("annotations", {}).get("summary")
                message = rule.get("annotations", {}).get("message")
                severity = rule.get("labels", {}).get("severity")
                description = rule.get("annotations", {}).get("description")
                threshold = rule.get("for")
                if name:
                    data.append({
                        "name": name,
                        "summary": "`" + (summary or message).replace("\n", " ") + "`"
                        if summary or message
                        else "",
                        "severity": severity,
                        "threshold": threshold,
                        "description": "`" + description.replace("\n", " ") + "`"
                        if description
                        else "",
                    })
    ctx.obj["options"]["sort"] = False
    data = sorted(data, key=sort_by_threshold)
    data = sorted(data, key=sort_by_severity)
    print_output(ctx.obj["options"], data, columns)


@get.command()
@click.pass_context
@thread_pool_size(default=5)
def aws_cost_report(ctx: click.Context, thread_pool_size: int) -> None:
    command = AwsCostReportCommand.create(thread_pool_size=thread_pool_size)
    print(command.execute())


@get.command()
@click.pass_context
@thread_pool_size(default=5)
def openshift_cost_report(ctx: click.Context, thread_pool_size: int) -> None:
    command = OpenShiftCostReportCommand.create(thread_pool_size=thread_pool_size)
    print(command.execute())


@get.command()
@click.pass_context
@thread_pool_size(default=5)
def openshift_cost_optimization_report(
    ctx: click.Context, thread_pool_size: int
) -> None:
    command = OpenShiftCostOptimizationReportCommand.create(
        thread_pool_size=thread_pool_size
    )
    print(command.execute())


@get.command()
@click.pass_context
def osd_component_versions(ctx: click.Context) -> None:
    osd_environments = [
        e["name"] for e in queries.get_environments() if e["product"]["name"] == "OSDv4"
    ]
    data = []
    saas_files = get_saas_files()
    for sf in saas_files:
        for rt in sf.resource_templates:
            for t in rt.targets:
                if t.namespace.environment.name not in osd_environments:
                    continue
                item = {
                    "environment": t.namespace.environment.name,
                    "namespace": t.namespace.name,
                    "cluster": t.namespace.cluster.name,
                    "app": sf.app.name,
                    "saas_file": sf.name,
                    "resource_template": rt.name,
                    "ref": f"[{t.ref}]({rt.url}/blob/{t.ref}{rt.path})",
                }
                data.append(item)

    columns = [
        "environment",
        "namespace",
        "cluster",
        "app",
        "saas_file",
        "resource_template",
        "ref",
    ]
    print_output(ctx.obj["options"], data, columns)


class MigrationStatusCount:
    def __init__(self, app: str) -> None:
        self.app = app
        self._source = 0
        self._target = 0

    def inc(self, source_or_target: str) -> None:
        match source_or_target:
            case "source":
                self._source += 1
            case "target":
                self._target += 1
            case _:
                raise ValueError("hcp migration label must be source or target")

    @property
    def classic(self) -> int:
        return self._source

    @property
    def hcp(self) -> int:
        return self._target

    @property
    def total(self) -> int:
        return self.classic + self.hcp

    @property
    def progress(self) -> float:
        return round(self.hcp / self.total * 100, 0)

    @property
    def item(self) -> dict[str, Any]:
        return {
            "app": self.app,
            "classic": self.classic or "0",
            "hcp": self.hcp or "0",
            "progress": self.progress or "0",
        }


@get.command()
@click.pass_context
def hcp_migration_status(ctx: click.Context) -> None:
    counts: dict[str, MigrationStatusCount] = {}
    total_count = MigrationStatusCount("total")
    saas_files = get_saas_files()
    for sf in saas_files:
        if sf.publish_job_logs:
            # ignore post deployment test saas files
            continue
        for rt in sf.resource_templates:
            if rt.provider == "directory" or "dashboard" in rt.name:
                # ignore grafana dashboards
                continue
            for t in rt.targets:
                if t.namespace.name.startswith("openshift-"):
                    # ignore openshift namespaces
                    continue
                if t.namespace.path.startswith("/openshift/"):
                    # ignore per-cluster namespaces
                    continue
                if t.delete:
                    continue
                if not t.namespace.cluster.labels:
                    continue
                if hcp_migration := t.namespace.cluster.labels.get("hcp_migration"):
                    app = sf.app.parent_app.name if sf.app.parent_app else sf.app.name
                    counts.setdefault(app, MigrationStatusCount(app))
                    counts[app].inc(hcp_migration)
                    total_count.inc(hcp_migration)

    data = [c.item for c in counts.values()]
    print(
        f"SUMMARY: {total_count.hcp} / {total_count.total} COMPLETED ({total_count.progress}%)"
    )
    columns = ["app", "classic", "hcp", "progress"]
    print_output(ctx.obj["options"], data, columns)


@get.command()
@click.pass_context
def systems_and_tools(ctx: click.Context) -> None:
    print(
        f"This report is obtained from app-interface Graphql endpoint available at: {config.get_config()['graphql']['server']}"
    )
    inventory = get_systems_and_tools_inventory()
    print_output(ctx.obj["options"], inventory.data, inventory.columns)


@get.command(
    name="secret-inventory",
    short_help="get read-only Vault secret inventory derived from GraphQL and Vault RBAC",
)
@click.option(
    "--vault-instance",
    default=None,
    help="Scope Vault policies and mounts to one Vault instance address (defaults to vault.server in config).",
)
@click.option(
    "--app",
    default=None,
    help="Filter to secrets owned or consumed by the specified app.",
)
@click.option(
    "--mount",
    default=None,
    help="Filter to secrets under the specified Vault mount.",
)
@click.option(
    "--vault-output-path",
    default="",
    help="Vault output prefix used by ERv1 terraform-resources (defaults to vault.output_path in config).",
)
@click.option(
    "--only-gaps",
    is_flag=True,
    default=False,
    help="Show only secrets with at least one ownership or metadata gap.",
)
@click.pass_context
def secret_inventory(
    ctx: click.Context,
    vault_instance: str | None,
    app: str | None,
    mount: str | None,
    vault_output_path: str,
    only_gaps: bool,
) -> None:
    from tools.cli_commands.secret_inventory import (
        CLI_COLUMNS,
        build_inventory,
        filter_inventory,
        get_configured_vault_output_path,
        get_configured_vault_server,
        query_inventory_data,
        render_markdown_report,
        to_cli_rows,
        validate_scoped_consumer_vault,
        validate_scoped_vault_output_path,
    )

    configured_vault_server = get_configured_vault_server()
    effective_vault_instance = vault_instance or configured_vault_server
    effective_vault_output_path = (
        vault_output_path or get_configured_vault_output_path()
    )
    try:
        consumer_vault_instance = validate_scoped_consumer_vault(
            effective_vault_instance,
            configured_vault_server,
        )
        erv1_vault_output_path = validate_scoped_vault_output_path(
            effective_vault_instance,
            effective_vault_output_path,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    gql_data = query_inventory_data(gql.get_api().query)
    try:
        records = build_inventory(
            gql_data,
            vault_instance=effective_vault_instance,
            consumer_vault_instance=consumer_vault_instance,
            erv1_vault_output_path=erv1_vault_output_path,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    filtered = filter_inventory(records, app=app, mount=mount, only_gaps=only_gaps)
    output_fmt = ctx.obj["options"].get("output")
    if output_fmt == "md":
        print(
            render_markdown_report(filtered, vault_instance=effective_vault_instance),
            end="",
        )
    else:
        max_consumers = None if output_fmt in {"json", "yaml"} else 3
        print_output(
            ctx.obj["options"],
            to_cli_rows(filtered, max_consumers=max_consumers),
            CLI_COLUMNS,
        )


@get.command(short_help="get integration logs")
@click.argument("integration_name")
@click.option(
    "--environment_name", default="production", help="environment to get logs from"
)
@click.pass_context
def logs(ctx: click.Context, integration_name: str, environment_name: str) -> None:
    integrations = [
        i
        for i in integrations_gql.query(query_func=gql.get_api().query).integrations
        or []
        if i.name == integration_name
    ]
    if not integrations:
        print("integration not found")
        return
    integration = integrations[0]
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    managed = integration.managed
    if not managed:
        print("integration is not managed")
        return
    namespaces = [
        m.namespace
        for m in managed
        if m.namespace.cluster.labels
        and m.namespace.cluster.labels.get("environment") == environment_name
    ]
    if not namespaces:
        print(f"no managed {environment_name} namespace found")
        return
    namespace = namespaces[0]
    cluster = namespaces[0].cluster
    automation_token = resolve_automation_token(
        cluster.automation_tokens, cluster.automation_token
    )
    if not automation_token:
        print("cluster automation token not found")
        return
    token = secret_reader.read_secret(automation_token)

    command = f"oc --server {cluster.server_url} --token {token} --namespace {namespace.name} logs -c int -l app=qontract-reconcile-{integration.name}"
    print(command)


@get.command
@click.pass_context
def jenkins_jobs(ctx: click.Context) -> None:
    jenkins_configs = queries.get_jenkins_configs()

    # stats dicts
    apps = {}
    totals = {"rhel8": 0, "other": 0}

    for jc in jenkins_configs:
        app_name = jc["app"]["name"]

        if app_name not in apps:
            apps[app_name] = {"rhel8": 0, "other": 0}

        config = json.loads(jc["config"]) if jc["config"] else []
        for c in config:
            if "project" not in c:
                continue

            project = c["project"]
            root_node = project.get("node") or ""
            if "jobs" not in project:
                continue

            for pj in project["jobs"]:
                for job in pj.values():
                    node = job.get("node", root_node)
                    if node in {"rhel8", "rhel8-app-interface"}:
                        apps[app_name]["rhel8"] += 1
                        totals["rhel8"] += 1
                    else:
                        apps[app_name]["other"] += 1
                        totals["other"] += 1

    results = [
        {"app": app} | stats
        for app, stats in sorted(apps.items(), key=lambda i: i[0].lower())
        if not (stats["other"] == 0 and stats["rhel8"] == 0)
    ]
    results.append({"app": "TOTALS"} | totals)

    if ctx.obj["options"]["output"] == "md":
        json_table = {
            "filter": True,
            "fields": [
                {"key": "app"},
                {"key": "other"},
                {"key": "rhel8"},
            ],
            "items": results,
        }

        print(
            f"""
You can view the source of this Markdown to extract the JSON data.

{len(results)} apps with Jenkins jobs

```json:table
{json.dumps(json_table)}
```
            """
        )
    else:
        columns = ["app", "other", "rhel8"]
        ctx.obj["options"]["sort"] = False
        print_output(ctx.obj["options"], results, columns)


@get.command
@click.pass_context
def container_image_details(ctx: click.Context) -> None:
    apps = get_apps_quay_repos_escalation_policies()
    data: list[dict[str, str | list[str]]] = []
    for app in apps:
        app_name = f"{app.parent_app.name}/{app.name}" if app.parent_app else app.name
        ep_channels = app.escalation_policy.channels
        email = ep_channels.email
        slack = ep_channels.slack_user_group[0].handle
        for org_items in app.quay_repos or []:
            org_name = org_items.org.name
            for repo in org_items.items or []:
                repository = f"quay.io/{org_name}/{repo.name}"
                item: dict[str, str | list[str]] = {
                    "app": app_name,
                    "repository": repository,
                    "email": email,
                    "slack": slack,
                }
                data.append(item)

    if ctx.obj["options"]["output"] == "md":
        json_table = {
            "filter": True,
            "fields": [
                {"key": "app", "sortable": True},
                {"key": "repository", "sortable": True},
                {"key": "email", "sortable": True},
                {"key": "slack", "sortable": True},
            ],
            "items": data,
        }

        print(
            f"""
You can view the source of this Markdown to extract the JSON data.

{len(data)} container images found.

```json:table
{json.dumps(json_table)}
```
            """
        )
    else:
        columns = [
            "app",
            "repository",
            "email",
            "slack",
        ]
        ctx.obj["options"]["sort"] = False
        print_output(ctx.obj["options"], data, columns)


@get.command
@click.pass_context
def change_log_tracking(ctx: click.Context) -> None:
    repo_url = get_app_interface_repo_url()
    change_types = fetch_change_type_processors(gql.get_api(), NoOpFileDiffResolver())
    state = init_state(integration=cl.QONTRACT_INTEGRATION)
    change_log = ChangeLog(**state.get(BUNDLE_DIFFS_OBJ))
    data: list[dict[str, str]] = []
    for change_log_item in change_log.items:
        commit = change_log_item.commit
        covered_change_types_descriptions = [
            ct.description
            for ct in change_types
            if ct.name in change_log_item.change_types
        ]
        data.append({
            "commit": f"[{commit[:7]}]({repo_url}/commit/{commit})",
            "merged_at": change_log_item.merged_at,
            "apps": ", ".join(change_log_item.apps),
            "changes": ", ".join(covered_change_types_descriptions),
        })

    # TODO(mafriedm): Fix this
    ctx.obj["options"]["sort"] = False
    columns = ["commit", "merged_at", "apps", "changes"]
    print_output(ctx.obj["options"], data, columns)


@root.group()
@environ(["APP_INTERFACE_STATE_BUCKET"])
@click.pass_context
def state(ctx: click.Context) -> None:
    pass


@state.command()
@click.argument("integration", default="")
@click.pass_context
def ls(ctx: click.Context, integration: str) -> None:
    state = init_state(integration=integration)
    keys = state.ls()
    # if integration in not defined the 2th token will be the integration name
    key_index = 1 if integration else 2
    table_content = [
        {
            "integration": integration or k.split("/")[1],
            "key": "/".join(k.split("/")[key_index:]),
        }
        for k in keys
    ]
    print_output(
        {"output": "table", "sort": False}, table_content, ["integration", "key"]
    )


@state.command(name="get")
@click.argument("integration")
@click.argument("key")
@click.pass_context
def state_get(ctx: click.Context, integration: str, key: str) -> None:
    state = init_state(integration=integration)
    value = state.get(key)
    print(value)


@state.command()
@click.argument("integration")
@click.argument("key")
@click.pass_context
def add(ctx: click.Context, integration: str, key: str) -> None:
    state = init_state(integration=integration)
    state.add(key)


@state.command(name="set")
@click.argument("integration")
@click.argument("key")
@click.argument("value")
@click.pass_context
def state_set(ctx: click.Context, integration: str, key: str, value: str) -> None:
    state = init_state(integration=integration)
    state.add(key, value=value, force=True)


@state.command()
@click.argument("integration")
@click.argument("key")
@click.pass_context
def rm(ctx: click.Context, integration: str, key: str) -> None:
    state = init_state(integration=integration)
    state.rm(key)


@root.group()
@environ(["APP_INTERFACE_STATE_BUCKET"])
@click.pass_context
def early_exit_cache(ctx: click.Context) -> None:
    pass


@early_exit_cache.command(name="head")
@click.option(
    "-i",
    "--integration",
    help="Integration name.",
    required=True,
)
@click.option(
    "-v",
    "--integration-version",
    help="Integration version.",
    required=True,
)
@click.option(
    "--dry-run/--no-dry-run",
    help="",
    default=False,
)
@click.option(
    "-c",
    "--cache-source",
    help="Cache source. It should be a JSON string.",
    required=True,
)
@click.option(
    "-s",
    "--shard",
    help="Shard",
    default="",
)
@click.pass_context
def early_exit_cache_head(
    ctx: click.Context,
    integration: str,
    integration_version: str,
    dry_run: bool,
    cache_source: str,
    shard: str,
) -> None:
    with EarlyExitCache.build() as cache:
        cache_key = CacheKey(
            integration=integration,
            integration_version=integration_version,
            dry_run=dry_run,
            cache_source=json.loads(cache_source),
            shard=shard,
        )
        print(f"cache_source_digest: {cache_key.cache_source_digest}")
        result = cache.head(cache_key)
        print(result)


@early_exit_cache.command(name="get")
@click.option(
    "-i",
    "--integration",
    help="Integration name.",
    required=True,
)
@click.option(
    "-v",
    "--integration-version",
    help="Integration version.",
    required=True,
)
@click.option(
    "--dry-run/--no-dry-run",
    help="",
    default=False,
)
@click.option(
    "-c",
    "--cache-source",
    help="Cache source. It should be a JSON string.",
    required=True,
)
@click.option(
    "-s",
    "--shard",
    help="Shard",
    default="",
)
@click.pass_context
def early_exit_cache_get(
    ctx: click.Context,
    integration: str,
    integration_version: str,
    dry_run: bool,
    cache_source: str,
    shard: str,
) -> None:
    with EarlyExitCache.build() as cache:
        cache_key = CacheKey(
            integration=integration,
            integration_version=integration_version,
            dry_run=dry_run,
            cache_source=json.loads(cache_source),
            shard=shard,
        )
        value = cache.get(cache_key)
        print(value)


@early_exit_cache.command(name="set")
@click.option(
    "-i",
    "--integration",
    help="Integration name.",
    required=True,
)
@click.option(
    "-v",
    "--integration-version",
    help="Integration version.",
    required=True,
)
@click.option(
    "--dry-run/--no-dry-run",
    help="",
    default=False,
)
@click.option(
    "-c",
    "--cache-source",
    help="Cache source. It should be a JSON string.",
    required=True,
)
@click.option(
    "-s",
    "--shard",
    help="Shard",
    default="",
)
@click.option(
    "-p",
    "--payload",
    help="Payload in Cache value. It should be a JSON string.",
    required=True,
)
@click.option(
    "-l",
    "--log-output",
    help="Log output.",
    default="",
)
@click.option(
    "-a",
    "--applied-count",
    help="Log output.",
    default=0,
    type=int,
)
@click.option(
    "-t",
    "--ttl",
    help="TTL, in seconds.",
    default=60,
    type=int,
)
@click.option(
    "-d",
    "--latest-cache-source-digest",
    help="Latest cache source digest.",
    default="",
)
@click.pass_context
def early_exit_cache_set(
    ctx: click.Context,
    integration: str,
    integration_version: str,
    dry_run: bool,
    cache_source: str,
    shard: str,
    payload: str,
    log_output: str,
    applied_count: int,
    ttl: int,
    latest_cache_source_digest: str,
) -> None:
    with EarlyExitCache.build() as cache:
        cache_key = CacheKey(
            integration=integration,
            integration_version=integration_version,
            dry_run=dry_run,
            cache_source=json.loads(cache_source),
            shard=shard,
        )
        cache_value = CacheValue(
            payload=json.loads(payload),
            log_output=log_output,
            applied_count=applied_count,
        )
        cache.set(cache_key, cache_value, ttl, latest_cache_source_digest)


@early_exit_cache.command(name="delete")
@click.option(
    "-i",
    "--integration",
    help="Integration name.",
    required=True,
)
@click.option(
    "-v",
    "--integration-version",
    help="Integration version.",
    required=True,
)
@click.option(
    "--dry-run/--no-dry-run",
    help="",
    default=False,
)
@click.option(
    "-d",
    "--cache-source-digest",
    help="Cache source digest.",
    required=True,
)
@click.option(
    "-s",
    "--shard",
    help="Shard",
    default="",
)
@click.pass_context
def early_exit_cache_delete(
    ctx: click.Context,
    integration: str,
    integration_version: str,
    dry_run: bool,
    cache_source_digest: str,
    shard: str,
) -> None:
    with EarlyExitCache.build() as cache:
        cache_key_with_digest = CacheKeyWithDigest(
            integration=integration,
            integration_version=integration_version,
            dry_run=dry_run,
            cache_source_digest=cache_source_digest,
            shard=shard,
        )
        cache.delete(cache_key_with_digest)
        print("deleted")


@root.command()
@click.argument("cluster")
@click.argument("namespace")
@click.argument("kind")
@click.argument("name")
@click.option(
    "-p",
    "--path",
    help="Only show templates that match with the given path.",
)
@click.option(
    "-s",
    "--secret-reader",
    default="vault",
    help="Location to read secrets.",
    type=click.Choice(["config", "vault"]),
)
@click.pass_context
def template(
    ctx: click.Context,
    cluster: str,
    namespace: str,
    kind: str,
    name: str,
    path: str,
    secret_reader: str,
) -> None:
    gqlapi = gql.get_api()
    data = gqlapi.query(orb.NAMESPACES_QUERY)
    if not data:
        raise ValueError("no namespaces found")
    namespaces = data.get("namespaces", [])
    namespaces_info = [
        n
        for n in namespaces
        if n["cluster"]["name"] == cluster and n["name"] == namespace
    ]
    if len(namespaces_info) != 1:
        print(f"{cluster}/{namespace} error")
        sys.exit(1)

    namespace_info = namespaces_info[0]
    settings = get_openshift_resources_settings()
    reader = create_secret_reader(use_vault=secret_reader == "vault")

    if path and path.startswith("resources"):
        path = path.replace("resources", "", 1)

    ob.aggregate_shared_resources(namespace_info, "openshiftResources")
    openshift_resources = namespace_info.get("openshiftResources")
    for r in openshift_resources:
        resource_path = r.get("resource", {}).get("path")
        if path and path != resource_path:
            continue
        openshift_resource = orb.fetch_openshift_resource(
            r, namespace_info, repo_url=settings.repo_url, secret_reader=reader
        )
        if openshift_resource.kind.lower() != kind.lower():
            continue
        if openshift_resource.name != name:
            continue
        print_output({"output": "yaml", "sort": False}, openshift_resource.body)  # type: ignore
        break


@root.command()
@binary(["promtool"])
@binary_version(
    "promtool",
    ["--version"],
    promtool.PROMTOOL_VERSION_REGEX,
    promtool.PROMTOOL_VERSION,
)
@click.argument("path")
@click.argument("cluster")
@click.option(
    "-n",
    "--namespace",
    default="openshift-customer-monitoring",
    help="Cluster namespace where the rules are deployed. It defaults to "
    "openshift-customer-monitoring.",
)
@click.option(
    "-s",
    "--secret-reader",
    default="vault",
    help="Location to read secrets.",
    type=click.Choice(["config", "vault"]),
)
@click.pass_context
def run_prometheus_test(
    ctx: click.Context, path: str, cluster: str, namespace: str, secret_reader: str
) -> None:
    """Run prometheus tests for the rule associated with the test in the PATH from given
    CLUSTER/NAMESPACE"""

    if path.startswith("resources"):
        path = path.replace("resources", "", 1)

    namespace_with_prom_rules, _ = orb.get_namespaces(
        ["prometheus-rule"],
        cluster_names=[cluster] if cluster else [],
        namespace_name=namespace,
    )

    rtf = None
    for ns in namespace_with_prom_rules:
        for resource in ns["openshiftResources"]:
            tests = resource.get("tests") or []
            if path not in tests:
                continue

            rtf = ptr.RuleToFetch(namespace=ns, resource=resource)
            break

    if not rtf:
        print(f"No test found with {path} in {cluster}/{namespace}")
        sys.exit(1)

    test = ptr.fetch_rule_and_tests(
        rule=rtf,
        secret_reader=create_secret_reader(use_vault=secret_reader == "vault"),
        repo_url=get_openshift_resources_settings().repo_url,
        cache=Jinja2TemplateCache(),
        test_content_cache={},
    )
    ptr.run_test(test=test, alerting_services=get_alerting_services())

    print(test.result)
    if test.result is None:
        sys.exit(1)


@root.command()
@binary(["amtool"])
@binary_version(
    "amtool", ["--version"], amtool.AMTOOL_VERSION_REGEX, amtool.AMTOOL_VERSION
)
@click.argument("cluster")
@click.argument("namespace")
@click.argument("rules_path")
@click.option(
    "-a",
    "--alert-name",
    help="Alert name in RULES_PATH. Receivers for all alerts will be returned if not "
    "specified.",
)
@click.option(
    "-c",
    "--alertmanager-secret-path",
    default="/observability/alertmanager/alertmanager-instance.secret.yaml",
    help="Alert manager secret path.",
)
@click.option(
    "-n",
    "--alertmanager-namespace",
    default="openshift-customer-monitoring",
    help="Alertmanager namespace.",
)
@click.option(
    "-k",
    "--alertmanager-secret-key",
    default="alertmanager.yaml",
    help="Alertmanager config key in secret.",
)
@click.option(
    "-s",
    "--secret-reader",
    default="vault",
    help="Location to read secrets.",
    type=click.Choice(["config", "vault"]),
)
@click.option(
    "-l",
    "--additional-label",
    help="Additional label in key=value format. It can be specified multiple times. If "
    "the same label is defined in the alert, the additional label will have "
    "precedence.",
    multiple=True,
)
@click.pass_context
def alert_to_receiver(
    ctx: click.Context,
    cluster: str,
    namespace: str,
    rules_path: str,
    alert_name: str,
    alertmanager_secret_path: str,
    alertmanager_namespace: str,
    alertmanager_secret_key: str,
    secret_reader: str,
    additional_label: list[str],
) -> None:
    additional_labels = {}
    for al in additional_label:
        try:
            key, value = al.split("=")
        except ValueError:
            print(f"Additional label {al} not passed using key=value format")
            sys.exit(1)

        if not key or not value:
            print(f"Additional label {al} not passed using key=value format")
            sys.exit(1)

        additional_labels[key] = value

    gqlapi = gql.get_api()
    data = gqlapi.query(orb.NAMESPACES_QUERY)
    if not data:
        raise ValueError("no namespaces found")
    namespaces = data.get("namespaces", [])
    cluster_namespaces = [n for n in namespaces if n["cluster"]["name"] == cluster]

    if len(cluster_namespaces) == 0:
        print(f"Unknown cluster {cluster}")
        sys.exit(1)

    settings = get_openshift_resources_settings()
    reader = create_secret_reader(use_vault=secret_reader == "vault")

    # Get alertmanager config
    am_config = ""
    for ni in cluster_namespaces:
        if ni["name"] != alertmanager_namespace:
            continue
        ob.aggregate_shared_resources(ni, "openshiftResources")
        for r in ni.get("openshiftResources"):
            if r.get("resource", {}).get("path") != alertmanager_secret_path:
                continue
            openshift_resource = orb.fetch_openshift_resource(
                r, ni, repo_url=settings.repo_url, secret_reader=reader
            )
            body = openshift_resource.body
            if "data" in body:
                am_config = base64.b64decode(
                    body["data"][alertmanager_secret_key]
                ).decode("utf-8")
            elif "stringData" in body:
                am_config = body["stringData"][alertmanager_secret_key]
            else:
                print("Cannot get alertmanager configuration")
                sys.exit(1)
        break

    rule_spec = {}
    for ni in cluster_namespaces:
        if ni["name"] != namespace:
            continue
        for r in ni.get("openshiftResources"):
            if r.get("resource", {}).get("path") != rules_path:
                continue
            openshift_resource = orb.fetch_openshift_resource(
                r, ni, repo_url=settings.repo_url, secret_reader=reader
            )
            if openshift_resource.kind.lower() != "prometheusrule":
                print(f"Object in {rules_path} is not a PrometheusRule")
                sys.exit(1)
            rule_spec = openshift_resource.body["spec"]

            break  # openshift resource
        break  # cluster_namespaces

    if not rule_spec:
        print(
            f"Cannot find any rule in {rules_path} from cluster {cluster} and "
            f"namespace {namespace}"
        )
        sys.exit(1)

    alert_labels: list[dict] = []
    for group in rule_spec["groups"]:
        for rule in group["rules"]:
            try:
                # alertname label is added automatically by Prometheus.
                alert_labels.append(
                    {"alertname": rule["alert"]} | rule["labels"] | additional_labels
                )
            except KeyError:
                print("Skipping rule with no alert and/or labels", file=sys.stderr)

    if alert_name:
        alert_labels = [al for al in alert_labels if al["alertname"] == alert_name]

        if not alert_labels:
            print(f"Cannot find alert {alert_name} in rules {rules_path}")
            sys.exit(1)

    for label in alert_labels:
        result = amtool.config_routes_test(am_config, label)
        if not result:
            print(f"Error running amtool: {result}")
            sys.exit(1)
        print("|".join([label["alertname"], str(result)]))


@root.command()
@click.option("--app-name", default=None, help="app to act on.")
@click.option("--saas-file-name", default=None, help="saas-file to act on.")
@click.option("--env-name", default=None, help="environment to use for parameters.")
@click.pass_context
def saas_dev(
    ctx: click.Context,
    app_name: str | None = None,
    saas_file_name: str | None = None,
    env_name: str | None = None,
) -> None:
    if not env_name:
        print("env-name must be defined")
        return
    saas_files = get_saas_files(saas_file_name, env_name, app_name)
    if not saas_files:
        print("no saas files found")
        sys.exit(1)

    for saas_file in saas_files:
        for rt in saas_file.resource_templates:
            for target in rt.targets:
                if target.namespace.environment.name != env_name:
                    continue

                parameters = TargetSpec(
                    saas_file=saas_file,
                    resource_template=rt,
                    target=target,
                    # process_template options
                    image_auth=None,  # type: ignore[arg-type]
                    hash_length=None,  # type: ignore[arg-type]
                    github=None,  # type: ignore[arg-type]
                    target_config_hash=None,  # type: ignore[arg-type]
                    secret_reader=None,  # type: ignore[arg-type]
                ).parameters()

                parameters_cmd = ""
                for k, v in parameters.items():
                    parameters_cmd += f' -p {k}="{v}"'
                raw_url = rt.url.replace("github.com", "raw.githubusercontent.com")
                if "gitlab" in raw_url:
                    raw_url += "/raw"
                raw_url += "/" + target.ref
                raw_url += rt.path
                cmd = (
                    "oc process --local --ignore-unknown-parameters"
                    + f"{parameters_cmd} -f {raw_url}"
                    + f" | oc apply -n {target.namespace.name} -f - --dry-run"
                )
                print(cmd)


@root.command()
@click.option("--saas-file-name", default=None, help="saas-file to act on.")
@click.option("--app-name", default=None, help="app to act on.")
@click.pass_context
def saas_targets(
    ctx: click.Context, saas_file_name: str | None = None, app_name: str | None = None
) -> None:
    """Resolve namespaceSelectors and print all resulting targets of a saas file."""
    console = Console()
    if not saas_file_name and not app_name:
        console.print("[b red]saas-file-name or app-name must be given")
        sys.exit(1)

    saas_files = get_saas_files(name=saas_file_name, app_name=app_name)
    if not saas_files:
        console.print("[b red]no saas files found")
        sys.exit(1)

    SaasHerder.resolve_templated_parameters(saas_files)
    root = Tree("Saas Files", highlight=True, hide_root=True)
    for saas_file in saas_files:
        saas_file_node = root.add(f":notebook: Saas File: [b green]{saas_file.name}")
        for rt in saas_file.resource_templates:
            rt_node = saas_file_node.add(
                f":page_with_curl: Resource Template: [b blue]{rt.name}"
            )
            for target in rt.targets:
                info = Table("Key", "Value")
                info.add_row("Ref", target.ref)
                info.add_row(
                    "Cluster/Namespace",
                    f"{target.namespace.cluster.name}/{target.namespace.name}",
                )

                if target.parameters:
                    param_table = Table("Key", "Value", box=box.MINIMAL)
                    for k, v in target.parameters.items():
                        param_table.add_row(k, str(v))
                    info.add_row("Parameters", param_table)

                if target.secret_parameters:
                    param_table = Table(
                        "Name", "Path", "Field", "Version", box=box.MINIMAL
                    )
                    for secret in target.secret_parameters:
                        param_table.add_row(
                            secret.name,
                            secret.secret.path,
                            secret.secret.field,
                            str(secret.secret.version),
                        )
                    info.add_row("Secret Parameters", param_table)

                rt_node.add(
                    Group(f"🎯 Target: [b yellow]{target.name or 'No name'}", info)
                )

    console.print(root)


@root.command()
@click.argument("query")
@click.option(
    "--output",
    "-o",
    help="output type",
    default="json",
    type=click.Choice(["json", "yaml"]),
)
def query(output: str, query: str) -> None:
    """Run a raw GraphQL query"""
    gqlapi = gql.get_api()
    result = gqlapi.query(query)

    if output == "yaml":
        print(yaml.safe_dump(result))
    elif output == "json":
        print(json.dumps(result))


@root.command()
@click.argument("cluster")
@click.argument("query")
def promquery(cluster: str, query: str) -> None:
    """Run a PromQL query"""
    config_data = config.get_config()
    prom_auth = {"path": config_data["promql-auth"]["secret_path"], "field": "token"}
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    prom_user, prom_pass = secret_reader.read(prom_auth).split(":")

    url = f"https://prometheus.{cluster}.devshift.net/api/v1/query"

    response = requests.get(
        url, params={"query": query}, auth=(prom_user, prom_pass), timeout=60
    )
    response.raise_for_status()

    print(json.dumps(response.json(), indent=4))


@root.command()
@click.option(
    "--app-path",
    help="Path in app-interface of the app.yml being reviewed (ex. /services/$APP_NAME/app.yml",
)
@click.option(
    "--parent-ticket",
    help="JIRA ticket to link all found issues to (ex. APPSRE-NNNN)",
    default=None,
)
@click.option(
    "--jiraboard",
    help="JIRA board where to send any new tickets. If not "
    "provided, the folder found in the application's escalation "
    "policy will be used. (ex. APPSRE)",
    default=None,
)
@click.option(
    "--jiradef",
    help="Path to the JIRA server's definition in app-interface ("
    "ex. /teams/$TEAM_NAME/jira/$JIRA_FILE.yaml",
    default=None,
)
@click.option(
    "--create-parent-ticket/--no-create-parent-ticket",
    help="Whether to create a parent ticket if none was provided",
    default=False,
)
@click.option(
    "--dry-run/--no-dry-run",
    help="Do not/do create tickets for failed checks",
    default=False,
)
def sre_checkpoint_metadata(
    app_path: str,
    parent_ticket: str,
    jiraboard: str,
    jiradef: str,
    create_parent_ticket: bool,
    dry_run: bool,
) -> None:
    """Check an app path for checkpoint-related metadata."""
    data = queries.get_app_metadata(app_path)
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)

    app = data[0]

    if jiradef:
        assert jiraboard
        board_info = queries.get_simple_jira_boards(jiradef)
    else:
        board_info = app["escalationPolicy"]["channels"]["jiraBoard"]
    assert board_info  # make mypy happy
    board = board_info[0]
    # Overrides for easier testing
    if jiraboard:
        board["name"] = jiraboard
    report_invalid_metadata(
        app=app,
        path=app_path,
        board=board,
        secret_reader=secret_reader,
        parent=parent_ticket,
        dry_run=dry_run,
    )


@root.command()
@click.option("--vault-path", help="Path to the secret in vault")
@click.option(
    "--vault-secret-version",
    help="Optionally also specify the secret's version",
    type=int,
    default=-1,
)
@click.option("--file-path", help="Local file path to the secret")
@click.option("--openshift-path", help="{cluster}/{namespace}/{secret}")
@click.option(
    "-o",
    "--output",
    help="File to print encrypted output to. If not set, prints to stdout.",
)
@click.option(
    "--for-user",
    help="OrgName of user whose gpg key will be used for encryption",
    default=None,
    required=True,
)
def gpg_encrypt(
    vault_path: str,
    vault_secret_version: int,
    file_path: str,
    openshift_path: str,
    output: str,
    for_user: str,
) -> None:
    """
    Encrypt the specified secret (local file, vault or openshift) with a
    given users gpg key. This is intended for easily sharing secrets with
    customers in case of emergency. The command requires access to
    a running gql server.
    """
    return GPGEncryptCommand.create(
        command_data=GPGEncryptCommandData(
            vault_secret_path=vault_path,
            vault_secret_version=vault_secret_version,
            secret_file_path=file_path,
            openshift_path=openshift_path,
            output=output,
            target_user=for_user,
        ),
    ).execute()


@root.command()
@click.option("--channel", help="the channel that state is part of")
@click.option("--sha", help="the commit sha we want state for")
@environ(["APP_INTERFACE_STATE_BUCKET"])
def get_promotion_state(channel: str, sha: str) -> None:
    from tools.saas_promotion_state.saas_promotion_state import (
        SaasPromotionState,
    )

    bucket = os.environ.get("APP_INTERFACE_STATE_BUCKET")
    region = os.environ.get("APP_INTERFACE_STATE_BUCKET_REGION", "us-east-1")
    promotion_state = SaasPromotionState.create(promotion_state=None, saas_files=None)
    for publisher_id, state in promotion_state.get(channel=channel, sha=sha).items():
        print()
        if not state:
            print(f"No state found for {publisher_id=}")
        else:
            print(f"{publisher_id=}")
            print(
                f"State link: https://{region}.console.aws.amazon.com/s3/object/{bucket}?region={region}&bucketType=general&prefix=state/openshift-saas-deploy/promotions_v2/{channel}/{publisher_id}/{sha}"
            )
            print(f"Content: {state}")


@root.command()
@click.option("--channel", help="the channel that state is part of")
@click.option("--sha", help="the commit sha we want state for")
@click.option("--publisher-id", help="the publisher id we want state for")
@environ(["APP_INTERFACE_STATE_BUCKET"])
def mark_promotion_state_successful(channel: str, sha: str, publisher_id: str) -> None:
    from tools.saas_promotion_state.saas_promotion_state import (
        SaasPromotionState,
    )

    promotion_state = SaasPromotionState.create(promotion_state=None, saas_files=None)
    print(f"Current states for {publisher_id=}")
    print(promotion_state.get(channel=channel, sha=sha).get(publisher_id, None))
    print()
    print("Pushing new state ...")
    promotion_state.set_successful(channel=channel, sha=sha, publisher_uid=publisher_id)
    print()
    print(f"New state for {publisher_id=}")
    print(promotion_state.get(channel=channel, sha=sha).get(publisher_id, None))


@root.command()
@click.option("--change-type-name")
@click.option("--role-name")
@click.option(
    "--app-interface-path",
    help="filesystem path to a local app-interface repo",
    default=os.environ.get("APP_INTERFACE_PATH", None),
)
def test_change_type(
    change_type_name: str, role_name: str, app_interface_path: str
) -> None:
    from reconcile.change_owners import tester

    # tester.test_change_type(change_type_name, datafile_path)
    tester.test_change_type_in_context(change_type_name, role_name, app_interface_path)


@root.group()
@click.option(
    "--provision-provider",
    required=True,
    help="externalResources.provider",
    default="aws",
)
@click.option(
    "--provisioner",
    required=True,
    help="externalResources.provisioner.name. E.g. app-sre-stage",
    prompt=True,
)
@click.option(
    "--provider",
    required=True,
    help="externalResources.resources.provider. E.g. rds, msk, ...",
    prompt=True,
)
@click.option(
    "--identifier",
    required=True,
    help="externalResources.resources.identifier. E.g. erv2-example",
    prompt=True,
)
@click.pass_context
def external_resources(
    ctx: click.Context,
    provision_provider: str,
    provisioner: str,
    provider: str,
    identifier: str,
) -> None:
    """External resources commands"""
    ctx.obj["provision_provider"] = provision_provider
    ctx.obj["provisioner"] = provisioner
    ctx.obj["provider"] = provider
    ctx.obj["identifier"] = identifier
    vault_settings = get_app_interface_vault_settings()
    ctx.obj["secret_reader"] = create_secret_reader(use_vault=vault_settings.vault)


@external_resources.command()
@click.pass_context
def get_input(ctx: click.Context) -> None:
    """Gets the input data for an external resource asset. Input data is what is used
    in the Reconciliation Job to manage the resource."""
    erv2cli = Erv2Cli(
        provision_provider=ctx.obj["provision_provider"],
        provisioner=ctx.obj["provisioner"],
        provider=ctx.obj["provider"],
        identifier=ctx.obj["identifier"],
        secret_reader=ctx.obj["secret_reader"],
    )
    print(erv2cli.input_data)


def _get_external_resources_credentials(
    secret_reader: SecretReaderBase,
    provisioner: str,
) -> str:
    query_func = gql.get_api().query

    # Fetch provisioner account credentials ([default] profile)
    provisioner_accounts = aws_accounts_query(
        query_func, variables={"filter": {"name": provisioner}}
    ).accounts
    if not provisioner_accounts:
        raise ValueError(f"AWS account '{provisioner}' not found")
    provisioner_token = secret_reader.read_all_secret(
        provisioner_accounts[0].automation_token
    )

    # Fetch state account credentials ([external-resources-state] profile)
    er_settings = get_er_settings(query_func=query_func)
    state_account_name = er_settings.state_dynamodb_account.name
    state_accounts = aws_accounts_query(
        query_func, variables={"filter": {"name": state_account_name}}
    ).accounts
    if not state_accounts:
        raise ValueError(f"State AWS account '{state_account_name}' not found")
    state_token = secret_reader.read_all_secret(state_accounts[0].automation_token)

    return (
        "[default]\n"
        f"aws_access_key_id={provisioner_token['aws_access_key_id']}\n"
        f"aws_secret_access_key={provisioner_token['aws_secret_access_key']}\n"
        "\n"
        "[external-resources-state]\n"
        f"aws_access_key_id={state_token['aws_access_key_id']}\n"
        f"aws_secret_access_key={state_token['aws_secret_access_key']}\n"
    )


@external_resources.command()
@click.pass_context
def get_credentials(ctx: click.Context) -> None:
    """Gets credentials file used in external-resources as AWS_SHARED_CREDENTIALS_FILE"""
    credentials = _get_external_resources_credentials(
        secret_reader=ctx.obj["secret_reader"],
        provisioner=ctx.obj["provisioner"],
    )
    print(credentials)


@external_resources.command()
@click.pass_context
def request_reconciliation(ctx: click.Context) -> None:
    """Marks a resource as it needs to get reconciled. The itegration will reconcile the resource at
    its next iteration."""
    erv2cli = Erv2Cli(
        provision_provider=ctx.obj["provision_provider"],
        provisioner=ctx.obj["provisioner"],
        provider=ctx.obj["provider"],
        identifier=ctx.obj["identifier"],
        secret_reader=ctx.obj["secret_reader"],
    )
    erv2cli.reconcile()


def _iam_rotation_error_message(error: Exception) -> str:
    if isinstance(error, StateInaccessibleError):
        return (
            "App-interface state store unavailable. Check its configuration, "
            "including APP_INTERFACE_STATE_BUCKET and the credential source."
        )
    if isinstance(error, ValidationError):
        return (
            "Invalid IAM rotation input. Check the options and resource configuration."
        )
    if isinstance(error, ClientError):
        code = error.response.get("Error", {}).get("Code")
        if isinstance(code, str) and re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", code
        ):
            return f"AWS request failed ({code})"
    return cloudwatch_rotation.error_message(error)


@external_resources.command(name="rotate-access-key")
@click.option("--dry-run/--no-dry-run", default=True, show_default=True)
@click.option(
    "--mode",
    type=click.Choice(["without-downtime", "with-downtime"]),
    default="without-downtime",
    show_default=True,
    help="Preserve the old key for consumer cutover, or replace it with possible interruption.",
)
@click.option(
    "--expected-key-id",
    help="Old access-key ID reported by inspection; required for execution/verification.",
)
@click.option(
    "--verify",
    is_flag=True,
    help="Check rotation progress in the selected mode; application adoption needs separate verification.",
)
@click.pass_context
def rotate_access_key(
    ctx: click.Context,
    dry_run: bool,
    expected_key_id: str | None,
    verify: bool,
    mode: cloudwatch_rotation.RotationMode,
) -> None:
    """Rotate one ERv2 CloudWatch key; inspect by default.

    Inspect first, then supply --expected-key-id with --no-dry-run to prepare
    rotation. The default mode keeps the old key active through cutover.
    With-downtime mode can interrupt consumers. Use --verify to check progress.
    Pause state/IAM writers and drain provider jobs before preparation. See the
    IAM key rotation runbook in app-interface for the full procedure.
    """
    if ctx.obj["provision_provider"] != "aws" or ctx.obj["provider"] != "cloudwatch":
        raise click.ClickException(
            "This command supports only AWS CloudWatch resources"
        )
    try:
        result = cloudwatch_rotation.run_single(
            provisioner=ctx.obj["provisioner"],
            identifier=ctx.obj["identifier"],
            secret_reader=ctx.obj["secret_reader"],
            dry_run=dry_run,
            expected_key_id=expected_key_id,
            verify=verify,
            mode=mode,
        )
    except Exception as error:
        raise click.ClickException(_iam_rotation_error_message(error)) from None
    print(result.model_dump_json(exclude_none=True))
    if result.exit_code:
        ctx.exit(result.exit_code)


@root.group(name="terraform-resources")
def legacy_terraform_resources() -> None:
    """Operations on legacy, account-wide terraform-resources state."""


@legacy_terraform_resources.command(name="rotate-access-key")
@click.option("--account", required=True, help="App-interface AWS account name.")
@click.option(
    "--iam-user",
    required=True,
    help="Exact IAM user from a legacy resource declaration.",
)
@click.option(
    "--expected-key-id",
    help="Old key ID from inspection; required for execution/verification.",
)
@click.option(
    "--expected-address",
    help="Exact Terraform address from inspection; required for execution/verification.",
)
@click.option(
    "--expected-cache-bucket",
    help="Cache bucket from inspection; required for execution.",
)
@click.option(
    "--terraform-binary",
    default="terraform",
    show_default=True,
    help="Executable matching the remote state's Terraform version.",
)
@click.option(
    "--integration-version",
    default=str(tfr.QONTRACT_INTEGRATION_VERSION),
    show_default=True,
    help="Version used by the deployed terraform-resources integration's cache.",
)
@click.option("--dry-run/--no-dry-run", default=True, show_default=True)
@click.option(
    "--verify",
    is_flag=True,
    help="Read-only verification of new-key creation and Terraform outputs.",
)
def rotate_legacy_access_key(
    account: str,
    iam_user: str,
    expected_key_id: str | None,
    expected_address: str | None,
    expected_cache_bucket: str | None,
    terraform_binary: str,
    integration_version: str,
    dry_run: bool,
    verify: bool,
) -> None:
    """Prepare a second IAM key without retiring the old credential.

    Inspect first and pass the reported key ID, Terraform address, and cache
    bucket with --no-dry-run. Pause and drain state writers before preparation.
    Resume terraform-resources to create the replacement and use --verify to
    check IAM and Terraform outputs. Verify consumers before retiring the old key.
    See the IAM key rotation runbook in app-interface for the full procedure.
    """
    from tools import rotate_terraform_resources_keys as legacy_rotation

    try:
        request = legacy_rotation.Request(
            account=account,
            iam_user=iam_user,
            expected_key_id=expected_key_id,
            expected_address=expected_address,
            expected_cache_bucket=expected_cache_bucket,
            dry_run=dry_run,
            verify=verify,
            integration_version=integration_version,
        )
        settings = get_app_interface_vault_settings()
        reader = create_secret_reader(use_vault=settings.vault)
        result = legacy_rotation.run_single(request, reader, terraform_binary)
    except Exception as error:
        raise click.ClickException(_iam_rotation_error_message(error)) from None
    print(result.model_dump_json(exclude_none=True))
    if result.exit_code:
        raise click.exceptions.Exit(result.exit_code)


def _run_legacy_key_retirement(
    action: Literal["deactivate", "delete"],
    account: str,
    iam_user: str,
    key_id: str,
    dry_run: bool,
) -> None:
    from tools import rotate_terraform_resources_keys as legacy_rotation

    try:
        request = legacy_rotation.RetirementRequest(
            account=account,
            iam_user=iam_user,
            action=action,
            key_id=key_id,
            dry_run=dry_run,
        )
        settings = get_app_interface_vault_settings()
        reader = create_secret_reader(use_vault=settings.vault)
        result = legacy_rotation.run_retirement(request, reader)
    except Exception as error:
        raise click.ClickException(_iam_rotation_error_message(error)) from None
    print(result.model_dump_json())


@legacy_terraform_resources.command(name="deactivate-access-key")
@click.option("--account", required=True, help="App-interface AWS account name.")
@click.option("--iam-user", required=True)
@click.option(
    "--key-id",
    required=True,
    help="IAM access key to deactivate after consumer cutover.",
)
@click.option("--dry-run/--no-dry-run", default=True, show_default=True)
def deactivate_legacy_access_key(
    account: str,
    iam_user: str,
    key_id: str,
    dry_run: bool,
) -> None:
    """Deactivate one IAM key while retaining another Active key.

    Verify consumer adoption separately. Deactivation does not free a key slot.
    This command does not read Terraform state or prove the key is unused.
    """
    _run_legacy_key_retirement(
        action="deactivate",
        account=account,
        iam_user=iam_user,
        key_id=key_id,
        dry_run=dry_run,
    )


@legacy_terraform_resources.command(name="delete-access-key")
@click.option("--account", required=True, help="App-interface AWS account name.")
@click.option("--iam-user", required=True)
@click.option(
    "--key-id", required=True, help="IAM access key to deactivate and delete."
)
@click.option("--dry-run/--no-dry-run", default=True, show_default=True)
def delete_legacy_access_key(
    account: str,
    iam_user: str,
    key_id: str,
    dry_run: bool,
) -> None:
    """Deactivate and delete one IAM key while retaining another Active key.

    An Active selected key is deactivated, verified Inactive, then deleted in the
    same command. Verify consumers before execution; there is no observation
    pause or Terraform-state lookup.
    """
    _run_legacy_key_retirement(
        action="delete",
        account=account,
        iam_user=iam_user,
        key_id=key_id,
        dry_run=dry_run,
    )


@external_resources.command()
@binary(["terraform", "docker"])
@binary_version("terraform", ["version"], TERRAFORM_VERSION_REGEX, TERRAFORM_VERSION)
@click.option(
    "--dry-run/--no-dry-run",
    help="Enable/Disable dry-run. Default: dry-run enabled!",
    default=True,
)
@click.option(
    "--skip-build/--no-skip-build",
    help="Skip/Do not skip the terraform builds. Default: build everything!",
    default=False,
)
@click.pass_context
def migrate(ctx: click.Context, dry_run: bool, skip_build: bool) -> None:
    """Migrate an existing external resource managed by terraform-resources to ERv2.


    E.g: qontract-reconcile --config=<config> external-resources migrate aws app-sre-stage rds dashdotdb-stage
    """

    if not Confirm.ask(
        dedent("""
            Please ensure [red]terraform-resources[/] is disabled before proceeding!

            Do you want to proceed?"""),
        default=True,
    ):
        sys.exit(0)

    # use a temporary directory in $HOME. The MacOS colima default configuration allows docker mounts from $HOME.
    tempdir = Path.home() / ".erv2-migration"
    rich_print(f"Using temporary directory: [b]{tempdir}[/]")
    tempdir.mkdir(exist_ok=True)
    temp_erv2 = Path(tempdir) / "erv2"
    temp_erv2.mkdir(exist_ok=True)
    temp_tfr = tempdir / "terraform-resources"
    temp_tfr.mkdir(exist_ok=True)

    with progress_spinner() as progress:
        with task(progress, "Preparing AWS credentials for local terraform"):
            # prepare AWS credentials for local terraform
            credentials_file = tempdir / "credentials"
            credentials_file.write_text(
                _get_external_resources_credentials(
                    secret_reader=ctx.obj["secret_reader"],
                    provisioner=ctx.obj["provisioner"],
                )
            )
        os.environ["AWS_SHARED_CREDENTIALS_FILE"] = str(credentials_file)

        erv2cli = Erv2Cli(
            provision_provider=ctx.obj["provision_provider"],
            provisioner=ctx.obj["provisioner"],
            provider=ctx.obj["provider"],
            identifier=ctx.obj["identifier"],
            secret_reader=ctx.obj["secret_reader"],
            temp_dir=temp_erv2,
            progress_spinner=progress,
        )

        with task(progress, "(erv2) Building the terraform configuration"):
            if not skip_build:
                if erv2cli.module_type == "terraform":
                    erv2cli.build_terraform(credentials_file)
                else:
                    raise ValueError(f"Unsupported module type: {erv2cli.module_type}")
            erv2_tf_cli = TerraformCli(
                temp_erv2, dry_run=dry_run, progress_spinner=progress
            )
            if not skip_build:
                erv2_tf_cli.init()

        with task(
            progress, "(terraform-resources) Building the terraform configuration"
        ):
            # build the terraform-resources output
            conf_tf = temp_tfr / "conf.tf.json"
            if not skip_build:
                tfr.run(
                    dry_run=True,
                    print_to_file=str(conf_tf),
                    account_name=[ctx.obj["provisioner"]],
                )
            # remove comments
            conf_tf.write_text(
                "\n".join(
                    line
                    for line in conf_tf.read_text().splitlines()
                    if not line.startswith("#")
                )
            )
            tfr_tf_cli = TerraformCli(
                temp_tfr, dry_run=dry_run, progress_spinner=progress
            )
            if not skip_build:
                tfr_tf_cli.init()

    with progress_spinner() as progress:
        # start a new spinner instance for clean output
        erv2_tf_cli.progress_spinner = progress
        with task(
            progress,
            "Migrating the resources from terraform-resources to ERv2",
        ):
            if ctx.obj["provider"] == "elasticache":
                erv2_tf_cli.migrate_elasticache_resources(source=tfr_tf_cli)
            elif ctx.obj["provider"] == "rds":
                erv2_tf_cli.migrate_rds_resources(source=tfr_tf_cli)
            else:
                erv2_tf_cli.migrate_resources(source=tfr_tf_cli)

    rich_print(f"[b red]Please remove the temporary directory ({tempdir}) manually!")


@external_resources.command()
@binary(["docker"])
@click.pass_context
def debug_shell(ctx: click.Context) -> None:
    """Enter an ERv2 debug shell to manually migrate resources."""
    # use a temporary directory in $HOME. The MacOS colima default configuration allows docker mounts from $HOME.
    with tempfile.TemporaryDirectory(dir=Path.home(), prefix="erv2-debug.") as tempdir_:
        tempdir = Path(tempdir_)
        with progress_spinner() as progress:
            with task(progress, "Preparing environment ..."):
                credentials_file = tempdir / "credentials"
                credentials_file.write_text(
                    _get_external_resources_credentials(
                        secret_reader=ctx.obj["secret_reader"],
                        provisioner=ctx.obj["provisioner"],
                    )
                )
            os.environ["AWS_SHARED_CREDENTIALS_FILE"] = str(credentials_file)

        erv2cli = Erv2Cli(
            provision_provider=ctx.obj["provision_provider"],
            provisioner=ctx.obj["provisioner"],
            provider=ctx.obj["provider"],
            identifier=ctx.obj["identifier"],
            secret_reader=ctx.obj["secret_reader"],
            temp_dir=tempdir,
            progress_spinner=progress,
        )
        erv2cli.enter_shell(credentials_file)


@external_resources.command()
@binary(["docker"])
@click.option(
    "--lock-id",
    required=True,
    help="The terraform lock ID to unlock",
    prompt=True,
)
@click.pass_context
def force_unlock(ctx: click.Context, lock_id: str) -> None:
    """Manually unlock the ERv2 terraform state."""
    # use a temporary directory in $HOME. The MacOS colima default configuration allows docker mounts from $HOME.
    with tempfile.TemporaryDirectory(
        dir=Path.home(), prefix="erv2-unlock."
    ) as tempdir_:
        tempdir = Path(tempdir_)
        with progress_spinner() as progress:
            with task(progress, "Preparing environment ..."):
                credentials_file = tempdir / "credentials"
                credentials_file.write_text(
                    _get_external_resources_credentials(
                        secret_reader=ctx.obj["secret_reader"],
                        provisioner=ctx.obj["provisioner"],
                    )
                )
            os.environ["AWS_SHARED_CREDENTIALS_FILE"] = str(credentials_file)

        erv2cli = Erv2Cli(
            provision_provider=ctx.obj["provision_provider"],
            provisioner=ctx.obj["provisioner"],
            provider=ctx.obj["provider"],
            identifier=ctx.obj["identifier"],
            secret_reader=ctx.obj["secret_reader"],
            temp_dir=tempdir,
            progress_spinner=progress,
        )
        erv2cli.force_unlock(credentials_file, lock_id)


@get.command(help="Get all container images in app-interface defined namespaces")
@cluster_name
@namespace_name
@thread_pool_size()
@click.option("--exclude-pattern", help="Exclude images that match this pattern")
@click.option("--include-pattern", help="Only include images that match this pattern")
@click.pass_context
def container_images(
    ctx: click.Context,
    cluster_name: str,
    namespace_name: str,
    thread_pool_size: int,
    exclude_pattern: str,
    include_pattern: str,
) -> None:
    from tools.cli_commands.container_images_report import get_all_pods_images

    results = get_all_pods_images(
        cluster_name=cluster_name,
        namespace_name=namespace_name,
        thread_pool_size=thread_pool_size,
        exclude_pattern=exclude_pattern,
        include_pattern=include_pattern,
    )

    if ctx.obj["options"]["output"] == "md":
        json_table = {
            "filter": True,
            "fields": [
                {"key": "name", "sortable": True},
                {"key": "namespaces", "sortable": True},
                {"key": "namespace_apps", "sortable": True},
                {"key": "count", "sortable": True},
            ],
            "items": results,
        }

        print(
            f"""
You can view the source of this Markdown to extract the JSON data.

{len(results)} container images found.

```json:table
{json.dumps(json_table)}
```
            """
        )
    else:
        columns = [
            "name",
            "namespaces",
            "namespace_apps",
            "count",
        ]
        ctx.obj["options"]["sort"] = False
        print_output(ctx.obj["options"], results, columns)


@get.command(help="Get all app tekton pipelines providers roles and users")
@click.argument("app-name")
@click.pass_context
def tekton_roles_and_users(ctx: click.Context, app_name: str) -> None:
    pp_namespaces = {
        p.namespace.path
        for p in get_tekton_pipeline_providers()
        if p.namespace.app.name == app_name
    }

    query_func = gql.get_api().query
    roles = (
        app_sre_tekton_access_revalidation_roles_query(query_func=query_func).roles
        or []
    )
    resolved_roles = resolve_role_members(
        roles, user_cls=TektonUser, query_func=query_func, role_cls=TektonRole
    )
    columns = ["namespace_path", "role_path", "users"]
    results = []
    for r in resolved_roles:
        if r.access is None:
            continue

        seen = False  # to avoid printing a namespace more than once
        for a in r.access:
            if a.namespace is None:
                continue
            if a.namespace.path in pp_namespaces:
                if not seen:
                    seen = True

                    users: str | list[str]
                    if ctx.obj["options"]["output"] == "table":
                        users = ", ".join([u.org_username for u in r.users])
                    else:
                        # LDAP-only identities have no app-interface user-file path.
                        users = [u.path or u.org_username for u in r.users]

                    results.append({
                        "namespace_path": a.namespace.path,
                        "role_path": r.path,
                        "users": users,
                    })

    print_output(ctx.obj["options"], results, columns)


@get.command(
    help="Get log group storage information from CloudWatch. This is an API-intensive operation so use wisely"
)
@click.argument("aws-account")
@click.pass_context
def log_group_usage(ctx: click.Context, aws_account: str) -> None:
    accounts = queries.get_aws_accounts(name=aws_account)
    if not accounts:
        print("no aws account found with that name")
        sys.exit(1)
    account = accounts[0]

    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    columns = ["log_group", "stored_bytes", "retention_days"]
    results: list[dict[str, str | int]] = []

    with AWSApi(1, [account], secret_reader=secret_reader) as aws:
        session = aws.get_session(account["name"])
        cloudwatch_client = aws.get_session_client(session, "logs")
        paginator = cloudwatch_client.get_paginator("describe_log_groups")
        for page in paginator.paginate(PaginationConfig={}):
            results.extend(
                {
                    "log_group": group["logGroupName"],
                    "stored_bytes": group["storedBytes"],
                    "retention_days": group["retentionInDays"],
                }
                for group in page["logGroups"]
                if group["storedBytes"] != 0
            )
    print_output(ctx.obj["options"], results, columns)


@root.group()
@click.option(
    "--instance",
    required=True,
    help="Glitchtip Instance Name",
    default="glitchtip-production",
)
@click.pass_context
def glitchtip(ctx: click.Context, instance: str) -> None:
    """Glitchtip commands"""

    gqlapi = gql.get_api()
    vault_settings = get_app_interface_vault_settings()
    secret_reader = create_secret_reader(use_vault=vault_settings.vault)
    for glitchtip_instance in (
        glitchtip_instance_query(query_func=gqlapi.query).instances or []
    ):
        if glitchtip_instance.name.lower() == instance.lower():
            ctx.obj["client"] = GlitchtipClient(
                host=glitchtip_instance.console_url,
                auth=BearerTokenAuth(
                    secret_reader.read_secret(glitchtip_instance.automation_token)
                ),
                read_timeout=glitchtip_instance.read_timeout,
                max_retries=glitchtip_instance.max_retries,
            )
    if "client" not in ctx.obj:
        print(f"Glitchtip instance {instance} not found")
        sys.exit(1)


@glitchtip.command()
@click.option(
    "--id",
    "ids",
    type=int,
    help="Glitchtip Project ID. Can be specified multiple times.",
    multiple=True,
)
@click.option(
    "--name",
    "names",
    help="Glitchtip Project Name. Can be specified multiple times.",
    multiple=True,
)
@click.pass_context
def projects(ctx: click.Context, ids: Iterable[int], names: Iterable[str]) -> None:
    """Display Glitchtip project information

    This command will display the project metadata for the specified project IDs or names.
    If no IDs or names are provided, all projects will be displayed.
    """
    console = Console()
    table = Table("ID", "Organization", "Name", "Throttle Rate")
    glitchtip_client: GlitchtipClient = ctx.obj["client"]
    with glitchtip_client as client:
        for project in client.all_projects():
            if (
                (ids or names)
                and (project.pk and project.pk not in ids)
                and (project.name not in names)
            ):
                continue

            assert project.organization  # make mypy happy

            table.add_row(
                str(project.pk),
                project.organization.name,
                project.name,
                str(project.event_throttle_rate),
            )
    console.print(table)


@glitchtip.command()
@click.option(
    "--top",
    type=int,
    help="Display the top N projects with the most events in the last 24 hours",
    default=10,
)
@click.pass_context
def top_talkers(ctx: click.Context, top: int) -> None:
    """Get the projects with the most events in the last 24 hours."""
    console = Console()
    table = Table("ID", "Organization", "Name", "Jira Board", "# Events in last 24h")

    glitchtip_client: GlitchtipClient = ctx.obj["client"]
    stats: list[tuple[Project, ProjectStatistics]] = []
    app_interface_glitchtip_projects = {
        p.name: p
        for p in glitchtip_project_query(
            query_func=gql.get_api().query
        ).glitchtip_projects
        or []
    }

    with glitchtip_client as client:
        for project in client.all_projects():
            assert project.organization  # make mypy happy
            assert project.pk  # make mypy happy

            now = utc_now()
            stat = client.project_statistics(
                organization_slug=project.organization.slug,
                project_pk=project.pk,
                start=now - timedelta(hours=24),
                end=now,
            )
            stats.append((project, stat))

    # sort by event count
    stats.sort(key=lambda x: x[1].events, reverse=True)

    for project, stat in stats[:top]:
        assert project.organization  # make mypy happy
        assert project.pk  # make mypy happy

        jira_boards = [
            board.name
            for board in app_interface_glitchtip_projects[
                project.name
            ].app.escalation_policy.channels.jira_board
        ]

        table.add_row(
            str(project.pk),
            project.organization.name,
            project.name,
            ", ".join(jira_boards),
            str(stat.events),
        )
    console.print(table)


if __name__ == "__main__":
    root()
