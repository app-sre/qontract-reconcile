from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import click
from pydantic import BaseModel

from reconcile.cli import (
    config_file,
    dry_run,
    log_level,
    vault_output_path,
)
from reconcile.typed_queries.app_interface_metrics_exporter.onboarding_status import (
    get_onboarding_status,
)
from reconcile.typed_queries.app_interface_metrics_exporter.terraform_repo import (
    get_tf_repo_inventory,
)
from reconcile.utils import (
    gql,
    metrics,
)
from reconcile.utils.metrics import GaugeMetric
from reconcile.utils.runtime.environment import init_env
from tools.cli_commands.secret_inventory import (
    SecretInventoryMetricBucket,
    build_inventory,
    compute_metric_buckets,
    get_configured_vault_output_path,
    get_configured_vault_server,
    query_inventory_data,
    validate_scoped_consumer_vault,
    validate_scoped_vault_output_path,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

INTEGRATION = "app-interface-metrics-exporter"


class OverviewBaseMetric(BaseModel):
    """Base class for overview metrics"""

    integration: str


class OverviewOnboardingStatus(OverviewBaseMetric, GaugeMetric):
    """Overview of onboarding status"""

    status: str

    @classmethod
    def name(cls) -> str:
        return "qontract_reconcile_onboarding_status"


class TerraformRepoInventory(OverviewBaseMetric, GaugeMetric):
    """Overview of deployed Terraform Repos"""

    aws_account: str

    @classmethod
    def name(cls) -> str:
        return "qontract_reconcile_terraform_repo_inventory"


class VaultSecretInventoryMetric(OverviewBaseMetric, GaugeMetric):
    """Bounded-cardinality overview of Vault secret inventory coverage and gaps."""

    mount: str
    kv_version: str
    owner_source: str
    classified: str
    shared: str

    @classmethod
    def name(cls) -> str:
        return "qontract_reconcile_vault_secret_inventory"


def publish_onboarding_status_metrics(
    onboarding_status: Mapping[str, int],
) -> None:
    logging.debug("Publishing onboarding status metrics: %s", onboarding_status)
    for status, count in onboarding_status.items():
        metrics.set_gauge(
            OverviewOnboardingStatus(
                integration=INTEGRATION,
                status=status,
            ),
            count,
        )


def publish_tf_repo_inventory(repos: Mapping[str, int]) -> None:
    for account, count in repos.items():
        metrics.set_gauge(
            TerraformRepoInventory(integration=INTEGRATION, aws_account=account),
            count,
        )


def publish_vault_secret_inventory(
    buckets: Mapping[SecretInventoryMetricBucket, int],
) -> None:
    for bucket, count in buckets.items():
        metrics.set_gauge(
            VaultSecretInventoryMetric(
                integration=INTEGRATION,
                mount=bucket.mount,
                kv_version=bucket.kv_version,
                owner_source=bucket.owner_source,
                classified=bucket.classified,
                shared=bucket.shared,
            ),
            count,
        )


@click.command()
@config_file
@dry_run
@log_level
@vault_output_path
@click.option(
    "--vault-instance",
    default=None,
    help="Vault instance address to enable and scope secret inventory metrics (opt-in).",
)
def main(
    configfile: str,
    dry_run: bool,
    log_level: str,
    vault_output_path: str = "",
    vault_instance: str | None = None,
) -> None:
    init_env(log_level=log_level, config_file=configfile)
    consumer_vault_instance: str | None = None
    erv1_vault_output_path: str | None = None
    if vault_instance:
        try:
            consumer_vault_instance = validate_scoped_consumer_vault(
                vault_instance,
                get_configured_vault_server(),
            )
            erv1_vault_output_path = validate_scoped_vault_output_path(
                vault_instance,
                vault_output_path or get_configured_vault_output_path(),
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    gqlapi = gql.get_api()
    repos = get_tf_repo_inventory(gqlapi)
    publish_tf_repo_inventory(repos)
    onboarding_status = get_onboarding_status(gqlapi)
    publish_onboarding_status_metrics(onboarding_status)
    if vault_instance:
        gql_data = query_inventory_data(gqlapi.query)
        try:
            secret_records = build_inventory(
                gql_data,
                vault_instance=vault_instance,
                consumer_vault_instance=consumer_vault_instance,
                erv1_vault_output_path=erv1_vault_output_path,
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        with metrics.transactional_metrics("vault-secret-inventory"):
            publish_vault_secret_inventory(compute_metric_buckets(secret_records))


if __name__ == "__main__":
    main()
