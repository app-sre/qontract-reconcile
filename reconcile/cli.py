# ruff: file-ignore[import-outside-top-level] - `import` should be at the top-level of a file
from __future__ import annotations

import faulthandler
import logging
import os
import re
import sys
import traceback
from signal import SIGUSR1
from typing import TYPE_CHECKING, Any

import click
import sentry_sdk
from qontract_utils.managed_sso_client import DEFAULT_OUTPUT_VAULT_PATH_PREFIX
from sentry_sdk.integrations.logging import LoggingIntegration

from reconcile.utils import gql
from reconcile.utils.aggregated_list import RunnerError
from reconcile.utils.amtool import AMTOOL_VERSION, AMTOOL_VERSION_REGEX
from reconcile.utils.binary import (
    binary,
    binary_version,
)
from reconcile.utils.constants import DEFAULT_THREAD_POOL_SIZE, REQUEST_TIMEOUT
from reconcile.utils.exceptions import PrintToFileInGitRepositoryError
from reconcile.utils.git import is_file_in_git_repo
from reconcile.utils.gql import GqlApiSingleton
from reconcile.utils.json import json_dumps
from reconcile.utils.promtool import PROMTOOL_VERSION, PROMTOOL_VERSION_REGEX
from reconcile.utils.runtime.environment import init_env
from reconcile.utils.runtime.integration import (
    ModuleArgsKwargsRunParams,
    ModuleBasedQontractReconcileIntegration,
    PydanticRunParams,
    QontractReconcileApiIntegration,
    QontractReconcileIntegration,
)
from reconcile.utils.runtime.meta import IntegrationMeta
from reconcile.utils.runtime.runner import (
    IntegrationRunConfiguration,
    run_integration_cfg,
)
from reconcile.utils.status import (
    ExitCodes,
    RunningState,
)
from reconcile.utils.unleash import get_feature_toggle_state
from reconcile.utils.versions import (
    HELM_VERSION_REGEX,
    HELM_VERSIONS,
    OC_VERSION_REGEX,
    OC_VERSIONS,
    TERRAFORM_VERSION,
    TERRAFORM_VERSION_REGEX,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from io import TextIOWrapper
    from types import ModuleType


def before_breadcrumb(crumb: dict, _: Any) -> dict:
    # https://docs.sentry.io/platforms/python/configuration/filtering/
    # Configure breadcrumb to filter error mesage
    if "category" in crumb and crumb["category"] == "subprocess":
        # remove cluster token
        crumb["message"] = re.sub(r"--token \S*\b", "--token ***", crumb["message"])
        # remove credentials in skopeo commands
        crumb["message"] = re.sub(
            r"(--(src|dest)-creds=[^:]+):[^ ]+", r"\1:***", crumb["message"]
        )

    return crumb


# Enable Sentry
if os.getenv("SENTRY_DSN"):
    match os.environ.get("SENTRY_EVENT_LEVEL", "CRITICAL").upper():
        case "CRITICAL":
            sentry_event_level = logging.CRITICAL
        case "ERROR":
            sentry_event_level = logging.ERROR
        case _:
            raise ValueError(
                "Invalid value for SENTRY_EVENT_LEVEL. Must be CRITICAL or ERROR."
            )

    sentry_sdk.init(
        os.environ["SENTRY_DSN"],
        before_breadcrumb=before_breadcrumb,
        integrations=[
            LoggingIntegration(event_level=sentry_event_level),
        ],
    )


def config_file(function: Callable) -> Callable:
    help_msg = "Path to configuration file in toml format."
    function = click.option(
        "--config",
        "configfile",
        required=True,
        default=os.environ.get("QONTRACT_CONFIG"),
        help=help_msg,
    )(function)
    return function


def log_level(function: Callable) -> Callable:
    function = click.option(
        "--log-level",
        help="log-level of the command. Defaults to INFO.",
        type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]),
    )(function)
    return function


def early_exit(function: Callable) -> Callable:
    help_msg = (
        "Runs integration in early exit mode. If the observed desired state of "
        "an integration does not change between the provided bundle SHA "
        "--early-exit-compare-sha and the current bundle sha, the integration "
        "exits without spending more time with reconciling."
    )
    function = click.option(
        "--early-exit-compare-sha",
        help=help_msg,
        default=lambda: os.environ.get("EARLY_EXIT_COMPARE_SHA", None),
    )(function)
    return function


def check_only_affected_shards(function: Callable) -> Callable:
    help_msg = (
        "Execute a dry-run only for those integration shards where the "
        "desired state changed. Works only when --early-exit-compare-sha is set"
    )
    function = click.option(
        "--check-only-affected-shards",
        default=False,
        is_flag=True,
        help=help_msg,
    )(function)
    return function


def dry_run(function: Callable) -> Callable:
    help_msg = (
        "If `true`, it will only print the planned actions "
        "that would be performed, without executing them."
    )

    function = click.option("--dry-run/--no-dry-run", default=False, help=help_msg)(
        function
    )
    return function


def validate_schemas(function: Callable) -> Callable:
    help_msg = "Fail integration if it queries forbidden schemas"

    function = click.option(
        "--validate-schemas/--no-validate-schemas", default=True, help=help_msg
    )(function)
    return function


def dump_schemas(function: Callable) -> Callable:
    help_msg = "Dump schemas to a file"

    function = click.option("--dump-schemas", "dump_schemas_file", help=help_msg)(
        function
    )
    return function


def gql_sha_url(function: Callable) -> Callable:
    help_msg = (
        "If `false`, it will not use the sha_url endpoint "
        "of graphql (prevent stopping execution on data reload)."
    )

    function = click.option(
        "--gql-sha-url/--no-gql-sha-url", default=True, help=help_msg
    )(function)
    return function


def gql_url_print(function: Callable) -> Callable:
    help_msg = "If `false`, it will not print the url endpoint of graphql."

    function = click.option(
        "--gql-url-print/--no-gql-url-print", default=True, help=help_msg
    )(function)
    return function


def threaded(default: int = DEFAULT_THREAD_POOL_SIZE) -> Callable:
    def f(function: Callable) -> Callable:
        opt = "--thread-pool-size"
        msg = "number of threads to run in parallel."
        function = click.option(opt, type=int, default=default, help=msg)(function)
        return function

    return f


def take_over() -> Callable:
    def f(function: Callable) -> Callable:
        help_msg = "manage resources exclusively (take over existing ones)."
        function = click.option(
            "--take-over/--no-take-over", help=help_msg, default=True
        )(function)
        return function

    return f


def internal() -> Callable:
    def f(function: Callable) -> Callable:
        help_msg = "manage resources in internal or external clusters only."
        function = click.option("--internal/--external", help=help_msg, default=None)(
            function
        )
        return function

    return f


def print_only(function: Callable) -> Callable:
    function = click.option(
        "--print-only/--no-print-only",
        help="only print the config file.",
        default=False,
    )(function)

    return function


def print_to_file(function: Callable) -> Callable:
    function = click.option(
        "--print-to-file", help="print the config to file.", default=None
    )(function)

    return function


def config_name(function: Callable) -> Callable:
    function = click.option(
        "--config-name",
        help="jenkins config name to print out.must works with --print-only mode",
        default=None,
    )(function)

    return function


def job_name(function: Callable) -> Callable:
    function = click.option(
        "--job-name", help="jenkins job name to print out.", default=None
    )(function)

    return function


def instance_name(function: Callable) -> Callable:
    function = click.option(
        "--instance-name", help="jenkins instance name to act on.", default=None
    )(function)

    return function


def throughput(function: Callable) -> Callable:
    function = click.option(
        "--io-dir", help="directory of input/output files.", default="throughput/"
    )(function)

    return function


def vault_input_path(function: Callable) -> Callable:
    function = click.option(
        "--vault-input-path", help="path in Vault to find input resources.", default=""
    )(function)

    return function


def vault_output_path(function: Callable) -> Callable:
    function = click.option(
        "--vault-output-path",
        help="path in Vault to store output resources.",
        default="",
    )(function)

    return function


def cluster_name(function: Callable) -> Callable:
    """This option can be used when more than one cluster needs to be passed as argument"""
    function = click.option(
        "--cluster-name",
        default=None,
        multiple=True,
        help="openshift cluster names to act on i.e.: --cluster-name cluster-1 --cluster-name cluster-2",
    )(function)

    return function


def exclude_cluster(function: Callable) -> Callable:
    function = click.option(
        "--exclude-cluster",
        multiple=True,
        help="openshift cluster names to remove from execution when in dry-run",
        default=[],
    )(function)

    return function


def namespace_name(function: Callable) -> Callable:
    function = click.option(
        "--namespace-name", help="namespace name to act on.", default=None
    )(function)

    return function


def environment_name(function: Callable) -> Callable:
    function = click.option(
        "--environment-name",
        help="environment name to act on.",
        default=os.environ.get("ENVIRONMENT_NAME"),
    )(function)

    return function


def resource_kind(function: Callable) -> Callable:
    function = click.option("--resource-kind", help="kind to act on.", default=None)(
        function
    )

    return function


def account_name(function: Callable) -> Callable:
    function = click.option(
        "--account-name", help="aws account name to act on.", default=None
    )(function)

    return function


def account_name_multiple(function: Callable) -> Callable:
    """This option can be used when more than one account needs to be passed as argument"""
    function = click.option(
        "--account-name",
        default=None,
        multiple=True,
        help="aws account names to act on i.e.: --account-name aws-account-1 --account-name aws-account-2",
    )(function)

    return function


def exclude_aws_accounts(function: Callable) -> Callable:
    function = click.option(
        "--exclude-accounts",
        multiple=True,
        help="aws account name to remove from execution when in dry-run",
        default=[],
    )(function)

    return function


def org_id_multiple(function: Callable) -> Callable:
    """This option can be used when more than one OCM organization ID needs to be passed as argument"""
    function = click.option(
        "--org-id",
        default=[],
        multiple=True,
        help="OCM organization IDs to act on",
    )(function)

    return function


def exclude_org_id(function: Callable) -> Callable:
    function = click.option(
        "--exclude-org-id",
        multiple=True,
        help="OCM organization to exclude from execution when in dry-run",
        default=[],
    )(function)

    return function


def workspace_name(function: Callable) -> Callable:
    function = click.option(
        "--workspace-name", help="slack workspace name to act on.", default=None
    )(function)

    return function


def usergroup_name(function: Callable) -> Callable:
    function = click.option(
        "--usergroup-name", help="slack usergroup name to act on.", default=None
    )(function)

    return function


def gitlab_project_id(function: Callable) -> Callable:
    function = click.option(
        "--gitlab-project-id",
        help="gitlab project id to submit PRs to. "
        "not required if mergeRequestGateway "
        "is not set to gitlab",
        default=None,
    )(function)

    return function


def saas_file_name(function: Callable) -> Callable:
    function = click.option(
        "--saas-file-name", help="saas-file to act on.", default=None
    )(function)

    return function


def enable_deletion(default: bool = True) -> Callable:
    def f(function: Callable) -> Callable:
        opt = "--enable-deletion/--no-enable-deletion"
        msg = "enable destroy/replace action."
        function = click.option(opt, default=default, help=msg)(function)
        return function

    return f


def send_mails(default: bool = False) -> Callable:
    def f(function: Callable) -> Callable:
        opt = "--send-mails/--no-send-mails"
        msg = "send email notification to users."
        function = click.option(opt, default=default, help=msg)(function)
        return function

    return f


def include_trigger_trace(function: Callable) -> Callable:
    help_msg = "If `true`, include traces of the triggering integration and reason."

    function = click.option(
        "--include-trigger-trace/--no-include-trigger-trace",
        default=False,
        help=help_msg,
    )(function)
    return function


def trigger_reason(function: Callable) -> Callable:
    function = click.option(
        "--trigger-reason",
        help="reason deployment was triggered.",
        default=None,
    )(function)

    return function


def trigger_integration(function: Callable) -> Callable:
    function = click.option(
        "--trigger-integration",
        help="integration deployment was triggered.",
        default=None,
    )(function)

    return function


def enable_extended_early_exit(function: Callable) -> Callable:
    return click.option(
        "--enable-extended-early-exit/--no-enable-extended-early-exit",
        default=False,
        help="enable extended early exit.",
    )(function)


def extended_early_exit_cache_ttl_seconds(function: Callable) -> Callable:
    return click.option(
        "--extended-early-exit-cache-ttl-seconds",
        default=3600,
        help="TTL of extended early exit cache in seconds.",
    )(function)


def log_cached_log_output(function: Callable) -> Callable:
    return click.option(
        "--log-cached-log-output/--no-log-cached-log-output",
        default=False,
        help="log the cached log output.",
    )(function)


def register_faulthandler(fileobj: TextIOWrapper | None = sys.__stderr__) -> None:
    if fileobj:
        if not faulthandler.is_enabled():
            try:
                faulthandler.enable(file=fileobj)
                logging.debug("faulthandler enabled.")
                faulthandler.register(SIGUSR1, file=fileobj, all_threads=True)
                logging.debug("SIGUSR1 registered with faulthandler.")
            except RunnerError:
                logging.warning("Failed to register USR1 or enable faulthandler.")
        else:
            logging.debug("Skipping, faulthandler already enabled")
    else:
        logging.warning(
            "None referenced as file descriptor, skipping faulthandler enablement."
        )


class UnknownIntegrationTypeError(Exception):
    pass


def run_integration(
    func_container: ModuleType,
    ctx: click.Context,
    *args: Any,
    **kwargs: Any,
) -> None:
    run_class_integration(
        integration=ModuleBasedQontractReconcileIntegration(
            ModuleArgsKwargsRunParams(func_container, *args, **kwargs)
        ),
        ctx=ctx,
    )


