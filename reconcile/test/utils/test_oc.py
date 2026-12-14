from __future__ import annotations

import logging
import os
from subprocess import CompletedProcess
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict, cast
from unittest import TestCase
from unittest.mock import MagicMock, patch

import pytest
import urllib3.util.retry
from kubernetes.client import ApiClient, Configuration
from kubernetes.client.exceptions import ApiException
from kubernetes.dynamic import Resource
from kubernetes.dynamic.exceptions import (
    BadRequestError,
    ForbiddenError,
    ResourceNotFoundError,
)

import reconcile.utils.oc
from reconcile.utils.oc import (
    GET_REPLICASET_MAX_ATTEMPTS,
    K8S_API_RETRY,
    LABEL_MAX_KEY_NAME_LENGTH,
    LABEL_MAX_KEY_PREFIX_LENGTH,
    LABEL_MAX_VALUE_LENGTH,
    OC,
    AmbiguousResourceTypeError,
    KindNotFoundError,
    OC_Map,
    OCCli,
    OCLogMsg,
    OCNative,
    PodNotReadyError,
    StatusCodeError,
    equal_spec_template,
    find_active_list_token_dict,
    validate_labels,
)
from reconcile.utils.openshift_resource import OpenshiftResource as OR
from reconcile.utils.secret_reader import (
    SecretNotFoundError,
    SecretReader,
)

if TYPE_CHECKING:
    from pytest_httpserver import HTTPServer
    from pytest_mock import MockerFixture


@patch.dict(os.environ, {"USE_NATIVE_CLIENT": "False"}, clear=True)
class TestGetOwnedPods(TestCase):
    @patch.object(OCCli, "get")
    @patch.object(OCCli, "get_obj_root_owner")
    def test_get_owned_pods(
        self, oc_get_obj_root_owner: MagicMock, oc_get: MagicMock
    ) -> None:
        owner_body = {"kind": "ownerkind", "metadata": {"name": "ownername"}}
        owner_resource = OR(owner_body, "", "")

        oc_get.return_value = {
            "items": [
                {
                    "metadata": {
                        "name": "pod1",
                        "ownerReferences": [
                            {
                                "controller": True,
                                "kind": "ownerkind",
                                "name": "ownername",
                            }
                        ],
                    }
                },
                {
                    "metadata": {
                        "name": "pod2",
                        "ownerReferences": [
                            {
                                "controller": True,
                                "kind": "notownerkind",
                                "name": "notownername",
                            }
                        ],
                    }
                },
                {
                    "metadata": {
                        "name": "pod3",
                        "ownerReferences": [
                            {
                                "controller": True,
                                "kind": "ownerkind",
                                "name": "notownername",
                            }
                        ],
                    }
                },
            ]
        }
        oc_get_obj_root_owner.side_effect = [
            owner_resource.body,
            {
                "kind": "notownerkind",
                "metadata": {"name": "notownername"},
            },
            {"kind": "ownerkind", "metadata": {"name": "notownername"}},
        ]

        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        pods = oc.get_owned_pods("namespace", owner_resource)
        self.assertEqual(len(pods), 1)
        self.assertEqual(pods[0]["metadata"]["name"], "pod1")


@patch.dict(os.environ, {"USE_NATIVE_CLIENT": "False"}, clear=True)
class TestValidatePodReady(TestCase):
    @patch.object(OCCli, "get")
    def test_validate_pod_ready_all_good(self, oc_get: MagicMock) -> None:
        oc_get.return_value = {
            "status": {
                "containerStatuses": [
                    {
                        "name": "container1",
                        "ready": True,
                    },
                    {"name": "container2", "ready": True},
                ]
            }
        }
        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        oc.validate_pod_ready("namespace", "podname")

    @patch.object(OCCli, "get")
    def test_validate_pod_ready_one_missing(self, oc_get: MagicMock) -> None:
        oc_get.return_value = {
            "status": {
                "containerStatuses": [
                    {
                        "name": "container1",
                        "ready": True,
                    },
                    {"name": "container2", "ready": False},
                ]
            }
        }

        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        with self.assertRaises(PodNotReadyError):
            # Bypass the retry stuff
            oc.validate_pod_ready.__wrapped__(oc, "namespace", "podname")  # type: ignore[attr-defined]


@patch.dict(os.environ, {"USE_NATIVE_CLIENT": "False"}, clear=True)
class TestGetObjRootOwner(TestCase):
    @patch.object(OCCli, "get")
    def test_owner(self, oc_get: MagicMock) -> None:
        obj = {
            "metadata": {
                "name": "pod1",
                "ownerReferences": [
                    {"controller": True, "kind": "ownerkind", "name": "ownername"}
                ],
            }
        }
        owner_obj = {"kind": "ownerkind", "metadata": {"name": "ownername"}}

        oc_get.side_effect = [owner_obj]

        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        result_owner_obj = oc.get_obj_root_owner("namespace", obj)
        self.assertEqual(result_owner_obj, owner_obj)
        oc_get.assert_called_once_with(
            "namespace", "ownerkind", "ownername", allow_not_found=False
        )

    @patch.object(OCCli, "get")
    def test_owner_kind_is_qualified_with_api_version_group(
        self, oc_get: MagicMock
    ) -> None:
        obj = {
            "metadata": {
                "name": "collector",
                "ownerReferences": [
                    {
                        "apiVersion": "observability.openshift.io/v1",
                        "controller": True,
                        "kind": "ClusterLogForwarder",
                        "name": "instance",
                    }
                ],
            }
        }
        owner_obj = {
            "kind": "ClusterLogForwarder",
            "metadata": {"name": "instance"},
        }
        oc_get.return_value = owner_obj

        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        result_owner_obj = oc.get_obj_root_owner("namespace", obj)
        self.assertEqual(result_owner_obj, owner_obj)
        oc_get.assert_called_once_with(
            "namespace",
            "ClusterLogForwarder.observability.openshift.io",
            "instance",
            allow_not_found=False,
        )

    @patch.object(OCCli, "get")
    def test_owner_core_kind_is_preserved(self, oc_get: MagicMock) -> None:
        obj = {
            "metadata": {
                "name": "pod1",
                "ownerReferences": [
                    {
                        "apiVersion": "v1",
                        "controller": True,
                        "kind": "Pod",
                        "name": "ownername",
                    }
                ],
            }
        }
        owner_obj = {"kind": "Pod", "metadata": {"name": "ownername"}}
        oc_get.return_value = owner_obj

        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        result_owner_obj = oc.get_obj_root_owner("namespace", obj)
        self.assertEqual(result_owner_obj, owner_obj)
        oc_get.assert_called_once_with(
            "namespace", "Pod", "ownername", allow_not_found=False
        )

    def test_no_owner(self) -> None:
        obj = {
            "metadata": {
                "name": "pod1",
            }
        }

        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        result_obj = oc.get_obj_root_owner("namespace", obj)
        self.assertEqual(result_obj, obj)

    def test_controller_false_return_obj(self) -> None:
        """Returns obj if all ownerReferences have controller set to false"""
        obj = {"metadata": {"name": "pod1", "ownerReferences": [{"controller": False}]}}

        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        result_obj = oc.get_obj_root_owner("namespace", obj)
        self.assertEqual(result_obj, obj)

    @patch.object(OCCli, "get")
    def test_controller_false_return_controller(self, oc_get: MagicMock) -> None:
        """Returns owner if all ownerReferences have controller set to false
        and allow_not_controller is set to True
        """
        obj = {
            "metadata": {
                "name": "pod1",
                "ownerReferences": [
                    {"controller": False, "kind": "ownerkind", "name": "ownername"}
                ],
            }
        }
        owner_obj = {"kind": "ownerkind", "metadata": {"name": "ownername"}}
        oc_get.side_effect = [owner_obj]

        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        result_obj = oc.get_obj_root_owner("namespace", obj, allow_not_controller=True)
        self.assertEqual(result_obj, owner_obj)

    @patch.object(OCCli, "get")
    def test_cont_true_allow_true_ref_not_found_return_obj(
        self, oc_get: MagicMock
    ) -> None:
        """Returns obj if controller is true, allow_not_found is true,
        but referenced object does not exist '{}'
        """
        obj = {
            "metadata": {
                "name": "pod1",
                "ownerReferences": [
                    {"controller": True, "kind": "ownerkind", "name": "ownername"}
                ],
            }
        }
        owner_obj: dict[str, Any] = {}

        oc_get.side_effect = [owner_obj]

        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        result_obj = oc.get_obj_root_owner("namespace", obj, allow_not_found=True)
        self.assertEqual(result_obj, obj)

    @patch.object(OCCli, "get")
    def test_controller_true_allow_false_ref_not_found_raise(
        self, oc_get: MagicMock
    ) -> None:
        """Throws an exception if controller is true, allow_not_found false,
        but referenced object does not exist
        """
        obj = {
            "metadata": {
                "name": "pod1",
                "ownerReferences": [
                    {"controller": True, "kind": "ownerkind", "name": "ownername"}
                ],
            }
        }

        oc_get.side_effect = StatusCodeError

        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        with self.assertRaises(StatusCodeError):
            oc.get_obj_root_owner("namespace", obj, allow_not_found=False)


