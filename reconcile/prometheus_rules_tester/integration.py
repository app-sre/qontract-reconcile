from __future__ import annotations

import json
import logging
import sys
from collections import defaultdict
from typing import TYPE_CHECKING, Any

import yaml
from deepdiff import DeepHash
from pydantic import BaseModel
from sretoolbox.utils import threaded

import reconcile.openshift_resources_base as orb
from reconcile.typed_queries.alerting_services_settings import get_alerting_services
from reconcile.typed_queries.openshift_resources import (
    get_openshift_resources_settings,
)
from reconcile.utils import (
    gql,
    promtool,
)
from reconcile.utils.jinja2.utils import (
    Jinja2TemplateCache,
    process_extracurlyjinja2_template,
)
from reconcile.utils.runtime.integration import DesiredStateShardConfig
from reconcile.utils.secret_reader import create_secret_reader
from reconcile.utils.semver_helper import make_semver
from reconcile.utils.status import ExitCodes
from reconcile.utils.structs import CommandExecutionResult

if TYPE_CHECKING:
    from collections.abc import (
        Iterable,
        Mapping,
    )

    from reconcile.gql_definitions.openshift_resources.settings import (
        AppInterfaceSettingsV1,
    )
    from reconcile.utils.secret_reader import SecretReaderBase

# This comes from prometheus-operator. It is the largest configmap that they will
# create. It is also the largest PrometheusRule yaml file they will process to add it
# to the configmap.
MAX_CONFIGMAP_SIZE = 0.5 * 1024 * 1024

QONTRACT_INTEGRATION = "prometheus_rules_tester"
QONTRACT_INTEGRATION_VERSION = make_semver(0, 1, 0)

PROVIDERS = ["prometheus-rule"]

NAMESPACE_NAMES = frozenset([
    "openshift-customer-monitoring",
    "app-sre-observability-per-cluster",
])
DEFAULT_PROMTOOL_VERSION = "3.9.1"


class TestContent(BaseModel):
    test_path: str
    test: dict


class Test(BaseModel):
    cluster_name: str
    namespace_name: str
    rule_path: str
    rule: dict
    rule_length: int
    tests: list[TestContent] | None = None
    result: CommandExecutionResult | None = None
    promtool_version: str
    content_hash: str


class RuleToFetch(BaseModel):
    namespace: dict[str, Any]
    resource: dict[str, Any]


def fetch_rule_and_tests(
    rule: RuleToFetch,
    secret_reader: SecretReaderBase,
    repo_url: str,
    cache: Jinja2TemplateCache,
    test_content_cache: dict[str, str],
) -> Test:
    """Fetches associated data from a rule and builds a Test object"""
    if "add_path_to_prom_rules" not in rule.resource:
        rule.resource["add_path_to_prom_rules"] = False

    openshift_resource = orb.fetch_openshift_resource(
        resource=rule.resource,
        parent=rule.namespace,
        secret_reader=secret_reader,
        repo_url=repo_url,
        cache=cache,
    )

    rule_body = openshift_resource.body
    rule_length = len(yaml.dump(rule_body))  # Same as prometheus-operator does it.

    promtool_version = rule.resource.get("promtool_version") or DEFAULT_PROMTOOL_VERSION

    if rule.resource["type"] == "resource-template-extracurlyjinja2":
        variables = json.loads(rule.resource.get("variables") or "{}")
        variables["resource"] = rule.resource

    tests: list[TestContent] = []
    for test_path in rule.resource.get("tests") or []:
        # the same test file is usually referenced from many clusters.
        # fetch each test file only once per run. concurrent fetches of the
        # same path are possible but harmless (the content is identical).
        if test_path not in test_content_cache:
            test_content_cache[test_path] = gql.get_resource(test_path)["content"]
        test_raw_yaml = test_content_cache[test_path]

        if rule.resource["type"] == "resource-template-extracurlyjinja2":
            test_raw_yaml = process_extracurlyjinja2_template(
                body=test_raw_yaml,
                vars=variables,
                secret_reader=secret_reader,
                cache=cache,
            )

        test_yaml_spec = yaml.safe_load(test_raw_yaml)
        test_yaml_spec.pop("$schema")
        test_yaml_spec.pop("target_clusters", None)

        tests.append(
            TestContent(
                test_path=test_path,
                test=test_yaml_spec,
            )
        )

    content = (rule_body, [t.test for t in tests], promtool_version)
    content_hash = str(DeepHash(content)[content])

    return Test(
        cluster_name=rule.namespace["cluster"]["name"],
        namespace_name=rule.namespace["name"],
        rule_path=rule.resource["resource"]["path"],
        rule=rule_body,
        rule_length=rule_length,
        tests=tests,
        promtool_version=promtool_version,
        content_hash=content_hash,
    )


