from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from pydantic import BaseModel
from qontract_utils.differ import (
    DiffPair,
    DiffResult,
)
from sretoolbox.utils.datatransformation import deep_merge

import reconcile.openshift_base as sut
import reconcile.utils.openshift_resource as resource
from reconcile.test.fixtures import Fixtures
from reconcile.utils import oc
from reconcile.utils.semver_helper import make_semver

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from unittest.mock import MagicMock

    from pytest_mock import MockerFixture

fxt = Fixtures("namespaces")


TEST_INT = "test_openshift_resources"
TEST_INT_VER = make_semver(1, 9, 2)


@pytest.mark.parametrize(
    ("user_key", "github_username", "expected"),
    [
        ("org_username", "alice-gh", "alice"),
        ("github_username", "alice-gh", "alice-gh"),
        ("github_username", None, None),
    ],
)
def test_shared_user_identity_lookup(
    user_key: str, github_username: str | None, expected: str | None
) -> None:
    from reconcile.openshift_bindings.models import BindingUser

    assert (
        sut.get_user_identity(
            BindingUser(org_username="alice", github_username=github_username), user_key
        )
        == expected
    )


def test_shared_user_identity_lookup_rejects_unknown_keys() -> None:
    from reconcile.openshift_bindings.models import BindingUser

    with pytest.raises(ValueError, match="Unsupported OpenShift user key"):
        sut.get_user_identity(BindingUser(org_username="alice"), "future_username")


def test_authentication_lookup_rejects_new_auth_methods() -> None:
    with pytest.raises(NotImplementedError, match="auth service not implemented"):
        sut.determine_user_keys_for_access("cluster", [{"service": "future-auth"}])


def build_resource(kind: str, api_version: str, name: str) -> dict[str, Any]:
    return {
        "kind": kind,
        "apiVersion": api_version,
        "metadata": {
            "name": name,
        },
    }


@pytest.fixture
def resource_inventory() -> resource.ResourceInventory:
    return resource.ResourceInventory()


@pytest.fixture
def namespaces() -> list[dict[str, Any]]:
    return [fxt.get_anymarkup("valid-ns.yml")]


@pytest.fixture
def oc_cs1(mocker: MockerFixture) -> oc.OCClient:
    def mock_get_api_resource(kind: str) -> oc.OCCliApiResource:
        if kind.startswith("ClusterRoleBinding"):
            return oc.OCCliApiResource(
                kind="ClusterRoleBinding",
                group="rbac.authorization.k8s.io",
                api_version="v1",
                namespaced=False,
            )
        return oc.OCCliApiResource(
            kind="Template",
            group="template.openshift.io",
            api_version="v1",
            namespaced=True,
        )

    m = mocker.patch("reconcile.utils.oc.OCNative", autospec=True)
    m.get_api_resource = mock_get_api_resource

    return m


@pytest.fixture
def oc_map(mocker: MockerFixture, oc_cs1: oc.OCNative) -> oc.OC_Map:
    def get_cluster(
        cluster: str, privileged: bool = False
    ) -> oc.OCCli | tuple[oc.OCLogMsg]:
        if cluster == "cs1":
            return oc_cs1

        return (
            oc.OCLogMsg(
                log_level=logging.DEBUG, message=f"[{cluster}] cluster skipped"
            ),
        )

    oc_map_mock = mocker.patch("reconcile.utils.oc.OC_Map", autospec=True).return_value
    oc_map_mock.get_cluster.side_effect = get_cluster
    return oc_map_mock


#
# init_specs_to_fetch tests
#


def test_only_cluster_or_namespace(
    resource_inventory: resource.ResourceInventory, oc_map: oc.OC_Map
) -> None:
    with pytest.raises(KeyError):
        sut.init_specs_to_fetch(
            ri=resource_inventory,
            oc_map=oc_map,
            namespaces=[{"foo": "bar"}],
            clusters=[{"name": "cs1"}],
        )


def test_no_cluster_or_namespace(
    resource_inventory: resource.ResourceInventory, oc_map: oc.OC_Map
) -> None:
    with pytest.raises(KeyError):
        sut.init_specs_to_fetch(
            ri=resource_inventory, oc_map=oc_map, namespaces=None, clusters=None
        )


def test_namespaces_managed_types(
    resource_inventory: resource.ResourceInventory,
    oc_map: oc.OC_Map,
    oc_cs1: oc.OCNative,
) -> None:
    namespace = yaml.safe_load(
        """
        name: ns1
        cluster:
          name: cs1
        managedResourceTypes:
        - Template
        managedResourceNames:
        - resource: Template
          resourceNames:
          - tp1
          - tp2
        openshiftResources:
        - provider: resource
          path: /some/path.yml
        """
    )
    expected: list[sut.StateSpec] = [
        sut.CurrentStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            kind="Template",
            resource_names=["tp1", "tp2"],
        ),
        sut.DesiredStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            resource={"provider": "resource", "path": "/some/path.yml"},
            parent=namespace,
            privileged=False,
        ),
    ]

    rs = sut.init_specs_to_fetch(
        resource_inventory,
        oc_map,
        namespaces=[namespace],
    )
    assert rs == expected


def test_namespaces_managed_types_with_resoruce_type_overrides(
    resource_inventory: resource.ResourceInventory,
    oc_map: oc.OC_Map,
    oc_cs1: oc.OCNative,
) -> None:
    namespace = yaml.safe_load(
        """
        name: ns1
        cluster:
          name: cs1
        managedResourceTypes:
        - Template
        managedResourceNames:
        - resource: Template
          resourceNames:
          - tp1
          - tp2
        managedResourceTypeOverrides:
        - resource: Template
          "override": "Template.something.something"
        openshiftResources:
        - provider: resource
          path: /some/path.yml
        """
    )
    expected: list[sut.StateSpec] = [
        sut.CurrentStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            kind="Template.something.something",
            resource_names=["tp1", "tp2"],
        ),
        sut.DesiredStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            resource={"provider": "resource", "path": "/some/path.yml"},
            parent=namespace,
            privileged=False,
        ),
    ]
    rs = sut.init_specs_to_fetch(
        resource_inventory,
        oc_map,
        namespaces=[namespace],
    )

    assert rs == expected


def test_namespaces_managed_types_no_managed_resource_names(
    resource_inventory: resource.ResourceInventory,
    oc_map: oc.OC_Map,
    oc_cs1: oc.OCNative,
) -> None:
    namespace = yaml.safe_load(
        """
        name: ns1
        cluster:
          name: cs1
        managedResourceTypes:
        - Template
        openshiftResources:
        - provider: resource
          path: /some/path.yml
        """
    )
    expected: list[sut.StateSpec] = [
        sut.CurrentStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            kind="Template",
            resource_names=None,
        ),
        sut.DesiredStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            resource={"provider": "resource", "path": "/some/path.yml"},
            parent=namespace,
            privileged=False,
        ),
    ]
    rs = sut.init_specs_to_fetch(
        resource_inventory,
        oc_map,
        namespaces=[namespace],
    )
    assert rs == expected


def test_namespaces_no_managed_resource_types(
    resource_inventory: resource.ResourceInventory,
    oc_map: oc.OC_Map,
) -> None:
    namespace = yaml.safe_load(
        """
        name: ns1
        cluster:
          name: cs1
        openshiftResources:
        - provider: resource
          path: /some/path.yml
        """
    )
    rs = sut.init_specs_to_fetch(
        resource_inventory,
        oc_map,
        namespaces=[namespace],
    )

    assert not rs