@patch.dict(os.environ, {"USE_NATIVE_CLIENT": "False"}, clear=True)
class TestPodOwnedPVCNames(TestCase):
    def test_no_volumes(self) -> None:
        pods: list[dict[str, Any]] = [{"spec": {"volumes": []}}]
        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        owned_pvc_names = oc.get_pod_owned_pvc_names(pods)
        self.assertEqual(len(owned_pvc_names), 0)

    def test_other_volumes(self) -> None:
        pods = [{"spec": {"volumes": [{"configMap": {"name": "cm"}}]}}]
        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        owned_pvc_names = oc.get_pod_owned_pvc_names(pods)
        self.assertEqual(len(owned_pvc_names), 0)

    def test_ok(self) -> None:
        pods = [{"spec": {"volumes": [{"persistentVolumeClaim": {"claimName": "cm"}}]}}]
        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        owned_pvc_names = oc.get_pod_owned_pvc_names(pods)
        self.assertEqual(len(owned_pvc_names), 1)
        self.assertEqual(next(iter(owned_pvc_names)), "cm")


@patch.dict(os.environ, {"USE_NATIVE_CLIENT": "False"}, clear=True)
class TestGetStorage(TestCase):
    def test_none(self) -> None:
        resource = {"spec": {"what": "ever"}}
        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        storage = oc.get_storage(resource)
        self.assertIsNone(storage)

    def test_ok(self) -> None:
        size = "100Gi"
        resource = {
            "spec": {
                "volumeClaimTemplates": [
                    {"spec": {"resources": {"requests": {"storage": size}}}}
                ]
            }
        }
        oc = cast("OCCli", OC("cluster", "server", "token", local=True))
        result = oc.get_storage(resource)
        self.assertEqual(result, size)


class TestValidateLabels(TestCase):
    def test_ok(self) -> None:
        self.assertFalse(validate_labels({"my.company.com/key-name": "value"}))

    def test_long_value(self) -> None:
        v = "a" * LABEL_MAX_VALUE_LENGTH
        self.assertFalse(validate_labels({"my.company.com/key-name": v}))

        v = "a" * (LABEL_MAX_VALUE_LENGTH + 1)
        r = validate_labels({"my.company.com/key-name": v})
        self.assertEqual(len(r), 1)

    def test_long_keyname(self) -> None:
        kn = "a" * LABEL_MAX_KEY_NAME_LENGTH
        self.assertFalse(validate_labels({f"my.company.com/{kn}": "value"}))

        kn = "a" * (LABEL_MAX_KEY_NAME_LENGTH + 1)
        r = validate_labels({f"my.company.com/{kn}": "value"})
        self.assertEqual(len(r), 1)

    def test_long_key_prefix(self) -> None:
        prefix = "a" * LABEL_MAX_KEY_PREFIX_LENGTH
        self.assertFalse(validate_labels({f"{prefix}/key": "value"}))

        prefix = "a" * (LABEL_MAX_KEY_PREFIX_LENGTH + 1)
        r = validate_labels({f"{prefix}/key": "value"})
        self.assertEqual(len(r), 1)

    def test_invalid_value(self) -> None:
        r = validate_labels({"my.company.com/key-name": "b@d"})
        self.assertEqual(len(r), 1)

    def test_invalid_key_name(self) -> None:
        r = validate_labels({"my.company.com/key@name": "value"})
        self.assertEqual(len(r), 1)

    def test_invalid_key_prefix(self) -> None:
        r = validate_labels({"my@company.com/key-name": "value"})
        self.assertEqual(len(r), 1)

    def test_reserved_key_prefix(self) -> None:
        r = validate_labels({"kubernetes.io/key-name": "value"})
        self.assertEqual(len(r), 1)

        r = validate_labels({"k8s.io/key-name": "value"})
        self.assertEqual(len(r), 1)

    def test_many_wrong(self) -> None:
        longstr = "a" * (LABEL_MAX_KEY_PREFIX_LENGTH + 1)
        key_prefix = "b@d." + longstr + ".com"
        key_name = "b@d-" + longstr
        value = "b@d-" + longstr
        r = validate_labels({
            f"{key_prefix}/{key_name}": value,
            "kubernetes.io/b@d": value,
        })
        self.assertEqual(len(r), 10)


class Cluster(TypedDict):
    name: str
    serverUrl: str
    automationToken: dict[str, str] | None
    clusterAdminAutomationToken: dict[str, str] | None
    internal: bool | None
    disable: dict[str, list[str]] | None
    automationTokens: NotRequired[list[dict[str, Any]] | None]
    clusterAdminAutomationTokens: NotRequired[list[dict[str, Any]] | None]


def test_find_active_list_token_dict_none() -> None:
    assert find_active_list_token_dict(None) is None


def test_find_active_list_token_dict_empty() -> None:
    assert find_active_list_token_dict([]) is None


def test_find_active_list_token_dict_no_active_entry() -> None:
    entries = [
        {"active": False, "delete": False, "secret": {"path": "p", "field": "f"}}
    ]
    assert find_active_list_token_dict(entries) is None


def test_find_active_list_token_dict_active_but_deleted() -> None:
    entries = [{"active": True, "delete": True, "secret": {"path": "p", "field": "f"}}]
    assert find_active_list_token_dict(entries) is None


def test_find_active_list_token_dict_active_without_secret() -> None:
    entries = [{"active": True, "delete": False, "secret": None}]
    assert find_active_list_token_dict(entries) is None


