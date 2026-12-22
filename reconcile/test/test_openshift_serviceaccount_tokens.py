from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import call, create_autospec

import pytest

from reconcile.gql_definitions.openshift_serviceaccount_tokens.tokens import NamespaceV1
from reconcile.openshift_serviceaccount_tokens import (
    QONTRACT_INTEGRATION,
    canonicalize_namespaces,
    construct_sa_token_oc_resource,
    early_exit_desired_state,
    fetch_desired_state,
    get_namespaces_with_serviceaccount_tokens,
    get_tokens_for_service_account,
    service_account_token_request,
    write_outputs_to_vault,
)
from reconcile.test.fixtures import Fixtures
from reconcile.utils.oc import OC_Map, OCCli
from reconcile.utils.openshift_resource import ResourceInventory
from reconcile.utils.vault import VaultClient

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from pytest_mock import MockerFixture


@pytest.fixture
def fx() -> Fixtures:
    return Fixtures("openshift_serviceaccount_tokens")


@pytest.fixture
def query_func(
    data_factory: Callable[[type[NamespaceV1], Mapping[str, Any]], Mapping[str, Any]],
    fx: Fixtures,
) -> Callable:
    def q(*args: Any, **kwargs: Any) -> dict:
        return {
            "namespaces": [
                data_factory(NamespaceV1, item)
                for item in fx.get_anymarkup("namespaces.yml")["namespaces"]
            ]
        }

    return q


@pytest.fixture
def namespaces(query_func: Callable) -> list[NamespaceV1]:
    return get_namespaces_with_serviceaccount_tokens(query_func)


@pytest.fixture
def ri(namespaces: list[NamespaceV1]) -> ResourceInventory:
    ri_ = ResourceInventory()
    ri_.initialize_resource_type(
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
    )
    ri_.initialize_resource_type(
        cluster="another-cluster",
        namespace="platform-changelog-stage",
        resource_type="Secret",
    )
    ri_.initialize_resource_type(
        cluster="another-cluster",
        namespace="with-openshift-serviceaccount-tokens",
        resource_type="Secret",
    )
    for ns in namespaces:
        ri_.initialize_resource_type(
            cluster=ns.cluster.name, namespace=ns.name, resource_type="Secret"
        )
    return ri_


def test_openshift_serviceaccount_tokens__construct_sa_token_oc_resource() -> None:
    qr = construct_sa_token_oc_resource("foobar", "token")
    assert qr.body == {
        "apiVersion": "v1",
        "data": {"token": "token"},
        "kind": "Secret",
        "metadata": {"name": "foobar"},
        "type": "Opaque",
    }


def test_openshift_serviceaccount_tokens__get_tokens_for_service_account() -> None:
    foobar_secret = {
        "metadata": {
            "annotations": {"kubernetes.io/service-account.name": "foobar-account"}
        },
        "type": "kubernetes.io/service-account-token",
    }
    assert get_tokens_for_service_account(
        service_account="foobar-account",
        tokens=[
            foobar_secret,
            {
                "metadata": {
                    "annotations": {
                        "kubernetes.io/service-account.name": "just-another-account"
                    }
                },
                "type": "kubernetes.io/service-account-token",
            },
            foobar_secret,
            {
                "metadata": {"annotations": {"whatever": "foobar-account"}},
                "type": "not-a-service-account-token",
            },
        ],
    ) == [foobar_secret, foobar_secret]


def test_openshift_serviceaccount_tokens__write_outputs_to_vault(
    mocker: MockerFixture, ri: ResourceInventory
) -> None:
    vault_client = mocker.create_autospec(VaultClient)

    ri.add_desired(
        cluster="cluster",
        namespace="namespace",
        resource_type="Secret",
        name="name",
        value=construct_sa_token_oc_resource("name", "token"),
    )
    write_outputs_to_vault(vault_client, "path/to/secrets", ri)
    assert vault_client.write.call_count == 2
    vault_client.write.assert_has_calls([
        call({
            "path": "path/to/secrets/openshift-serviceaccount-tokens/cluster/namespace/name",
            "data": {"token": "token"},
        }),
        call({
            "path": "path/to/secrets/openshift-serviceaccount-tokens/shared-resources/name",
            "data": {"token": "token"},
        }),
    ])


def test_openshift_serviceaccount_tokens__write_outputs_to_vault_with_service_account_token_request(
    ri: ResourceInventory,
) -> None:
    vault_client = create_autospec(VaultClient)
    ri.add_desired_resource(
        cluster="cluster",
        namespace="namespace",
        resource=service_account_token_request("grafana"),
    )

    write_outputs_to_vault(vault_client, "path/to/secrets", ri)

    vault_client.write.assert_not_called()


def test_openshift_serviceaccount_tokens__get_namespaces_with_serviceaccount_tokens(
    namespaces: list[NamespaceV1],
) -> None:
    assert len(namespaces) == 3
    assert namespaces[0].name == "with-openshift-serviceaccount-tokens"
    assert namespaces[1].name == "with-shared-resources"
    assert (
        namespaces[2].name
        == "with-openshift-serviceaccount-tokens-and-shared-resources"
    )