def test_namespaces_resources_names_for_unmanaged_type(
    resource_inventory: resource.ResourceInventory,
    oc_map: oc.OC_Map,
) -> None:
    namespace = yaml.safe_load(
        """
        name: ns1
        cluster:
          name: cs1
        managedResourceTypes:
        - Template
        managedResourceNames:
        - resource: Template
          resourceNames:
          - tp1
          - tp2
        - resource: Secret
          resourceNames:
          - s1
          - s2
        openshiftResources:
        - provider: resource
          path: /some/path.yml
        """
    )

    with pytest.raises(KeyError):
        sut.init_specs_to_fetch(
            resource_inventory,
            oc_map,
            namespaces=[namespace],
        )


def test_namespaces_type_override_for_unmanaged_type(
    resource_inventory: resource.ResourceInventory,
    oc_map: oc.OC_Map,
) -> None:
    namespace = yaml.safe_load(
        """
        name: ns1
        cluster:
          name: cs1
        managedResourceTypes:
        - Template
        managedResourceTypeOverrides:
        - resource: UnmanagedType
          override: UnmanagedType.unmanagedapi
        openshiftResources:
        - provider: resource
          path: /some/path.yml
        """
    )
    with pytest.raises(KeyError):
        sut.init_specs_to_fetch(resource_inventory, oc_map, namespaces=[namespace])


def test_namespaces_override_managed_type(
    resource_inventory: resource.ResourceInventory,
    oc_map: oc.OC_Map,
    oc_cs1: oc.OCNative,
) -> None:
    """
    test that the override_managed_types parameter for init_specs_to_fetch takes
    precedence over what might be defined on the namespace. this is relevant for
    integrations that specifically handle only a subset of types e.g. terraform-resources
    only managing Secrets
    """
    namespace = yaml.safe_load(
        """
        name: ns1
        cluster:
          name: cs1
        managedResourceTypes:
        - Template
        managedResourceNames:
        - resource: Template
          resourceNames:
          - tp1
          - tp2
        openshiftResources:
        - provider: resource
          path: /some/path.yml
        """
    )
    expected: list[sut.StateSpec] = [
        sut.CurrentStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            kind="LimitRanges",
            resource_names=None,
        ),
        sut.DesiredStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            resource={"provider": "resource", "path": "/some/path.yml"},
            parent=namespace,
            privileged=False,
        ),
    ]

    rs = sut.init_specs_to_fetch(
        resource_inventory,
        oc_map=oc_map,
        namespaces=[namespace],
        override_managed_types=["LimitRanges"],
    )
    assert rs == expected

    registrations = list(resource_inventory)
    # make sure only the override_managed_type LimitRange is present
    # and not the Template from the namespace
    assert len(registrations) == 1
    cluster, ns, kind, _ = registrations[0]
    assert (cluster, ns, kind) == ("cs1", "ns1", "LimitRanges")


def test_namespaces_managed_fully_qualified_types(
    resource_inventory: resource.ResourceInventory,
    oc_map: oc.OC_Map,
    oc_cs1: oc.OCNative,
) -> None:
    namespace = yaml.safe_load(
        """
        name: ns1
        cluster:
          name: cs1
        managedResourceTypes:
        - Template.template.openshift.io
        openshiftResources:
        - provider: resource
          path: /some/path.yml
        """
    )
    expected: list[sut.StateSpec] = [
        sut.CurrentStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            kind="Template.template.openshift.io",
            resource_names=None,
        ),
        sut.DesiredStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            resource={"provider": "resource", "path": "/some/path.yml"},
            parent=namespace,
            privileged=False,
        ),
    ]

    rs = sut.init_specs_to_fetch(
        resource_inventory,
        oc_map,
        namespaces=[namespace],
    )
    assert rs == expected


def test_namespaces_managed_fully_qualified_types_with_resource_names(
    resource_inventory: resource.ResourceInventory,
    oc_map: oc.OC_Map,
    oc_cs1: oc.OCNative,
) -> None:
    namespace = yaml.safe_load(
        """
        name: ns1
        cluster:
          name: cs1
        managedResourceTypes:
        - Template.template.openshift.io
        managedResourceNames:
        - resource: Template.template.openshift.io
          resourceNames:
          - n1
          - n2
        openshiftResources:
        - provider: resource
          path: /some/path.yml
        """
    )
    expected: list[sut.StateSpec] = [
        sut.CurrentStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            kind="Template.template.openshift.io",
            resource_names=["n1", "n2"],
        ),
        sut.DesiredStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            resource={"provider": "resource", "path": "/some/path.yml"},
            parent=namespace,
            privileged=False,
        ),
    ]

    rs = sut.init_specs_to_fetch(
        resource_inventory,
        oc_map,
        namespaces=[namespace],
    )
    assert rs == expected


def test_namespaces_managed_mixed_qualified_types_with_resource_names(
    resource_inventory: resource.ResourceInventory,
    oc_map: oc.OC_Map,
    oc_cs1: oc.OCNative,
) -> None:
    namespace = yaml.safe_load(
        """
        name: ns1
        cluster:
          name: cs1
        managedResourceTypes:
        - Template.template.openshift.io
        - Deployment
        managedResourceNames:
        - resource: Template.template.openshift.io
          resourceNames:
          - fname
        - resource: Deployment
          resourceNames:
          - name
        openshiftResources:
        - provider: resource
          path: /some/path.yml
        """
    )
    expected: list[sut.StateSpec] = [
        sut.CurrentStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            kind="Template.template.openshift.io",
            resource_names=["fname"],
        ),
        sut.CurrentStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            kind="Deployment",
            resource_names=["name"],
        ),
        sut.DesiredStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            resource={"provider": "resource", "path": "/some/path.yml"},
            parent=namespace,
            privileged=False,
        ),
    ]

    rs = sut.init_specs_to_fetch(
        resource_inventory,
        oc_map,
        namespaces=[namespace],
    )

    assert len(expected) == len(rs)
    for e in expected:
        assert e in rs


def test_namespaces_managed_resources_cluster_scoped_resource(
    resource_inventory: resource.ResourceInventory,
    oc_map: oc.OC_Map,
    oc_cs1: oc.OCNative,
) -> None:
    namespace = yaml.safe_load(
        """
        name: ns1
        cluster:
          name: cs1

        managedResourceTypes:
        - ClusterRoleBinding.rbac.authorization.k8s.io

        managedResourceNames:
        - resource: ClusterRoleBinding.rbac.authorization.k8s.io
          resourceNames:
          - resource1
          - resource2

        openshiftResources:
        - provider: resource
          path: /some/path.yml
        """
    )

    expected: list[sut.StateSpec] = [
        sut.CurrentStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            kind="ClusterRoleBinding.rbac.authorization.k8s.io",
            resource_names=["resource1", "resource2"],
        ),
        sut.DesiredStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            resource={"provider": "resource", "path": "/some/path.yml"},
            parent=namespace,
            privileged=False,
        ),
    ]

    rs = sut.init_specs_to_fetch(
        resource_inventory,
        oc_map,
        namespaces=[namespace],
    )

    assert len(expected) == len(rs)
    for e in expected:
        assert e in rs


def test_namespaces_managed_resources_cluster_scoped_resource_no_managed_resource_names(
    resource_inventory: resource.ResourceInventory, oc_map: oc.OC_Map
) -> None:
    namespace = yaml.safe_load(
        """
        name: ns1
        cluster:
          name: cs1

        managedResourceTypes:
        - ClusterRoleBinding.rbac.authorization.k8s.io

        openshiftResources:
        - provider: resource
          path: /some/path.yml
        """
    )

    sut.init_specs_to_fetch(
        resource_inventory,
        oc_map,
        namespaces=[namespace],
        cluster_scope_resource_validation=True,
    )
    assert resource_inventory.has_error_registered()


