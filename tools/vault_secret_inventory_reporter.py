from __future__ import annotations

import logging
import re
from pathlib import Path

import click

from reconcile import mr_client_gateway
from reconcile.cli import (
    config_file,
    dry_run,
    log_level,
    vault_output_path,
)
from reconcile.utils import gql
from reconcile.utils.gitlab_api import GitLabApi
from reconcile.utils.mr.vault_secret_inventory_report import (
    UpdateVaultSecretInventoryReport,
)
from reconcile.utils.runtime.environment import init_env
from tools.cli_commands.secret_inventory import (
    build_inventory,
    get_configured_vault_server,
    query_inventory_data,
    render_markdown_report,
    validate_scoped_consumer_vault,
)


@click.command()
@config_file
@dry_run
@log_level
@click.option(
    "--gitlab-project-id",
    required=True,
    help="GitLab project ID of the internal output repository for the report MR.",
)
@vault_output_path
@click.option(
    "--vault-instance",
    default=None,
    help="Scope Vault RBAC/mounts to one Vault instance address (e.g. https://vault.devshift.net).",
)
@click.option(
    "--superuser-role-pattern",
    default=None,
    help="Optional regex matching tenant-wide superuser roles to separate from sub-team write owners.",
)
@click.option(
    "--report-path",
    default="vault-secret-inventory.md",
    show_default=True,
    help="Path to the generated Markdown report inside an internal access-controlled GitLab repository (e.g. service/app-interface-output).",
)
def main(
    configfile: str,
    dry_run: bool,
    log_level: str,
    gitlab_project_id: str,
    vault_output_path: str,
    vault_instance: str | None,
    superuser_role_pattern: str | None,
    report_path: str,
) -> None:
    """Generate and publish the read-only Vault secret inventory Markdown report.

    Reports contain zero secret values but do list internal Vault paths, owners,
    and consumers; target only internal access-controlled repositories.
    """
    init_env(log_level=log_level, config_file=configfile)

    try:
        consumer_vault_instance = validate_scoped_consumer_vault(
            vault_instance,
            get_configured_vault_server(),
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    compiled_superuser = (
        re.compile(superuser_role_pattern, re.IGNORECASE)
        if superuser_role_pattern
        else None
    )
    gql_data = query_inventory_data(gql.get_api().query)
    try:
        records = build_inventory(
            gql_data,
            vault_instance=vault_instance,
            consumer_vault_instance=consumer_vault_instance,
            erv1_vault_output_path=vault_output_path or None,
            superuser_role_pattern=compiled_superuser,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    report_md = render_markdown_report(records, vault_instance=vault_instance)

    mr = UpdateVaultSecretInventoryReport(
        report_content=report_md,
        report_path=Path(report_path),
    )
    with mr_client_gateway.init(
        gitlab_project_id=gitlab_project_id, sqs_or_gitlab="gitlab"
    ) as mr_cli:
        if dry_run:
            if isinstance(mr_cli, GitLabApi):
                mr.preview(mr_cli)
            return

        result = mr.submit(cli=mr_cli)
        if result:
            logging.info(["created_mr", result.web_url])


if __name__ == "__main__":
    main()
