from typing import Any
from unittest.mock import (
    MagicMock,
    create_autospec,
    patch,
)

import pytest

from reconcile.gql_definitions.openshift_resources.settings import (
    AppInterfaceSettingsV1,
)
from reconcile.openshift_resources_base import NAMESPACES_QUERY
from reconcile.prometheus_rules_tester.integration import Test as PTest
from reconcile.prometheus_rules_tester.integration import (
    check_rules_and_tests,
    run,
    run_test,
)
from reconcile.utils import gql, promtool
from reconcile.utils.status import ExitCodes
from reconcile.utils.structs import CommandExecutionResult

from .fixtures import Fixtures

THREAD_POOL_SIZE = 2


class TstUnsupportedGqlQueryError(Exception):
    pass


class TestPrometheusRulesTester:
    def mock_gql_get_resource(self, path: str) -> dict[str, str]:
        """Mock for GqlApi.get_resources using fixtures. Namespace fixtures have paths
        that refer to files in fixture dir so that this methos loads them."""
        content = self.fxt.get(path)
        return {
            "path": path,
            "content": content,
            "sha256sum": "",
        }

    def mock_gql_query(self, query: str) -> dict[str, Any]:
        """Mock for GqlApi.query using test_data set in setup_method."""
        if query == NAMESPACES_QUERY:
            return {"namespaces": self.ns_data}

        raise TstUnsupportedGqlQueryError("Unsupported query")

    def setup_method(self) -> None:
        self.ns_data: dict[str, Any] = {}

        self.fxt = Fixtures("prometheus_rules_tester")
        self.alerting_services = {"yak-shaver"}
        self.settings = AppInterfaceSettingsV1(
            repoUrl="https://git.example.com/app-interface", vault=False
        )

        # Patcher for GqlApi methods
        self.gql_patcher = patch.object(gql, "get_api", autospec=True)
        self.gql = self.gql_patcher.start()
        gqlapi_mock = create_autospec(gql.GqlApi)
        self.gql.return_value = gqlapi_mock
        gqlapi_mock.query.side_effect = self.mock_gql_query
        gqlapi_mock.get_resource.side_effect = self.mock_gql_get_resource

    def teardown_method(self) -> None:
        """cleanup patches created in setup_method"""
        self.gql_patcher.stop()

    def run_check(self, cluster_name: str | None = None) -> list[PTest]:
        return check_rules_and_tests(
            settings=self.settings,
            alerting_services=self.alerting_services,
            thread_pool_size=THREAD_POOL_SIZE,
            cluster_names=cluster_name,
        )

    def test_ok_non_templated(self) -> None:
        self.ns_data = self.fxt.get_anymarkup("ns-ok-non-templated.yaml")
        assert self.run_check() == []

    def test_ok_templated(self) -> None:
        self.ns_data = self.fxt.get_anymarkup("ns-ok-templated.yaml")
        assert self.run_check() == []

    # Bad rule syntax should me caught by schema, but since we check it, we test it."
    def test_bad_rule(self) -> None:
        self.ns_data = self.fxt.get_anymarkup("ns-bad-rule.yaml")
        failed = self.run_check()
        assert len(failed) == 1
        assert "Error running promtool command" in str(failed[0].result)

    def test_bad_alerting_service(self) -> None:
        self.ns_data = self.fxt.get_anymarkup("ns-ok-templated.yaml")
        self.alerting_services = {"not-a-yak-shaver"}
        failed = self.run_check()
        assert len(failed) == 1
        assert "services are missing from alertingServices" in str(failed[0].result)

    @patch("reconcile.prometheus_rules_tester.integration.MAX_CONFIGMAP_SIZE", 1)
    def test_rule_too_long(self) -> None:
        self.ns_data = self.fxt.get_anymarkup("ns-ok-non-templated.yaml")
        failed = self.run_check()
        assert len(failed) == 1
        assert "Rules spec is larger than 1 bytes" in str(failed[0].result)

    def test_bad_test(self) -> None:
        self.ns_data = self.fxt.get_anymarkup("ns-bad-test.yaml")
        failed = self.run_check()
        assert len(failed) == 1
        assert "Error running promtool command" in str(failed[0].result)

    # duplicate rules only make promtool emit a non-fatal lint warning, the
    # batched check must keep treating such rules as passing
    def test_ok_duplicate_rules(self) -> None:
        self.ns_data = self.fxt.get_anymarkup("ns-duplicate-rules.yaml")
        assert self.run_check() == []

    @patch.object(promtool, "check_rules")
    def test_batch_check_grouped_by_promtool_version(
        self, mocker_check_rules: MagicMock
    ) -> None:
        self.ns_data = self.fxt.get_anymarkup("ns-promtool-versions.yaml")

        calls: dict[str | None, int] = {}

        def fake_check_rules(
            yaml_specs: list[Any], promtool_version: str | None = None
        ) -> list[CommandExecutionResult]:
            calls[promtool_version] = len(yaml_specs)
            return [CommandExecutionResult(True, "") for _ in yaml_specs]

        mocker_check_rules.side_effect = fake_check_rules

        assert self.run_check() == []
        assert calls == {"2.55.1": 1, "3.9.1": 1}

    # qontract-cli's run-prometheus-test calls run_test for a single rule
    # without precomputed check results; the rule must then be checked inline.
    def test_run_test_single_rule_without_precomputed_check(self) -> None:
        test = PTest(
            cluster_name="cluster-1",
            namespace_name="namespace-1",
            rule_path="/prometheusrules/ok.yaml",
            rule={
                "spec": {
                    "groups": [
                        {"name": "g", "rules": [{"record": "a", "expr": "vector(1)"}]}
                    ]
                }
            },
            rule_length=100,
            tests=[],
            promtool_version="3.9.1",
            content_hash="hash",
        )
        run_test(test=test, alerting_services=self.alerting_services)
        assert test.result

        test.rule["spec"]["groups"][0]["rules"][0]["expr"] = "not promql ("
        run_test(test=test, alerting_services=self.alerting_services)
        assert not test.result

    # Tests regarding filtering by cluster name.
    def test_2_ns_bad_alerting_service_unfiltered(self) -> None:
        self.ns_data = self.fxt.get_anymarkup("2-ns-ok-non-templated.yaml")
        self.alerting_services = {"not-a-yak-shaver"}
        assert len(self.run_check()) == 2

    def test_2_ns_bad_alerting_service_filtered(self) -> None:
        self.ns_data = self.fxt.get_anymarkup("2-ns-ok-non-templated.yaml")
        self.alerting_services = {"not-a-yak-shaver"}

        failed = self.run_check(cluster_name="appint-ex-01")
        assert len(failed) == 1

        failed = self.run_check(cluster_name="appint-ex-02")
        assert len(failed) == 1

        failed = self.run_check(cluster_name="no-such-cluster")
        assert len(failed) == 0

    @patch("reconcile.prometheus_rules_tester.integration.get_alerting_services")
    @patch(
        "reconcile.prometheus_rules_tester.integration.get_openshift_resources_settings"
    )
    def test_run_logs_error(
        self,
        mocker_settings: MagicMock,
        mocker_alerting_services: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self.ns_data = self.fxt.get_anymarkup("ns-bad-test.yaml")
        mocker_alerting_services.return_value = {"yak-shaver"}
        mocker_settings.return_value = self.settings
        cluster_name = ("appint-ex-01",)

        with pytest.raises(SystemExit) as exc:
            run(False, THREAD_POOL_SIZE, cluster_names=cluster_name)

        assert exc.value.code == ExitCodes.ERROR

        error_msg = (
            "Error checking rule bad-test.prometheusrules.yaml "
            "from namespace openshift-customer-monitoring in "
            f"cluster {cluster_name[0]}: Error running promtool command"
        )
        assert error_msg in caplog.text


class TestPromtoolCheckRules:
    """Tests for batching multiple rule files into one promtool invocation.
    These tests run the real promtool binary."""

    OK_SPEC: dict[str, Any] = {
        "groups": [
            {
                "name": "yak-shaver.rules",
                "rules": [
                    {
                        "alert": "YakShaverIsDown",
                        "annotations": {"message": "Yak Shaver is down."},
                        "expr": 'absent(up{job="yak-shaver"} == 1)',
                        "for": "1m",
                        "labels": {"service": "yak-shaver", "severity": "high"},
                    }
                ],
            }
        ]
    }
    BAD_SPEC: dict[str, Any] = {
        "groups": [
            {
                "name": "yak-shaver.rules",
                "rules": [
                    {
                        "alert": "YakShaverIsDown",
                        "expr": "this is (not valid promql +++",
                    }
                ],
            }
        ]
    }
    # emits a non-fatal duplicate-rule lint warning
    DUPLICATE_SPEC: dict[str, Any] = {
        "groups": [
            {
                "name": "yak-shaver.rules",
                "rules": [
                    {
                        "alert": "YakShaverIsDown",
                        "expr": 'absent(up{job="yak-shaver"} == 1)',
                        "for": "1m",
                        "labels": {"service": "yak-shaver", "severity": "high"},
                    },
                    {
                        "alert": "YakShaverIsDown",
                        "expr": 'absent(up{job="yak-shaver"} == 1)',
                        "for": "1m",
                        "labels": {"service": "yak-shaver", "severity": "high"},
                    },
                ],
            }
        ]
    }

    def test_no_specs(self) -> None:
        assert promtool.check_rules([]) == []

    @patch.object(promtool, "CHECK_RULES_BATCH_SIZE", 2)
    def test_batch_success(self) -> None:
        specs = [self.OK_SPEC, self.OK_SPEC, self.DUPLICATE_SPEC, self.OK_SPEC]
        results = promtool.check_rules(specs)
        assert len(results) == len(specs)
        assert all(results)

    @patch.object(promtool, "CHECK_RULES_BATCH_SIZE", 2)
    def test_batch_failure_attribution(self) -> None:
        specs = [
            self.OK_SPEC,
            self.OK_SPEC,
            self.BAD_SPEC,
            self.OK_SPEC,
            self.OK_SPEC,
        ]
        results = promtool.check_rules(specs)
        assert len(results) == len(specs)
        assert results[0] and results[1] and results[3] and results[4]
        assert not results[2]
        assert "Error running promtool command" in str(results[2])

    def test_lint_warnings_pass(self) -> None:
        results = promtool.check_rules([self.DUPLICATE_SPEC])
        assert len(results) == 1
        assert results[0]