def test_find_active_list_token_dict_returns_active_secret() -> None:
    secret = {"path": "p", "field": "f"}
    entries = [
        {"active": False, "delete": False, "secret": {"path": "old", "field": "f"}},
        {"active": True, "delete": False, "secret": secret},
    ]
    assert find_active_list_token_dict(entries) == secret


class TestOCMapInit(TestCase):
    def test_missing_serverurl(self) -> None:
        """
        When a cluster with a missing serverUrl is passed into OC_Map, it
        should be skipped.
        """
        cluster: Cluster = {
            "name": "test-1",
            "serverUrl": "",
            "automationToken": {"path": "some-path", "field": "some-field"},
            "clusterAdminAutomationToken": None,
            "internal": False,
            "disable": None,
        }
        oc_map = OC_Map(clusters=[cluster])
        self.assertIsInstance(oc_map.get(cluster["name"]), OCLogMsg)
        self.assertEqual(
            oc_map.get(cluster["name"]).message,  # type: ignore ## mypy doesn't understand the assertIsInstance above
            f"[{cluster['name']}] has no serverUrl",
        )
        self.assertEqual(len(oc_map.clusters()), 0)

    def test_missing_automationtoken(self) -> None:
        """
        When a cluster with a missing automationToken is passed into OC_Map, it
        should be skipped.
        """
        cluster: Cluster = {
            "name": "test-1",
            "serverUrl": "http://localhost",
            "automationToken": None,
            "clusterAdminAutomationToken": None,
            "internal": False,
            "disable": None,
        }
        oc_map = OC_Map(clusters=[cluster])

        self.assertIsInstance(oc_map.get(cluster["name"]), OCLogMsg)
        self.assertEqual(
            oc_map.get(cluster["name"]).message,  # type: ignore ## mypy doesn't understand the assertIsInstance above
            f"[{cluster['name']}] has no automation token",
        )
        self.assertEqual(len(oc_map.clusters()), 0)

    @patch.object(reconcile.utils.oc, "OC", autospec=True)
    @patch.object(SecretReader, "read_all", autospec=True)
    def test_list_only_automationtoken(
        self, mock_secret_reader: MagicMock, mock_oc: MagicMock
    ) -> None:
        """
        A cluster relying solely on the rotation-aware automationTokens list
        (no legacy singular automationToken) must still get a real OC client,
        not be treated as if it had no credential at all.
        """
        mock_secret_reader.return_value = {
            "server": "http://localhost",
            "some-field": "bar",
        }

        cluster: Cluster = {
            "name": "test-1",
            "serverUrl": "http://localhost",
            "automationToken": None,
            "clusterAdminAutomationToken": None,
            "internal": False,
            "disable": None,
            "automationTokens": [
                {
                    "name": "test-1-token",
                    "namespace": "dedicated-admin",
                    "active": True,
                    "delete": False,
                    "secret": {"path": "some-path", "field": "some-field"},
                }
            ],
        }

        oc_map = OC_Map(clusters=[cluster])

        self.assertIsInstance(oc_map.get(cluster["name"]), OC)
        self.assertEqual(oc_map.clusters(), [cluster["name"]])

    @patch.object(reconcile.utils.oc, "OC", autospec=True)
    @patch.object(SecretReader, "read_all", autospec=True)
    def test_list_only_cluster_admin_automationtoken(
        self, mock_secret_reader: MagicMock, mock_oc: MagicMock
    ) -> None:
        """
        Same as test_list_only_automationtoken, but for the privileged
        (clusterAdminAutomationToken/clusterAdminAutomationTokens) branch,
        which has separate, independently-regressable logic in init_oc_client.
        """
        mock_secret_reader.return_value = {
            "server": "http://localhost",
            "some-field": "bar",
        }

        cluster: Cluster = {
            "name": "test-1",
            "serverUrl": "http://localhost",
            "automationToken": None,
            "clusterAdminAutomationToken": None,
            "internal": False,
            "disable": None,
            "clusterAdminAutomationTokens": [
                {
                    "name": "test-1-admin-token",
                    "namespace": "openshift-app-sre",
                    "active": True,
                    "delete": False,
                    "secret": {"path": "some-path", "field": "some-field"},
                }
            ],
        }

        oc_map = OC_Map(clusters=[cluster], cluster_admin=True)

        self.assertIsInstance(oc_map.get(cluster["name"], privileged=True), OC)
        self.assertEqual(oc_map.clusters(privileged=True), [cluster["name"]])

    @patch.object(SecretReader, "read_all", autospec=True)
    def test_automationtoken_not_found(self, mock_secret_reader: MagicMock) -> None:
        mock_secret_reader.side_effect = SecretNotFoundError

        cluster: Cluster = {
            "name": "test-1",
            "serverUrl": "http://localhost",
            "automationToken": {"path": "some-path", "field": "some-field"},
            "clusterAdminAutomationToken": None,
            "internal": False,
            "disable": None,
        }

        oc_map = OC_Map(clusters=[cluster])

        self.assertIsInstance(oc_map.get(cluster["name"]), OCLogMsg)
        self.assertEqual(
            oc_map.get(cluster["name"]).message,  # type: ignore ## mypy doesn't understand the assertIsInstance above
            f"[{cluster['name']}] secret not found",
        )
        self.assertEqual(len(oc_map.clusters()), 0)

    @patch.object(SecretReader, "read_all", autospec=True)
    def test_server_url_mismatch(self, mock_secret_reader: MagicMock) -> None:
        mock_secret_reader.return_value = {"server": "foo", "some-field": "bar"}

        cluster: Cluster = {
            "name": "test-1",
            "serverUrl": "http://localhost",
            "automationToken": {"path": "some-path", "field": "some-field"},
            "clusterAdminAutomationToken": None,
            "internal": False,
            "disable": None,
        }

        oc_map = OC_Map(clusters=[cluster])

        self.assertIsInstance(oc_map.get(cluster["name"]), OCLogMsg)
        self.assertEqual(
            oc_map.get(cluster["name"]).message,  # type: ignore ## mypy doesn't understand the assertIsInstance above
            f"[{cluster['name']}] server URL mismatch",
        )
        self.assertEqual(len(oc_map.clusters()), 0)