def test_namespaces_managed_resources_cluster_scoped_resource_validation_disabled(
    resource_inventory: resource.ResourceInventory,
    oc_map: oc.OC_Map,
    oc_cs1: oc.OCNative,
) -> None:
    namespace = yaml.safe_load(
        """
        name: ns1
        cluster:
          name: cs1

        managedResourceTypes:
        - ClusterRoleBinding.rbac.authorization.k8s.io

        openshiftResources:
        - provider: resource
          path: /some/path.yml
        """
    )

    expected: list[sut.StateSpec] = [
        sut.CurrentStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            kind="ClusterRoleBinding.rbac.authorization.k8s.io",
            resource_names=None,
        ),
        sut.DesiredStateSpec(
            oc=oc_cs1,
            cluster="cs1",
            namespace="ns1",
            resource={"provider": "resource", "path": "/some/path.yml"},
            parent=namespace,
            privileged=False,
        ),
    ]

    rs = sut.init_specs_to_fetch(
        resource_inventory,
        oc_map,
        namespaces=[namespace],
        cluster_scope_resource_validation=False,
    )

    assert len(expected) == len(rs)
    for e in expected:
        assert e in rs


#
# populate state tests
#


@pytest.fixture
def api_resources() -> dict[str, list[oc.OCCliApiResource]]:
    r1 = oc.OCCliApiResource(
        kind="Kind",
        group="fully.qualified",
        api_version="v1",
        namespaced=True,
    )
    r2 = oc.OCCliApiResource(
        kind="Kind",
        group="another.group",
        api_version="v1",
        namespaced=True,
    )
    return {"Kind": [r1, r2]}


def test_populate_current_state(
    api_resources: dict[str, list[oc.OCCliApiResource]],
    resource_inventory: resource.ResourceInventory,
    oc_cs1: oc.OCNative,
) -> None:
    """
    test that populate_current_state properly populates the resource inventory
    """
    # prepare client and resource inventory
    oc_cs1.init_api_resources = True
    oc_cs1.api_resources = api_resources
    oc_cs1.get_items = lambda kind, **kwargs: [  # type: ignore[method-assign]
        build_resource("Kind", "fully.qualified/v1", "name")
    ]
    resource_inventory.initialize_resource_type("cs1", "ns1", "Kind.fully.qualified")

    # process
    spec = sut.CurrentStateSpec(
        oc=oc_cs1,
        cluster="cs1",
        namespace="ns1",
        kind="Kind.fully.qualified",
        resource_names=["name"],
    )
    sut.populate_current_state(spec, resource_inventory, TEST_INT, TEST_INT_VER)

    # verify
    cluster, namespace, kind, data = next(iter(resource_inventory))
    assert (cluster, namespace, kind) == ("cs1", "ns1", "Kind.fully.qualified")
    assert data["current"]["name"] == resource.OpenshiftResource(
        build_resource("Kind", "fully.qualified/v1", "name"), TEST_INT, TEST_INT_VER
    )


def test_populate_current_state_unknown_kind(
    resource_inventory: resource.ResourceInventory, oc_cs1: MagicMock
) -> None:
    """
    test that a missing kind in the cluster is catched early on
    """
    oc_cs1.is_kind_supported.return_value = False

    spec = sut.CurrentStateSpec(
        oc=oc_cs1,
        cluster="cs1",
        namespace="ns1",
        kind="Kind.fully.qualified",
        resource_names=["name"],
    )
    sut.populate_current_state(spec, resource_inventory, TEST_INT, TEST_INT_VER)

    assert len(list(iter(resource_inventory))) == 0
    oc_cs1.get_items.assert_not_called()


def test_populate_current_state_resource_name_filtering(
    resource_inventory: resource.ResourceInventory,
    oc_cs1: MagicMock,
    mocker: MockerFixture,
) -> None:
    """
    test if the resource names are passed properly to the oc client when fetching items
    """
    spec = sut.CurrentStateSpec(
        oc=oc_cs1,
        cluster="cs1",
        namespace="ns1",
        kind="Kind.fully.qualified",
        resource_names=["name1", "name2"],
    )
    sut.populate_current_state(spec, resource_inventory, TEST_INT, TEST_INT_VER)

    oc_cs1.get_items.assert_called_with(
        "Kind.fully.qualified",
        namespace="ns1",
        resource_names=["name1", "name2"],
    )


#
# determine_user_keys_for_access tests
#


class OpenshiftBaseAuthService(BaseModel):
    service: str


class OpenshiftBaseCluster(BaseModel):
    name: str
    auth: list[OpenshiftBaseAuthService]


class OpenshiftBaseUser(BaseModel):
    org_username: str
    github_username: str


@pytest.mark.parametrize(
    "auth, expected",
    [
        # dicts
        ([{"service": "github-org"}], ["github_username"]),
        ([{"service": "github-org-team"}], ["github_username"]),
        ([{"service": "oidc"}], ["org_username"]),
        (
            [{"service": "oidc"}, {"service": "github-org-team"}],
            ["org_username", "github_username"],
        ),
        (
            [{"service": "github-org"}, {"service": "github-org-team"}],
            ["github_username"],
        ),
        # class
        ([OpenshiftBaseAuthService(service="github-org")], ["github_username"]),
        ([OpenshiftBaseAuthService(service="github-org-team")], ["github_username"]),
        ([OpenshiftBaseAuthService(service="oidc")], ["org_username"]),
        (
            [
                OpenshiftBaseAuthService(service="oidc"),
                OpenshiftBaseAuthService(service="github-org-team"),
            ],
            ["org_username", "github_username"],
        ),
        (
            [
                OpenshiftBaseAuthService(service="github-org"),
                OpenshiftBaseAuthService(service="github-org-team"),
            ],
            ["github_username"],
        ),
        # backward_compatibility
        ([], ["github_username"]),
    ],
)
def test_determine_user_keys_for_access(
    auth: Sequence[dict[str, str] | sut.HasService], expected: Sequence[str]
) -> None:
    assert sut.determine_user_keys_for_access("cluster-name", auth) == expected


def test_determine_user_keys_enforced_user_keys() -> None:
    assert sut.determine_user_keys_for_access(
        "cluster-name",
        [{"service": "github-org"}],
        enforced_user_keys=["my-enforced-key"],
    ) == ["my-enforced-key"]


def test_determine_user_keys_for_access_not_implemented() -> None:
    auth = {"service": "not-implemented"}
    with pytest.raises(NotImplementedError):
        sut.determine_user_keys_for_access("cluster-name", [auth])


def test_is_namespace_deleted_true() -> None:
    ns = {"delete": True}
    assert sut.is_namespace_deleted(ns) is True


def test_is_namespace_deleted_false() -> None:
    ns = {"delete": False}
    assert sut.is_namespace_deleted(ns) is False


def test_is_namespace_deleted_none() -> None:
    ns = {"delete": None}
    assert sut.is_namespace_deleted(ns) is False


def test_is_namespace_deleted_empty() -> None:
    assert sut.is_namespace_deleted({}) is False


@pytest.fixture
def apply_options() -> sut.ApplyOptions:
    options = sut.ApplyOptions(
        dry_run=True,
        no_dry_run_skip_compare=False,
        wait_for_namespace=True,
        recycle_pods=True,
        take_over=False,
        override_enable_deletion=False,
        caller="saas-test",
        all_callers=["saas-test"],
        privileged=False,
        enable_deletion=False,
    )
    return options


def build_openshift_resource(
    kind: str,
    api_version: str,
    name: str,
    extra_body: dict[str, Any] | None,
    integration: str = "",
    integration_version: str = "",
    error_details: str = "",
    caller_name: str = "",
) -> resource.OpenshiftResource:
    body = deep_merge(
        {
            "kind": kind,
            "apiVersion": api_version,
            "metadata": {"name": name},
        },
        extra_body or {},
    )
    return resource.OpenshiftResource(
        body=body,
        integration=integration,
        integration_version=integration_version,
        error_details=error_details,
        caller_name=caller_name,
        validate_k8s_object=False,
    )