def run_class_integration(
    integration: QontractReconcileIntegration | QontractReconcileApiIntegration,
    ctx: click.Context,
) -> None:
    register_faulthandler()
    dump_schemas_file = ctx.obj["dump_schemas_file"]
    try:
        running_state = RunningState()
        running_state.integration = integration.name  # type: ignore[attr-defined]

        unleash_feature_state = get_feature_toggle_state(integration.name)
        if not unleash_feature_state:
            logging.info("Integration toggle is disabled, skipping integration.")
            sys.exit(ExitCodes.SUCCESS)

        check_only_affected_shards = (
            ctx.obj["check_only_affected_shards"]
            or os.environ.get("CHECK_ONLY_AFFECTED_SHARDS", "false") == "true"
        )
        run_integration_cfg(
            IntegrationRunConfiguration(
                integration=integration,
                valdiate_schemas=ctx.obj["validate_schemas"],
                dry_run=ctx.obj["dry_run"],
                early_exit_compare_sha=ctx.obj["early_exit_compare_sha"],
                check_only_affected_shards=check_only_affected_shards,
                gql_sha_url=ctx.obj["gql_sha_url"],
                print_url=ctx.obj["gql_url_print"],
            )
        )
    except gql.GqlApiIntegrationNotFoundError as e:
        sys.stderr.write(str(e) + "\n")
        sys.exit(ExitCodes.INTEGRATION_NOT_FOUND)
    except RunnerError as e:
        sys.stderr.write(str(e) + "\n")
        sys.exit(ExitCodes.ERROR)
    except gql.GqlApiErrorForbiddenSchemaError as e:
        sys.stderr.write(str(e) + "\n")
        sys.exit(ExitCodes.FORBIDDEN_SCHEMA)
    except Exception:
        traceback.print_exc(file=sys.stderr)
        sys.exit(ExitCodes.ERROR)
    finally:
        if dump_schemas_file:
            gqlapi = gql.get_api()
            with open(dump_schemas_file, "w", encoding="locale") as f:
                f.write(json_dumps(gqlapi.get_queried_schemas()))


@click.group()
@config_file
@dry_run
@early_exit
@check_only_affected_shards
@validate_schemas
@dump_schemas
@gql_sha_url
@gql_url_print
@log_level
@click.pass_context
def integration(
    ctx: click.Context,
    configfile: str,
    dry_run: bool,
    early_exit_compare_sha: str,
    check_only_affected_shards: bool,
    validate_schemas: bool,
    dump_schemas_file: str | None,
    log_level: str | None,
    gql_sha_url: bool,
    gql_url_print: bool,
) -> None:
    ctx.ensure_object(dict)
    ctx.obj["gql_url_print"] = not dry_run and gql_url_print

    init_env(
        log_level=log_level,
        config_file=configfile,
        dry_run=dry_run,
        # don't print gql url in dry-run mode - less noisy PR check logs and
        # the actual SHA is not that important during PR checks
        print_gql_url=ctx.obj["gql_url_print"],
    )

    ctx.obj["dry_run"] = dry_run
    ctx.obj["early_exit_compare_sha"] = early_exit_compare_sha
    ctx.obj["check_only_affected_shards"] = check_only_affected_shards
    ctx.obj["validate_schemas"] = validate_schemas
    ctx.obj["gql_sha_url"] = gql_sha_url
    ctx.obj["dump_schemas_file"] = dump_schemas_file


@integration.result_callback()
def exit_integration(*args: Any, **kwargs: Any) -> None:
    GqlApiSingleton.close()


@integration.command(short_help="Manage AWS Route53 resources using Terraform.")
@print_to_file
@threaded()
@binary(["terraform", "git"])
@binary_version("terraform", ["version"], TERRAFORM_VERSION_REGEX, TERRAFORM_VERSION)
@enable_deletion(default=True)
@account_name
@click.pass_context
def terraform_aws_route53(
    ctx: click.Context,
    print_to_file: str | None,
    enable_deletion: bool,
    thread_pool_size: int,
    account_name: str | None,
) -> None:
    import reconcile.terraform_aws_route53

    run_integration(
        reconcile.terraform_aws_route53,
        ctx,
        print_to_file,
        enable_deletion,
        thread_pool_size,
        account_name,
    )