class TestOCMapGetClusters(TestCase):
    @patch.object(SecretReader, "read_all", autospec=True)
    def test_clusters_errors_empty_return(self, mock_secret_reader: MagicMock) -> None:
        """
        clusters() shouldn't return the names of any clusters that didn't
        initialize a client successfully.
        """
        mock_secret_reader.return_value = {
            "server": "http://localhost",
            "some-field": "bar",
        }

        cluster: Cluster = {
            "name": "test-1",
            "serverUrl": "http://localhost",
            "automationToken": None,
            "clusterAdminAutomationToken": None,
            "internal": False,
            "disable": None,
        }

        oc_map = OC_Map(clusters=[cluster])

        self.assertEqual(oc_map.clusters(), [])
        self.assertIsInstance(oc_map.oc_map.get(cluster["name"]), OCLogMsg)

    @patch.object(reconcile.utils.oc, "OC", autospec=True)
    @patch.object(SecretReader, "read_all", autospec=True)
    def test_clusters_errors_with_include_errors(
        self, mock_secret_reader: MagicMock, mock_oc: MagicMock
    ) -> None:
        """
        With the include_errors kwarg set to true, clusters that didn't
        initialize a client are still included.
        """
        mock_secret_reader.return_value = {
            "server": "http://localhost",
            "some-field": "bar",
        }

        cluster_1: Cluster = {
            "name": "test-1",
            "serverUrl": "http://localhost",
            "automationToken": None,
            "clusterAdminAutomationToken": None,
            "internal": False,
            "disable": None,
        }

        cluster_2: Cluster = {
            "name": "test-2",
            "serverUrl": "http://localhost",
            "automationToken": {"path": "some-path", "field": "some-field"},
            "clusterAdminAutomationToken": None,
            "internal": False,
            "disable": None,
        }

        cluster_names = [cluster_1["name"], cluster_2["name"]]

        oc_map = OC_Map(clusters=[cluster_1, cluster_2])

        self.assertEqual(oc_map.clusters(include_errors=True), cluster_names)
        self.assertIsInstance(oc_map.oc_map.get(cluster_1["name"]), OCLogMsg)

    @patch.object(reconcile.utils.oc, "OC", autospec=True)
    @patch.object(SecretReader, "read_all", autospec=True)
    def test_namespace_with_cluster_admin(
        self, mock_secret_reader: MagicMock, mock_oc: MagicMock
    ) -> None:
        mock_secret_reader.return_value = {
            "server": "http://localhost",
            "some-field": "bar",
        }

        cluster_1: Cluster = {
            "name": "cl1",
            "serverUrl": "http://localhost",
            "clusterAdminAutomationToken": {"path": "some-path", "field": "some-field"},
            "automationToken": {"path": "some-path", "field": "some-field"},
            "internal": False,
            "disable": None,
        }
        cluster_2: Cluster = {
            "name": "cl2",
            "serverUrl": "http://localhost",
            "clusterAdminAutomationToken": {"path": "some-path", "field": "some-field"},
            "automationToken": {"path": "some-path", "field": "some-field"},
            "internal": False,
            "disable": None,
        }
        namespace_1 = {"name": "ns1", "clusterAdmin": True, "cluster": cluster_1}

        namespace_2 = {"name": "ns2", "cluster": cluster_2}

        oc_map = OC_Map(namespaces=[namespace_1, namespace_2])

        self.assertEqual(oc_map.clusters(), ["cl1", "cl2"])
        self.assertEqual(oc_map.clusters(privileged=True), ["cl1"])

        # both clusters are present as non privileged clusters in the map
        self.assertIsInstance(oc_map.get(cluster_1["name"]), OC)
        self.assertIsInstance(oc_map.get(cluster_2["name"]), OC)

        # only cluster_1 is present as privileged cluster in the map
        self.assertIsInstance(oc_map.get(cluster_1["name"], privileged=True), OC)
        self.assertIsInstance(oc_map.get(cluster_2["name"], privileged=True), OCLogMsg)

    @patch.object(reconcile.utils.oc, "OC", autospec=True)
    @patch.object(SecretReader, "read_all", autospec=True)
    def test_missing_cluster_automation_token(
        self, mock_secret_reader: MagicMock, mock_oc: MagicMock
    ) -> None:
        mock_secret_reader.return_value = {
            "server": "http://localhost",
            "some-field": "bar",
        }

        cluster_1: Cluster = {
            "name": "cl1",
            "serverUrl": "http://localhost",
            "automationToken": {"path": "some-path", "field": "some-field"},
            "clusterAdminAutomationToken": None,
            "internal": False,
            "disable": None,
        }
        namespace_1 = {"name": "ns1", "clusterAdmin": True, "cluster": cluster_1}

        oc_map = OC_Map(namespaces=[namespace_1])

        # check that non-priv OC got instantiated but priv one not
        self.assertEqual(oc_map.clusters(), ["cl1"])
        self.assertEqual(oc_map.clusters(privileged=True), [])
        self.assertEqual(
            oc_map.clusters(include_errors=True, privileged=True), [cluster_1["name"]]
        )

        self.assertIsInstance(oc_map.get(cluster_1["name"]), OC)
        self.assertFalse(oc_map.get(cluster_1["name"], privileged=True))

    @patch.object(reconcile.utils.oc, "OC", autospec=True)
    @patch.object(SecretReader, "read_all", autospec=True)
    def test_internal_clusters(
        self, mock_secret_reader: MagicMock, mock_oc: MagicMock
    ) -> None:
        mock_secret_reader.return_value = {
            "server": "http://localhost",
            "some-field": "bar",
        }

        cluster: Cluster = {
            "name": "cl1",
            "serverUrl": "http://localhost",
            "internal": True,
            "automationToken": {"path": "some-path", "field": "some-field"},
            "clusterAdminAutomationToken": None,
            "disable": None,
        }
        namespace = {"name": "ns1", "cluster": cluster}

        # internal cluster must be in oc_map when internal is enabled
        internal_oc_map = OC_Map(internal=True, namespaces=[namespace])
        self.assertIsInstance(internal_oc_map.get(cluster["name"]), OC)

        # internal cluster must not be in oc_map when internal is disabled
        oc_map = OC_Map(internal=False, namespaces=[namespace])
        self.assertFalse(oc_map.get(cluster["name"]))

    @patch.object(reconcile.utils.oc, "OC", autospec=True)
    @patch.object(SecretReader, "read_all", autospec=True)
    def test_disabled_integration(
        self, mock_secret_reader: MagicMock, mock_oc: MagicMock
    ) -> None:
        mock_secret_reader.return_value = {
            "server": "http://localhost",
            "some-field": "bar",
        }

        calling_int = "calling_integration"
        cluster: Cluster = {
            "name": "cl1",
            "serverUrl": "http://localhost",
            "disable": {"integrations": [calling_int.replace("_", "-")]},
            "automationToken": {"path": "some-path", "field": "some-field"},
            "clusterAdminAutomationToken": None,
            "internal": False,
        }
        namespace = {"name": "ns1", "cluster": cluster}

        oc_map = OC_Map(integration=calling_int, namespaces=[namespace])
        self.assertFalse(oc_map.get(cluster["name"]))


OC_CLI_BASE_CMD = [
    "oc",
    "--kubeconfig",
    "/dev/null",
    "--server",
    "server",
    "--token",
    "token",
]


@pytest.fixture
def oc_cli(monkeypatch: pytest.MonkeyPatch) -> OCCli:
    monkeypatch.setenv("USE_NATIVE_CLIENT", "False")
    return OC("cluster", "server", "token", local=True)


@pytest.fixture
def pod() -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": "pod1",
        },
        "spec": {
            "volumes": [
                {"secret": {"secretName": "secret1"}},
                {"configMap": {"name": "configmap1"}},
            ],
            "containers": [
                {
                    "envFrom": [
                        {
                            "secretRef": {"name": "secret2"},
                        },
                        {"configMapRef": {"name": "configmap2"}},
                    ],
                    "env": [
                        {
                            "valueFrom": {
                                "secretKeyRef": {"name": "secret3", "key": "secretkey3"}
                            }
                        },
                        {
                            "valueFrom": {
                                "configMapKeyRef": {
                                    "name": "configmap3",
                                    "key": "configmapkey3",
                                }
                            }
                        },
                    ],
                }
            ],
        },
    }


def test_get_resources_used_in_pod_spec_unsupported_kind(oc_cli: OCCli) -> None:
    with pytest.raises(KeyError):
        oc_cli.get_resources_used_in_pod_spec({}, "Deployment")


