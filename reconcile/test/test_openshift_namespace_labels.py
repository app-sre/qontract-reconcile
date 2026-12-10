from dataclasses import dataclass
from typing import Any
from unittest import TestCase
from unittest.mock import (
    Mock,
    call,
    create_autospec,
    patch,
)

from reconcile import openshift_namespace_labels
from reconcile.gql_definitions.common.app_interface_vault_settings import (
    AppInterfaceSettingsV1,
)
from reconcile.gql_definitions.common.namespaces import NamespaceV1
from reconcile.openshift_namespace_labels import state_key
from reconcile.test.fixtures import Fixtures
from reconcile.utils.oc_map import OCMap
from reconcile.utils.secret_reader import SecretReaderBase

fxt = Fixtures("openshift_namespace_labels")


def load_namespace(name: str) -> NamespaceV1:
    content = fxt.get_anymarkup(name)
    return NamespaceV1(**content)


@dataclass
class NS:
    """
    Simple utility class holding test information about current,
    desired and managed labels for a single cluster/namespace. It allows to
    simplify the test data creation.
    Some methods are there to convert this data into GQL, State or OC outputs.
    """

    cluster: str
    name: str
    current: dict[str, str] | None
    managed: list[str] | None
    desired: dict[str, str]
    exists: bool = True

    def data(self) -> NamespaceV1:
        """Get typed namespace data"""
        namespace = load_namespace(f"{self.name}.yml")
        namespace.name = self.name
        namespace.cluster.name = self.cluster
        if self.desired is not None:
            namespace.labels = self.desired
        return namespace

    def oc_get_all(self) -> dict[str, Any] | None:
        """Get this namespace as an output of oc get namespace"""
        if not self.exists:
            return None
        d: dict[str, Any] = {"metadata": {"name": self.name}}
        if self.current:
            d["metadata"]["labels"] = self.current
        return d

    def state_key(self) -> str:
        """Get the managed state key for this namespace"""
        return state_key(self.cluster, self.name)


# Some shortcuts
c1, c2 = "cluster1", "cluster2"
k1v1, k2v2, k3v3, k1v2 = {"k1": "v1"}, {"k2": "v2"}, {"k3": "v3"}, {"k1": "v2"}
k1v1_k2v2, k2v3_k3v3 = {"k1": "v1", "k2": "v2"}, {"k2": "v3", "k3": "v3"}
k1, k2, k1_k2, k2_k3 = ["k1"], ["k2"], ["k1", "k2"], ["k2", "k3"]
k1_k2_k3 = ["k1", "k2", "k3"]


def run_integration(
    dry_run: bool = False,
    thread_pool_size: int = 1,
    internal: bool | None = None,
    raise_errors: bool = True,
) -> None:
    """Calls the integration with sensible overridable defaults"""
    openshift_namespace_labels.run(
        dry_run=dry_run,
        thread_pool_size=thread_pool_size,
        internal=internal,
        raise_errors=raise_errors,
    )