def build_openshift_resource_1() -> resource.OpenshiftResource:
    spec = {"spec": {"test-attr": "test-value-1"}}
    return build_openshift_resource(
        kind="test-kind",
        api_version="v1",
        name="test-resource",
        extra_body=spec,
        caller_name="saas-test",
    )


def build_openshift_resource_2() -> resource.OpenshiftResource:
    spec = {"spec": {"test-attr": "test-value-2"}}
    return build_openshift_resource(
        kind="test-kind",
        api_version="v1",
        name="test-resource",
        extra_body=spec,
        caller_name="saas-test",
    )


def test_validate_resources_used_exist_skips_missing_namespace(
    resource_inventory: resource.ResourceInventory,
    oc_cs1: MagicMock,
) -> None:
    oc_cs1.get_resources_used_in_pod_spec.return_value = {
        "missing-secret": {"required-key"}
    }
    oc_cs1.project_exists.return_value = False

    sut._validate_resources_used_exist(
        resource_inventory,
        oc_cs1,
        {"containers": []},
        "cs1",
        "ns1",
        "Deployment",
        "deployment",
        "Secret",
        {},
    )

    assert not resource_inventory.has_error_registered()
    oc_cs1.project_exists.assert_called_once_with("ns1")
    oc_cs1.get.assert_not_called()


@pytest.mark.parametrize("used_kind", ["Secret", "ConfigMap"])
def test_validate_resources_used_exist_reports_missing_resource(
    resource_inventory: resource.ResourceInventory,
    oc_cs1: MagicMock,
    used_kind: str,
) -> None:
    oc_cs1.get_resources_used_in_pod_spec.return_value = {
        f"missing-{used_kind.lower()}": set()
    }
    oc_cs1.project_exists.return_value = True
    oc_cs1.get.return_value = {}

    sut._validate_resources_used_exist(
        resource_inventory,
        oc_cs1,
        {"containers": []},
        "cs1",
        "ns1",
        "Deployment",
        "deployment",
        used_kind,
        {},
    )

    assert resource_inventory.has_error_registered()
    oc_cs1.project_exists.assert_called_once_with("ns1")
    oc_cs1.get.assert_called_once_with(
        "ns1",
        used_kind,
        name=f"missing-{used_kind.lower()}",
        allow_not_found=True,
    )


def test_validate_resources_used_exist_preserves_resource_errors(
    resource_inventory: resource.ResourceInventory,
    oc_cs1: MagicMock,
) -> None:
    oc_cs1.get_resources_used_in_pod_spec.return_value = {"secret": set()}
    oc_cs1.project_exists.return_value = True
    oc_cs1.get.side_effect = oc.StatusCodeError("Forbidden")

    with pytest.raises(oc.StatusCodeError, match="Forbidden"):
        sut._validate_resources_used_exist(
            resource_inventory,
            oc_cs1,
            {"containers": []},
            "cs1",
            "ns1",
            "Deployment",
            "deployment",
            "Secret",
            {},
        )


def test_validate_resources_used_exist_preserves_namespace_errors(
    resource_inventory: resource.ResourceInventory,
    oc_cs1: MagicMock,
) -> None:
    oc_cs1.get_resources_used_in_pod_spec.return_value = {"secret": set()}
    oc_cs1.project_exists.side_effect = oc.StatusCodeError("Forbidden")

    with pytest.raises(oc.StatusCodeError, match="Forbidden"):
        sut._validate_resources_used_exist(
            resource_inventory,
            oc_cs1,
            {"containers": []},
            "cs1",
            "ns1",
            "Deployment",
            "deployment",
            "Secret",
            {},
        )

    oc_cs1.get.assert_not_called()


def test_validate_resources_used_exist_validates_desired_resource_keys(
    resource_inventory: resource.ResourceInventory,
    oc_cs1: MagicMock,
) -> None:
    resource_inventory.initialize_resource_type("cs1", "ns1", "Secret")
    resource_inventory.add_desired(
        "cs1",
        "ns1",
        "Secret",
        "secret",
        build_openshift_resource(
            kind="Secret", api_version="v1", name="secret", extra_body={"data": {}}
        ),
    )
    oc_cs1.get_resources_used_in_pod_spec.return_value = {"secret": {"required-key"}}

    sut._validate_resources_used_exist(
        resource_inventory,
        oc_cs1,
        {"containers": []},
        "cs1",
        "ns1",
        "Deployment",
        "deployment",
        "Secret",
        {},
    )

    assert resource_inventory.has_error_registered()
    oc_cs1.project_exists.assert_not_called()
    oc_cs1.get.assert_not_called()


def test_validate_resources_used_exist_validates_serving_cert_keys(
    resource_inventory: resource.ResourceInventory,
    oc_cs1: MagicMock,
) -> None:
    resource_inventory.initialize_resource_type("cs1", "ns1", "Service")
    resource_inventory.add_desired(
        "cs1",
        "ns1",
        "Service",
        "service",
        build_openshift_resource(
            kind="Service",
            api_version="v1",
            name="service",
            extra_body={
                "metadata": {
                    "annotations": {
                        "service.beta.openshift.io/serving-cert-secret-name": "secret"
                    }
                }
            },
        ),
    )
    oc_cs1.get_resources_used_in_pod_spec.return_value = {"secret": {"required-key"}}

    sut._validate_resources_used_exist(
        resource_inventory,
        oc_cs1,
        {"containers": []},
        "cs1",
        "ns1",
        "Deployment",
        "deployment",
        "Secret",
        {},
    )

    assert resource_inventory.has_error_registered()
    oc_cs1.project_exists.assert_not_called()
    oc_cs1.get.assert_not_called()


def test_validate_planned_data_caches_namespace_checks(
    resource_inventory: resource.ResourceInventory,
    oc_map: oc.OC_Map,
    oc_cs1: MagicMock,
) -> None:
    resource_inventory.initialize_resource_type("cs1", "ns1", "Deployment")
    resource_inventory.add_desired(
        "cs1",
        "ns1",
        "Deployment",
        "deployment",
        build_openshift_resource(
            kind="Deployment",
            api_version="apps/v1",
            name="deployment",
            extra_body={
                "spec": {
                    "template": {
                        "spec": {"containers": [{"name": "app", "image": "image"}]}
                    }
                }
            },
        ),
    )

    def get_used_resources(
        _spec: Mapping[str, Any], used_kind: str, include_optional: bool
    ) -> dict[str, set[str]]:
        assert not include_optional
        return {f"missing-{used_kind.lower()}": set()}

    oc_cs1.get_resources_used_in_pod_spec.side_effect = get_used_resources
    oc_cs1.project_exists.return_value = True
    oc_cs1.get.return_value = {}

    sut.validate_planned_data(resource_inventory, oc_map)

    assert resource_inventory.has_error_registered()
    oc_cs1.project_exists.assert_called_once_with("ns1")
    assert oc_cs1.get.call_count == 2