def test_get_resources_used_in_pod_spec_secret(
    oc_cli: OCCli, pod: dict[str, Any]
) -> None:
    expected = {"secret1": set(), "secret2": set(), "secret3": {"secretkey3"}}
    results = oc_cli.get_resources_used_in_pod_spec(pod["spec"], "Secret")
    assert results == expected


def test_get_resources_used_in_pod_spec_configmap(
    oc_cli: OCCli, pod: dict[str, Any]
) -> None:
    expected = {
        "configmap1": set(),
        "configmap2": set(),
        "configmap3": {"configmapkey3"},
    }
    results = oc_cli.get_resources_used_in_pod_spec(pod["spec"], "ConfigMap")
    assert results == expected


def test_secret_used_in_pod_true(oc_cli: OCCli, pod: dict[str, Any]) -> None:
    result = oc_cli.is_resource_used_in_pod("secret1", "Secret", pod)
    assert result is True


def test_secret_used_in_pod_false(oc_cli: OCCli, pod: dict[str, Any]) -> None:
    result = oc_cli.is_resource_used_in_pod("secret9999", "Secret", pod)
    assert result is False


def test_configmap_used_in_pod_true(oc_cli: OCCli, pod: dict[str, Any]) -> None:
    result = oc_cli.is_resource_used_in_pod("configmap1", "ConfigMap", pod)
    assert result is True


def test_configmap_used_in_pod_false(oc_cli: OCCli, pod: dict[str, Any]) -> None:
    result = oc_cli.is_resource_used_in_pod("configmap9999", "ConfigMap", pod)
    assert result is False


def test_oc_map_exception_on_missing_cluster() -> None:
    cluster: Cluster = {
        "name": "test-1",
        "serverUrl": "",
        "automationToken": {"path": "some-path", "field": "some-field"},
        "clusterAdminAutomationToken": None,
        "internal": False,
        "disable": None,
    }
    oc_map = OC_Map(clusters=[cluster])

    assert isinstance(oc_map.get(cluster["name"]), OCLogMsg)
    with pytest.raises(OCLogMsg) as ctx:
        oc_map.get_cluster(cluster["name"])

    assert ctx.value.message == "[test-1] has no serverUrl"
    assert ctx.value.log_level == logging.ERROR


@pytest.mark.parametrize(
    "t1, t2, expected",
    [
        # trivial examples
        ({"a": "b"}, {"a": "b"}, True),
        ({"a": "b", "c": "d"}, {"c": "d", "a": "b"}, True),
        ({"a": "b", "c": "d"}, {"a": "b"}, False),
        # w/o pod-template-hash
        (
            # t1
            {
                "metadata": {},
                "spec": {"containers": [{"command": ["foobar"], "image": "lalala"}]},
            },
            # t2
            {
                "metadata": {},
                "spec": {"containers": [{"command": ["foobar"], "image": "lalala"}]},
            },
            # expected
            True,
        ),
        (
            # t1
            {
                "metadata": {},
                "spec": {"containers": [{"command": ["foobar"], "image": "lalala"}]},
            },
            # t2
            {
                "metadata": {},
                "spec": {
                    "containers": [{"command": ["something else"], "image": "lalala"}]
                },
            },
            # expected
            False,
        ),
        # with pod-template-hash
        (
            # t1
            {
                "metadata": {
                    "labels": {"a": "b", "pod-template-hash": "lala"},
                },
                "spec": {"containers": [{"command": ["foobar"], "image": "lalala"}]},
            },
            # t2
            {
                "metadata": {"labels": {"a": "b"}},
                "spec": {"containers": [{"command": ["foobar"], "image": "lalala"}]},
            },
            # expected
            True,
        ),
    ],
)
def test_equal_spec_template(
    t1: dict[str, Any], t2: dict[str, Any], expected: bool
) -> None:
    assert equal_spec_template(t1, t2) == expected


@pytest.fixture()
def deployment() -> dict[str, Any]:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "annotations": {"qontract.update": "2022-07-12T09:15:14"},
            "creationTimestamp": "2022-07-12T07:36:50Z",
            "generation": 5,
            "name": "busybox",
        },
        "spec": {
            "replicas": 2,
            "selector": {"matchLabels": {"deployment": "busybox"}},
            "strategy": {
                "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"},
                "type": "RollingUpdate",
            },
            "template": {
                "metadata": {"labels": {"deployment": "busybox"}},
                "spec": {
                    "containers": [
                        {
                            "command": ["/bin/sleep", "1000000"],
                            "image": "busybox",
                            "name": "busybox",
                        }
                    ]
                },
            },
        },
    }


@pytest.fixture()
def replicasets(deployment: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        # last active
        {
            "apiVersion": "apps/v1",
            "kind": "ReplicaSet",
            "metadata": {
                "name": "busybox-current",
                "creationTimestamp": "2022-07-12T09:37:12Z",
                "ownerReferences": [
                    {
                        "apiVersion": "apps/v1",
                        "blockOwnerDeletion": True,
                        "controller": True,
                        "kind": "Deployment",
                        "name": "busybox",
                        "uid": "dab46569-9a6a-43d1-ab6d-53aa410fb737",
                    }
                ],
            },
            "spec": {
                "replicas": 2,
                "selector": {
                    "matchLabels": {
                        "deployment": "busybox",
                        "pod-template-hash": "hashhashhash",
                    }
                },
                "template": deployment["spec"]["template"],
            },
        },
        # older rs
        {
            "apiVersion": "apps/v1",
            "kind": "ReplicaSet",
            "metadata": {
                "name": "busybox-old-one",
                "creationTimestamp": "2022-07-12T09:35:12Z",
                "ownerReferences": [
                    {
                        "apiVersion": "apps/v1",
                        "blockOwnerDeletion": True,
                        "controller": True,
                        "kind": "Deployment",
                        "name": "busybox",
                        "uid": "dab46569-9a6a-43d1-ab6d-53aa410fb737",
                    }
                ],
            },
            "spec": {
                "replicas": 2,
                "selector": {
                    "matchLabels": {
                        "deployment": "busybox",
                        "pod-template-hash": "hashhashhash",
                    }
                },
                "template": {
                    "metadata": {
                        "labels": {
                            "deployment": "busybox",
                            "pod-template-hash": "hashhashhash",
                        }
                    },
                    "spec": {
                        "containers": [
                            {
                                "command": ["something different"],
                                "image": "busybox",
                                "name": "busybox",
                            }
                        ],
                    },
                },
            },
        },
        # another RS
        {
            "apiVersion": "apps/v1",
            "kind": "ReplicaSet",
            "metadata": {
                "name": "busybox-older-one",
                "creationTimestamp": "2022-07-12T09:35:12Z",
                "ownerReferences": [
                    {
                        "apiVersion": "apps/v1",
                        "blockOwnerDeletion": True,
                        "controller": True,
                        "kind": "Deployment",
                        "name": "busybox",
                        "uid": "dab46569-9a6a-43d1-ab6d-53aa410fb737",
                    }
                ],
            },
            "spec": {
                "replicas": 2,
                "selector": {
                    "matchLabels": {
                        "deployment": "busybox",
                        "pod-template-hash": "hashhashhash",
                    }
                },
                "template": {
                    "metadata": {
                        "labels": {
                            "deployment": "busybox",
                            "pod-template-hash": "hashhashhash",
                        }
                    },
                    "spec": {
                        "containers": [
                            {
                                "command": ["something different whatever"],
                                "image": "busybox",
                                "name": "busybox",
                            }
                        ],
                    },
                },
            },
        },
    ]