def test_openshift_serviceaccount_tokens__canonicalize_namespaces(
    namespaces: list[NamespaceV1],
) -> None:
    nss = canonicalize_namespaces(namespaces)
    # sort by number of tokens and namespace name
    nss.sort(key=lambda n: f"{len(n.openshift_service_account_tokens or [])}-{n.name}")
    assert len(nss) == 6

    # added via remote service account token
    assert nss[0].name == "observability"
    assert nss[0].openshift_service_account_tokens is None
    assert nss[1].name == "platform-changelog-stage"
    assert nss[1].openshift_service_account_tokens is None
    assert nss[2].name == "with-openshift-serviceaccount-tokens"
    assert nss[2].openshift_service_account_tokens is None

    # namespace with tokens or shared resources defined
    assert nss[3].name == "with-shared-resources"
    assert nss[3].cluster.name == "cluster"
    assert len(nss[3].openshift_service_account_tokens or []) == 1

    assert nss[4].name == "with-openshift-serviceaccount-tokens"
    assert len(nss[4].openshift_service_account_tokens or []) == 2

    assert nss[5].name == "with-openshift-serviceaccount-tokens-and-shared-resources"
    assert len(nss[5].openshift_service_account_tokens or []) == 2


def test_openshift_serviceaccount_tokens__fetch_desired_state(
    mocker: MockerFixture, namespaces: list[NamespaceV1], ri: ResourceInventory
) -> None:
    grafana_secret = {
        "metadata": {
            "name": "grafana-secret",
            "annotations": {"kubernetes.io/service-account.name": "grafana"},
        },
        "type": "kubernetes.io/service-account-token",
        "data": {"token": "super-secret-token"},
    }

    oc_map = mocker.create_autospec(OC_Map)
    oc = mocker.create_autospec(OCCli)
    oc_map.get.return_value = oc
    oc.get_items.return_value = [
        grafana_secret,
        {
            "metadata": {
                "name": "just-another-account-secret",
                "annotations": {
                    "kubernetes.io/service-account.name": "just-another-account"
                },
            },
            "type": "kubernetes.io/service-account-token",
        },
        grafana_secret,
        {
            "metadata": {
                "name": "just-something-different",
                "annotations": {"whatever": "grafana"},
            },
            "type": "not-a-service-account-token",
        },
    ]
    fetch_desired_state(
        namespaces=namespaces,
        ri=ri,
        oc_map=oc_map,
    )
    assert (
        len(
            ri._clusters["cluster"]["with-openshift-serviceaccount-tokens"]["Secret"][
                "desired"
            ].keys()
        )
        == 2
    )
    assert (
        len(
            ri._clusters["cluster"][
                "with-openshift-serviceaccount-tokens-and-shared-resources"
            ]["Secret"]["desired"].keys()
        )
        == 1
    )
    assert (
        "another-cluster-with-openshift-serviceaccount-tokens-grafana"
        in ri._clusters["cluster"]["with-openshift-serviceaccount-tokens"]["Secret"][
            "desired"
        ]
    )


def test_openshift_serviceaccount_tokens__fetch_desired_state_create_token(
    mocker: MockerFixture, namespaces: list[NamespaceV1], ri: ResourceInventory
) -> None:
    oc_map = mocker.create_autospec(OC_Map)
    oc = mocker.create_autospec(OCCli)
    oc_map.get.return_value = oc
    oc.get_items.return_value = []

    fetch_desired_state(
        namespaces=[namespaces[0]],
        ri=ri,
        oc_map=oc_map,
    )

    assert (
        len(
            ri._clusters["cluster"]["with-openshift-serviceaccount-tokens"]["Secret"][
                "desired"
            ].keys()
        )
        == 1
    )
    r = next(
        iter(
            ri._clusters["cluster"]["with-openshift-serviceaccount-tokens"]["Secret"][
                "desired"
            ].values()
        )
    )
    assert r.body["type"] == "kubernetes.io/service-account-token"


def test_openshift_serviceaccount_tokens__service_account_token_request() -> None:
    resource = service_account_token_request("grafana")
    assert resource.name.startswith("grafana-")
    assert resource.body["type"] == "kubernetes.io/service-account-token"
    assert resource.kind == "Secret"
    assert resource.integration != QONTRACT_INTEGRATION


def test_openshift_serviceaccount_tokens__early_exit_desired_state(
    query_func: Callable,
) -> None:
    state = early_exit_desired_state(query_func=query_func)

    assert state["state"]["cluster"]["shard"] == "cluster"
    assert state == early_exit_desired_state(query_func=query_func)


def test_openshift_serviceaccount_tokens__early_exit_desired_state_changes_with_tokens(
    query_func: Callable,
) -> None:
    before = early_exit_desired_state(query_func=query_func)

    changed_value = {"namespaces": query_func()["namespaces"][:1]}
    after = early_exit_desired_state(query_func=lambda *a, **k: changed_value)

    assert before["state"]["cluster"]["hash"] != after["state"]["cluster"]["hash"]


def test_openshift_serviceaccount_tokens__run_filters_namespaces_by_cluster(
    mocker: MockerFixture,
    query_func: Callable,
) -> None:
    from reconcile.openshift_serviceaccount_tokens import run

    gql_api = mocker.patch("reconcile.openshift_serviceaccount_tokens.gql.get_api")
    gql_api.return_value.query = query_func
    fetch_current_state = mocker.patch(
        "reconcile.openshift_serviceaccount_tokens.ob.fetch_current_state"
    )
    mocker.patch("reconcile.openshift_serviceaccount_tokens.ob.realize_data")
    fetch_desired_state = mocker.patch(
        "reconcile.openshift_serviceaccount_tokens.fetch_desired_state"
    )
    ri = mocker.MagicMock()
    ri.has_error_registered.return_value = False
    fetch_current_state.return_value = (ri, mocker.MagicMock())

    # shard run for a cluster without any token definitions
    run(dry_run=True, thread_pool_size=1, cluster_name=["unknown-cluster"])

    passed_namespaces = fetch_current_state.call_args.kwargs["namespaces"]
    assert passed_namespaces == []
    # full run passes all namespaces
    run(dry_run=True, thread_pool_size=1)
    assert fetch_desired_state.called
    passed_namespaces = fetch_current_state.call_args.kwargs["namespaces"]
    assert passed_namespaces != []