@pytest.mark.parametrize(
    "pod_spec",
    [
        pytest.param(
            {
                "containers": [{"name": "app", "image": "image"}],
                "volumes": [
                    {
                        "name": "projected-secret",
                        "projected": {"sources": [{"secret": {"name": "unmanaged"}}]},
                    }
                ],
            },
            id="projected-secret",
        ),
        pytest.param(
            {
                "containers": [{"name": "app", "image": "image"}],
                "volumes": [
                    {
                        "name": "projected-configmap",
                        "projected": {
                            "sources": [{"configMap": {"name": "unmanaged"}}]
                        },
                    }
                ],
            },
            id="projected-configmap",
        ),
        *[
            pytest.param(
                {
                    "containers": [{"name": "app", "image": "image"}],
                    "volumes": [{"name": plugin, plugin: reference}],
                },
                id=f"in-tree-{plugin}",
            )
            for plugin, reference in [
                ("azureFile", {"secretName": "unmanaged"}),
                ("cephfs", {"secretRef": {"name": "unmanaged"}}),
                ("cinder", {"secretRef": {"name": "unmanaged"}}),
                ("flexVolume", {"secretRef": {"name": "unmanaged"}}),
                ("iscsi", {"secretRef": {"name": "unmanaged"}}),
                ("rbd", {"secretRef": {"name": "unmanaged"}}),
                ("scaleIO", {"secretRef": {"name": "unmanaged"}}),
                ("storageos", {"secretRef": {"name": "unmanaged"}}),
            ]
        ],
        pytest.param(
            {
                "containers": [{"name": "app", "image": "image"}],
                "volumes": [
                    {
                        "name": "csi",
                        "csi": {"nodePublishSecretRef": {"name": "unmanaged"}},
                    }
                ],
            },
            id="csi-node-publish-secret",
        ),
        pytest.param(
            {
                "containers": [{"name": "app", "image": "image"}],
                "ephemeralContainers": [
                    {
                        "name": "debugger",
                        "envFrom": [{"secretRef": {"name": "unmanaged"}}],
                    }
                ],
            },
            id="ephemeral-secret-env-from",
        ),
        pytest.param(
            {
                "containers": [{"name": "app", "image": "image"}],
                "ephemeralContainers": [
                    {
                        "name": "debugger",
                        "env": [
                            {
                                "name": "VALUE",
                                "valueFrom": {
                                    "secretKeyRef": {
                                        "name": "unmanaged",
                                        "key": "value",
                                    }
                                },
                            }
                        ],
                    }
                ],
            },
            id="ephemeral-secret-env",
        ),
        pytest.param(
            {
                "containers": [{"name": "app", "image": "image"}],
                "ephemeralContainers": [
                    {
                        "name": "debugger",
                        "envFrom": [{"configMapRef": {"name": "unmanaged"}}],
                    }
                ],
            },
            id="ephemeral-configmap-env-from",
        ),
        pytest.param(
            {
                "containers": [{"name": "app", "image": "image"}],
                "ephemeralContainers": [
                    {
                        "name": "debugger",
                        "env": [
                            {
                                "name": "VALUE",
                                "valueFrom": {
                                    "configMapKeyRef": {
                                        "name": "unmanaged",
                                        "key": "value",
                                    }
                                },
                            }
                        ],
                    }
                ],
            },
            id="ephemeral-configmap-env",
        ),
        pytest.param(
            {
                "containers": [{"name": "thanos", "image": "image"}],
                "imagePullSecrets": [{"name": "quayio"}],
            },
            id="image-pull-secret-pr-5912",
        ),
    ],
)
def test_validate_planned_data_ignores_non_preflight_reference_forms(
    resource_inventory: resource.ResourceInventory,
    oc_map: oc.OC_Map,
    oc_cs1: MagicMock,
    pod_spec: dict[str, Any],
) -> None:
    """Protect preflight from every shared-parser expansion reverted by PR 5912."""
    resource_inventory.initialize_resource_type("cs1", "ns1", "Deployment")
    resource_inventory.add_desired(
        "cs1",
        "ns1",
        "Deployment",
        "thanos-querier",
        build_openshift_resource(
            kind="Deployment",
            api_version="apps/v1",
            name="thanos-querier",
            extra_body={"spec": {"template": {"spec": pod_spec}}},
        ),
    )
    oc_cs1.get_resources_used_in_pod_spec.side_effect = (
        oc.OCCli.get_resources_used_in_pod_spec
    )
    oc_cs1.project_exists.return_value = True
    oc_cs1.get.return_value = {}

    sut.validate_planned_data(resource_inventory, oc_map)

    assert not resource_inventory.has_error_registered()
    assert oc_cs1.get_resources_used_in_pod_spec.call_count == 2
    oc_cs1.project_exists.assert_not_called()
    oc_cs1.get.assert_not_called()


@pytest.mark.parametrize(
    ("used_kind", "pod_spec"),
    [
        pytest.param(
            "Secret",
            {
                "containers": [{"name": "app", "image": "image"}],
                "volumes": [{"name": "data", "secret": {"secretName": "missing"}}],
            },
            id="secret-volume",
        ),
        pytest.param(
            "ConfigMap",
            {
                "containers": [{"name": "app", "image": "image"}],
                "volumes": [{"name": "data", "configMap": {"name": "missing"}}],
            },
            id="configmap-volume",
        ),
        *[
            pytest.param(
                used_kind,
                {
                    "containers": [
                        {
                            "name": "app",
                            "image": "image",
                            "envFrom": [{ref_kind: {"name": "missing"}}],
                        }
                    ]
                },
                id=f"{used_kind.lower()}-env-from",
            )
            for used_kind, ref_kind in (
                ("Secret", "secretRef"),
                ("ConfigMap", "configMapRef"),
            )
        ],
        *[
            pytest.param(
                used_kind,
                {
                    "containers": [
                        {
                            "name": "app",
                            "image": "image",
                            "env": [
                                {
                                    "name": "VALUE",
                                    "valueFrom": {
                                        ref_kind: {
                                            "name": "missing",
                                            "key": "value",
                                        }
                                    },
                                }
                            ],
                        }
                    ]
                },
                id=f"{used_kind.lower()}-env",
            )
            for used_kind, ref_kind in (
                ("Secret", "secretKeyRef"),
                ("ConfigMap", "configMapKeyRef"),
            )
        ],
        *[
            pytest.param(
                used_kind,
                {
                    "containers": [{"name": "app", "image": "image"}],
                    "initContainers": [
                        {
                            "name": "init",
                            "image": "image",
                            "envFrom": [{ref_kind: {"name": "missing"}}],
                        }
                    ],
                },
                id=f"init-{used_kind.lower()}-env-from",
            )
            for used_kind, ref_kind in (
                ("Secret", "secretRef"),
                ("ConfigMap", "configMapRef"),
            )
        ],
        *[
            pytest.param(
                used_kind,
                {
                    "containers": [{"name": "app", "image": "image"}],
                    "initContainers": [
                        {
                            "name": "init",
                            "image": "image",
                            "env": [
                                {
                                    "name": "VALUE",
                                    "valueFrom": {
                                        ref_kind: {
                                            "name": "missing",
                                            "key": "value",
                                        }
                                    },
                                }
                            ],
                        }
                    ],
                },
                id=f"init-{used_kind.lower()}-env",
            )
            for used_kind, ref_kind in (
                ("Secret", "secretKeyRef"),
                ("ConfigMap", "configMapKeyRef"),
            )
        ],
    ],
)
def test_validate_planned_data_preserves_preflight_reference_forms(
    resource_inventory: resource.ResourceInventory,
    oc_map: oc.OC_Map,
    oc_cs1: MagicMock,
    used_kind: str,
    pod_spec: dict[str, Any],
) -> None:
    """Prove the real parser still returns every supported preflight reference."""
    resource_inventory.initialize_resource_type("cs1", "ns1", "Deployment")
    resource_inventory.add_desired(
        "cs1",
        "ns1",
        "Deployment",
        "consumer",
        build_openshift_resource(
            kind="Deployment",
            api_version="apps/v1",
            name="consumer",
            extra_body={"spec": {"template": {"spec": pod_spec}}},
        ),
    )
    oc_cs1.get_resources_used_in_pod_spec.side_effect = (
        oc.OCCli.get_resources_used_in_pod_spec
    )
    oc_cs1.project_exists.return_value = True
    oc_cs1.get.return_value = {}

    sut.validate_planned_data(resource_inventory, oc_map)

    assert resource_inventory.has_error_registered()
    oc_cs1.project_exists.assert_called_once_with("ns1")
    oc_cs1.get.assert_called_once_with(
        "ns1", used_kind, name="missing", allow_not_found=True
    )