def test_get_owned_replicasets(
    mocker: MockerFixture,
    oc_cli: OCCli,
    deployment: dict[str, Any],
) -> None:
    oc__get = mocker.patch.object(oc_cli, "get", autospec=True)
    oc__get_obj_root_owner = mocker.patch.object(
        oc_cli, "get_obj_root_owner", autospec=True
    )
    oc__get.return_value = {"items": ["stub1", "stub2", "stub3"]}
    oc__get_obj_root_owner.side_effect = [
        deployment,
        deployment,
        {"kind": "ownerkind", "metadata": {"name": "notownername"}},
    ]
    owned_replicasets = oc_cli.get_owned_replicasets("namespace", deployment)
    assert len(owned_replicasets) == 2


def test_get_replicaset(
    patch_sleep: MagicMock,
    mocker: MockerFixture,
    oc_cli: OCCli,
    deployment: dict[str, Any],
    replicasets: list[dict[str, Any]],
) -> None:
    oc__get_owned_replicasets = mocker.patch.object(
        oc_cli, "get_owned_replicasets", autospec=True
    )
    oc__get_owned_replicasets.return_value = replicasets

    assert (
        oc_cli.get_replicaset("namespace", deployment)["metadata"]["name"]
        == "busybox-current"
    )


def test_get_replicaset_fail(
    patch_sleep: MagicMock,
    mocker: MockerFixture,
    oc_cli: OCCli,
    deployment: dict[str, Any],
) -> None:
    oc__get_owned_replicasets = mocker.patch.object(
        oc_cli, "get_owned_replicasets", autospec=True
    )
    oc__get_owned_replicasets.return_value = []

    with pytest.raises(ResourceNotFoundError):
        oc_cli.get_replicaset("namespace", deployment)["metadata"]["name"]
    assert oc__get_owned_replicasets.call_count == GET_REPLICASET_MAX_ATTEMPTS


def test_get_replicaset_allow_empty(
    patch_sleep: MagicMock,
    mocker: MockerFixture,
    oc_cli: OCCli,
    deployment: dict[str, Any],
) -> None:
    oc__get_owned_replicasets = mocker.patch.object(
        oc_cli, "get_owned_replicasets", autospec=True
    )
    oc__get_owned_replicasets.return_value = []
    assert oc_cli.get_replicaset("namespace", deployment, allow_empty=True) == {}


K1_G1 = Resource(
    prefix="", kind="kind1", group="group1", api_version="v1", namespaced=True
)
K2_G2 = Resource(
    prefix="", kind="kind2", group="group2", api_version="v2", namespaced=False
)
K3_G1 = Resource(
    prefix="", kind="kind3", group="group1", api_version="v1", namespaced=True
)
K3_G2 = Resource(
    prefix="", kind="kind3", group="group2", api_version="v2", namespaced=True
)


@pytest.fixture
def api_resources() -> dict[str, list[Resource]]:
    return {"kind1": [K1_G1], "kind2": [K2_G2], "kind3": [K3_G1, K3_G2]}


@pytest.fixture
def oc_api_resources(
    monkeypatch: Any, mocker: MockerFixture, api_resources: dict[str, list[Resource]]
) -> OCCli:
    monkeypatch.setenv("USE_NATIVE_CLIENT", "False")
    get_api_resources = mocker.patch.object(OCCli, "get_api_resources", autospec=True)
    get_api_resources.return_value = api_resources
    return OC("cluster", "server", "token", local=True, init_api_resources=True)


def test_is_kind_supported(oc_api_resources: OCCli) -> None:
    assert oc_api_resources.is_kind_supported("kind1")


def test_is_kind_supported_full_qualified(oc_api_resources: OCCli) -> None:
    assert oc_api_resources.is_kind_supported("kind1.group1")


def test_is_kind_supported_bad_kind(oc_api_resources: OCCli) -> None:
    assert not oc_api_resources.is_kind_supported("unknown")


def test_is_kind_namespaced(oc_api_resources: OCCli) -> None:
    assert oc_api_resources.is_kind_namespaced("kind1")


def test_is_kind_namespaced_full_name(oc_api_resources: OCCli) -> None:
    assert oc_api_resources.is_kind_namespaced("kind1.group1")


def test_is_kind_not_namespaced(oc_api_resources: OCCli) -> None:
    assert not oc_api_resources.is_kind_namespaced("kind2")


def test_is_kind_not_namespaced_full_name(oc_api_resources: OCCli) -> None:
    assert not oc_api_resources.is_kind_namespaced("kind2.group2")


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("kind1", K1_G1),
        ("kind2", K2_G2),
        ("kind3.group1", K3_G1),
        ("kind3.group2", K3_G2),
        # bad group of single kind
        pytest.param(
            "kind2.unknown", None, marks=pytest.mark.xfail(raises=KindNotFoundError)
        ),
        # unknown kind
        pytest.param(
            "unknown", None, marks=pytest.mark.xfail(raises=KindNotFoundError)
        ),
        # ambiguous kind
        pytest.param(
            "kind3", None, marks=pytest.mark.xfail(raises=AmbiguousResourceTypeError)
        ),
        # bad group of multiple kind
        pytest.param(
            "kind3.unknown", None, marks=pytest.mark.xfail(raises=KindNotFoundError)
        ),
    ],
)
def test_find_resource(oc_api_resources: OCCli, kind: str, expected: Resource) -> None:
    assert oc_api_resources.get_api_resource(kind) == expected


@pytest.mark.parametrize(
    ("kind_string", "expected_kind", "expected_group", "expected_version"),
    [
        ("Pod", "Pod", "", ""),
        ("Service", "Service", "", ""),
        ("Secret.core", "Secret", "core", ""),
        ("Template.template.openshift.io", "Template", "template.openshift.io", ""),
        (
            "Template.template.openshift.io/v1",
            "Template",
            "template.openshift.io",
            "v1",
        ),
        ("CronJob.batch/v1", "CronJob", "batch", "v1"),
        (
            "CustomResourceDefinition.apiextensions.k8s.io/v1",
            "CustomResourceDefinition",
            "apiextensions.k8s.io",
            "v1",
        ),
        pytest.param("", "", "", "", marks=pytest.mark.xfail),
        pytest.param("..", "", "", "", marks=pytest.mark.xfail),
        pytest.param(".group", "", "", "", marks=pytest.mark.xfail),
        pytest.param(".group.lala/version", "", "", "", marks=pytest.mark.xfail),
    ],
)
def test_parse_kind_string_parametrized(
    oc_cli: OCCli,
    kind_string: str,
    expected_kind: str,
    expected_group: str,
    expected_version: str,
) -> None:
    """Parametrized test for various kind string formats."""
    kind, group, version = oc_cli.parse_kind(kind_string)
    assert kind == expected_kind
    assert group == expected_group
    assert version == expected_version


def test_oc_recycle(
    oc_cli: OCCli,
    mocker: MockerFixture,
) -> None:
    mock_run = mocker.patch(
        "reconcile.utils.oc.subprocess.run",
        return_value=CompletedProcess(
            args=[],
            returncode=0,
            stdout=b"{}",
            stderr=b"",
        ),
    )

    oc_cli.recycle(
        dry_run=False,
        namespace="namespace",
        kind="Deployment",
        name="name",
    )

    mock_run.assert_called_once_with(
        OC_CLI_BASE_CMD + ["rollout", "restart", "Deployment/name", "-n", "namespace"],
        input=None,
        capture_output=True,
        check=False,
    )