def get_rules_and_tests(
    settings: AppInterfaceSettingsV1,
    thread_pool_size: int,
    cluster_names: Iterable[str] | None = None,
) -> list[Test]:
    """Iterates through all namespaces and returns a list of tests to run"""
    all_namespaces, _ = orb.get_namespaces(
        PROVIDERS,
        cluster_names=cluster_names or [],
    )
    namespace_with_prom_rules = [
        ns for ns in all_namespaces if ns["name"] in NAMESPACE_NAMES
    ]

    iterable: list[RuleToFetch] = []
    for namespace in namespace_with_prom_rules:
        prom_rules = [
            r for r in namespace["openshiftResources"] if r["provider"] in PROVIDERS
        ]
        iterable.extend(
            RuleToFetch(
                namespace=namespace,
                resource=resource,
            )
            for resource in prom_rules
        )

    return threaded.run(
        func=fetch_rule_and_tests,
        iterable=iterable,
        thread_pool_size=thread_pool_size,
        secret_reader=create_secret_reader(use_vault=settings.vault),
        repo_url=settings.repo_url,
        # one cache per run so all template renders share the results of the
        # external lookups (vault, github, s3, graphql queries) they perform
        cache=Jinja2TemplateCache(),
        test_content_cache={},
    )


# prometheus rule spec
# spec:
#   groups:
#   - name: name
#     rules:
#     - alert: alertName
#       annotations:
#         ...
#       expr: expression
#       for: duration
#       labels:
#         service: serviceName
#         ...
def check_valid_services(
    rule: Mapping, alerting_services: Iterable[str]
) -> CommandExecutionResult:
    """Check that all services in Prometheus rules are known.
    This replaces an enum in the json schema with a list
    in app-interface settings."""
    missing_services = set()
    spec = rule["spec"]
    groups = spec["groups"]
    for g in groups:
        group_rules = g["rules"]
        for r in group_rules:
            rule_labels = r.get("labels")
            if not rule_labels:
                continue
            service = rule_labels.get("service")
            if not service:
                continue
            if service not in alerting_services:
                missing_services.add(service)

    if missing_services:
        return CommandExecutionResult(
            False, f"services are missing from alertingServices: {missing_services}"
        )

    return CommandExecutionResult(True, "")


# We return here a CommandExecutionResult as it is what run_test function has to
# add to the "result" field.
def check_rule_length(rule_length: int) -> CommandExecutionResult:
    """Checks rule length so that prom operator has no issues with it"""
    if rule_length > MAX_CONFIGMAP_SIZE:
        return CommandExecutionResult(
            False, f"Rules spec is larger than {MAX_CONFIGMAP_SIZE} bytes."
        )
    return CommandExecutionResult(True, "")


def run_test(
    test: Test,
    alerting_services: Iterable[str],
    check_rule_results: Mapping[str, CommandExecutionResult] | None = None,
) -> None:
    """Checks rules, run tests and stores the result in test.result

    check_rule_results is the precomputed promtool check rules result per
    test content hash, as built by _check_rules for the batched integration
    run. Single-rule callers (qontract-cli run-prometheus-test) omit it and
    get the rule checked inline."""
    if check_rule_results is None:
        check_rule_result = promtool.check_rule(
            test.rule["spec"], promtool_version=test.promtool_version
        )
    else:
        check_rule_result = check_rule_results[test.content_hash]
    valid_services_result = check_valid_services(test.rule, alerting_services)
    rule_length_result = check_rule_length(test.rule_length)
    test.result = check_rule_result and valid_services_result and rule_length_result

    if not test.result:
        return

    rule_files = {test.rule_path: test.rule["spec"]}
    for t in test.tests or []:
        result = promtool.run_test(
            t.test, rule_files, promtool_version=test.promtool_version
        )
        test.result = test.result and result