@pytest.fixture
def diff_result() -> DiffResult:
    r1 = build_openshift_resource_1()
    r2 = build_openshift_resource_2()
    return DiffResult(
        add={"test-resource": r1},
        change={"test-resource": DiffPair(r1, r2)},
        delete={"test-resource": r1},
        identical={"test-resource": DiffPair(r1, r1)},
    )


def test_handle_new_resources(
    mocker: MockerFixture,
    oc_map: oc.OC_Map,
    resource_inventory: resource.ResourceInventory,
    diff_result: DiffResult,
    apply_options: sut.ApplyOptions,
) -> None:
    apply_mock = mocker.patch.object(sut, "apply", autospec=True)
    cluster = "test-cluster"
    namespace = "test-namespace"
    resource_type = "test-Kind"
    data = {"use_admin_token": {"test-resource": False}}

    actions = sut.handle_new_resources(
        oc_map=oc_map,
        ri=resource_inventory,
        new_resources=diff_result.add,
        cluster=cluster,
        namespace=namespace,
        resource_type=resource_type,
        data=data,
        options=apply_options,
    )

    assert len(actions) == 1
    apply_expected_args = {
        "dry_run": True,
        "oc_map": oc_map,
        "cluster": "test-cluster",
        "namespace": "test-namespace",
        "resource_type": "test-Kind",
        "resource": diff_result.add["test-resource"],
        "wait_for_namespace": True,
        "recycle_pods": True,
        "privileged": False,
        "deletion_gate": None,
    }
    apply_mock.assert_called_with(**apply_expected_args)


@pytest.mark.parametrize(
    "apply_options, should_apply, should_error_ri",
    [
        (  # Same Caller. The resource should be updated
            sut.ApplyOptions(
                dry_run=True,
                no_dry_run_skip_compare=False,
                wait_for_namespace=True,
                recycle_pods=True,
                take_over=False,
                override_enable_deletion=False,
                caller="saas-test",
                all_callers=["saas-test"],
                privileged=False,
                enable_deletion=False,
            ),
            True,
            False,
        ),
        (  # The resource is owned by "saas-test" but is present in "different".
            # An error must be raised
            sut.ApplyOptions(
                dry_run=True,
                no_dry_run_skip_compare=False,
                wait_for_namespace=True,
                recycle_pods=True,
                take_over=False,
                override_enable_deletion=False,
                caller="different",
                all_callers=["saas-test", "different"],
                privileged=False,
                enable_deletion=False,
            ),
            False,
            True,
        ),
        (  # The Resource is owned by "saas-test" and is being deployed by "different"
            # Since "saas-test" is not in all_callers it means it has been
            # deprecated. The Resource needs to be taken over by "different"
            sut.ApplyOptions(
                dry_run=True,
                no_dry_run_skip_compare=False,
                wait_for_namespace=True,
                recycle_pods=True,
                take_over=False,
                override_enable_deletion=False,
                caller="different",
                all_callers=["different"],
                privileged=False,
                enable_deletion=False,
            ),
            True,
            False,
        ),
        (  # Take over resources from another Saas-file
            sut.ApplyOptions(
                dry_run=True,
                no_dry_run_skip_compare=False,
                wait_for_namespace=True,
                recycle_pods=True,
                take_over=True,
                override_enable_deletion=False,
                caller="different",
                all_callers=["saas-test", "different"],
                privileged=False,
                enable_deletion=False,
            ),
            True,
            False,
        ),
    ],
)
def test_handle_modified_resources(
    mocker: MockerFixture,
    oc_map: oc.OC_Map,
    resource_inventory: resource.ResourceInventory,
    diff_result: DiffResult,
    apply_options: sut.ApplyOptions,
    should_apply: bool,
    should_error_ri: bool,
) -> None:
    apply_mock = mocker.patch.object(sut, "apply", autospec=True)
    cluster = "test-cluster"
    namespace = "test-namespace"
    resource_type = "test-Kind"
    data = {"use_admin_token": {"test-resource": False}}

    modified_resources = diff_result.change

    actions = sut.handle_modified_resources(
        oc_map=oc_map,
        ri=resource_inventory,
        modified_resources=modified_resources,
        cluster=cluster,
        namespace=namespace,
        resource_type=resource_type,
        data=data,
        options=apply_options,
    )

    if should_apply:
        assert len(actions) == 1
        apply_expected_args = {
            "dry_run": True,
            "oc_map": oc_map,
            "cluster": "test-cluster",
            "namespace": "test-namespace",
            "resource_type": "test-Kind",
            "resource": diff_result.change["test-resource"].desired,
            "wait_for_namespace": True,
            "recycle_pods": True,
            "privileged": False,
            "deletion_gate": None,
        }
        apply_mock.assert_called_with(**apply_expected_args)
    else:
        assert len(actions) == 0

    if should_error_ri:
        assert resource_inventory.has_error_registered()


@pytest.mark.parametrize(
    "apply_options, should_take_over, should_error_ri",
    [
        (  # Same Caller and Identical Resource. Nothing should happen
            sut.ApplyOptions(
                dry_run=True,
                no_dry_run_skip_compare=False,
                wait_for_namespace=True,
                recycle_pods=True,
                take_over=False,
                override_enable_deletion=False,
                caller="saas-test",
                all_callers=["saas-test"],
                privileged=False,
                enable_deletion=False,
            ),
            False,
            False,
        ),
        (  # The resource is owned by "saas-test" but is present in "different".
            # An error must be raised
            sut.ApplyOptions(
                dry_run=True,
                no_dry_run_skip_compare=False,
                wait_for_namespace=True,
                recycle_pods=True,
                take_over=False,
                override_enable_deletion=False,
                caller="different",
                all_callers=["saas-test", "different"],
                privileged=False,
                enable_deletion=False,
            ),
            False,
            True,
        ),
        (  # The Resource is owned by "saas-test" and is being deployed by "different"
            # Since "saas-test" is not in all_callers it means it has been
            # deprecated. The Resource needs to be taken over by "different"
            sut.ApplyOptions(
                dry_run=True,
                no_dry_run_skip_compare=False,
                wait_for_namespace=True,
                recycle_pods=True,
                take_over=False,
                override_enable_deletion=False,
                caller="different",
                all_callers=["different"],
                privileged=False,
                enable_deletion=False,
            ),
            True,
            False,
        ),
        (  # Take over resources from another Saas-file
            sut.ApplyOptions(
                dry_run=True,
                no_dry_run_skip_compare=False,
                wait_for_namespace=True,
                recycle_pods=True,
                take_over=True,
                override_enable_deletion=False,
                caller="different",
                all_callers=["saas-test", "different"],
                privileged=False,
                enable_deletion=False,
            ),
            True,
            False,
        ),
    ],
)
def test_handle_identical_resources(
    mocker: MockerFixture,
    oc_map: oc.OC_Map,
    resource_inventory: resource.ResourceInventory,
    diff_result: DiffResult,
    apply_options: sut.ApplyOptions,
    should_take_over: bool,
    should_error_ri: bool,
) -> None:
    apply_mock = mocker.patch.object(sut, "apply", autospec=True)
    cluster = "test-cluster"
    namespace = "test-namespace"
    resource_type = "test-Kind"
    data = {"use_admin_token": {"test-resource": False}}

    actions = sut.handle_identical_resources(
        oc_map=oc_map,
        ri=resource_inventory,
        identical_resources=diff_result.identical,
        cluster=cluster,
        namespace=namespace,
        resource_type=resource_type,
        data=data,
        options=apply_options,
    )

    if should_take_over:
        assert len(actions) == 1
        apply_expected_args = {
            "dry_run": True,
            "oc_map": oc_map,
            "cluster": "test-cluster",
            "namespace": "test-namespace",
            "resource_type": "test-Kind",
            "resource": diff_result.identical["test-resource"].desired,
            "wait_for_namespace": True,
            "recycle_pods": True,
            "privileged": False,
            "deletion_gate": None,
        }
        apply_mock.assert_called_with(**apply_expected_args)
    else:
        assert len(actions) == 0
    if should_error_ri:
        assert resource_inventory.has_error_registered()