def test_oc_recycle_pods(
    oc_cli: OCCli,
    mocker: MockerFixture,
    pod: dict[str, Any],
    deployment: dict[str, Any],
) -> None:
    mock_get = mocker.patch.object(
        oc_cli,
        "get",
        return_value={"items": [pod]},
    )
    mock_get_obj_root_owner = mocker.patch.object(
        oc_cli,
        "get_obj_root_owner",
        return_value=deployment,
    )
    mock_recycle = mocker.patch.object(oc_cli, "recycle")

    oc_cli.recycle_pods(
        dry_run=False,
        namespace="namespace",
        resource=OR(
            body={
                "metadata": {
                    "name": "secret1",
                    "annotations": {
                        "qontract.recycle": "true",
                    },
                },
                "kind": "Secret",
            },
            integration="test-integration",
            integration_version="0.0.1",
        ),
    )

    mock_get.assert_called_once_with("namespace", "Pod")
    mock_get_obj_root_owner.assert_called_once_with(
        "namespace",
        pod,
        allow_not_found=True,
    )
    mock_recycle.assert_called_once_with(
        dry_run=False,
        namespace="namespace",
        kind="Deployment",
        name="busybox",
    )


@pytest.fixture
def oc_native(
    monkeypatch: Any,
    mocker: MockerFixture,
    api_resources: dict[str, list[Resource]],
) -> OCNative:
    monkeypatch.setenv("USE_NATIVE_CLIENT", "True")
    get_api_resources = mocker.patch.object(OCCli, "get_api_resources", autospec=True)
    get_api_resources.return_value = api_resources
    mocker.patch.object(OCNative, "_get_client", autospec=True)
    return OC("cluster", "server", "token", local=True)  # type: ignore[return-value]


def test_oc_native_get(oc_native: OCNative) -> None:
    oc_native.get("namespace", "kind1", "name")

    oc_native.client.resources.get.assert_called_once_with(
        api_version="group1/v1",
        kind="kind1",
    )
    oc_native.client.resources.get.return_value.get.assert_called_once_with(
        namespace="namespace",
        name="name",
        _request_timeout=60,
    )


def test_oc_native_get_items(oc_native: OCNative) -> None:
    oc_native.get_items("kind1", labels={"label1": "value1"})

    oc_native.client.resources.get.assert_called_once_with(
        api_version="group1/v1",
        kind="kind1",
    )
    oc_native.client.resources.get.return_value.get.assert_called_once_with(
        namespace="",
        label_selector="label1=value1",
        _request_timeout=60,
    )


def test_oc_native_get_items_with_resource_names(oc_native: OCNative) -> None:
    oc_native.get_items("kind1", labels={"label1": "value1"}, resource_names=["name"])

    oc_native.client.resources.get.assert_called_once_with(
        api_version="group1/v1",
        kind="kind1",
    )
    oc_native.client.resources.get.return_value.get.assert_called_once_with(
        namespace="",
        name="name",
        label_selector="label1=value1",
        _request_timeout=60,
    )


def test_oc_native_get_all(oc_native: OCNative) -> None:
    oc_native.get_all("kind1")

    oc_native.client.resources.get.assert_called_once_with(
        api_version="group1/v1",
        kind="kind1",
    )
    oc_native.client.resources.get.return_value.get.assert_called_once_with(
        _request_timeout=60,
    )


def _make_dynamic_error(
    exc_cls: type[Exception], status: int, reason: str
) -> Exception:
    return exc_cls(ApiException(status=status, reason=reason))


def _make_test_api_client(base_url: str) -> ApiClient:
    configuration = Configuration()
    configuration.host = base_url
    configuration.verify_ssl = False
    configuration.retries = K8S_API_RETRY
    return ApiClient(configuration)


def _call_k8s_api(api_client: ApiClient, method: str, url: str) -> Any:
    response = api_client.call_api(method, url)
    response.read()
    if not 200 <= response.status <= 299:
        api_client.response_deserialize(response, {})
    return response


def test_oc_native_get_client_configures_k8s_api_retry(
    mocker: MockerFixture,
) -> None:
    fake_client = MagicMock()
    mock_api_client = mocker.patch("reconcile.utils.oc.ApiClient")
    mocker.patch("reconcile.utils.oc.DynamicClient", return_value=fake_client)
    oc_instance = object.__new__(OCNative)

    client = oc_instance._get_client("https://example.cluster", "token")

    assert client is fake_client
    configuration = mock_api_client.call_args.args[0]
    assert configuration.retries is K8S_API_RETRY
    assert K8S_API_RETRY.total == 4
    assert K8S_API_RETRY.status_forcelist == frozenset({429, 500, 502, 503, 504})
    assert K8S_API_RETRY.allowed_methods == frozenset({"GET", "HEAD"})
    assert K8S_API_RETRY.respect_retry_after_header is True
    assert K8S_API_RETRY.raise_on_status is False


@pytest.fixture
def patch_urllib3_sleep(mocker: MockerFixture) -> MagicMock:
    mock_sleep = MagicMock()
    mocker.patch.object(urllib3.util.retry, "time", SimpleNamespace(sleep=mock_sleep))
    return mock_sleep


@pytest.mark.usefixtures("patch_urllib3_sleep")
@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_k8s_api_retry_retries_transient_get_statuses(
    httpserver: HTTPServer,
    status: int,
) -> None:
    httpserver.expect_ordered_request(
        "/api/v1/namespaces/ns1", method="GET"
    ).respond_with_data("transient error", status=status)
    httpserver.expect_ordered_request(
        "/api/v1/namespaces/ns1", method="GET"
    ).respond_with_json({"metadata": {"name": "ns1"}}, status=200)

    api_client = _make_test_api_client(httpserver.url_for("").rstrip("/"))
    try:
        response = _call_k8s_api(
            api_client, "GET", httpserver.url_for("/api/v1/namespaces/ns1")
        )
        assert response.status == 200
    finally:
        api_client.close()

    assert len(httpserver.log) == 2


def test_k8s_api_retry_honors_retry_after_header(
    httpserver: HTTPServer,
    patch_urllib3_sleep: MagicMock,
) -> None:
    httpserver.expect_ordered_request(
        "/api/v1/namespaces/ns1", method="GET"
    ).respond_with_data(
        "rate limited",
        status=429,
        headers={"Retry-After": "7"},
    )
    httpserver.expect_ordered_request(
        "/api/v1/namespaces/ns1", method="GET"
    ).respond_with_json({"metadata": {"name": "ns1"}}, status=200)

    api_client = _make_test_api_client(httpserver.url_for("").rstrip("/"))
    try:
        response = _call_k8s_api(
            api_client, "GET", httpserver.url_for("/api/v1/namespaces/ns1")
        )
        assert response.status == 200
    finally:
        api_client.close()

    assert len(httpserver.log) == 2
    patch_urllib3_sleep.assert_called_once_with(7.0)