def _check_rules(representatives: Iterable[Test]) -> dict[str, CommandExecutionResult]:
    """Batch-check the rule specs of the given tests with promtool, grouped by
    promtool version. Returns the check result per test content hash."""
    reps_by_version: dict[str, list[Test]] = defaultdict(list)
    for representative in representatives:
        reps_by_version[representative.promtool_version].append(representative)

    check_rule_results: dict[str, CommandExecutionResult] = {}
    for promtool_version, reps in reps_by_version.items():
        results = promtool.check_rules(
            [rep.rule["spec"] for rep in reps],
            promtool_version=promtool_version,
        )
        for rep, result in zip(reps, results, strict=True):
            check_rule_results[rep.content_hash] = result

    return check_rule_results


def check_rules_and_tests(
    settings: AppInterfaceSettingsV1,
    alerting_services: Iterable[str],
    thread_pool_size: int,
    cluster_names: Iterable[str] | None = None,
) -> list[Test]:
    """Fetch rules and associated tests, run checks on rules and tests if they exist
    and return a list of failed checks/tests"""
    tests = get_rules_and_tests(
        settings=settings,
        thread_pool_size=thread_pool_size,
        cluster_names=cluster_names,
    )

    groups: dict[str, list[Test]] = defaultdict(list)
    for test in tests:
        groups[test.content_hash].append(test)

    representatives = [group[0] for group in groups.values()]

    check_rule_results = _check_rules(representatives)

    threaded.run(
        func=run_test,
        iterable=representatives,
        thread_pool_size=thread_pool_size,
        alerting_services=alerting_services,
        check_rule_results=check_rule_results,
    )

    for group in groups.values():
        for duplicate in group[1:]:
            duplicate.result = group[0].result

    failed_tests = [test for test in tests if not test.result]

    return failed_tests


def run(
    dry_run: bool, thread_pool_size: int, cluster_names: Iterable[str] | None = None
) -> None:
    """Check prometheus rules syntax and run the tests associated to them"""
    orb.QONTRACT_INTEGRATION = QONTRACT_INTEGRATION
    orb.QONTRACT_INTEGRATION_VERSION = QONTRACT_INTEGRATION_VERSION

    failed_tests = check_rules_and_tests(
        cluster_names=cluster_names,
        settings=get_openshift_resources_settings(),
        alerting_services=get_alerting_services(),
        thread_pool_size=thread_pool_size,
    )
    if failed_tests:
        for ft in failed_tests:
            logging.error(
                f"Error checking rule {ft.rule_path} from namespace {ft.namespace_name} in "
                f"cluster {ft.cluster_name}: {ft.result}"
            )

        sys.exit(ExitCodes.ERROR)


def early_exit_desired_state(*args: Any, **kwargs: Any) -> dict[str, Any]:
    # early_exit doesn't support dataclasses or BaseModels yet, hence we have to store dicts
    with orb.early_exit_monkey_patch():
        state_for_clusters = defaultdict(list)
        tests = get_rules_and_tests(
            settings=get_openshift_resources_settings(),
            thread_pool_size=10,
        )
        for t in tests:
            state_for_clusters[t.cluster_name].append(t)

        state = {
            "state": {
                cluster: {"shard": cluster, "hash": DeepHash(state).get(state)}
                for cluster, state in state_for_clusters.items()
            }
        }

    return state


def desired_state_shard_config() -> DesiredStateShardConfig:
    return DesiredStateShardConfig(
        shard_arg_name="cluster_names",
        shard_path_selectors={"state.*.shard"},
        sharded_run_review=lambda proposal: len(proposal.proposed_shards) <= 4,
    )