def test_handle_deleted_resources(
    mocker: MockerFixture,
    oc_map: oc.OC_Map,
    resource_inventory: resource.ResourceInventory,
    diff_result: DiffResult,
    apply_options: sut.ApplyOptions,
) -> None:
    delete_mock = mocker.patch.object(sut, "delete", autospec=True)

    # mock has_qontract_annotations to own the resource
    hqa = mocker.patch.object(
        resource.OpenshiftResource, "has_qontract_annotations", autospec=True
    )
    hqa.return_value = True

    cluster = "test-cluster"
    namespace = "test-namespace"
    resource_type = "test-Kind"
    apply_options.privileged = True

    actions = sut.handle_deleted_resources(
        oc_map=oc_map,
        ri=resource_inventory,
        deleted_resources=diff_result.delete,
        cluster=cluster,
        namespace=namespace,
        resource_type=resource_type,
        options=apply_options,
    )

    assert len(actions) == 1
    delete_expected_args = {
        "dry_run": True,
        "oc_map": oc_map,
        "cluster": "test-cluster",
        "namespace": "test-namespace",
        "resource_type": "test-Kind",
        "name": "test-resource",
        "enable_deletion": False,
        "privileged": False,
        "deletion_gate": None,
    }
    delete_mock.assert_called_with(**delete_expected_args)


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("resolved_privileged", [None, False, True])
@pytest.mark.parametrize("desired_change", ["absent", "new", "modified"])
def test_realize_data_resolves_delete_privilege_but_uses_inventory_for_apply(
    mocker: MockerFixture,
    dry_run: bool,
    resolved_privileged: bool | None,
    desired_change: str,
) -> None:
    ri = resource.ResourceInventory()
    ri.initialize_resource_type("cluster", "namespace", "ConfigMap")
    current = resource.OpenshiftResource(
        build_resource("ConfigMap", "v1", "old"),
        TEST_INT,
        TEST_INT_VER,
        caller_name="ours",
    ).annotate()
    unowned = resource.OpenshiftResource(
        build_resource("ConfigMap", "v1", "unowned"),
        TEST_INT,
        TEST_INT_VER,
    )
    other_caller = resource.OpenshiftResource(
        build_resource("ConfigMap", "v1", "other"),
        TEST_INT,
        TEST_INT_VER,
        caller_name="theirs",
    ).annotate()
    for item in (current, unowned, other_caller):
        ri.add_current("cluster", "namespace", item.kind, item.name, item)
    data = next(iter(ri))[3]
    data["use_admin_token"][current.name] = True
    desired = resource.OpenshiftResource(
        build_resource("ConfigMap", "v1", "new"),
        TEST_INT,
        TEST_INT_VER,
    )
    if desired_change == "modified":
        existing = resource.OpenshiftResource(
            build_resource("ConfigMap", "v1", "new"),
            TEST_INT,
            TEST_INT_VER,
            caller_name="ours",
        ).annotate()
        ri.add_current("cluster", "namespace", existing.kind, existing.name, existing)
        desired.body["data"] = {"changed": "value"}
    if desired_change != "absent":
        ri.add_desired_resource("cluster", "namespace", desired, privileged=True)
    apply = mocker.patch.object(sut, "apply")
    oc_map = mocker.Mock()
    resolver = None
    if resolved_privileged is not None:
        resolver = mocker.create_autospec(sut.PrivilegeResolver, instance=True)
        resolver.resolve.return_value = resolved_privileged

    actions = sut.realize_data(
        dry_run,
        oc_map,
        ri,
        thread_pool_size=1,
        caller="ours",
        privilege_resolver=resolver,
    )

    privileged = resolved_privileged is True
    assert [action for action in actions if action["action"] == "deleted"] == [
        {
            "action": "deleted",
            "cluster": "cluster",
            "namespace": "namespace",
            "kind": "ConfigMap",
            "name": "old",
            "privileged": privileged,
        }
    ]
    if resolver is not None:
        resolver.resolve.assert_called_once_with(
            cluster="cluster",
            namespace="namespace",
            resource_type="ConfigMap",
            current=current,
        )
    assert data["use_admin_token"][current.name] is True
    if desired_change == "absent":
        apply.assert_not_called()
    else:
        assert apply.call_args.kwargs["privileged"] is True
    oc_map.get_cluster.assert_called_once_with("cluster", privileged)
    if dry_run:
        oc_map.get_cluster.return_value.delete.assert_not_called()
    else:
        oc_map.get_cluster.return_value.delete.assert_called_once_with(
            "namespace", "ConfigMap", "old"
        )


def test_delete_privilege_resolver_can_select_privilege_per_resource(
    mocker: MockerFixture,
) -> None:
    ri = resource.ResourceInventory()
    ri.initialize_resource_type("cluster", "namespace", "ConfigMap")
    for name in ("admin", "ordinary"):
        current = resource.OpenshiftResource(
            build_resource("ConfigMap", "v1", name),
            TEST_INT,
            TEST_INT_VER,
        ).annotate()
        ri.add_current("cluster", "namespace", current.kind, current.name, current)
    oc_map = mocker.Mock()
    resolver = mocker.create_autospec(sut.PrivilegeResolver, instance=True)
    resolver.resolve.side_effect = lambda **kwargs: kwargs["current"].name == "admin"
    actions = sut.realize_data(
        False,
        oc_map,
        ri,
        thread_pool_size=1,
        privilege_resolver=resolver,
    )
    assert {a["name"]: a["privileged"] for a in actions} == {
        "admin": True,
        "ordinary": False,
    }
    assert resolver.resolve.call_count == 2
    assert oc_map.get_cluster.call_count == 2
    oc_map.get_cluster.assert_has_calls(
        [mocker.call("cluster", True), mocker.call("cluster", False)],
        any_order=True,
    )


@pytest.mark.parametrize("error_cluster", [None, "cluster"])
def test_delete_privilege_resolver_preserves_error_protection(
    mocker: MockerFixture,
    error_cluster: str | None,
) -> None:
    ri = resource.ResourceInventory()
    ri.initialize_resource_type("cluster", "namespace", "ConfigMap")
    current = resource.OpenshiftResource(
        build_resource("ConfigMap", "v1", "old"),
        TEST_INT,
        TEST_INT_VER,
    ).annotate()
    ri.add_current("cluster", "namespace", current.kind, current.name, current)
    ri.register_error(cluster=error_cluster)
    oc_map = mocker.Mock()
    sut.realize_data(
        False,
        oc_map,
        ri,
        thread_pool_size=1,
        privilege_resolver=mocker.Mock(resolve=mocker.Mock(return_value=True)),
    )
    oc_map.get_cluster.assert_not_called()


def test_delete_privilege_resolver_failure_does_not_delete(
    mocker: MockerFixture,
    resource_inventory: resource.ResourceInventory,
    apply_options: sut.ApplyOptions,
) -> None:
    current = resource.OpenshiftResource(
        build_resource("ConfigMap", "v1", "old"),
        TEST_INT,
        TEST_INT_VER,
        caller_name="saas-test",
    ).annotate()
    resolver = mocker.create_autospec(sut.PrivilegeResolver, instance=True)
    resolver.resolve.side_effect = ValueError("unknown owner")
    apply_options.privilege_resolver = resolver
    delete = mocker.patch.object(sut, "delete_action")
    with pytest.raises(ValueError, match="unknown owner"):
        sut.handle_deleted_resources(
            oc_map=mocker.Mock(),
            ri=resource_inventory,
            deleted_resources={current.name: current},
            cluster="cluster",
            namespace="namespace",
            resource_type=current.kind,
            options=apply_options,
        )
    delete.assert_not_called()