def test_k8s_api_retry_raises_api_exception_when_exhausted(
    httpserver: HTTPServer,
    patch_urllib3_sleep: MagicMock,
) -> None:
    httpserver.expect_request("/api/v1/namespaces/ns1", method="GET").respond_with_data(
        "service unavailable", status=503
    )

    api_client = _make_test_api_client(httpserver.url_for("").rstrip("/"))
    try:
        with pytest.raises(ApiException) as exc_info:
            _call_k8s_api(
                api_client, "GET", httpserver.url_for("/api/v1/namespaces/ns1")
            )
    finally:
        api_client.close()

    assert exc_info.value.status == 503
    # 1 initial attempt + 4 retries = 5 total requests (urllib3 skips sleep on 1st retry)
    assert len(httpserver.log) == 5
    assert [c.args[0] for c in patch_urllib3_sleep.call_args_list] == [1.0, 2.0, 4.0]


@pytest.mark.parametrize(
    ("method", "status"),
    [
        ("GET", 400),
        ("GET", 404),
        ("POST", 503),
    ],
)
def test_k8s_api_retry_does_not_retry_non_transient_get_or_writes(
    httpserver: HTTPServer,
    patch_urllib3_sleep: MagicMock,
    method: str,
    status: int,
) -> None:
    httpserver.expect_request(
        "/api/v1/namespaces/ns1", method=method
    ).respond_with_data("error", status=status)

    api_client = _make_test_api_client(httpserver.url_for("").rstrip("/"))
    try:
        with pytest.raises(ApiException) as exc_info:
            _call_k8s_api(
                api_client, method, httpserver.url_for("/api/v1/namespaces/ns1")
            )
    finally:
        api_client.close()

    assert exc_info.value.status == status
    assert len(httpserver.log) == 1
    patch_urllib3_sleep.assert_not_called()


def test_oc_native_get_retries_forbidden_error(
    patch_sleep: MagicMock,
    oc_native: OCNative,
) -> None:
    result_obj = MagicMock()
    result_obj.to_dict.return_value = {"kind": "kind1", "metadata": {"name": "name"}}
    oc_native.client.resources.get.return_value.get.side_effect = [
        _make_dynamic_error(ForbiddenError, 403, "Forbidden"),
        result_obj,
    ]

    result = oc_native.get("namespace", "kind1", "name")

    assert result == {"kind": "kind1", "metadata": {"name": "name"}}
    assert oc_native.client.resources.get.return_value.get.call_count == 2
    patch_sleep.assert_called_once_with(1)


def test_oc_native_get_does_not_retry_bad_request(
    patch_sleep: MagicMock,
    oc_native: OCNative,
) -> None:
    oc_native.client.resources.get.return_value.get.side_effect = _make_dynamic_error(
        BadRequestError, 400, "Bad Request"
    )

    with pytest.raises(BadRequestError):
        oc_native.get("namespace", "kind1", "name")

    assert oc_native.client.resources.get.return_value.get.call_count == 1
    patch_sleep.assert_not_called()


def test_oc_native_get_client_retries_forbidden_error(
    patch_sleep: MagicMock,
    mocker: MockerFixture,
) -> None:
    fake_client = MagicMock()
    mock_dynamic_client = mocker.patch(
        "reconcile.utils.oc.DynamicClient",
        side_effect=[
            _make_dynamic_error(ForbiddenError, 403, "Forbidden"),
            fake_client,
        ],
    )
    mocker.patch("reconcile.utils.oc.ApiClient")
    oc_instance = object.__new__(OCNative)

    client = oc_instance._get_client("https://example.cluster", "token")

    assert client is fake_client
    assert mock_dynamic_client.call_count == 2
    patch_sleep.assert_called_once_with(1)


@pytest.mark.parametrize(
    ("namespace", "project_kind_supported", "expected_command"),
    [
        # OpenShift cluster with regular namespace - should use new-project
        ("my-namespace", True, ["new-project", "my-namespace"]),
        # OpenShift cluster with openshift-* namespace - should use create namespace
        ("openshift-monitoring", True, ["create", "namespace", "openshift-monitoring"]),
        ("openshift-config", True, ["create", "namespace", "openshift-config"]),
        # Vanilla Kubernetes cluster - should use create namespace
        ("my-namespace", False, ["create", "namespace", "my-namespace"]),
        ("openshift-something", False, ["create", "namespace", "openshift-something"]),
    ],
)
def test_new_project_command_selection(
    oc_cli: OCCli,
    mocker: MockerFixture,
    namespace: str,
    project_kind_supported: bool,
    expected_command: list[str],
) -> None:
    """Test that new_project selects the correct command based on cluster type and namespace name."""
    mock_is_kind_supported = mocker.patch.object(
        oc_cli, "is_kind_supported", return_value=project_kind_supported
    )
    mock_run = mocker.patch.object(oc_cli, "_run", return_value=b"{}")

    # Call the unwrapped function to bypass the decorator
    oc_cli.new_project.__wrapped__(oc_cli, namespace)  # type: ignore[attr-defined]

    mock_is_kind_supported.assert_called_once()
    mock_run.assert_called_once()
    actual_command = mock_run.call_args[0][0]
    assert actual_command == expected_command


@pytest.mark.parametrize(
    ("namespace", "project_kind_supported", "expected_command"),
    [
        # OpenShift cluster with regular namespace - should use delete project
        ("my-namespace", True, ["delete", "project", "my-namespace"]),
        # OpenShift cluster with openshift-* namespace - should use delete namespace
        ("openshift-monitoring", True, ["delete", "namespace", "openshift-monitoring"]),
        ("openshift-config", True, ["delete", "namespace", "openshift-config"]),
        # Vanilla Kubernetes cluster - should use delete namespace
        ("my-namespace", False, ["delete", "namespace", "my-namespace"]),
        ("openshift-something", False, ["delete", "namespace", "openshift-something"]),
    ],
)
def test_delete_project_command_selection(
    oc_cli: OCCli,
    mocker: MockerFixture,
    namespace: str,
    project_kind_supported: bool,
    expected_command: list[str],
) -> None:
    """Test that delete_project selects the correct command based on cluster type and namespace name."""
    mock_is_kind_supported = mocker.patch.object(
        oc_cli, "is_kind_supported", return_value=project_kind_supported
    )
    mock_run = mocker.patch.object(
        oc_cli,
        "_run",
        return_value=b'project.project.openshift.io "my-namespace" deleted',
    )

    # Call the unwrapped function to bypass the decorator
    oc_cli.delete_project.__wrapped__(oc_cli, namespace)  # type: ignore[attr-defined]

    mock_is_kind_supported.assert_called_once()
    mock_run.assert_called_once()
    actual_command = mock_run.call_args[0][0]
    assert actual_command == expected_command


@pytest.mark.parametrize(
    ("server_side", "expected_command"),
    [
        (
            True,
            [
                "apply",
                "--server-side",
                "-n",
                "test-namespace",
                "-f",
                "-",
            ],
        ),
        (
            False,
            [
                "apply",
                "-n",
                "test-namespace",
                "-f",
                "-",
            ],
        ),
    ],
)
def test_oc_apply(
    oc_cli: OCCli,
    mocker: MockerFixture,
    server_side: bool,
    expected_command: list[str],
) -> None:
    mock_run = mocker.patch.object(
        oc_cli,
        "_run",
        return_value=b"{}",
    )
    resource = OR(
        body={
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "test-configmap"},
            "data": {"key": "value"},
        },
        integration="test-integration",
        integration_version="0.0.1",
    )

    oc_cli.apply.__wrapped__(  # type: ignore[attr-defined]
        oc_cli,
        namespace="test-namespace",
        resource=resource,
        server_side=server_side,
    )

    mock_run.assert_called_once_with(
        expected_command,
        stdin=resource.to_json(),
        apply=True,
    )