class TestOpenshiftNamespaceLabels(TestCase):
    """
    This test case class runs the full openshift-namespace-labels integration
    in several cases. For this we mock OC, State and GQL queries, patching them
    with functions that use the individual tests data from self.test_ns.
    This allows to code teh mock logic only once.
    """

    def _get_namespaces(self) -> list[NamespaceV1]:
        """Mock get_namespaces() by returning our test data"""
        return [ns.data() for ns in self.test_ns]

    def _oc_map_clusters(self) -> list[str]:
        """Mock OCMap.clusters() by listing clusters in our test data"""
        return list({ns.cluster for ns in self.test_ns if ns.exists})

    def _oc_map_get(self, cluster: str) -> Mock:
        """Mock OCMap.get() by getting namespaces from our test data"""
        oc = self.oc_clients.setdefault(cluster, Mock(name=f"oc_{cluster}"))
        ns = [
            ns.oc_get_all()
            for ns in self.test_ns
            if ns.exists and ns.cluster == cluster
        ]
        oc.get_all.return_value = {"items": ns}
        return oc

    def _state_ls(self) -> list[str]:
        """Mock State.ls() by getting state keys from our test data"""
        return [f"/{ns.state_key()}" for ns in self.test_ns if ns.managed is not None]

    def _ns_from_key(self, key: str) -> NS | None:
        """Get a namespace from test data, matching the provided state key"""
        for ns in self.test_ns:
            if key == ns.state_key():
                return ns
        return None

    def _state_get(self, key: str, default: Any) -> Any:
        """Mock State.get() by getting managed state from our test data"""
        ns = self._ns_from_key(key)
        if ns is not None:
            return ns.managed
        return default

    # We could avoid implementing this method.
    # We just ensure it is called with correct parameters
    def _state_add(self, key: str, value: Any = None, force: bool = False) -> None:
        """Mock State.add() by updating our test data"""
        ns = self._ns_from_key(key)
        self.assertIsNotNone(ns)
        ns.managed = value  # type: ignore

    def setUp(self) -> None:
        """Setup GQL, State and Openshift mocks, using self.test_ns data"""
        self.test_ns: list[NS] = []
        self.oc_clients: dict[str, Mock] = {}

        module = "reconcile.openshift_namespace_labels"

        self.queries_patcher = patch("reconcile.queries")
        self.queries = self.queries_patcher.start()

        self.namespaces_patcher = patch(f"{module}.get_namespaces")
        self.namespaces = self.namespaces_patcher.start()
        self.namespaces.side_effect = self._get_namespaces

        vault_settings = AppInterfaceSettingsV1(vault=False)
        self.get_vault_settings_patcher = patch(
            f"{module}.get_app_interface_vault_settings"
        )
        self.get_vault_settings = self.get_vault_settings_patcher.start()
        self.get_vault_settings.side_effect = [vault_settings]

        self.create_secret_reader_patcher = patch(f"{module}.create_secret_reader")
        self.create_secret_reader = self.create_secret_reader_patcher.start()
        self.create_secret_reader.side_effect = [create_autospec(spec=SecretReaderBase)]

        self.oc_map = create_autospec(spec=OCMap)
        self.oc_map.clusters.side_effect = self._oc_map_clusters
        self.oc_map.get.side_effect = self._oc_map_get
        self.init_oc_map_patcher = patch(f"{module}.init_oc_map_from_namespaces")
        self.init_oc_map = self.init_oc_map_patcher.start()
        self.init_oc_map.side_effect = [self.oc_map]
        self.state_patcher = patch(f"{module}.init_state")
        self.state = self.state_patcher.start().return_value
        self.state.ls.side_effect = self._state_ls
        self.state.get.side_effect = self._state_get
        self.state.add.side_effect = self._state_add

    def tearDown(self) -> None:
        """cleanup patches created in self.setUp"""
        self.init_oc_map_patcher.stop()
        self.queries_patcher.stop()
        self.state_patcher.stop()
        self.create_secret_reader_patcher.stop()
        self.namespaces_patcher.stop()

    def test_no_change(self) -> None:
        """No label change: nothing should be done"""
        self.test_ns = [
            NS(c1, "namespace", k1v1, k1, k1v1),
        ]
        run_integration()
        self.state.add.assert_not_called()
        for oc in self.oc_clients.values():
            oc.label.assert_not_called()

    def test_update(self) -> None:
        """single label value change"""
        self.test_ns = [
            NS(c1, "namespace", k1v1, k1, k1v2),
        ]
        run_integration()
        # no change in the managed key store: we have the same keys than before
        self.state.add.assert_not_called()
        oc = self.oc_clients[c1]
        oc.label.assert_called_once_with(
            None, "Namespace", "namespace", k1v2, overwrite=True
        )

    def test_add(self) -> None:
        """addition of a label"""
        self.test_ns = [
            NS(c1, "namespace", k1v1, k1, k1v1_k2v2),
        ]
        run_integration()
        self.state.add.assert_called_once_with(
            state_key(c1, "namespace"), k1_k2, force=True
        )
        oc = self.oc_clients[c1]
        oc.label.assert_called_once_with(
            None, "Namespace", "namespace", k2v2, overwrite=True
        )

    def test_add_from_none(self) -> None:
        """addition of a label from none on the current namespace"""
        self.test_ns = [
            NS(c1, "namespace", {}, None, k1v1),
        ]
        run_integration()
        self.state.add.assert_called_once_with(
            state_key(c1, "namespace"), k1, force=True
        )
        oc = self.oc_clients[c1]
        oc.label.assert_called_once_with(
            None, "Namespace", "namespace", k1v1, overwrite=True
        )

    def test_remove_step1(self) -> None:
        """removal of a label step 1: remove label"""
        self.test_ns = [
            NS(c1, "namespace", k1v1_k2v2, k1_k2, k1v1),
        ]
        run_integration()
        self.state.add.assert_not_called()
        oc = self.oc_clients[c1]
        oc.label.assert_called_once_with(
            None, "Namespace", "namespace", {"k2": None}, overwrite=True
        )

    def test_remove_step2(self) -> None:
        """removal of a label step 2: remove key from managed state"""
        self.test_ns = [
            NS(c1, "namespace", k1v1, k1_k2, k1v1),
        ]
        run_integration()
        self.state.add.assert_called_once_with(
            state_key(c1, "namespace"), k1, force=True
        )
        oc = self.oc_clients[c1]
        oc.label.assert_not_called()

    def test_remove_add_modify_step1(self) -> None:
        """Remove, add and modify labels all at once, step 1 (removals are in
        two steps)"""
        self.test_ns = [
            NS(c1, "namespace", k1v1_k2v2, k1_k2, k2v3_k3v3),
        ]
        run_integration()
        self.state.add.assert_called_once_with(
            state_key(c1, "namespace"), k1_k2_k3, force=True
        )
        oc = self.oc_clients[c1]
        labels = {"k1": None, "k2": "v3", "k3": "v3"}
        oc.label.assert_called_once_with(
            None, "Namespace", "namespace", labels, overwrite=True
        )

    def test_remove_add_modify_step2(self) -> None:
        """Remove, add and modify labels all at once, step 2 (removals are in
        two steps)"""
        self.test_ns = [
            NS(c1, "namespace", k2v3_k3v3, k1_k2_k3, k2v3_k3v3),
        ]
        run_integration()
        self.state.add.assert_called_once_with(
            state_key(c1, "namespace"), k2_k3, force=True
        )
        oc = self.oc_clients[c1]
        oc.label.assert_not_called()

    def test_namespace_not_exists(self) -> None:
        """namespace does not exist (yet)"""
        self.test_ns = [
            NS(c1, "namespace", None, None, k1v1, exists=False),
        ]
        run_integration()
        self.state.add.assert_not_called()
        self.assertNotIn(c1, self.oc_clients.keys())

    def test_duplicate_namespace(self) -> None:
        """Namespace declared several times in a single cluster: ignored"""
        self.test_ns = [
            NS(c1, "namespace", k1v1, k1, k1v1),
            NS(c1, "namespace", k1v1, k1, k2v2),
            NS(c1, "namespace", k1v1, k1, k1v2),
        ]
        run_integration()
        self.state.add.assert_not_called()
        for oc in self.oc_clients.values():
            oc.label.assert_not_called()

    def test_multi_cluster(self) -> None:
        """Namespace declared in several clusters. All get updated"""
        self.test_ns = [
            NS(c1, "namespace", k1v1, k1, k1v1_k2v2),
            NS(c2, "namespace", k1v1, k1, k1v1_k2v2),
        ]
        run_integration()
        self.assertEqual(self.state.add.call_count, 2)
        calls = [
            call(state_key(c1, "namespace"), k1_k2, force=True),
            call(state_key(c2, "namespace"), k1_k2, force=True),
        ]
        self.state.add.assert_has_calls(calls)

        self.assertIn(c1, self.oc_clients)
        self.assertIn(c2, self.oc_clients)
        for oc in self.oc_clients.values():
            oc.label.assert_called_once_with(
                None, "Namespace", "namespace", k2v2, overwrite=True
            )

    def test_dry_run(self) -> None:
        """Ensures nothing is done in dry_run mode"""
        self.test_ns = [
            NS(c1, "namespace", k1v1_k2v2, k1_k2, k2v3_k3v3),
        ]
        run_integration(dry_run=True)
        self.state.add.assert_not_called()
        oc = self.oc_clients[c1]
        oc.label.assert_not_called()

    def test_no_init_projects(self) -> None:
        """OCMap must not initialize projects: the fetched projects set is
        unused in this integration and its init costs a full project-list
        API call plus an API-discovery call per cluster"""
        self.test_ns = [
            NS(c1, "namespace", k1v1, k1, k1v1),
        ]
        run_integration()
        kwargs = self.init_oc_map.call_args.kwargs
        self.assertEqual(self.init_oc_map.call_count, 1)
        self.assertNotIn("init_projects", kwargs)
        self.assertEqual(
            openshift_namespace_labels.QONTRACT_INTEGRATION, kwargs["integration"]
        )


