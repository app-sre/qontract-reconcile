from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import sys
import tempfile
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
from reconcile.utils.defer import defer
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
    # transient field for the promtool phases, not part of the
    # content hash: the serialized rule spec file and the batched
    # check result
    rule_spec_file: str | None = None
    check_result: CommandExecutionResult | None = None


class RuleToFetch(BaseModel):
    namespace: dict[str, Any]
    resource: dict[str, Any]


def fetch_test_files(test_paths: Iterable[str], chunk_size: int = 50) -> dict[str, str]:
    """Fetches multiple resource files in as few round trips as possible.

    Individual paths that are not returned exactly once by the server fall
    back to a regular single-resource fetch, preserving the error behavior
    of gql.get_resource.
    """
    paths = sorted(set(test_paths))
    if not paths:
        return {}

    gqlapi = gql.get_api()
    result: dict[str, str] = {}
    for chunk_start in range(0, len(paths), chunk_size):
        chunk = paths[chunk_start : chunk_start + chunk_size]
        query = "{ %s }" % " ".join(
            f"t{i}: resources_v1(path: {json.dumps(path)}) {{ path content }}"
            for i, path in enumerate(chunk)
        )
        response = gqlapi.query(query, skip_validation=True)
        for i, path in enumerate(chunk):
            resources = response[f"t{i}"]
            if len(resources) == 1:
                result[path] = resources[0]["content"]
    return result


def fetch_rule_and_tests(
    rule: RuleToFetch,
    secret_reader: SecretReaderBase,
    repo_url: str,
    cache: Jinja2TemplateCache,
    prefetched_tests: Mapping[str, str],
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
        if test_path in prefetched_tests:
            test_raw_yaml = prefetched_tests[test_path]
        else:
            test_raw_yaml = gql.get_resource(test_path)["content"]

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
    test_paths: set[str] = set()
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
        test_paths.update(
            test_path
            for resource in prom_rules
            for test_path in resource.get("tests") or []
        )

    # fetching all referenced test files upfront in a few batched queries
    # saves hundreds of round trips compared to fetching them one by one
    # while the rules are processed.
    prefetched_tests = fetch_test_files(test_paths)

    # a single cache instance is shared by all template renderings of this
    # run. it is created per get_rules_and_tests call, so that early exit
    # runs that fetch the desired state once per bundle do not share cached
    # lookup results between bundles.
    return threaded.run(
        func=fetch_rule_and_tests,
        iterable=iterable,
        thread_pool_size=thread_pool_size,
        secret_reader=create_secret_reader(use_vault=settings.vault),
        repo_url=settings.repo_url,
        cache=Jinja2TemplateCache(),
        prefetched_tests=prefetched_tests,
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


def _prepare_rule_spec_file(test: Test) -> None:
    """Serialize the rule spec to a temporary file.

    The file is shared by the batched check rules invocation and by all
    test rules invocations for this rule, so the expensive yaml
    serialization of the spec happens exactly once.
    """
    try:
        with tempfile.NamedTemporaryFile(
            delete=False, suffix=".yaml", mode="w", encoding="utf-8"
        ) as fp:
            yaml.dump(test.rule["spec"], fp)
            test.rule_spec_file = fp.name
    except Exception as e:
        test.check_result = CommandExecutionResult(
            False, f"Error serializing rule spec: {e}"
        )
        return

    defer(lambda: _cleanup_rule_spec_file(test))


def _cleanup_rule_spec_file(test: Test) -> None:
    if test.rule_spec_file:
        with contextlib.suppress(Exception):
            os.unlink(test.rule_spec_file)


def _batch_check_rules(representatives: list[Test], batch_size: int = 50) -> None:
    """Runs promtool check rules in batched invocations.

    The representatives are grouped by promtool version and their
    prepared rule files are passed to a single invocation per batch. If
    a batch fails, its members are re-checked individually, so every
    test keeps an accurate per-rule error message.
    """
    by_version: dict[str, list[Test]] = defaultdict(list)
    for test in representatives:
        if test.check_result is not None:
            # prepare step failed for this rule
            continue
        by_version[test.promtool_version].append(test)

    for version, version_tests in by_version.items():
        for chunk_start in range(0, len(version_tests), batch_size):
            chunk = version_tests[chunk_start : chunk_start + batch_size]
            batch_result = promtool.check_rules(
                [t.rule_spec_file for t in chunk if t.rule_spec_file],
                promtool_version=version,
            )
            if batch_result:
                for t in chunk:
                    t.check_result = batch_result
            else:
                # re-check the members of the failed batch individually
                # to attribute the failure to the exact rules
                for t in chunk:
                    t.check_result = promtool.check_rules(
                        [t.rule_spec_file] if t.rule_spec_file else [],
                        promtool_version=version,
                    )


def run_test(test: Test, alerting_services: Iterable[str]) -> None:
    """Checks rules, run tests and stores the result in test.result"""
    if test.check_result is None:
        test.check_result = CommandExecutionResult(False, "rule check did not run")
    valid_services_result = check_valid_services(test.rule, alerting_services)
    rule_length_result = check_rule_length(test.rule_length)
    test.result = test.check_result and valid_services_result and rule_length_result

    if not test.result:
        return

    if not test.tests:
        return

    # rewrite the rule_files entries of the test specs to point at the
    # prepared rule spec file
    rule_files = {test.rule_path: test.rule_spec_file} if test.rule_spec_file else {}
    temp_test_files = []
    try:
        for t in test.tests:
            temp_test_yaml_spec = copy.deepcopy(t.test)
            new_rule_files = []
            for rule_file in temp_test_yaml_spec["rule_files"]:
                if rule_file not in rule_files:
                    test.result = test.result and CommandExecutionResult(
                        False, f"{rule_file} not in rule_files dict"
                    )
                    return

                new_rule_files.append(rule_files[rule_file])

            temp_test_yaml_spec["rule_files"] = new_rule_files
            with tempfile.NamedTemporaryFile(
                delete=False, suffix=".yaml", mode="w", encoding="utf-8"
            ) as fp:
                yaml.dump(temp_test_yaml_spec, fp)
                temp_test_files.append(fp.name)
    except Exception as e:
        test.result = test.result and CommandExecutionResult(
            False, f"Error building temp test files: {e}"
        )
        return

    defer(lambda: _cleanup_files(temp_test_files))

    result = promtool.run_test_files(
        temp_test_files, promtool_version=test.promtool_version
    )
    test.result = test.result and result


def _cleanup_files(paths: Iterable[str]) -> None:
    for path in paths:
        with contextlib.suppress(Exception):
            os.unlink(path)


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

    # serialize every representative's rule spec to a temporary file
    # (threaded, this is the expensive yaml work), then check all rules
    # in batched promtool invocations. the prepared file is reused by
    # the test invocations below, so each spec is serialized exactly
    # once.
    threaded.run(
        func=_prepare_rule_spec_file,
        iterable=representatives,
        thread_pool_size=thread_pool_size,
    )
    _batch_check_rules(representatives)

    threaded.run(
        func=run_test,
        iterable=representatives,
        thread_pool_size=thread_pool_size,
        alerting_services=alerting_services,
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