@integration.command(short_help="Manage the SAML IDP config for all AWS accounts.")
@print_to_file
@threaded()
@binary(["terraform", "git"])
@binary_version("terraform", ["version"], TERRAFORM_VERSION_REGEX, TERRAFORM_VERSION)
@enable_deletion(default=True)
@account_name
@click.option(
    "--saml-idp-name",
    help="Name of the SAML IDP. Must match the name the SAML response!",
    required=True,
    default="RedHatInternal",
)
@click.option(
    "--saml-metadata-url",
    help="URL of the SAML metadata xml file. Must be a valid URL!",
    required=True,
    default="https://auth.redhat.com/auth/realms/EmployeeIDP/protocol/saml/descriptor",
)
@click.option(
    "--request-timeout",
    help="SAML metadata request timeout in seconds",
    required=False,
    default=REQUEST_TIMEOUT,
    show_default=True,
)
@enable_extended_early_exit
@extended_early_exit_cache_ttl_seconds
@log_cached_log_output
@click.pass_context
def aws_saml_idp(
    ctx: click.Context,
    print_to_file: str | None,
    enable_deletion: bool,
    thread_pool_size: int,
    account_name: str | None,
    saml_idp_name: str,
    saml_metadata_url: str,
    request_timeout: int,
    enable_extended_early_exit: bool,
    extended_early_exit_cache_ttl_seconds: int,
    log_cached_log_output: bool,
) -> None:
    from reconcile.aws_saml_idp.integration import (
        AwsSamlIdpIntegration,
        AwsSamlIdpIntegrationParams,
    )

    run_class_integration(
        integration=AwsSamlIdpIntegration(
            AwsSamlIdpIntegrationParams(
                thread_pool_size=thread_pool_size,
                print_to_file=print_to_file,
                enable_deletion=enable_deletion,
                saml_idp_name=saml_idp_name,
                saml_metadata_url=saml_metadata_url,
                request_timeout=request_timeout,
                account_name=account_name,
                enable_extended_early_exit=enable_extended_early_exit,
                extended_early_exit_cache_ttl_seconds=extended_early_exit_cache_ttl_seconds,
                log_cached_log_output=log_cached_log_output,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Configures the teams and members in a GitHub org.")
@click.pass_context
def github(ctx: click.Context) -> None:
    import reconcile.github_org

    run_integration(reconcile.github_org, ctx)


@integration.command(short_help="Configures owners in a GitHub org via qontract-api.")
@click.option("--org", help="Reconcile just this GitHub org.", default=None)
@click.pass_context
def github_owners_api(ctx: click.Context, org: str | None) -> None:
    from reconcile.github_owners_api import (
        GithubOwnersIntegration,
        GithubOwnersIntegrationParams,
    )

    run_class_integration(
        integration=GithubOwnersIntegration(
            GithubOwnersIntegrationParams(org_name=org)
        ),
        ctx=ctx,
    )


@integration.command(short_help="Validates GitHub organization settings.")
@click.pass_context
def github_validator(ctx: click.Context) -> None:
    import reconcile.github_validator

    run_integration(reconcile.github_validator, ctx)


@integration.command(short_help="Configures ClusterRolebindings in OpenShift clusters.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@click.pass_context
def openshift_clusterrolebindings(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
) -> None:
    from reconcile.openshift_bindings.openshift_clusterrolebindings import (
        OpenShiftClusterRoleBindingsIntegration,
        OpenShiftClusterRoleBindingsIntegrationParams,
    )

    run_class_integration(
        integration=OpenShiftClusterRoleBindingsIntegration(
            OpenShiftClusterRoleBindingsIntegrationParams(
                thread_pool_size=thread_pool_size,
                internal=internal,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Configures Rolebindings in OpenShift clusters.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@click.option(
    "--support-role-ref",
    default=False,
    help="Support roleRef in Rolebindings.",
)
@click.pass_context
def openshift_rolebindings(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    support_role_ref: bool,
) -> None:
    from reconcile.openshift_bindings.openshift_rolebindings import (
        OpenShiftRoleBindingsIntegration,
        OpenShiftRoleBindingsIntegrationParams,
    )

    run_class_integration(
        integration=OpenShiftRoleBindingsIntegration(
            OpenShiftRoleBindingsIntegrationParams(
                thread_pool_size=thread_pool_size,
                internal=internal,
                support_role_ref=support_role_ref,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Manages OpenShift Groups.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@click.pass_context
def openshift_groups(ctx: click.Context, thread_pool_size: int, internal: bool) -> None:
    import reconcile.openshift_groups

    run_integration(reconcile.openshift_groups, ctx, thread_pool_size, internal)


@integration.command(short_help="Deletion of users from OpenShift clusters.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@click.pass_context
def openshift_users(ctx: click.Context, thread_pool_size: int, internal: bool) -> None:
    import reconcile.openshift_users

    run_integration(reconcile.openshift_users, ctx, thread_pool_size, internal)


@integration.command(
    short_help="Use OpenShift ServiceAccount tokens across namespaces/clusters."
)
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@vault_output_path
@click.pass_context
def openshift_serviceaccount_tokens(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    vault_output_path: str,
) -> None:
    import reconcile.openshift_serviceaccount_tokens

    run_integration(
        reconcile.openshift_serviceaccount_tokens,
        ctx,
        thread_pool_size,
        internal,
        vault_output_path,
    )


@integration.command(
    short_help="Manage the SAML IAM roles for all AWS accounts with SSO enabled."
)
@print_to_file
@threaded()
@binary(["terraform", "git"])
@binary_version("terraform", ["version"], TERRAFORM_VERSION_REGEX, TERRAFORM_VERSION)
@enable_deletion(default=True)
@account_name
@click.option(
    "--saml-idp-name",
    help="Name of the SAML IDP. Must match the name the SAML response!",
    required=True,
    default="RedHatInternal",
)
@click.option(
    "--max-session-duration-hours",
    help="Maximum session duration (in hours) that you want to set for the specified role",
    required=True,
    default=6,
)
@enable_extended_early_exit
@extended_early_exit_cache_ttl_seconds
@log_cached_log_output
@click.pass_context
def aws_saml_roles(
    ctx: click.Context,
    print_to_file: str | None,
    enable_deletion: bool,
    thread_pool_size: int,
    account_name: str | None,
    saml_idp_name: str,
    max_session_duration_hours: int,
    enable_extended_early_exit: bool,
    extended_early_exit_cache_ttl_seconds: int,
    log_cached_log_output: bool,
) -> None:
    from reconcile.aws_saml_roles.integration import (
        AwsSamlRolesIntegration,
        AwsSamlRolesIntegrationParams,
    )

    run_class_integration(
        integration=AwsSamlRolesIntegration(
            AwsSamlRolesIntegrationParams(
                thread_pool_size=thread_pool_size,
                print_to_file=print_to_file,
                enable_deletion=enable_deletion,
                saml_idp_name=saml_idp_name,
                max_session_duration_hours=max_session_duration_hours,
                account_name=account_name,
                enable_extended_early_exit=enable_extended_early_exit,
                extended_early_exit_cache_ttl_seconds=extended_early_exit_cache_ttl_seconds,
                log_cached_log_output=log_cached_log_output,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Create and manage AWS accounts.")
@account_name
@click.option(
    "--flavor",
    help="Flavor of the AWS account manager.",
    required=True,
    default="app-interface-commercial",
)
@click.option(
    "--tag",
    "-t",
    type=(str, str),
    multiple=True,
    default=[("managed-by", "app-interface")],
)
@click.option(
    "--initial-user-name",
    help="The name of the initial user to be created in the account.",
    required=True,
    default="terraform",
)
@click.option(
    "--initial-user-policy-arn",
    help="The ARN of the policy that is attached to the initial user.",
    required=True,
    default="arn:aws:iam::aws:policy/AdministratorAccess",
)
@click.option(
    "--initial-user-secret-vault-path",
    help="The path in Vault to store the initial user secret. Python format string with access to 'account_name' attribute.",
    required=True,
    default="app-sre-v2/creds/terraform/{account_name}/config",  # ruff: ignore[missing-f-string-syntax]
)
@click.option(
    "--account-tmpl-resource",
    help="Resource name of the account template-collection template in the app-interface.",
    required=True,
    default="/aws-account-manager/account-tmpl.yml.j2",
)
@click.option(
    "--template-collection-root-path",
    help="File path to the root directory to store new account template-collections.",
    required=True,
    default="data/templating/collections/aws-account",
)
@click.pass_context
def aws_account_manager(
    ctx: click.Context,
    account_name: str | None,
    flavor: str,
    tag: Iterable[tuple[str, str]],
    initial_user_name: str,
    initial_user_policy_arn: str,
    initial_user_secret_vault_path: str,
    account_tmpl_resource: str,
    template_collection_root_path: str,
) -> None:
    from reconcile.aws_account_manager.integration import (
        AwsAccountMgmtIntegration,
        AwsAccountMgmtIntegrationParams,
    )

    run_class_integration(
        integration=AwsAccountMgmtIntegration(
            AwsAccountMgmtIntegrationParams(
                account_name=account_name,
                flavor=flavor,
                default_tags=dict(tag),
                initial_user_name=initial_user_name,
                initial_user_policy_arn=initial_user_policy_arn,
                initial_user_secret_vault_path=initial_user_secret_vault_path,
                account_tmpl_resource=account_tmpl_resource,
                template_collection_root_path=template_collection_root_path,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Initialize AWS accounts for Terraform usage.")
@account_name
@click.option(
    "--state-tmpl-resource",
    help="Resource name of the state template-collection template in the app-interface.",
    required=True,
    default="/terraform-init/terraform-state.yml.j2",
)
@click.option(
    "--template-collection-root-path",
    help="File path to the root directory to store new state template-collections.",
    required=True,
    default="data/templating/collections/terraform-init",
)
@click.option(
    "--cloudformation-template-resource",
    help="Resource name of the CloudFormation template to create the S3 bucket",
    required=True,
    default="/terraform-init/terraform-state-s3-bucket.yaml",
)
@click.option(
    "--cloudformation-import-template-resource",
    help="Resource name of the CloudFormation template to import existing S3 bucket",
    required=True,
    default="/terraform-init/terraform-state-s3-bucket-import.yaml",
)
@click.pass_context
def terraform_init(
    ctx: click.Context,
    account_name: str | None,
    state_tmpl_resource: str,
    template_collection_root_path: str,
    cloudformation_template_resource: str,
    cloudformation_import_template_resource: str,
) -> None:
    from reconcile.terraform_init.integration import (
        TerraformInitIntegration,
        TerraformInitIntegrationParams,
    )

    run_class_integration(
        integration=TerraformInitIntegration(
            TerraformInitIntegrationParams(
                account_name=account_name,
                state_tmpl_resource=state_tmpl_resource,
                template_collection_root_path=template_collection_root_path,
                cloudformation_template_resource=cloudformation_template_resource,
                cloudformation_import_template_resource=cloudformation_import_template_resource,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Manage Jenkins roles association via REST API.")
@click.pass_context
def jenkins_roles(ctx: click.Context) -> None:
    import reconcile.jenkins_roles

    run_integration(reconcile.jenkins_roles, ctx)


@integration.command(short_help="Manage Jenkins worker fleets via JCasC.")
@click.pass_context
def jenkins_worker_fleets(ctx: click.Context) -> None:
    import reconcile.jenkins_worker_fleets

    run_integration(reconcile.jenkins_worker_fleets, ctx)


@integration.command(
    short_help="Manage Jenkins jobs configurations using jenkins-jobs."
)
@print_only
@config_name
@job_name
@instance_name
@throughput
@click.pass_context
def jenkins_job_builder(
    ctx: click.Context,
    io_dir: str,
    print_only: bool,
    config_name: str | None,
    job_name: str | None,
    instance_name: str | None,
) -> None:
    import reconcile.jenkins_job_builder

    run_integration(
        reconcile.jenkins_job_builder,
        ctx,
        io_dir,
        print_only,
        config_name,
        job_name,
        instance_name,
    )


@integration.command(short_help="Clean up jenkins job history.")
@click.pass_context
def jenkins_job_builds_cleaner(ctx: click.Context) -> None:
    import reconcile.jenkins_job_builds_cleaner

    run_integration(reconcile.jenkins_job_builds_cleaner, ctx)


@integration.command(short_help="Manage web hooks to Jenkins jobs.")
@click.pass_context
def jenkins_webhooks(ctx: click.Context) -> None:
    import reconcile.jenkins_webhooks

    run_integration(reconcile.jenkins_webhooks, ctx)


@integration.command(short_help="Remove webhooks to previous Jenkins instances.")
@click.pass_context
def jenkins_webhooks_cleaner(ctx: click.Context) -> None:
    import reconcile.jenkins_webhooks_cleaner

    run_integration(reconcile.jenkins_webhooks_cleaner, ctx)


@integration.command(short_help="Validate permissions in Jira.")
@click.option(
    "--jira-board-name", help="The Jira board to act on.", default=None, multiple=True
)
@click.option("--board-check-interval", help="Check interval in minutes", default=120)
@click.option(
    "--use-cache/--no-use-cache",
    default=True,
    help="Use cached results for validation.",
)
@click.pass_context
def jira_permissions_validator(
    ctx: click.Context,
    jira_board_name: Iterable[str] | None,
    board_check_interval: int,
    use_cache: bool,
) -> None:
    import reconcile.jira_permissions_validator

    run_integration(
        reconcile.jira_permissions_validator,
        ctx,
        jira_board_name=jira_board_name,
        board_check_interval_sec=board_check_interval * 60,
        use_cache=use_cache,
    )


@integration.command(
    short_help="Watches for OpenShift upgrades and sends notifications."
)
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@threaded()
@internal()
@click.pass_context
def openshift_upgrade_watcher(
    ctx: click.Context, thread_pool_size: int, internal: bool
) -> None:
    import reconcile.openshift_upgrade_watcher

    run_integration(
        reconcile.openshift_upgrade_watcher,
        ctx,
        thread_pool_size,
        internal,
    )


@integration.command(
    short_help="Diffs app-interface vault secret pins against vault and notifies owners of misses."
)
@threaded()
@click.option(
    "--remind-after-days",
    type=int,
    default=7,
    help="Re-notify about an unchanged miss set after this many days.",
    show_default=True,
)
@click.option(
    "--max-notifications",
    type=int,
    default=25,
    help="Maximum number of app digests sent per run. Overflow is consolidated "
    "into a single summary message.",
    show_default=True,
)
@click.option(
    "--max-secrets-per-message",
    type=int,
    default=15,
    help="Maximum number of secrets listed per app digest.",
    show_default=True,
)
@click.pass_context
def vault_secret_pin_liveness(
    ctx: click.Context,
    thread_pool_size: int,
    remind_after_days: int,
    max_notifications: int,
    max_secrets_per_message: int,
) -> None:
    import reconcile.vault_secret_pin_liveness

    run_integration(
        reconcile.vault_secret_pin_liveness,
        ctx,
        thread_pool_size,
        remind_after_days=remind_after_days,
        max_notifications=max_notifications,
        max_secrets_per_message=max_secrets_per_message,
    )


@integration.command(short_help="Manage Slack User Groups (channels and users).")
@workspace_name
@usergroup_name
@click.pass_context
def slack_usergroups_api(
    ctx: click.Context, workspace_name: str | None, usergroup_name: str | None
) -> None:
    from reconcile.slack_usergroups_api import (
        SlackUsergroupsIntegration,
        SlackUsergroupsIntegrationParams,
    )

    run_class_integration(
        integration=SlackUsergroupsIntegration(
            SlackUsergroupsIntegrationParams(
                workspace_name=workspace_name,
                usergroup_name=usergroup_name,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Manage issues and merge requests on GitLab projects.")
@click.option(
    "--wait-for-pipeline/--no-wait-for-pipeline",
    default=False,
    help="wait for pending/running pipelines before acting.",
)
@click.pass_context
def gitlab_housekeeping(ctx: click.Context, wait_for_pipeline: bool) -> None:
    import reconcile.gitlab_housekeeping.integration

    run_integration(reconcile.gitlab_housekeeping.integration, ctx, wait_for_pipeline)


@integration.command(short_help="Listen to SQS and creates MRs out of the messages.")
@click.argument("gitlab-project-id")
@click.pass_context
def gitlab_mr_sqs_consumer(ctx: click.Context, gitlab_project_id: str) -> None:
    import reconcile.gitlab_mr_sqs_consumer

    run_integration(reconcile.gitlab_mr_sqs_consumer, ctx, gitlab_project_id)


@integration.command(short_help="Delete IAM access keys by access key ID.")
@threaded()
@account_name
@click.pass_context
def aws_iam_keys(
    ctx: click.Context, thread_pool_size: int, account_name: str | None
) -> None:
    import reconcile.aws_iam_keys

    run_integration(
        reconcile.aws_iam_keys, ctx, thread_pool_size, account_name=account_name
    )


@integration.command(short_help="Reset IAM user password by user reference.")
@click.pass_context
def aws_iam_password_reset(ctx: click.Context) -> None:
    import reconcile.aws_iam_password_reset

    run_integration(reconcile.aws_iam_password_reset, ctx)


@integration.command(short_help="Share AMI and AMI tags between accounts.")
@click.pass_context
def aws_ami_share(ctx: click.Context) -> None:
    import reconcile.aws_ami_share

    run_integration(reconcile.aws_ami_share, ctx)


@integration.command(short_help="Cleanup old and unused AMIs.")
@threaded()
@click.pass_context
def aws_ami_cleanup(ctx: click.Context, thread_pool_size: int) -> None:
    import reconcile.aws_ami_cleanup.integration

    run_integration(reconcile.aws_ami_cleanup.integration, ctx, thread_pool_size)


@integration.command(short_help="Set up retention period and tags for Cloudwatch logs.")
@click.pass_context
def aws_cloudwatch_log_retention(ctx: click.Context) -> None:
    import reconcile.aws_cloudwatch_log_retention.integration

    run_integration(
        reconcile.aws_cloudwatch_log_retention.integration,
        ctx,
    )


@integration.command(
    short_help="Generate AWS ECR image pull secrets and store them in Vault."
)
@vault_output_path
@click.pass_context
def aws_ecr_image_pull_secrets(ctx: click.Context, vault_output_path: str) -> None:
    import reconcile.aws_ecr_image_pull_secrets

    run_integration(reconcile.aws_ecr_image_pull_secrets, ctx, vault_output_path)


@integration.command(
    short_help="Scan AWS support cases for reports of leaked keys and "
    "remove them (only submits PR)"
)
@gitlab_project_id
@threaded()
@click.pass_context
def aws_support_cases_sos(
    ctx: click.Context, gitlab_project_id: str | None, thread_pool_size: int
) -> None:
    import reconcile.aws_support_cases_sos

    run_integration(
        reconcile.aws_support_cases_sos, ctx, gitlab_project_id, thread_pool_size
    )


@integration.command(short_help="Manages OpenShift Resources.")
@threaded()
@binary(["oc", "amtool"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@binary_version("amtool", ["--version"], AMTOOL_VERSION_REGEX, AMTOOL_VERSION)
@internal()
@cluster_name
@exclude_cluster
@namespace_name
@click.pass_context
def openshift_resources(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    cluster_name: Iterable[str] | None,
    exclude_cluster: Iterable[str],
    namespace_name: str | None,
) -> None:
    import reconcile.openshift_resources

    run_integration(
        reconcile.openshift_resources,
        ctx,
        thread_pool_size,
        internal,
        cluster_name=cluster_name,
        exclude_cluster=exclude_cluster,
        namespace_name=namespace_name,
    )


@integration.command(short_help="Manage OpenShift resources defined in Saas files.")
@threaded()
@throughput
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@binary_version("helm", ["version"], HELM_VERSION_REGEX, HELM_VERSIONS)
@click.option("--saas-file-name", default=None, help="saas-file to act on.")
@click.option("--env-name", default=None, help="environment to deploy to.")
@click.option(
    "--grafana-saas-deploy-url",
    default=None,
    metavar="URL",
    help=("Grafana dashboard URL"),
)
@click.option(
    "--pipelinerun-name",
    default=None,
    help="Tekton PipelineRun name for Grafana log links.",
)
@trigger_integration
@trigger_reason
@click.pass_context
def openshift_saas_deploy(
    ctx: click.Context,
    thread_pool_size: int,
    io_dir: str,
    saas_file_name: str | None,
    env_name: str | None,
    grafana_saas_deploy_url: str | None,
    pipelinerun_name: str | None,
    trigger_integration: str | None,
    trigger_reason: str | None,
) -> None:
    import reconcile.openshift_saas_deploy

    run_integration(
        reconcile.openshift_saas_deploy,
        ctx,
        thread_pool_size=thread_pool_size,
        io_dir=io_dir,
        saas_file_name=saas_file_name,
        env_name=env_name,
        grafana_saas_deploy_url=grafana_saas_deploy_url,
        pipelinerun_name=pipelinerun_name,
        trigger_integration=trigger_integration,
        trigger_reason=trigger_reason,
    )


@integration.command(
    short_help="Runs openshift-saas-deploy for each saas-file that changed within a bundle."
)
@click.argument("gitlab-project-id")
@click.argument("gitlab-merge-request-id")
@threaded()
@click.option(
    "--comparison-sha",
    help="bundle sha to compare to to find changes",
)
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@click.pass_context
def openshift_saas_deploy_change_tester(
    ctx: click.Context,
    gitlab_project_id: str,
    gitlab_merge_request_id: str,
    thread_pool_size: int,
    comparison_sha: str | None,
) -> None:
    import reconcile.openshift_saas_deploy_change_tester

    run_integration(
        reconcile.openshift_saas_deploy_change_tester,
        ctx,
        gitlab_project_id,
        gitlab_merge_request_id,
        thread_pool_size,
        comparison_sha,
    )


@integration.command(short_help="Validates Saas files.")
@click.pass_context
def saas_file_validator(ctx: click.Context) -> None:
    import reconcile.saas_file_validator

    run_integration(reconcile.saas_file_validator, ctx)


@integration.command(short_help="Trigger deployments when a commit changed for a ref.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@include_trigger_trace
@click.pass_context
def openshift_saas_deploy_trigger_moving_commits(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    include_trigger_trace: bool,
) -> None:
    import reconcile.openshift_saas_deploy_trigger_moving_commits

    run_integration(
        reconcile.openshift_saas_deploy_trigger_moving_commits,
        ctx,
        thread_pool_size,
        internal,
        include_trigger_trace,
    )


@integration.command(short_help="Trigger deployments when upstream job runs.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@include_trigger_trace
@click.pass_context
def openshift_saas_deploy_trigger_upstream_jobs(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    include_trigger_trace: bool,
) -> None:
    import reconcile.openshift_saas_deploy_trigger_upstream_jobs

    run_integration(
        reconcile.openshift_saas_deploy_trigger_upstream_jobs,
        ctx,
        thread_pool_size,
        internal,
        include_trigger_trace,
    )


@integration.command(short_help="Trigger deployments when images are pushed.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@include_trigger_trace
@click.pass_context
def openshift_saas_deploy_trigger_images(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    include_trigger_trace: bool,
) -> None:
    import reconcile.openshift_saas_deploy_trigger_images

    run_integration(
        reconcile.openshift_saas_deploy_trigger_images,
        ctx,
        thread_pool_size,
        internal,
        include_trigger_trace,
    )


@integration.command(short_help="Trigger deployments when configuration changes.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@include_trigger_trace
@click.pass_context
def openshift_saas_deploy_trigger_configs(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    include_trigger_trace: bool,
) -> None:
    import reconcile.openshift_saas_deploy_trigger_configs

    run_integration(
        reconcile.openshift_saas_deploy_trigger_configs,
        ctx,
        thread_pool_size,
        internal,
        include_trigger_trace,
    )


@integration.command(
    short_help="Manages custom resources for Tekton based deployments."
)
@threaded()
@internal()
@saas_file_name
@click.pass_context
def openshift_tekton_resources(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    saas_file_name: str | None,
) -> None:
    import reconcile.openshift_tekton_resources

    run_integration(
        reconcile.openshift_tekton_resources,
        ctx,
        thread_pool_size,
        internal,
        saas_file_name,
    )


@integration.command(
    short_help="Guesses and adds labels to merge requests according to changed paths."
)
@click.argument("gitlab-project-id")
@click.argument("gitlab-merge-request-id")
@click.pass_context
def gitlab_labeler(
    ctx: click.Context, gitlab_project_id: str, gitlab_merge_request_id: str
) -> None:
    import reconcile.gitlab_labeler

    run_integration(
        reconcile.gitlab_labeler, ctx, gitlab_project_id, gitlab_merge_request_id
    )


@integration.command(short_help="Manages labels on OpenShift namespaces.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@click.pass_context
def openshift_namespace_labels(
    ctx: click.Context, thread_pool_size: int, internal: bool
) -> None:
    import reconcile.openshift_namespace_labels

    run_integration(
        reconcile.openshift_namespace_labels,
        ctx,
        thread_pool_size,
        internal,
    )


@integration.command(short_help="Manages OpenShift Namespaces.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@cluster_name
@namespace_name
@click.pass_context
def openshift_namespaces(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    cluster_name: Iterable[str] | None,
    namespace_name: str | None,
) -> None:
    import reconcile.openshift_namespaces

    run_integration(
        reconcile.openshift_namespaces,
        ctx,
        thread_pool_size,
        internal,
        cluster_name=cluster_name,
        namespace_name=namespace_name,
    )


@integration.command(short_help="Manages OpenShift Namespaces via qontract-api.")
@cluster_name
@namespace_name
@click.pass_context
def openshift_namespaces_api(
    ctx: click.Context,
    cluster_name: Iterable[str] | None,
    namespace_name: str | None,
) -> None:
    from reconcile.openshift_namespaces_api import (
        OpenShiftNamespacesIntegration,
        OpenShiftNamespacesIntegrationParams,
    )

    run_class_integration(
        integration=OpenShiftNamespacesIntegration(
            OpenShiftNamespacesIntegrationParams(
                cluster_names=frozenset(cluster_name) if cluster_name else None,
                namespace_name=namespace_name,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Manages OpenShift NetworkPolicies.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@cluster_name
@click.pass_context
def openshift_network_policies(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    cluster_name: Iterable[str] | None,
) -> None:
    import reconcile.openshift_network_policies

    run_integration(
        reconcile.openshift_network_policies,
        ctx,
        thread_pool_size,
        internal,
        cluster_name=cluster_name,
    )


@integration.command(short_help="Manages OpenShift LimitRange objects.")
@threaded()
@take_over()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@click.pass_context
def openshift_limitranges(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    take_over: bool,
) -> None:
    import reconcile.openshift_limitranges

    run_integration(
        reconcile.openshift_limitranges,
        ctx,
        thread_pool_size,
        internal,
        take_over,
    )


@integration.command(short_help="Manages OpenShift ResourceQuota objects.")
@threaded()
@take_over()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@click.pass_context
def openshift_resourcequotas(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    take_over: bool,
) -> None:
    import reconcile.openshift_resourcequotas

    run_integration(
        reconcile.openshift_resourcequotas,
        ctx,
        thread_pool_size,
        internal,
        take_over,
    )


@integration.command(short_help="Manages OpenShift Secrets from Vault.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@cluster_name
@namespace_name
@click.pass_context
def openshift_vault_secrets(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    cluster_name: Iterable[str] | None,
    namespace_name: str | None,
) -> None:
    import reconcile.openshift_vault_secrets

    run_integration(
        reconcile.openshift_vault_secrets,
        ctx,
        thread_pool_size,
        internal,
        cluster_name=cluster_name,
        namespace_name=namespace_name,
    )


@integration.command(short_help="Manages OpenShift Secrets for RHCS certificates")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@cluster_name
@click.pass_context
def openshift_rhcs_certs(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    cluster_name: Iterable[str] | None,
) -> None:
    import reconcile.openshift_rhcs_certs

    run_integration(
        reconcile.openshift_rhcs_certs,
        ctx,
        thread_pool_size,
        internal,
        cluster_name=cluster_name,
    )


@integration.command(
    short_help="Manages OpenShift Secrets for managed SSO client credentials."
)
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@cluster_name
@namespace_name
@click.option(
    "--vault-path-prefix",
    help=(
        "Vault path prefix used to resolve a managed-sso-client's tenant-facing "
        "credential secret when its `output` field is unset. Shares its default "
        "with qontract-api's ManagedSsoClientSettings.default_output_vault_path_prefix "
        "via qontract_utils.managed_sso_client.DEFAULT_OUTPUT_VAULT_PATH_PREFIX, but "
        "if that qontract-api setting is overridden at runtime this flag must be "
        "passed explicitly to match."
    ),
    default=DEFAULT_OUTPUT_VAULT_PATH_PREFIX,
)
@click.pass_context
def openshift_managed_sso_client_secrets(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    cluster_name: Iterable[str] | None,
    namespace_name: str | None,
    vault_path_prefix: str,
) -> None:
    from reconcile.openshift_managed_sso_client_secrets import (
        OpenshiftManagedSsoClientSecretsIntegration,
        OpenshiftManagedSsoClientSecretsIntegrationParams,
    )

    run_class_integration(
        integration=OpenshiftManagedSsoClientSecretsIntegration(
            OpenshiftManagedSsoClientSecretsIntegrationParams(
                thread_pool_size=thread_pool_size,
                internal=internal,
                cluster_name=list(cluster_name) if cluster_name else None,
                namespace_name=namespace_name,
                vault_path_prefix=vault_path_prefix,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Manages OpenShift Routes.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@cluster_name
@namespace_name
@click.pass_context
def openshift_routes(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    cluster_name: Iterable[str] | None,
    namespace_name: str | None,
) -> None:
    import reconcile.openshift_routes

    run_integration(
        reconcile.openshift_routes,
        ctx,
        thread_pool_size,
        internal,
        cluster_name=cluster_name,
        namespace_name=namespace_name,
    )


@integration.command(short_help="Manages OpenShift Prometheus Rules.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@cluster_name
@namespace_name
@click.pass_context
def openshift_prometheus_rules(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    cluster_name: Iterable[str] | None,
    namespace_name: str | None,
) -> None:
    import reconcile.openshift_prometheus_rules

    run_integration(
        reconcile.openshift_prometheus_rules,
        ctx,
        thread_pool_size,
        internal,
        cluster_name=cluster_name,
        namespace_name=namespace_name,
    )


@integration.command(short_help="Discover routes and update endpoints")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@cluster_name
@enable_extended_early_exit
@extended_early_exit_cache_ttl_seconds
@log_cached_log_output
@click.option("--app-name", default=None, help="Consider this app only.")
@click.option(
    "--endpoint-tmpl-resource",
    help="Resource name of the endpoint template in the app-interface.",
    required=False,
)
@click.pass_context
def endpoints_discovery(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    cluster_name: Iterable[str] | None,
    enable_extended_early_exit: bool,
    extended_early_exit_cache_ttl_seconds: int,
    log_cached_log_output: bool,
    app_name: str | None,
    endpoint_tmpl_resource: str | None,
) -> None:
    from reconcile.endpoints_discovery.integration import (
        EndpointsDiscoveryIntegration,
        EndpointsDiscoveryIntegrationParams,
    )

    params = EndpointsDiscoveryIntegrationParams(
        thread_pool_size=thread_pool_size,
        internal=internal,
        cluster_name=cluster_name,
        app_name=app_name,
        enable_extended_early_exit=enable_extended_early_exit,
        extended_early_exit_cache_ttl_seconds=extended_early_exit_cache_ttl_seconds,
        log_cached_log_output=log_cached_log_output,
    )
    if endpoint_tmpl_resource:
        params.endpoint_tmpl_resource = endpoint_tmpl_resource
    run_class_integration(
        integration=EndpointsDiscoveryIntegration(params),
        ctx=ctx,
    )


@integration.command(short_help="Configures the teams and members in Quay.")
@click.pass_context
def quay_membership(ctx: click.Context) -> None:
    import reconcile.quay_membership

    run_integration(reconcile.quay_membership, ctx)


@integration.command(short_help="Manages robot accounts in Quay organizations.")
@click.pass_context
def quay_robot_accounts(ctx: click.Context) -> None:
    import reconcile.quay_robot_accounts

    run_integration(reconcile.quay_robot_accounts, ctx)


@integration.command(
    short_help="Manages robot accounts in Quay organizations via qontract-api."
)
@click.option(
    "--org",
    help="Reconcile just this Quay org (`instance/name`, or a unique org name).",
    default=None,
)
@click.pass_context
def quay_robot_accounts_api(ctx: click.Context, org: str | None) -> None:
    from reconcile.quay_robot_accounts_api import (
        QuayRobotAccountsIntegration,
        QuayRobotAccountsIntegrationParams,
    )

    run_class_integration(
        integration=QuayRobotAccountsIntegration(
            QuayRobotAccountsIntegrationParams(org_name=org)
        ),
        ctx=ctx,
    )


@integration.command(short_help="Mirrors external images into GCP Artifact Registry.")
@click.pass_context
@binary(["skopeo"])
def gcp_image_mirror(ctx: click.Context) -> None:
    import reconcile.container_registry_mirror.gcp

    run_integration(reconcile.container_registry_mirror.gcp, ctx)


@integration.command(short_help="Mirrors external images into Quay.")
@click.option(
    "-d",
    "--control-file-dir",
    help="Directory where integration control file will be created. This file controls "
    "when to compare tags (very slow) apart from mirroring new tags.",
)
@click.option(
    "-t/-n",
    "--compare-tags/--no-compare-tags",
    help="Forces the integration to do or do not do tag comparation no matter what the "
    "control file says.",
    default=None,
)
@click.option(
    "-c",
    "--compare-tags-interval",
    help="Time to wait between compare-tags runs (in seconds). It defaults to 86400 "
    "(24h).",
    type=int,
    default=86400,
)
@click.option(
    "-r",
    "--repository-url",
    help="Only considers this repository to mirror. It can be specified multiple times.",
    multiple=True,
)
@click.option(
    "-e",
    "--exclude-repository-url",
    help="excludes this repository  to mirror. It can be specified multiple times.",
    multiple=True,
)
@click.pass_context
@binary(["skopeo"])
def quay_mirror(
    ctx: click.Context,
    control_file_dir: str | None,
    compare_tags: bool | None,
    compare_tags_interval: int,
    repository_url: Iterable[str] | None,
    exclude_repository_url: Iterable[str] | None,
) -> None:
    import reconcile.container_registry_mirror.quay

    run_integration(
        reconcile.container_registry_mirror.quay,
        ctx,
        control_file_dir,
        compare_tags,
        compare_tags_interval,
        repository_url,
        exclude_repository_url,
    )


@integration.command(short_help="Mirrors entire Quay orgs.")
@click.option(
    "-d",
    "--control-file-dir",
    help="Directory where integration control file will be created. This file controls "
    "when to compare tags (very slow) apart from mirroring new tags.",
)
@click.option(
    "-t/-n",
    "--compare-tags/--no-compare-tags",
    help="Forces the integration to do or do not do tag comparation no matter what the "
    "control file says.",
    default=None,
)
@click.option(
    "-c",
    "--compare-tags-interval",
    help="Time to wait between compare-tags runs (in seconds). It defaults to 86400 "
    "(8h).",
    type=int,
    default=28800,
)
@click.option(
    "-o",
    "--org",
    help="Only considers this organisation to mirror. It can be specified multiple "
    "times.",
    multiple=True,
)
@click.option(
    "-r",
    "--repository",
    help="Only considers this repository to mirror. It can be specified multiple "
    "times.",
    multiple=True,
)
@click.pass_context
@binary(["skopeo"])
def quay_mirror_org(
    ctx: click.Context,
    control_file_dir: str | None,
    compare_tags: bool | None,
    compare_tags_interval: int,
    org: Iterable[str] | None,
    repository: Iterable[str] | None,
) -> None:
    import reconcile.quay_mirror_org

    run_integration(
        reconcile.quay_mirror_org,
        ctx,
        control_file_dir,
        compare_tags,
        compare_tags_interval,
        org,
        repository,
    )


@integration.command(short_help="Creates and Manages Quay Repos (via qontract-api).")
@click.pass_context
def quay_repos_api(
    ctx: click.Context,
) -> None:
    from reconcile.quay_repos_api import (
        QuayReposIntegration,
        QuayReposIntegrationParams,
    )

    run_class_integration(
        integration=QuayReposIntegration(QuayReposIntegrationParams()),
        ctx=ctx,
    )


@integration.command(short_help="Manage permissions for Quay Repositories.")
@click.pass_context
def quay_permissions(ctx: click.Context) -> None:
    import reconcile.quay_permissions

    run_integration(reconcile.quay_permissions, ctx)


@integration.command(
    short_help="Manages tenant-declared SSO clients in Keycloak via qontract-api."
)
@click.pass_context
def managed_sso_client(ctx: click.Context) -> None:
    from reconcile.managed_sso_client.integration import (
        ManagedSsoClientIntegration,
        ManagedSsoClientIntegrationParams,
    )

    run_class_integration(
        integration=ManagedSsoClientIntegration(ManagedSsoClientIntegrationParams()),
        ctx=ctx,
    )


@integration.command(
    short_help="Syncs github_username on internal users from LDAP (API)."
)
@click.option(
    "--app-interface-repo-url",
    required=True,
    help="App-interface GitLab repository URL.",
)
@click.option(
    "--app-interface-target-branch",
    default="master",
    help="App-interface repository target branch.",
)
@click.option(
    "--label",
    multiple=True,
    default=["github-username-sync"],
    help="Labels to apply to created MRs (repeatable).",
)
@click.option(
    "--auto-merge-threshold",
    type=int,
    default=10,
    help=(
        "If the number of github_username updates in a run exceeds this "
        "threshold, auto-merge is suppressed on the resulting MR, requiring "
        "manual review."
    ),
)
@click.pass_context
def github_username_sync(
    ctx: click.Context,
    app_interface_repo_url: str,
    app_interface_target_branch: str,
    label: tuple[str, ...],
    auto_merge_threshold: int,
) -> None:
    from reconcile.github_username_sync.integration import (
        GithubUsernameSyncIntegration,
        GithubUsernameSyncParams,
    )

    run_class_integration(
        integration=GithubUsernameSyncIntegration(
            GithubUsernameSyncParams(
                app_interface_repo_url=app_interface_repo_url,
                app_interface_target_branch=app_interface_target_branch,
                labels=list(label),
                auto_merge_threshold=auto_merge_threshold,
            )
        ),
        ctx=ctx,
    )


@integration.command(
    short_help="Removes users which are not found in LDAP search (API)."
)
@click.option(
    "--app-interface-repo-url",
    required=True,
    help="App-interface GitLab repository URL.",
)
@click.option(
    "--app-interface-target-branch",
    default="master",
    help="App-interface repository target branch.",
)
@click.option(
    "--infra-repo-url",
    required=True,
    help="Infra GitLab repository URL.",
)
@click.option(
    "--infra-target-branch",
    default="master",
    help="Infra repository target branch.",
)
@click.option(
    "--infra-path",
    multiple=True,
    default=[
        "ansible/hosts/host_vars/bastion.ci.int.devshift.net",
        "ansible/hosts/group_vars/all",
    ],
    help="Infra YAML files to scan for user entries (repeatable).",
)
@click.option(
    "--label",
    multiple=True,
    default=["ldap-users"],
    help="Labels to apply to created MRs (repeatable).",
)
@click.option(
    "--auto-merge-threshold",
    type=int,
    default=10,
    help=(
        "If the number of users to delete in a run exceeds this threshold, "
        "auto-merge is suppressed on the resulting MR(s), requiring manual review."
    ),
)
@click.pass_context
def ldap_users_api(
    ctx: click.Context,
    app_interface_repo_url: str,
    app_interface_target_branch: str,
    infra_repo_url: str,
    infra_target_branch: str,
    infra_path: tuple[str, ...],
    label: tuple[str, ...],
    auto_merge_threshold: int,
) -> None:
    from reconcile.ldap_users_api.integration import (
        LdapUsersApiIntegration,
        LdapUsersApiIntegrationParams,
    )

    run_class_integration(
        integration=LdapUsersApiIntegration(
            LdapUsersApiIntegrationParams(
                app_interface_repo_url=app_interface_repo_url,
                app_interface_target_branch=app_interface_target_branch,
                infra_repo_url=infra_repo_url,
                infra_target_branch=infra_target_branch,
                infra_paths=list(infra_path),
                labels=list(label),
                auto_merge_threshold=auto_merge_threshold,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Manages LDAP groups based on App-Interface roles.")
@click.option(
    "--aws-sso-namespace",
    help="Namespace used to store AWS SSO groups.",
    required=True,
    default="it-cloud-aws",
)
@click.pass_context
def ldap_groups(ctx: click.Context, aws_sso_namespace: str) -> None:
    from reconcile.ldap_groups.integration import (
        LdapGroupsIntegration,
        LdapGroupsIntegrationParams,
    )

    run_class_integration(
        integration=LdapGroupsIntegration(
            LdapGroupsIntegrationParams(aws_sso_namespace=aws_sso_namespace)
        ),
        ctx=ctx,
    )


@integration.command(short_help="Sync AWS asset version numbers to App-Interface")
@click.option(
    "--aws-resource-exporter-clusters",
    help="A comma seperated list of cluster names where aws-resource-exporter is deployed.",
    required=True,
    envvar="AVS_AWS_RESOURCE_EXPORTER_CLUSTERS",
)
@click.option(
    "--clusters",
    help="A comma seperated list of cluster names to operator on. If none is specified, all clusters are considered.",
    required=False,
    envvar="AVS_CLUSTERS",
)
@click.option(
    "--supported-providers",
    help="A comma seperated list of supported external resource providers to operator on. Default: rds, elasticache",
    required=False,
    envvar="AVS_SUPPORTED_PROVIDERS",
)
@click.option(
    "--prometheus-timeout",
    help="Prometheus timeout in seconds. Default: 10",
    required=False,
    envvar="AVS_PROMETHEUS_TIMEOUT",
)
@click.pass_context
def aws_version_sync(
    ctx: click.Context,
    aws_resource_exporter_clusters: str,
    clusters: str | None,
    supported_providers: str | None,
    prometheus_timeout: str | None,
) -> None:
    from reconcile.aws_version_sync.integration import (
        AVSIntegration,
        AVSIntegrationParams,
    )

    run_class_integration(
        integration=AVSIntegration(
            AVSIntegrationParams(
                aws_resource_exporter_clusters=aws_resource_exporter_clusters.split(
                    ","
                ),
                supported_providers=supported_providers.split(",")
                if supported_providers
                else ["rds", "elasticache"],
                clusters=clusters.split(",") if clusters else [],
                prometheus_timeout=int(prometheus_timeout)
                if prometheus_timeout
                else 10,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Manages raw HCL Terraform from a separate repository.")
@click.option(
    "-o",
    "--output-file",
    help="Specify where to place the output of the integration",
)
@click.argument("gitlab-project-id", required=False)
@click.argument("gitlab-merge-request-id", required=False)
@click.pass_context
def terraform_repo(
    ctx: click.Context,
    output_file: str | None,
    gitlab_project_id: str | None,
    gitlab_merge_request_id: str | None,
) -> None:
    from reconcile import terraform_repo

    run_class_integration(
        integration=terraform_repo.TerraformRepoIntegration(
            terraform_repo.TerraformRepoIntegrationParams(
                output_file=output_file,
                validate_git=True,
                gitlab_project_id=gitlab_project_id,
                gitlab_merge_request_id=gitlab_merge_request_id,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Test app-interface templates.")
@click.pass_context
def template_validator(ctx: click.Context) -> None:
    from reconcile.templating import validator

    run_class_integration(
        integration=validator.TemplateValidatorIntegration(PydanticRunParams()),
        ctx=ctx,
    )


@integration.command(short_help="Render datafile templates in app-interface.")
@click.option(
    "--app-interface-root-path",
    help="Path to root of app-interface repo. Use this for local rendering or in MR checks.",
    required=False,
    envvar="APP_INTERFACE_ROOT_PATH",
)
@click.option(
    "--clone-repo",
    is_flag=True,
    help="Flag to enable cloning of the app-interface repo. Use this for regular integration run.",
    default=False,
)
@click.option(
    "--template-collection-name",
    help="specific template collection name to render",
    required=False,
)
@click.pass_context
def template_renderer(
    ctx: click.Context,
    app_interface_root_path: str | None,
    clone_repo: bool,
    template_collection_name: str | None,
) -> None:
    from reconcile.templating.renderer import (
        TemplateRendererIntegration,
        TemplateRendererIntegrationParams,
    )

    run_class_integration(
        integration=TemplateRendererIntegration(
            TemplateRendererIntegrationParams(
                app_interface_root_path=app_interface_root_path,
                clone_repo=clone_repo,
                template_collection_name=template_collection_name,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Manage AWS Resources using Terraform.")
@print_to_file
@vault_output_path
@threaded()
@binary(["terraform", "oc", "git"])
@binary_version("terraform", ["version"], TERRAFORM_VERSION_REGEX, TERRAFORM_VERSION)
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@enable_deletion(default=False)
@account_name_multiple
@exclude_aws_accounts
@enable_extended_early_exit
@extended_early_exit_cache_ttl_seconds
@log_cached_log_output
@click.option(
    "--light/--full",
    default=False,
    help="run without executing terraform plan and apply.",
)
@click.pass_context
def terraform_resources(
    ctx: click.Context,
    print_to_file: str | None,
    enable_deletion: bool,
    thread_pool_size: int,
    internal: bool,
    light: bool,
    vault_output_path: str,
    account_name: Iterable[str] | None,
    exclude_accounts: Iterable[str],
    enable_extended_early_exit: bool,
    extended_early_exit_cache_ttl_seconds: int,
    log_cached_log_output: bool,
) -> None:
    import reconcile.terraform_resources

    if print_to_file and is_file_in_git_repo(print_to_file):
        raise PrintToFileInGitRepositoryError(print_to_file)
    run_integration(
        reconcile.terraform_resources,
        ctx,
        print_to_file,
        enable_deletion,
        thread_pool_size,
        internal,
        light,
        vault_output_path,
        account_name=account_name,
        exclude_accounts=exclude_accounts,
        enable_extended_early_exit=enable_extended_early_exit,
        extended_early_exit_cache_ttl_seconds=extended_early_exit_cache_ttl_seconds,
        log_cached_log_output=log_cached_log_output,
    )


@integration.command(short_help="Manage auto-promotions defined in SaaS files")
@threaded()
@click.option("--env-name", default=None, help="environment to filter saas files by")
@click.option("--app-name", default=None, help="app to filter saas files by.")
@click.pass_context
def saas_auto_promotions_manager(
    ctx: click.Context,
    thread_pool_size: int,
    env_name: str | None,
    app_name: str | None,
) -> None:
    from reconcile.saas_auto_promotions_manager.integration import (
        SaasAutoPromotionsManager,
    )

    run_class_integration(
        integration=SaasAutoPromotionsManager.create(
            env_name=env_name,
            app_name=app_name,
            thread_pool_size=thread_pool_size,
            dry_run=ctx.obj["dry_run"],
        ),
        ctx=ctx,
    )


@integration.command(short_help="Manage AWS users using Terraform.")
@print_to_file
@threaded()
@binary(["terraform", "gpg", "git"])
@binary_version("terraform", ["version"], TERRAFORM_VERSION_REGEX, TERRAFORM_VERSION)
@enable_deletion(default=True)
@send_mails(default=True)
@account_name
@click.pass_context
def terraform_users(
    ctx: click.Context,
    print_to_file: str | None,
    enable_deletion: bool,
    thread_pool_size: int,
    send_mails: bool,
    account_name: str | None,
) -> None:
    import reconcile.terraform_users

    if print_to_file and is_file_in_git_repo(print_to_file):
        raise PrintToFileInGitRepositoryError(print_to_file)
    run_integration(
        reconcile.terraform_users,
        ctx,
        print_to_file,
        enable_deletion,
        thread_pool_size,
        send_mails,
        account_name=account_name,
    )


@integration.command(short_help="Manage VPC creation")
@binary(["terraform"])
@binary_version("terraform", ["version"], TERRAFORM_VERSION_REGEX, TERRAFORM_VERSION)
@account_name
@print_to_file
@threaded()
@enable_deletion(default=False)
@click.pass_context
def terraform_vpc_resources(
    ctx: click.Context,
    account_name: str | None,
    print_to_file: str | None,
    thread_pool_size: int,
    enable_deletion: bool,
) -> None:
    from reconcile.terraform_vpc_resources.integration import (
        TerraformVpcResources,
        TerraformVpcResourcesParams,
    )

    run_class_integration(
        TerraformVpcResources(
            TerraformVpcResourcesParams(
                account_name=account_name,
                print_to_file=print_to_file,
                thread_pool_size=thread_pool_size,
                enable_deletion=enable_deletion,
            )
        ),
        ctx,
    )


@integration.command(
    short_help="Manage VPC peerings between OSD clusters and AWS accounts or other OSD clusters."
)
@print_to_file
@threaded()
@binary(["terraform", "git"])
@binary_version("terraform", ["version"], TERRAFORM_VERSION_REGEX, TERRAFORM_VERSION)
@enable_deletion(default=False)
@account_name
@enable_extended_early_exit
@extended_early_exit_cache_ttl_seconds
@log_cached_log_output
@click.pass_context
def terraform_vpc_peerings(
    ctx: click.Context,
    print_to_file: str | None,
    enable_deletion: bool,
    thread_pool_size: int,
    account_name: str | None,
    enable_extended_early_exit: bool,
    extended_early_exit_cache_ttl_seconds: int,
    log_cached_log_output: bool,
) -> None:
    import reconcile.terraform_vpc_peerings

    if print_to_file and is_file_in_git_repo(print_to_file):
        raise PrintToFileInGitRepositoryError(print_to_file)
    run_integration(
        reconcile.terraform_vpc_peerings,
        ctx,
        print_to_file,
        enable_deletion,
        thread_pool_size,
        account_name,
        enable_extended_early_exit=enable_extended_early_exit,
        extended_early_exit_cache_ttl_seconds=extended_early_exit_cache_ttl_seconds,
        log_cached_log_output=log_cached_log_output,
    )


@integration.command(
    short_help="Validates that VPC peerings do not exist between public and internal clusters."
)
@click.pass_context
def vpc_peerings_validator(ctx: click.Context) -> None:
    import reconcile.vpc_peerings_validator

    run_integration(
        reconcile.vpc_peerings_validator,
        ctx,
    )


@integration.command(short_help="Manages Transit Gateway attachments.")
@print_to_file
@threaded()
@binary(["terraform", "git"])
@binary_version("terraform", ["version"], TERRAFORM_VERSION_REGEX, TERRAFORM_VERSION)
@enable_extended_early_exit
@extended_early_exit_cache_ttl_seconds
@log_cached_log_output
@enable_deletion(default=False)
@account_name
@click.pass_context
def terraform_tgw_attachments(
    ctx: click.Context,
    print_to_file: str | None,
    enable_deletion: bool,
    thread_pool_size: int,
    account_name: str | None,
    enable_extended_early_exit: bool,
    extended_early_exit_cache_ttl_seconds: int,
    log_cached_log_output: bool,
) -> None:
    import reconcile.terraform_tgw_attachments

    if print_to_file and is_file_in_git_repo(print_to_file):
        raise PrintToFileInGitRepositoryError(print_to_file)
    run_integration(
        reconcile.terraform_tgw_attachments,
        ctx,
        print_to_file,
        enable_deletion,
        thread_pool_size,
        account_name=account_name,
        enable_extended_early_exit=enable_extended_early_exit,
        extended_early_exit_cache_ttl_seconds=extended_early_exit_cache_ttl_seconds,
        log_cached_log_output=log_cached_log_output,
    )


@integration.command(
    short_help="Accept GitHub repository invitations for known repositories."
)
@click.pass_context
def github_repo_invites(ctx: click.Context) -> None:
    import reconcile.github_repo_invites

    run_integration(reconcile.github_repo_invites, ctx)


@integration.command(short_help="Validates permissions in github repositories.")
@click.argument("instance-name")
@click.pass_context
def github_repo_permissions_validator(ctx: click.Context, instance_name: str) -> None:
    import reconcile.github_repo_permissions_validator

    run_integration(reconcile.github_repo_permissions_validator, ctx, instance_name)


@integration.command(short_help="Create GitLab projects via qontract-api.")
@click.option(
    "--instance-name", help="Reconcile just this GitLab instance.", default=None
)
@click.option(
    "--project-name",
    default=None,
    multiple=True,
    help="Reconcile just this project i.e.: --project-name foo --project-name bar",
)
@click.pass_context
def gitlab_projects(
    ctx: click.Context,
    instance_name: str | None,
    project_name: Iterable[str] | None,
) -> None:
    from reconcile.gitlab_projects import (
        GitLabProjectsIntegration,
        GitlabProjectsIntegrationParams,
    )

    run_class_integration(
        integration=GitLabProjectsIntegration(
            GitlabProjectsIntegrationParams(
                instance_name=instance_name,
                project_names=frozenset(project_name) if project_name else None,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Manage GitLab group members via qontract-api.")
@click.pass_context
def gitlab_members_api(ctx: click.Context) -> None:
    from reconcile.gitlab_members_api import (
        GitlabMembersIntegration,
        GitlabMembersIntegrationParams,
    )

    run_class_integration(
        integration=GitlabMembersIntegration(GitlabMembersIntegrationParams()),
        ctx=ctx,
    )


@integration.command(short_help="Manage membership in OpenShift groups via OCM.")
@threaded()
@click.pass_context
def ocm_groups(ctx: click.Context, thread_pool_size: int) -> None:
    import reconcile.ocm_groups

    run_integration(reconcile.ocm_groups, ctx, thread_pool_size)


@integration.command(
    short_help="Manage membership in OpenShift groups via OCM (via qontract-api)."
)
@click.pass_context
def ocm_groups_api(ctx: click.Context) -> None:
    from reconcile.ocm_groups_api import (
        OcmGroupsIntegration,
        OcmGroupsIntegrationParams,
    )

    run_class_integration(
        integration=OcmGroupsIntegration(OcmGroupsIntegrationParams()),
        ctx=ctx,
    )


@integration.command(short_help="Manages clusters via OCM.")
@gitlab_project_id
@threaded()
@click.option(
    "--job-controller-cluster",
    help="The cluster holding the job-controller namepsace",
    required=False,
    envvar="JOB_CONTROLLER_CLUSTER",
)
@click.option(
    "--job-controller-namespace",
    help="The namespace used for ROSA jobs",
    required=False,
    envvar="JOB_CONTROLLER_NAMESPACE",
)
@click.option(
    "--rosa-job-service-account",
    help="The service-account used for ROSA jobs",
    required=False,
    envvar="ROSA_JOB_SERVICE_ACCOUNT",
)
@click.option(
    "--rosa-job-image",
    help="The container image to use to run ROSA cli command jobs",
    required=False,
    envvar="ROSA_JOB_IMAGE",
)
@click.option(
    "--rosa-role",
    help="The role to assume in the ROSA cluster account",
    required=False,
    envvar="ROSA_ROLE",
)
@click.pass_context
def ocm_clusters(
    ctx: click.Context,
    gitlab_project_id: str | None,
    thread_pool_size: int,
    job_controller_cluster: str | None,
    job_controller_namespace: str | None,
    rosa_job_service_account: str | None,
    rosa_role: str | None,
    rosa_job_image: str | None,
) -> None:
    from reconcile.ocm_clusters import (
        OcmClusters,
        OcmClustersParams,
    )

    run_class_integration(
        integration=OcmClusters(
            OcmClustersParams(
                gitlab_project_id=gitlab_project_id,
                thread_pool_size=thread_pool_size,
                job_controller_cluster=job_controller_cluster,
                job_controller_namespace=job_controller_namespace,
                rosa_job_service_account=rosa_job_service_account,
                rosa_job_image=rosa_job_image,
                rosa_role=rosa_role,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Manages dedicated-admin and cluster-admin creds.")
@gitlab_project_id
@click.option(
    "--vault-creds-path",
    help="path in Vault to store creds.",
    default="app-sre/creds/kube-configs",
)
@click.option(
    "--dedicated-admin-namespace",
    default="dedicated-admin",
    help="namespace for the dedicated-admin bot",
)
@click.option(
    "--dedicated-admin-service-account",
    default="app-sre",
    help="service account name for the dedicated-admin bot",
)
@click.option(
    "--cluster-admin-namespace",
    default="app-sre",
    help="namespace for the cluster-admin bot",
)
@click.option(
    "--cluster-admin-service-account",
    default="app-sre-cluster-admin-bot",
    help="service account name for the cluster-admin bot",
)
@click.pass_context
def openshift_cluster_bots(
    ctx: click.Context,
    gitlab_project_id: str | None,
    vault_creds_path: str,
    dedicated_admin_namespace: str,
    dedicated_admin_service_account: str,
    cluster_admin_namespace: str,
    cluster_admin_service_account: str,
) -> None:
    import reconcile.openshift_cluster_bots

    run_integration(
        reconcile.openshift_cluster_bots,
        ctx,
        gitlab_project_id,
        vault_creds_path,
        dedicated_admin_ns=dedicated_admin_namespace,
        dedicated_admin_sa=dedicated_admin_service_account,
        cluster_admin_ns=cluster_admin_namespace,
        cluster_admin_sa=cluster_admin_service_account,
    )


@integration.command(short_help="Manage External Configuration labels in OCM.")
@threaded()
@click.pass_context
def ocm_external_configuration_labels(
    ctx: click.Context, thread_pool_size: int
) -> None:
    import reconcile.ocm_external_configuration_labels

    run_integration(reconcile.ocm_external_configuration_labels, ctx, thread_pool_size)


@integration.command(short_help="Trigger jenkins jobs following Addon upgrades.")
@click.pass_context
def ocm_addons_upgrade_tests_trigger(ctx: click.Context) -> None:
    import reconcile.ocm_addons_upgrade_tests_trigger

    run_integration(reconcile.ocm_addons_upgrade_tests_trigger, ctx)


@integration.command(short_help="Manage Machine Pools in OCM.")
@click.pass_context
def ocm_machine_pools(ctx: click.Context) -> None:
    import reconcile.ocm_machine_pools

    run_integration(reconcile.ocm_machine_pools, ctx)


@integration.command(short_help="Manage Machine Pools in OCM (via qontract-api).")
@click.pass_context
def ocm_machine_pools_api(ctx: click.Context) -> None:
    from reconcile.ocm_machine_pools_api import (
        OcmMachinePoolsIntegration,
        OcmMachinePoolsIntegrationParams,
    )

    run_class_integration(
        integration=OcmMachinePoolsIntegration(OcmMachinePoolsIntegrationParams()),
        ctx=ctx,
    )


@integration.command(short_help="Manage Upgrade Policy schedules in OCM organizations.")
@org_id_multiple
@exclude_org_id
@click.pass_context
def ocm_upgrade_scheduler_org(
    ctx: click.Context, org_id: Iterable[str], exclude_org_id: Iterable[str]
) -> None:
    from reconcile.aus.base import AdvancedUpgradeSchedulerBaseIntegrationParams
    from reconcile.aus.ocm_upgrade_scheduler_org import (
        OCMClusterUpgradeSchedulerOrgIntegration,
    )

    run_class_integration(
        integration=OCMClusterUpgradeSchedulerOrgIntegration(
            AdvancedUpgradeSchedulerBaseIntegrationParams(
                ocm_organization_ids=set(org_id),
                excluded_ocm_organization_ids=set(exclude_org_id),
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Update Upgrade Policy schedules in OCM organizations.")
@gitlab_project_id
@click.pass_context
def ocm_upgrade_scheduler_org_updater(
    ctx: click.Context, gitlab_project_id: str | None
) -> None:
    import reconcile.ocm_upgrade_scheduler_org_updater

    run_integration(reconcile.ocm_upgrade_scheduler_org_updater, ctx, gitlab_project_id)


@integration.command(
    short_help="Manage Addons Upgrade Policy schedules in OCM organizations."
)
@click.option(
    "--ocm-env",
    help="The OCM environment the integration should operator on. If none is specified, all environments will be operated on.",
    required=False,
    envvar="OCM_ENV",
)
@org_id_multiple
@exclude_org_id
@click.pass_context
def ocm_addons_upgrade_scheduler_org(
    ctx: click.Context,
    ocm_env: str,
    org_id: Iterable[str],
    exclude_org_id: Iterable[str],
) -> None:
    from reconcile.aus.base import AdvancedUpgradeSchedulerBaseIntegrationParams
    from reconcile.aus.ocm_addons_upgrade_scheduler_org import (
        OCMAddonsUpgradeSchedulerOrgIntegration,
    )

    run_class_integration(
        integration=OCMAddonsUpgradeSchedulerOrgIntegration(
            AdvancedUpgradeSchedulerBaseIntegrationParams(
                ocm_environment=ocm_env,
                ocm_organization_ids=set(org_id),
                excluded_ocm_organization_ids=set(exclude_org_id),
            )
        ),
        ctx=ctx,
    )


@integration.command(
    short_help="Manage Cluster Upgrade Policy schedules in OCM organizations based on OCM labels."
)
@click.option(
    "--ocm-env",
    help="The OCM environment AUS should operator on. If none is specified, all environments will be operated on.",
    required=False,
    envvar="AUS_OCM_ENV",
)
@org_id_multiple
@exclude_org_id
@click.option(
    "--ignore-sts-clusters",
    is_flag=True,
    default=bool(os.environ.get("IGNORE_STS_CLUSTERS")),
    help="Ignore STS clusters",
)
@click.option(
    "--job-controller-cluster",
    help="The cluster holding the job-controller namepsace",
    required=False,
    envvar="JOB_CONTROLLER_CLUSTER",
)
@click.option(
    "--job-controller-namespace",
    help="The namespace used for ROSA jobs",
    required=False,
    envvar="JOB_CONTROLLER_NAMESPACE",
)
@click.option(
    "--rosa-job-service-account",
    help="The service-account used for ROSA jobs",
    required=False,
    envvar="ROSA_JOB_SERVICE_ACCOUNT",
)
@click.option(
    "--rosa-job-image",
    help="The container image to use to run ROSA cli command jobs",
    required=False,
    envvar="ROSA_JOB_IMAGE",
)
@click.option(
    "--rosa-role",
    help="The role to assume in the ROSA cluster account",
    required=False,
    envvar="ROSA_ROLE",
)
@click.pass_context
def advanced_upgrade_scheduler(
    ctx: click.Context,
    ocm_env: str,
    org_id: Iterable[str],
    exclude_org_id: Iterable[str],
    ignore_sts_clusters: bool,
    job_controller_cluster: str | None,
    job_controller_namespace: str | None,
    rosa_job_service_account: str | None,
    rosa_role: str | None,
    rosa_job_image: str | None,
) -> None:
    from reconcile.aus.advanced_upgrade_service import (
        QONTRACT_INTEGRATION,
        QONTRACT_INTEGRATION_VERSION,
        AdvancedUpgradeServiceIntegration,
    )
    from reconcile.aus.base import (
        AdvancedUpgradeSchedulerBaseIntegrationParams,
        RosaRoleUpgradeHandlerParams,
    )

    run_class_integration(
        integration=AdvancedUpgradeServiceIntegration(
            AdvancedUpgradeSchedulerBaseIntegrationParams(
                ocm_environment=ocm_env,
                ocm_organization_ids=set(org_id),
                excluded_ocm_organization_ids=set(exclude_org_id),
                ignore_sts_clusters=ignore_sts_clusters,
                rosa_role_upgrade_handler_params=RosaRoleUpgradeHandlerParams(
                    job_controller_cluster=job_controller_cluster,
                    job_controller_namespace=job_controller_namespace,
                    rosa_job_service_account=rosa_job_service_account,
                    rosa_role=rosa_role,
                    rosa_job_image=rosa_job_image,
                    integration_name=QONTRACT_INTEGRATION,
                    integration_version=QONTRACT_INTEGRATION_VERSION,
                )
                if all([
                    job_controller_cluster,
                    job_controller_namespace,
                    rosa_job_service_account,
                    rosa_role,
                ])
                else None,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Approves OCM cluster upgrade version gates.")
@click.option(
    "--job-controller-cluster",
    help="The cluster holding the job-controller namepsace",
    required=True,
    envvar="JOB_CONTROLLER_CLUSTER",
)
@click.option(
    "--job-controller-namespace",
    help="The namespace used for ROSA jobs",
    required=True,
    envvar="JOB_CONTROLLER_NAMESPACE",
)
@click.option(
    "--rosa-job-service-account",
    help="The service-account used for ROSA jobs",
    required=True,
    envvar="ROSA_JOB_SERVICE_ACCOUNT",
)
@click.option(
    "--rosa-job-image",
    help="The container image to use to run ROSA cli command jobs",
    required=False,
    envvar="ROSA_JOB_IMAGE",
)
@click.option(
    "--rosa-role",
    help="The role to assume in the ROSA cluster account",
    required=True,
    envvar="ROSA_ROLE",
)
@click.pass_context
def version_gate_approver(
    ctx: click.Context,
    job_controller_cluster: str,
    job_controller_namespace: str,
    rosa_job_service_account: str,
    rosa_role: str,
    rosa_job_image: str | None,
) -> None:
    from reconcile.aus.version_gate_approver import (
        VersionGateApprover,
        VersionGateApproverParams,
    )

    run_class_integration(
        integration=VersionGateApprover(
            VersionGateApproverParams(
                job_controller_cluster=job_controller_cluster,
                job_controller_namespace=job_controller_namespace,
                rosa_job_service_account=rosa_job_service_account,
                rosa_job_image=rosa_job_image,
                rosa_role=rosa_role,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Manage Databases and Database Users.")
@vault_output_path
@click.pass_context
def database_access_manager(ctx: click.Context, vault_output_path: str) -> None:
    from reconcile.database_access_manager import (
        DatabaseAccessManagerIntegration,
        DBAMIntegrationParams,
    )

    run_class_integration(
        integration=DatabaseAccessManagerIntegration(
            DBAMIntegrationParams(vault_output_path=vault_output_path)
        ),
        ctx=ctx,
    )


@integration.command(
    short_help="Export Product and Application informnation to Status Board."
)
@click.pass_context
def status_board_exporter(ctx: click.Context) -> None:
    from reconcile.status_board import StatusBoardExporterIntegration

    run_class_integration(
        integration=StatusBoardExporterIntegration(PydanticRunParams()),
        ctx=ctx,
    )


@integration.command(short_help="Update recommended version for OCM orgs")
@gitlab_project_id
@click.pass_context
def ocm_update_recommended_version(
    ctx: click.Context, gitlab_project_id: str | None
) -> None:
    import reconcile.ocm_update_recommended_version

    run_integration(reconcile.ocm_update_recommended_version, ctx, gitlab_project_id)


@integration.command(short_help="Manages cluster Addons in OCM.")
@click.pass_context
def ocm_addons(ctx: click.Context) -> None:
    import reconcile.ocm_addons

    run_integration(reconcile.ocm_addons, ctx)


@integration.command(
    short_help="Grants AWS infrastructure access to members in AWS groups via OCM."
)
@click.pass_context
def ocm_aws_infrastructure_access(ctx: click.Context) -> None:
    import reconcile.ocm_aws_infrastructure_access

    run_integration(reconcile.ocm_aws_infrastructure_access, ctx)


@integration.command(
    short_help="Manage Keycloak SSO clients for OCM clusters via qontract-api. Part of RHIDP."
)
@click.option(
    "--keycloak-instances",
    help=(
        "A JSON array of Keycloak instances, each with the instance's issuer URL and "
        'the Vault reference to its initial-access-token secret, e.g. \'[{"url": '
        '"https://sso.example.com", "secret": {"secret_manager_url": '
        '"https://it-vault.example.com", "path": "path/to/iat"}}]\'. The Vault instance '
        "holding these secrets is often different from the one used for everything else."
    ),
    required=True,
)
@click.option(
    "--vault-input-path",
    help="path in Vault to find input resources.",
    required=True,
)
@click.option(
    "--ocm-env",
    help="The OCM environment RHIDP should operator on. If none is specified, all environments will be operated on.",
    required=False,
    envvar="RHIDP_OCM_ENV",
)
@click.option(
    "--default-auth-name",
    default="redhat-sso",
    help="The authentication name must match that one used in the redirect URL.",
    required=True,
    envvar="RHIDP_DEFAULT_AUTH_NAME",
)
@click.option(
    "--default-auth-issuer-url",
    default="https://auth.redhat.com/auth/realms/EmployeeIDP",
    help="Use this Issuer (SSO server) URL if nothing else is specified for a cluster in the OCM cluster labels.",
    required=True,
    envvar="RHIDP_DEFAULT_AUTH_ISSUER_URL",
)
@click.pass_context
def rhidp_sso_client_api(
    ctx: click.Context,
    keycloak_instances: str,
    vault_input_path: str,
    ocm_env: str | None,
    default_auth_name: str,
    default_auth_issuer_url: str,
) -> None:
    import json

    from reconcile.rhidp_api.sso_client.integration import (
        SSOClientApiIntegration,
        SSOClientApiIntegrationParams,
    )

    try:
        parsed_keycloak_instances = json.loads(keycloak_instances)
    except json.JSONDecodeError as exc:
        raise click.BadParameter(
            "must be valid JSON", param_hint="--keycloak-instances"
        ) from exc

    run_class_integration(
        integration=SSOClientApiIntegration(
            SSOClientApiIntegrationParams(
                keycloak_instances=parsed_keycloak_instances,
                vault_input_path=vault_input_path,
                ocm_environment=ocm_env,
                default_auth_name=default_auth_name,
                default_auth_issuer_url=default_auth_issuer_url,
            )
        ),
        ctx=ctx,
    )


@integration.command(
    short_help="Manage OCM OIDC identity providers for OCM clusters via qontract-api. Part of RHIDP."
)
@click.option(
    "--vault-input-path",
    help="path in Vault to find input resources.",
    required=True,
)
@click.option(
    "--ocm-env",
    help="The OCM environment RHIDP should operator on. If none is specified, all environments will be operated on.",
    required=False,
    envvar="RHIDP_OCM_ENV",
)
@click.option(
    "--default-auth-name",
    default="redhat-sso",
    help="The authentication name must match that one used in the redirect URL.",
    required=True,
    envvar="RHIDP_DEFAULT_AUTH_NAME",
)
@click.option(
    "--default-auth-issuer-url",
    default="https://auth.redhat.com/auth/realms/EmployeeIDP",
    help="Use this Issuer (SSO server) URL if nothing else is specified for a cluster in the OCM cluster labels.",
    required=True,
    envvar="RHIDP_DEFAULT_AUTH_ISSUER_URL",
)
@click.pass_context
def ocm_oidc_idp_api(
    ctx: click.Context,
    vault_input_path: str,
    ocm_env: str | None,
    default_auth_name: str,
    default_auth_issuer_url: str,
) -> None:
    from reconcile.rhidp_api.ocm_oidc_idp.integration import (
        OCMOidcIdpApiIntegration,
        OCMOidcIdpApiIntegrationParams,
    )

    run_class_integration(
        integration=OCMOidcIdpApiIntegration(
            OCMOidcIdpApiIntegrationParams(
                vault_input_path=vault_input_path,
                ocm_environment=ocm_env,
                default_auth_name=default_auth_name,
                default_auth_issuer_url=default_auth_issuer_url,
            )
        ),
        ctx=ctx,
    )


@integration.command(
    short_help="Manages the OCM subscription labels for clusters with RHIDP authentication. Part of RHIDP."
)
@click.pass_context
def cluster_auth_rhidp(ctx: click.Context) -> None:
    from reconcile.cluster_auth_rhidp.integration import (
        ClusterAuthRhidpIntegration,
        ClusterAuthRhidpIntegrationParams,
    )

    run_class_integration(
        integration=ClusterAuthRhidpIntegration(ClusterAuthRhidpIntegrationParams()),
        ctx=ctx,
    )


@integration.command(
    short_help="Automatically provide dedicated Dynatrace tokens to management clusters"
)
@click.pass_context
def dynatrace_token_provider(ctx: click.Context) -> None:
    from reconcile.dynatrace_token_provider.integration import (
        DynatraceTokenProviderIntegration,
    )

    run_class_integration(
        integration=DynatraceTokenProviderIntegration(),
        ctx=ctx,
    )


@integration.command(short_help="Manage labels across cluster fleets in OCM")
@click.pass_context
def fleet_labeler(ctx: click.Context) -> None:
    from reconcile.fleet_labeler.integration import (
        FleetLabelerIntegration,
    )

    run_class_integration(
        integration=FleetLabelerIntegration(),
        ctx=ctx,
    )


@integration.command(short_help="Manage additional routers in OCM.")
@click.pass_context
def ocm_additional_routers(ctx: click.Context) -> None:
    import reconcile.ocm_additional_routers

    run_integration(reconcile.ocm_additional_routers, ctx)


@integration.command(short_help="Send email notifications to app-interface audience.")
@click.pass_context
def email_sender(ctx: click.Context) -> None:
    import reconcile.email_sender

    run_integration(reconcile.email_sender, ctx)


@integration.command(
    short_help="Send emails to users based on requests submitted to app-interface."
)
@click.pass_context
def requests_sender(ctx: click.Context) -> None:
    import reconcile.requests_sender

    run_integration(reconcile.requests_sender, ctx)


@integration.command(short_help="Validate dependencies are defined for each service.")
@click.pass_context
def service_dependencies(ctx: click.Context) -> None:
    import reconcile.service_dependencies

    run_integration(reconcile.service_dependencies, ctx)


@integration.command(short_help="Runs SQL Queries against app-interface RDS resources.")
@enable_deletion(default=False)
@click.pass_context
def sql_query(ctx: click.Context, enable_deletion: bool) -> None:
    import reconcile.sql_query

    run_integration(reconcile.sql_query, ctx, enable_deletion)


@integration.command(
    short_help="Manages labels on gitlab merge requests based on OWNERS files schema."
)
@threaded()
@click.pass_context
def gitlab_owners(ctx: click.Context, thread_pool_size: int) -> None:
    import reconcile.gitlab_owners

    run_integration(reconcile.gitlab_owners, ctx, thread_pool_size)


@integration.command(short_help="Ensures that forks of App Interface are compliant.")
@click.argument("gitlab-project-id")
@click.argument("gitlab-merge-request-id")
@click.argument("gitlab-maintainers-group", required=False)
@click.pass_context
def gitlab_fork_compliance(
    ctx: click.Context,
    gitlab_project_id: str,
    gitlab_merge_request_id: str,
    gitlab_maintainers_group: str | None,
) -> None:
    import reconcile.gitlab_fork_compliance

    run_integration(
        reconcile.gitlab_fork_compliance,
        ctx,
        gitlab_project_id,
        gitlab_merge_request_id,
        gitlab_maintainers_group,
    )


@integration.command(
    short_help="Collects the DeploymentValidations from all the clusters "
    "and posts them to Dashdotdb."
)
@threaded(default=2)
@click.pass_context
@cluster_name
def dashdotdb_dvo(
    ctx: click.Context, thread_pool_size: int, cluster_name: Iterable[str] | None
) -> None:
    import reconcile.dashdotdb_dvo

    run_integration(reconcile.dashdotdb_dvo, ctx, thread_pool_size, cluster_name)


@integration.command(
    short_help="Collects the ServiceSloMetrics from all the clusters "
    "and posts them to Dashdotdb."
)
@threaded(default=2)
@click.pass_context
def dashdotdb_slo(ctx: click.Context, thread_pool_size: int) -> None:
    import reconcile.dashdotdb_slo

    run_integration(reconcile.dashdotdb_slo, ctx, thread_pool_size)


@integration.command(short_help="Collects dora metrics.")
@gitlab_project_id
@threaded(default=5)
@click.pass_context
def dashdotdb_dora(
    ctx: click.Context, gitlab_project_id: str | None, thread_pool_size: int
) -> None:
    import reconcile.dashdotdb_dora

    run_integration(reconcile.dashdotdb_dora, ctx, gitlab_project_id, thread_pool_size)


@integration.command(short_help="Tests prometheus rules using promtool.")
@threaded(default=5)
@binary(["promtool"])
@binary_version("promtool", ["--version"], PROMTOOL_VERSION_REGEX, PROMTOOL_VERSION)
@cluster_name
@click.pass_context
def prometheus_rules_tester(
    ctx: click.Context, thread_pool_size: int, cluster_name: Iterable[str] | None
) -> None:
    import reconcile.prometheus_rules_tester.integration

    run_integration(
        reconcile.prometheus_rules_tester.integration,
        ctx,
        thread_pool_size,
        cluster_names=cluster_name,
    )


@integration.command(short_help="Tests templating of resources.")
@click.pass_context
def resource_template_tester(ctx: click.Context) -> None:
    import reconcile.resource_template_tester

    run_integration(reconcile.resource_template_tester, ctx)


@integration.command(
    short_help="Validate queries to maintain consumer schema compatibility."
)
@click.pass_context
def query_validator(ctx: click.Context) -> None:
    import reconcile.query_validator

    run_integration(reconcile.query_validator, ctx)


@integration.command(short_help="Manages SendGrid teammates for a given account.")
@click.pass_context
def sendgrid_teammates(ctx: click.Context) -> None:
    import reconcile.sendgrid_teammates

    run_integration(reconcile.sendgrid_teammates, ctx)


@integration.command(short_help="Maps ClusterDeployment resources to Cluster IDs.")
@vault_output_path
@click.pass_context
def cluster_deployment_mapper(ctx: click.Context, vault_output_path: str) -> None:
    import reconcile.cluster_deployment_mapper

    run_integration(reconcile.cluster_deployment_mapper, ctx, vault_output_path)


@integration.command(short_help="Get resources from clusters and store in Vault.")
@namespace_name
@resource_kind
@vault_output_path
@click.pass_context
def resource_scraper(
    ctx: click.Context,
    namespace_name: str | None,
    resource_kind: str | None,
    vault_output_path: str,
) -> None:
    import reconcile.resource_scraper

    run_integration(
        reconcile.resource_scraper,
        ctx,
        namespace_name,
        resource_kind,
        vault_output_path,
    )


@integration.command(short_help="Manages user access for GABI instances.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@click.pass_context
def gabi_authorized_users(
    ctx: click.Context, thread_pool_size: int, internal: bool
) -> None:
    import reconcile.gabi_authorized_users

    run_integration(
        reconcile.gabi_authorized_users,
        ctx,
        thread_pool_size,
        internal,
    )


@integration.command(
    short_help="Manages OCM cluster usergroups and notifications via OCM labels."
)
@click.option(
    "--ocm-env",
    help="The OCM environment the integration should operator on. If none is specified, all environments will be operated on.",
    required=False,
    envvar="OCM_ENV",
)
@click.option(
    "--ocm-org-ids",
    help="A comma seperated list of OCM organization IDs the integration should operator on. If none is specified, all organizations are considered.",
    required=False,
    envvar="OCM_ORG_IDS",
)
@click.option(
    "--group-provider",
    help="A group provider spec is the form of <provider-name>:<provider-type>:<provider-args>.",
    required=False,
    multiple=True,
)
@click.pass_context
def ocm_standalone_user_management(
    ctx: click.Context,
    ocm_env: str | None,
    ocm_org_ids: str | None,
    group_provider: Iterable[str] | None,
) -> None:
    from reconcile.oum.base import OCMUserManagementIntegrationParams
    from reconcile.oum.standalone import OCMStandaloneUserManagementIntegration

    ocm_organization_ids = set(ocm_org_ids.split(",")) if ocm_org_ids else None
    run_class_integration(
        OCMStandaloneUserManagementIntegration(
            OCMUserManagementIntegrationParams(
                ocm_environment=ocm_env,
                ocm_organization_ids=ocm_organization_ids,
                group_provider_specs=group_provider,
            ),
        ),
        ctx,
    )


@integration.command(
    short_help="Manages Prometheus Probe resources for blackbox-exporter"
)
@threaded()
@internal()
@click.pass_context
def blackbox_exporter_endpoint_monitoring(
    ctx: click.Context, thread_pool_size: int, internal: bool
) -> None:
    import reconcile.blackbox_exporter_endpoint_monitoring

    run_integration(
        reconcile.blackbox_exporter_endpoint_monitoring,
        ctx,
        thread_pool_size,
        internal,
    )


@integration.command(
    short_help="Manages Prometheus Probe resources for signalfx exporter"
)
@threaded()
@internal()
@click.pass_context
def signalfx_prometheus_endpoint_monitoring(
    ctx: click.Context, thread_pool_size: int, internal: bool
) -> None:
    import reconcile.signalfx_endpoint_monitoring

    run_integration(
        reconcile.signalfx_endpoint_monitoring,
        ctx,
        thread_pool_size,
        internal,
    )


def parse_image_tag_from_ref(
    ctx: click.Context | None, param: Any, value: Iterable[str]
) -> dict[str, str] | None:
    if value:
        result = {}
        for v in value:
            if v.count("=") != 1 or v.startswith("=") or v.endswith("="):
                logging.error(
                    f'image-tag-from-ref "{v}" should be of the form "<env_name>=<ref>"'
                )
                sys.exit(ExitCodes.ERROR)
            k, v = v.split("=")
            result[k] = v
        return result
    return None


@integration.command(short_help="Allow vault to replicate secrets to other instances.")
@click.pass_context
def vault_replication(ctx: click.Context) -> None:
    import reconcile.vault_replication

    run_integration(reconcile.vault_replication, ctx)


@integration.command(short_help="Manages Qontract Reconcile integrations.")
@environment_name
@threaded()
@binary(["oc", "helm"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@click.option(
    "--image-tag-from-ref",
    "-r",
    help="git ref to use as IMAGE_TAG for given environment. example: '--image-tag-from-ref app-interface-dev=master'.",
    multiple=True,
    callback=parse_image_tag_from_ref,
    envvar="INTEGRATIONS_MANAGER_IMAGE_TAG_FROM_REF",
)
@click.option(
    "--upstream",
    "-u",
    help="specify upstream of managed integrations",
    default=None,
    envvar="INTEGRATIONS_MANAGER_UPSTREAM",
)
@click.option(
    "--image",
    "-i",
    help="image to use for integrations",
    default=None,
    envvar="INTEGRATIONS_MANAGER_IMAGE",
)
@click.pass_context
def integrations_manager(
    ctx: click.Context,
    environment_name: str | None,
    thread_pool_size: int,
    internal: bool,
    image_tag_from_ref: dict[str, str] | None,
    upstream: str | None,
    image: str | None,
) -> None:
    import reconcile.integrations_manager

    run_integration(
        reconcile.integrations_manager,
        ctx,
        environment_name,
        get_integration_cli_meta(),
        thread_pool_size,
        internal,
        image_tag_from_ref,
        upstream,
        image,
    )


@integration.command(
    short_help="Detects owners for changes in app-interface PRs and allows them to self-service merge."
)
@click.argument("gitlab-project-id")
@click.argument("gitlab-merge-request-id")
@click.option(
    "--comparison-sha",
    help="bundle sha to compare to to find changes",
)
@click.option(
    "--change-type-processing-mode",
    help="if `limited` (default) the integration will not make any final decisions on the MR, but if `authoritative` it will ",
    default=os.environ.get("CHANGE_TYPE_PROCESSING_MODE", "limited"),
    type=click.Choice(["limited", "authoritative"], case_sensitive=True),
)
@click.option(
    "--mr-management",
    is_flag=True,
    default=bool(os.environ.get("MR_MANAGEMENT")),
    help="Manage MR labels and comments (default to false)",
)
@click.option(
    "--mr-report-file",
    type=click.Path(dir_okay=False),
    help="With --mr-management, write the coverage report to this file for CI to publish.",
)
@click.pass_context
def change_owners(
    ctx: click.Context,
    gitlab_project_id: str,
    gitlab_merge_request_id: str,
    comparison_sha: str | None,
    change_type_processing_mode: str,
    mr_management: bool,
    mr_report_file: str | None,
) -> None:
    import reconcile.change_owners.change_owners

    run_integration(
        reconcile.change_owners.change_owners,
        ctx,
        gitlab_project_id,
        gitlab_merge_request_id,
        comparison_sha,
        change_type_processing_mode,
        mr_management,
        mr_report_file,
    )


@integration.command(short_help="Analyze bundle diffs by change types.")
@gitlab_project_id
@click.option(
    "--process-existing/--no-process-existing",
    default=False,
    help="wait for pending/running pipelines before acting.",
)
@click.option("--commit", help="Reconcile just this commit.", default=None)
@click.pass_context
def change_log_tracking(
    ctx: click.Context,
    gitlab_project_id: str | None,
    process_existing: bool,
    commit: str | None,
) -> None:
    from reconcile.change_owners.change_log_tracking import (
        ChangeLogIntegration,
        ChangeLogIntegrationParams,
    )

    run_class_integration(
        ChangeLogIntegration(
            ChangeLogIntegrationParams(
                gitlab_project_id=gitlab_project_id,
                process_existing=process_existing,
                commit=commit,
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Configure Glitchtip project alerts.")
@click.option("--instance", help="Reconcile just this instance.", default=None)
@click.pass_context
def glitchtip_project_alerts_api(ctx: click.Context, instance: str | None) -> None:
    from reconcile.glitchtip_project_alerts_api.integration import (
        GlitchtipProjectAlertsIntegration,
        GlitchtipProjectAlertsIntegrationParams,
    )

    run_class_integration(
        integration=GlitchtipProjectAlertsIntegration(
            GlitchtipProjectAlertsIntegrationParams(instance=instance)
        ),
        ctx=ctx,
    )


@integration.command(
    short_help="Configure and enforce glitchtip instance configuration (API)."
)
@click.option("--instance", help="Reconcile just this instance.", default=None)
@click.pass_context
def glitchtip_api(ctx: click.Context, instance: str | None) -> None:
    from reconcile.glitchtip_api.integration import (
        GlitchtipApiIntegration,
        GlitchtipApiIntegrationParams,
    )

    run_class_integration(
        integration=GlitchtipApiIntegration(
            GlitchtipApiIntegrationParams(instance=instance)
        ),
        ctx=ctx,
    )


@integration.command(short_help="Glitchtip project dsn as openshift secret.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@click.option("--instance", help="Reconcile just this instance.", default=None)
@click.pass_context
def glitchtip_project_dsn(
    ctx: click.Context,
    thread_pool_size: int,
    internal: bool,
    instance: str | None,
) -> None:
    import reconcile.glitchtip_project_dsn.integration

    run_integration(
        reconcile.glitchtip_project_dsn.integration,
        ctx,
        thread_pool_size,
        internal,
        instance,
    )


@integration.command(short_help="Manages Skupper Networks.")
@threaded()
@binary(["oc"])
@binary_version("oc", ["version", "--client"], OC_VERSION_REGEX, OC_VERSIONS)
@internal()
@click.pass_context
def skupper_network(ctx: click.Context, thread_pool_size: int, internal: bool) -> None:
    import reconcile.skupper_network.integration

    run_integration(
        reconcile.skupper_network.integration,
        ctx,
        thread_pool_size,
        internal,
    )


@integration.command(short_help="Manage cluster OCM labels.")
@click.option(
    "--managed-label-prefixes",
    help="A comma list of label prefixes that are managed.",
    required=True,
    envvar="OL_MANAGED_LABEL_PREFIXES",
    default="sre-capabilities",
)
@click.option(
    "--ignored-label-prefixes",
    help="A comma list of label prefixes that must be ignored.",
    required=True,
    envvar="OL_IGNORED_LABEL_PREFIXES",
    default="sre-capabilities.rhidp",
)
@click.pass_context
def ocm_labels(
    ctx: click.Context, managed_label_prefixes: str, ignored_label_prefixes: str
) -> None:
    from reconcile.ocm_labels.integration import (
        OcmLabelsIntegration,
        OcmLabelsIntegrationParams,
    )

    run_class_integration(
        integration=OcmLabelsIntegration(
            OcmLabelsIntegrationParams(
                managed_label_prefixes=list(set(managed_label_prefixes.split(","))),
                ignored_label_prefixes=list(set(ignored_label_prefixes.split(","))),
            )
        ),
        ctx=ctx,
    )


@integration.command(short_help="Manages RHACS rbac configuration")
@click.option("--instance", help="Reconcile just this ACS instance.", default=None)
@click.pass_context
def acs_rbac(ctx: click.Context, instance: str | None) -> None:
    from reconcile.acs_rbac import AcsIntegrationParams, AcsRbacIntegration

    run_class_integration(
        integration=AcsRbacIntegration(AcsIntegrationParams(instance=instance)),
        ctx=ctx,
    )


@integration.command(short_help="Manages RHACS security policy configurations")
@click.option("--instance", help="Reconcile just this ACS instance.", default=None)
@click.pass_context
def acs_policies(ctx: click.Context, instance: str | None) -> None:
    from reconcile.acs_policies import (
        AcsPoliciesIntegration,
        AcsPoliciesIntegrationParams,
    )

    run_class_integration(
        integration=AcsPoliciesIntegration(
            AcsPoliciesIntegrationParams(instance=instance)
        ),
        ctx=ctx,
    )


@integration.command(short_help="Manage Unleash feature toggles.")
@click.option("--instance", help="Reconcile just this Unlash instance.", default=None)
@click.pass_context
def unleash_feature_toggles(ctx: click.Context, instance: str | None) -> None:
    from reconcile.unleash_feature_toggles.integration import (
        UnleashTogglesIntegration,
        UnleashTogglesIntegrationParams,
    )

    run_class_integration(
        integration=UnleashTogglesIntegration(
            UnleashTogglesIntegrationParams(instance=instance)
        ),
        ctx=ctx,
    )


@integration.command(short_help="Automate Deadmanssnitch Creation/Deletion")
@click.pass_context
def deadmanssnitch(ctx: click.Context) -> None:
    from reconcile import deadmanssnitch

    run_class_integration(
        integration=deadmanssnitch.DeadMansSnitchIntegration(),
        ctx=ctx,
    )


@integration.command(short_help="Manages External Resources")
@click.pass_context
@threaded(default=5)
@click.option(
    "--workers_cluster",
    help="Cluster name where the Jobs will be created",
    default=None,
)
@click.option(
    "--workers_namespace",
    help="Namespace name where the Jobs will be created",
    default=None,
)
@click.option(
    "--dry-run-job-suffix",
    help="Suffix jons run in pr_checks. e.g: gitlab merge request id",
    default="",
)
def external_resources(
    ctx: click.Context,
    dry_run_job_suffix: str,
    thread_pool_size: int,
    workers_cluster: str,
    workers_namespace: str,
) -> None:
    import reconcile.external_resources.integration

    run_integration(
        reconcile.external_resources.integration,
        ctx,
        dry_run_job_suffix=dry_run_job_suffix,
        thread_pool_size=thread_pool_size,
        workers_cluster=workers_cluster,
        workers_namespace=workers_namespace,
    )


@integration.command(
    short_help="Syncs External Resources Secrets from Vault to Clusters"
)
@click.pass_context
@threaded(default=5)
def external_resources_secrets_sync(
    ctx: click.Context,
    thread_pool_size: int,
) -> None:
    import reconcile.external_resources.integration_secrets_sync

    run_integration(
        reconcile.external_resources.integration_secrets_sync,
        ctx,
        thread_pool_size,
    )


@integration.command(short_help="Deploy the Automated Actions Config")
@threaded()
@internal()
@click.pass_context
def automated_actions_config(
    ctx: click.Context, thread_pool_size: int, internal: bool
) -> None:
    from reconcile.automated_actions.config.integration import (
        AutomatedActionsConfigIntegration,
        AutomatedActionsConfigIntegrationParams,
    )

    run_class_integration(
        integration=AutomatedActionsConfigIntegration(
            AutomatedActionsConfigIntegrationParams(
                thread_pool_size=thread_pool_size,
                internal=internal,
            )
        ),
        ctx=ctx,
    )


def get_integration_cli_meta() -> dict[str, IntegrationMeta]:
    """
    returns all integrations known to cli.py via click introspection

    todo(geoberle, janboll) - this needs rework in the long run, especially since go-integrations
    are becoming relevant and this kind of meta programming just solves the python part, and even
    the python part is not solved in a robust enough way
    """
    integration_meta = {}
    for integration_name in integration.list_commands(None):  # type: ignore
        integration_cmd = integration.get_command(None, integration_name)  # type: ignore
        integration_meta[integration_name] = IntegrationMeta(
            name=integration_name,
            args=[
                p.opts[0]
                for p in integration_cmd.params  # type: ignore
                if p.opts and len(p.opts) > 0
            ],
            short_help=integration_cmd.short_help,  # type: ignore
        )
    return integration_meta