class TestGetManaged(TestCase):
    """get_managed() reads the managed state per namespace. Missing desired
    state or a missing state key registers nothing, a state entry registers
    the managed labels - threaded across the pool."""

    def test_get_managed(self) -> None:
        m = openshift_namespace_labels
        desired: dict[str, str | None] = dict(k1v1)
        inv = m.LabelInventory()
        inv.set(cluster=c1, namespace="ns-with-state", type=m.DESIRED, labels=desired)
        inv.set(cluster=c1, namespace="ns-no-state", type=m.DESIRED, labels=desired)
        inv.set(cluster=c2, namespace="ns-not-desired", type=m.CURRENT, labels={})

        state = Mock()
        key_with_state = state_key(c1, "ns-with-state")
        state.ls.return_value = [f"/{key_with_state}"]
        state.get.side_effect = lambda key, default: (
            ["k1"] if key == key_with_state else default
        )

        m.get_managed(inv, state, thread_pool_size=2)

        self.assertEqual(inv.get(c1, "ns-with-state", m.MANAGED), ["k1"])
        self.assertIsNone(inv.get(c1, "ns-no-state", m.MANAGED))
        self.assertIsNone(inv.get(c2, "ns-not-desired", m.MANAGED))
        state.get.assert_called_once_with(key_with_state, [])