# Fixtures does not work with parametrize
# functions are used to build resources instead
@pytest.mark.parametrize(
    "data, len_actions, apply_calls, delete_calls",
    [
        (
            {
                "current": {},
                "desired": {"test-resource": build_openshift_resource_1()},
                "use_admin_token": {},
            },
            1,
            1,
            0,
        ),
        (
            {
                "current": {"test-resource": build_openshift_resource_1()},
                "desired": {"test-resource": build_openshift_resource_2()},
                "use_admin_token": {},
            },
            1,
            1,
            0,
        ),
        (
            {
                "current": {"test-resource": build_openshift_resource_1()},
                "desired": {},
                "use_admin_token": {},
            },
            1,
            0,
            1,
        ),
    ],
)
def test_realize_resource_data_3way_diff(
    mocker: MockerFixture,
    oc_map: oc.OC_Map,
    resource_inventory: resource.ResourceInventory,
    apply_options: sut.ApplyOptions,
    data: Mapping[str, Any],
    len_actions: int,
    apply_calls: int,
    delete_calls: int,
) -> None:
    apply_mock = mocker.patch.object(sut, "apply", autospec=True)
    delete_mock = mocker.patch.object(sut, "delete", autospec=True)
    # Patch has_qontract_annotations to own the resource
    mocker.patch.object(
        resource.OpenshiftResource, "has_qontract_annotations", autospec=True
    ).return_value = True

    ri_item = ("test-cluster", "test-namespace", "test-kind", data)
    actions = sut._realize_resource_data_3way_diff(
        ri_item=ri_item, oc_map=oc_map, ri=resource_inventory, options=apply_options
    )
    assert len(actions) == len_actions
    assert apply_mock.call_count == apply_calls
    assert delete_mock.call_count == delete_calls


@pytest.mark.parametrize(
    ("kind", "annotation"),
    [
        ("DaemonSet", "kubectl.kubernetes.io/restartedAt"),
        ("DaemonSet", "openshift.openshift.io/restartedAt"),
        ("Deployment", "kubectl.kubernetes.io/restartedAt"),
        ("Deployment", "openshift.openshift.io/restartedAt"),
        ("DeploymentConfig", "kubectl.kubernetes.io/restartedAt"),
        ("DeploymentConfig", "openshift.openshift.io/restartedAt"),
        ("StatefulSet", "kubectl.kubernetes.io/restartedAt"),
        ("StatefulSet", "openshift.openshift.io/restartedAt"),
    ],
)
def test_realize_resource_data_3way_diff_keep_recycle_annotations(
    mocker: MockerFixture,
    oc_map: oc.OC_Map,
    resource_inventory: resource.ResourceInventory,
    kind: str,
    annotation: str,
    apply_options: sut.ApplyOptions,
) -> None:
    apply_mock = mocker.patch.object(sut, "apply", autospec=True)

    cluster = "test-cluster"
    namespace = "test-namespace"

    current = build_openshift_resource(
        kind=kind,
        api_version="v1",
        name="test-resource",
        extra_body={
            "spec": {
                "replicas": 3,
                "template": {
                    "metadata": {"annotations": {annotation: "2024-01-01T00:00:00Z"}}
                },
            },
        },
        caller_name="saas-test",
    )
    desired = build_openshift_resource(
        kind=kind,
        api_version="v1",
        name="test-resource",
        extra_body={
            "spec": {"replicas": 6},
        },
        caller_name="saas-test",
    )
    data = {
        "current": {"test-resource": current},
        "desired": {"test-resource": desired},
        "use_admin_token": {"test-resource": False},
    }

    actions = sut._realize_resource_data_3way_diff(
        oc_map=oc_map,
        ri_item=(cluster, namespace, kind, data),
        ri=resource_inventory,
        options=apply_options,
    )

    assert len(actions) == 1
    apply_mock.assert_called_with(
        dry_run=True,
        oc_map=oc_map,
        cluster=cluster,
        namespace=namespace,
        resource_type=kind,
        resource=build_openshift_resource(
            kind=kind,
            api_version="v1",
            name="test-resource",
            extra_body={
                "spec": {
                    "replicas": 6,
                    "template": {
                        "metadata": {
                            "annotations": {annotation: "2024-01-01T00:00:00Z"}
                        }
                    },
                },
            },
            caller_name="saas-test",
        ),
        wait_for_namespace=True,
        recycle_pods=True,
        privileged=False,
        deletion_gate=None,
    )


def test_get_state_count_combinations() -> None:
    state = [
        {"cluster": "c1"},
        {"cluster": "c2"},
        {"cluster": "c1"},
        {"cluster": "c3"},
        {"cluster": "c2"},
    ]
    expected = {"c1": 2, "c2": 2, "c3": 1}
    assert expected == sut.get_state_count_combinations(state)


def test_aggregate_shared_resources_typed_openshift_service_resources() -> None:
    class OpenShiftResourcesStub(BaseModel):
        openshift_resources: list | None = None

    class OpenShiftResourcesStubRequired(BaseModel):
        openshift_resources: list

    class OpenShiftResourcesAndSharedResourcesStub(OpenShiftResourcesStub, BaseModel):
        shared_resources: list[OpenShiftResourcesStubRequired] | None = None

    namespace = OpenShiftResourcesAndSharedResourcesStub(
        openshift_resources=[1], shared_resources=None
    )
    sut.aggregate_shared_resources_typed(namespace=namespace)
    assert namespace.openshift_resources == [1]

    namespace = OpenShiftResourcesAndSharedResourcesStub(
        openshift_resources=None,
        shared_resources=[OpenShiftResourcesStubRequired(openshift_resources=[2])],
    )
    sut.aggregate_shared_resources_typed(namespace=namespace)
    assert namespace.openshift_resources == [2]

    namespace = OpenShiftResourcesAndSharedResourcesStub(
        openshift_resources=[1],
        shared_resources=[OpenShiftResourcesStubRequired(openshift_resources=[2])],
    )
    sut.aggregate_shared_resources_typed(namespace=namespace)
    assert namespace.openshift_resources == [1, 2]


def test_aggregate_shared_resources_typed_openshift_service_account_token() -> None:
    class OpenshiftServiceAccountTokensStub(BaseModel):
        openshift_service_account_tokens: list | None = None

    class OpenshiftServiceAccountTokensAndSharedResourcesStub(
        OpenshiftServiceAccountTokensStub, BaseModel
    ):
        shared_resources: list[OpenshiftServiceAccountTokensStub] | None = None

    namespace = OpenshiftServiceAccountTokensAndSharedResourcesStub(
        openshift_service_account_tokens=[1], shared_resources=None
    )
    sut.aggregate_shared_resources_typed(namespace=namespace)
    assert namespace.openshift_service_account_tokens == [1]

    namespace = OpenshiftServiceAccountTokensAndSharedResourcesStub(
        openshift_service_account_tokens=None,
        shared_resources=[
            OpenshiftServiceAccountTokensStub(openshift_service_account_tokens=[2])
        ],
    )
    sut.aggregate_shared_resources_typed(namespace=namespace)
    assert namespace.openshift_service_account_tokens == [2]

    namespace = OpenshiftServiceAccountTokensAndSharedResourcesStub(
        openshift_service_account_tokens=[1],
        shared_resources=[
            OpenshiftServiceAccountTokensStub(openshift_service_account_tokens=[2])
        ],
    )
    sut.aggregate_shared_resources_typed(namespace=namespace)
    assert namespace.openshift_service_account_tokens == [1, 2]