def test_early_exit_desired_state(monkeypatch: Any) -> None:
    namespace = load_namespace("namespace.yml")

    def _ns(cluster: str, name: str, labels: Any) -> Any:
        ns = namespace.model_copy(deep=True)
        ns.name = name
        ns.cluster.name = cluster
        ns.labels = labels
        return ns

    namespaces = [
        _ns("c1", "ns1", {"l": "v"}),
        _ns("c1", "ns-no-labels", None),
        _ns("c2", "ns2", {"l": "v"}),
    ]
    monkeypatch.setattr(
        openshift_namespace_labels, "get_gql_namespaces_in_shard", lambda: namespaces
    )

    state = openshift_namespace_labels.early_exit_desired_state()

    assert set(state["state"]) == {"c1", "c2"}
    assert state["state"]["c1"]["shard"] == "c1"
    assert state == openshift_namespace_labels.early_exit_desired_state()


def test_early_exit_desired_state_changes_on_label_change(
    monkeypatch: Any,
) -> None:
    namespace = load_namespace("namespace.yml")
    namespace.labels = {"l": "v"}
    monkeypatch.setattr(
        openshift_namespace_labels, "get_gql_namespaces_in_shard", lambda: [namespace]
    )
    before = openshift_namespace_labels.early_exit_desired_state()

    namespace.labels = {"l": "changed"}
    after = openshift_namespace_labels.early_exit_desired_state()

    cluster = next(iter(before["state"]))
    assert before["state"][cluster]["hash"] != after["state"][cluster]["hash"]


def test_desired_state_shard_config() -> None:
    config = openshift_namespace_labels.desired_state_shard_config()
    assert config.shard_arg_name == "cluster_name"
    assert config.shard_arg_is_collection
    assert config.shard_path_selectors == {"state.*.shard"}


def test_run_filters_namespaces_by_cluster(
    monkeypatch: Any, gql_class_factory: Any
) -> None:
    """a shard run only passes namespaces of the affected clusters to the
    OC map"""
    namespace = load_namespace("namespace.yml")
    namespace.labels = {"l": "v"}

    def _ns(cluster: str, name: str) -> Any:
        ns = namespace.model_copy(deep=True)
        ns.name = name
        ns.cluster.name = cluster
        return ns

    namespaces = [_ns("c1", "namespace"), _ns("c2", "namespace")]
    monkeypatch.setattr(
        openshift_namespace_labels, "get_gql_namespaces_in_shard", lambda: namespaces
    )
    monkeypatch.setattr(
        openshift_namespace_labels,
        "get_app_interface_vault_settings",
        lambda: Mock(vault=False),
    )
    monkeypatch.setattr(
        openshift_namespace_labels, "create_secret_reader", lambda **kwargs: None
    )
    init_oc_map = Mock(
        return_value=Mock(
            clusters=lambda: {"c1", "c2"},
            cleanup=lambda: None,
        )
    )
    monkeypatch.setattr(
        openshift_namespace_labels, "init_oc_map_from_namespaces", init_oc_map
    )
    monkeypatch.setattr(
        openshift_namespace_labels,
        "init_state",
        lambda integration, thread_pool_size: Mock(ls=list, cleanup=lambda: None),
    )
    monkeypatch.setattr(openshift_namespace_labels, "get_current", lambda *a, **k: None)
    monkeypatch.setattr(openshift_namespace_labels, "realize", lambda *a, **k: None)

    openshift_namespace_labels.run(
        dry_run=True,
        raise_errors=False,
        cluster_name=["c2"],
    )

    passed_namespaces = init_oc_map.call_args.kwargs["namespaces"]
    assert {ns.cluster.name for ns in passed_namespaces} == {"c2"}
