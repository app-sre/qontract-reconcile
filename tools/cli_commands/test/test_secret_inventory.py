from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner

from reconcile.gql_definitions.vault_secret_inventory.vault_secret_inventory import (
    NamespaceOpenshiftResourceVaultSecretV1,
    VaultSecretInventoryQueryData,
)
from tools import qontract_cli
from tools.cli_commands.secret_inventory import (
    SecretInventoryMetricBucket,
    build_inventory,
    compute_metric_buckets,
    derive_pickup_mode,
    derive_rotation_path,
    derive_rotation_ring,
    filter_inventory,
    get_configured_vault_output_path,
    normalize_vault_address,
    parse_vault_policy_hcl,
    policy_grants_write,
    query_inventory_data,
    render_markdown_report,
    to_cli_rows,
    validate_scoped_consumer_vault,
    validate_scoped_vault_output_path,
    vault_glob_matches,
)

if TYPE_CHECKING:
    from pytest_mock import MockerFixture


def _sample_raw_gql_data() -> dict[str, Any]:
    return {
        "vault_secret_engines": [
            {
                "_path": "app-sre/",
                "type": "kv",
                "description": "Legacy AppSRE KV v1",
                "instance": {
                    "address": "https://vault.devshift.net",
                },
                "options": {"_type": "kv", "version": "1"},
            },
            {
                "_path": "osd-sre/",
                "type": "kv",
                "description": "OSD SRE KV v2",
                "instance": {
                    "address": "https://vault.devshift.net",
                },
                "options": {"_type": "kv", "version": "2"},
            },
            {
                "_path": "osd-sre/",
                "type": "kv",
                "description": "Staging mount should not bleed into prod",
                "instance": {
                    "address": "https://vault.stage.devshift.net",
                },
                "options": {"_type": "kv", "version": "1"},
            },
        ],
        "vault_policies": [
            {
                "name": "app-sre-policy",
                "instance": {
                    "address": "https://vault.devshift.net",
                },
                "rules": """
                path "app-sre/*" {
                  capabilities = ["create", "read", "update", "delete", "list"]
                }
                path "osd-sre/data/*" {
                  capabilities = ["create", "read", "update", "delete", "list"]
                }
                """,
            },
            {
                "name": "osd-sre-ims-rw",
                "instance": {
                    "address": "https://vault.devshift.net",
                },
                "rules": """
                path "osd-sre/data/ims/*" {
                  capabilities = ["create", "read", "update", "list"]
                }
                path "osd-sre/data/ims/restricted" {
                  capabilities = ["deny"]
                }
                """,
            },
            {
                "name": "backplane-ro",
                "instance": {
                    "address": "https://vault.devshift.net",
                },
                "rules": """
                path "osd-sre/data/ims/*" {
                  capabilities = ["read", "list"]
                }
                path "osd-sre/metadata/ims/*" {
                  capabilities = ["read", "list", "update"]
                }
                """,
            },
            {
                "name": "stage-only-rw",
                "instance": {
                    "address": "https://vault.stage.devshift.net",
                },
                "rules": """
                path "osd-sre/data/ims/*" {
                  capabilities = ["create", "update"]
                }
                """,
            },
        ],
        "vault_roles": [
            {
                "name": "qontract-reconcile",
                "type": "kubernetes",
                "mount": {"_path": "kubernetes-prod/"},
                "instance": {
                    "address": "https://vault.devshift.net",
                },
                "options": {
                    "_type": "kubernetes",
                    "bound_service_account_names": ["qontract-reconcile"],
                    "bound_service_account_namespaces": ["app-interface"],
                    "token_policies": [{"name": "app-sre-policy"}],
                },
            }
        ],
        "roles": [
            {
                "name": "app-sre",
                "description": "AppSRE",
                "expirationDate": None,
                "oidc_permissions": [
                    {
                        "name": "app-sre-oidc-vault",
                        "service": "vault",
                        "instance": {
                            "address": "https://vault.devshift.net",
                        },
                        "vault_policies": [{"name": "app-sre-policy"}],
                    }
                ],
                "users": [{"org_username": "jmosco"}],
            },
            {
                "name": "sre",
                "description": "OSD SRE",
                "expirationDate": None,
                "oidc_permissions": [
                    {
                        "name": "sd-sre-oidc-vault",
                        "service": "vault",
                        "instance": {
                            "address": "https://vault.devshift.net",
                        },
                        "vault_policies": [{"name": "osd-sre-ims-rw"}],
                    }
                ],
                "users": [{"org_username": "alice"}],
            },
            {
                "name": "backplane-readers",
                "description": "Read-only consumers",
                "expirationDate": None,
                "oidc_permissions": [
                    {
                        "name": "backplane-ro-vault",
                        "service": "vault",
                        "instance": {
                            "address": "https://vault.devshift.net",
                        },
                        "vault_policies": [{"name": "backplane-ro"}],
                    },
                    {
                        "name": "stage-only-vault",
                        "service": "vault",
                        "instance": {
                            "address": "https://vault.stage.devshift.net",
                        },
                        "vault_policies": [{"name": "stage-only-rw"}],
                    },
                ],
                "users": [{"org_username": "bob"}],
            },
        ],
        "external_resources_settings": [
            {"vault_secrets_path": "app-sre/integrations-output/external-resources"}
        ],
        "external_resources_modules": [
            {
                "provision_provider": "aws",
                "provider": "rds",
                "outputs_secret_sync": True,
            },
            {
                "provision_provider": "cloudflare",
                "provider": "cloudflare_zone",
                "outputs_secret_sync": True,
            },
        ],
        "namespaces": [
            {
                "name": "backplane-prod",
                "path": "/services/backplane/namespaces/backplane-prod.yml",
                "delete": False,
                "managedExternalResources": True,
                "cluster": {"name": "backplanep05ue1"},
                "environment": {"name": "production", "servicePhase": "prod"},
                "app": {
                    "name": "backplane",
                    "appCode": "APP-BP01",
                    "serviceOwners": [
                        {"name": "Backplane Team", "email": "bp@example.com"}
                    ],
                    "escalationPolicy": {"name": "bp-escalation"},
                },
                "openshiftResources": [
                    {
                        "provider": "vault-secret",
                        "path": "osd-sre/ims/ims-prod",
                        "version": 3,
                        "name": None,
                        "type": None,
                        "annotations": json.dumps({"qontract.recycle": "true"}),
                        "labels": None,
                    },
                    {
                        "provider": "vault-secret",
                        "path": "app-sre/integrations-output/external-resources/backplanep05ue1/backplane-prod/backplane-db-rds",
                        "version": 1,
                        "name": "backplane-db-rds",
                        "type": "Opaque",
                        "annotations": None,
                        "labels": None,
                    },
                ],
                "sharedResources": [
                    {
                        "name": "shared-sast-and-pull",
                        "path": "/shared/sast-and-pull.yml",
                        "openshiftResources": [
                            {
                                "provider": "vault-secret",
                                "path": "app-sre/creds/sast",
                                "version": 2,
                                "name": "sast-creds",
                                "type": None,
                                "annotations": None,
                                "labels": None,
                            },
                            {
                                "provider": "vault-secret",
                                "path": "app-sre/creds/global-pull-secret",
                                "version": 5,
                                "name": "pull-secret",
                                "type": "kubernetes.io/dockerconfigjson",
                                "annotations": None,
                                "labels": None,
                            },
                        ],
                    }
                ],
                "externalResources": [
                    {
                        "provider": "aws",
                        "provisioner": {"name": "backplane-aws"},
                        "resources": [
                            {
                                "provider": "rds",
                                "identifier": "backplane-db",
                                "output_resource_name": "backplane-db-rds",
                                "managed_by_erv2": True,
                                "delete": False,
                            }
                        ],
                    }
                ],
            }
        ],
    }


def _sample_gql_data(
    raw: dict[str, Any] | None = None,
) -> VaultSecretInventoryQueryData:
    return VaultSecretInventoryQueryData(**(raw or _sample_raw_gql_data()))


def test_parse_hcl_kv2_deny_and_metadata_exclusion() -> None:
    hcl = """
    # comment
    path "osd-sre/data/ims/*" {
      capabilities = ["create", "read", "update"]
    }
    path "osd-sre/data/ims/restricted" {
      capabilities = ["deny"]
    }
    path "other/metadata/foo/*" {
      capabilities = ["update", "read"]
    }
    """
    rules = parse_vault_policy_hcl("pol", hcl)
    assert policy_grants_write(rules, "osd-sre/ims/ims-prod") is True
    assert policy_grants_write(rules, "osd-sre/ims/restricted") is False
    assert policy_grants_write(rules, "other/foo/bar") is False


def test_parse_hcl2_nested_blocks_quoted_hashes_and_json_policies() -> None:
    hcl_with_nested = """
    path "osd-sre/data/nested/*" {
      allowed_parameters = {
        "ttl" = ["1h", "2h"]
      }
      capabilities = ["create", "update"]
    }
    path "osd-sre/data/has#hash" {
      capabilities = ["update"]
    }
    path "osd-sre/data/legacy-write" {
      policy = "write"
    }
    """
    rules = parse_vault_policy_hcl("pol", hcl_with_nested)
    assert policy_grants_write(rules, "osd-sre/nested/secret") is True
    assert policy_grants_write(rules, "osd-sre/has#hash") is True
    assert policy_grants_write(rules, "osd-sre/legacy-write") is True

    json_policy = json.dumps({
        "path": {
            "osd-sre/data/json/*": {"capabilities": ["create", "update"]},
            "osd-sre/data/json/blocked": {"capabilities": ["deny"]},
        }
    })
    json_rules = parse_vault_policy_hcl("json-pol", json_policy)
    assert policy_grants_write(json_rules, "osd-sre/json/ok") is True
    assert policy_grants_write(json_rules, "osd-sre/json/blocked") is False

    assert parse_vault_policy_hcl("broken", 'path "unterminated {') == []


def test_policy_path_priority_exact_read_overrides_wildcard_write() -> None:
    hcl = """
    path "osd-sre/data/ims/*" {
      capabilities = ["create", "read", "update"]
    }
    path "osd-sre/data/ims/readonly-key" {
      capabilities = ["read"]
    }
    """
    rules = parse_vault_policy_hcl("pol", hcl)
    assert policy_grants_write(rules, "osd-sre/ims/readonly-key") is False
    assert policy_grants_write(rules, "osd-sre/ims/writable-key") is True


def test_cross_policy_deny_overrides_write_per_role() -> None:
    raw = _sample_raw_gql_data()
    raw["vault_policies"].append({
        "name": "deny-ims-prod",
        "instance": {
            "address": "https://vault.devshift.net",
        },
        "rules": """
        path "osd-sre/data/ims/ims-prod" {
          capabilities = ["deny"]
        }
        """,
    })
    raw["roles"].append({
        "name": "sre-restricted",
        "description": "Has write policy plus explicit deny policy on ims-prod",
        "expirationDate": None,
        "oidc_permissions": [
            {
                "name": "sre-restricted-vault",
                "service": "vault",
                "instance": {
                    "address": "https://vault.devshift.net",
                },
                "vault_policies": [
                    {"name": "osd-sre-ims-rw"},
                    {"name": "deny-ims-prod"},
                ],
            }
        ],
        "users": [{"org_username": "dave"}],
    })

    records = {
        r.vault_path: r
        for r in build_inventory(
            _sample_gql_data(raw), vault_instance="https://vault.devshift.net"
        )
    }
    ims = records["osd-sre/ims/ims-prod"]
    assert ims.owners == ("app-sre", "sre")
    assert "sre-restricted" not in ims.write_rbac_roles


def test_sudo_alone_is_not_write_capability() -> None:
    hcl = """
    path "osd-sre/data/ims/readonly" {
      capabilities = ["read", "sudo"]
    }
    path "osd-sre/data/ims/writable" {
      capabilities = ["update", "sudo"]
    }
    """
    rules = parse_vault_policy_hcl("pol", hcl)
    assert policy_grants_write(rules, "osd-sre/ims/readonly") is False
    assert policy_grants_write(rules, "osd-sre/ims/writable") is True


def test_kv1_preserves_literal_data_and_metadata_segments() -> None:
    hcl = """
    path "legacy/data/key" {
      capabilities = ["update"]
    }
    path "legacy/metadata/secret" {
      capabilities = ["create", "update"]
    }
    """
    rules = parse_vault_policy_hcl("pol", hcl)
    assert policy_grants_write(rules, "legacy/data/key", kv_version="kv-v1") is True
    assert policy_grants_write(rules, "legacy/key", kv_version="kv-v1") is False
    assert (
        policy_grants_write(rules, "legacy/metadata/secret", kv_version="kv-v1") is True
    )
    assert policy_grants_write(rules, "legacy/key", kv_version="kv-v2") is True
    assert policy_grants_write(rules, "legacy/secret", kv_version="kv-v2") is False


def test_plus_wildcard_does_not_cross_slash() -> None:
    assert vault_glob_matches("osd-sre/+/key", "osd-sre/a/key") is True
    assert vault_glob_matches("osd-sre/+/key", "osd-sre/a/b/key") is False


def test_kv2_raw_api_path_matching_handles_plus_and_rejects_missing_data_prefix() -> (
    None
):
    hcl = """
    path "osd-sre/+/key" {
      capabilities = ["update"]
    }
    path "osd-sre/foo/*" {
      capabilities = ["create", "update"]
    }
    """
    rules = parse_vault_policy_hcl("pol", hcl)
    assert policy_grants_write(rules, "osd-sre/key", kv_version="kv-v2") is True
    assert policy_grants_write(rules, "osd-sre/foo/secret", kv_version="kv-v2") is False
    assert policy_grants_write(rules, "osd-sre/foo/secret", kv_version="kv-v1") is True


def test_derive_pickup_mode_exact_recycle_and_no_reloader_prefix_heuristic() -> None:
    assert derive_pickup_mode({"qontract.recycle": "true"}, {}) == (
        "qontract-recycle",
        "annotation:qontract.recycle",
    )
    assert derive_pickup_mode({"qontract.recycle": "True"}, {}) == (
        "unknown",
        "unclassified",
    )
    assert derive_pickup_mode({"reloader.stakater.com/ignore": "true"}, {}) == (
        "unknown",
        "unclassified",
    )
    assert derive_pickup_mode(
        {"reloader.stakater.com/match": "true"}, {"pickupMode": "reloader"}
    ) == ("reloader", "declared-metadata")


def test_unscoped_multi_instance_data_raises_value_error() -> None:
    with pytest.raises(ValueError, match="Multiple Vault instances found"):
        build_inventory(_sample_gql_data(), vault_instance=None)


def test_build_inventory_scopes_vault_instance_and_separates_owners() -> None:
    records = {
        r.vault_path: r
        for r in build_inventory(
            _sample_gql_data(), vault_instance="https://vault.devshift.net"
        )
    }

    ims = records["osd-sre/ims/ims-prod"]
    assert ims.kv_version == "kv-v2"
    assert ims.owners == ("app-sre", "sre")
    assert ims.owner_source == "vault-rbac-write"
    assert ims.write_rbac_roles == ("app-sre", "sre")
    assert ims.consumers[0].pickup_mode == "qontract-recycle"
    assert ims.is_opaque_unclassified is True

    sast = records["app-sre/creds/sast"]
    assert sast.kv_version == "kv-v1"
    assert sast.owners == ("app-sre",)
    assert sast.owner_source == "vault-rbac-write"
    assert sast.is_shared_secret is True
    assert sast.is_opaque_unclassified is True

    pull = records["app-sre/creds/global-pull-secret"]
    assert pull.credential_type == "pull-secret"
    assert pull.is_opaque_unclassified is False

    rds = records[
        "app-sre/integrations-output/external-resources/backplanep05ue1/backplane-prod/backplane-db-rds"
    ]
    assert rds.owners == ("backplane",)
    assert rds.owner_source == "graphql-er-spec"
    assert rds.producer == "erv2"
    assert rds.credential_type == "rds-password"
    assert rds.is_opaque_unclassified is False


def test_er_spec_respects_managed_flag_and_supports_cloudflare_and_default_name() -> (
    None
):
    raw = _sample_raw_gql_data()
    raw["namespaces"][0]["externalResources"].append({
        "provider": "cloudflare",
        "provisioner": {"name": "cf-acct"},
        "resources": [
            {
                "provider": "cloudflare_zone",
                "identifier": "my-zone",
                "managed_by_erv2": True,
                "delete": False,
            }
        ],
    })
    raw["namespaces"][0]["openshiftResources"].append({
        "provider": "vault-secret",
        "path": "app-sre/integrations-output/external-resources/backplanep05ue1/backplane-prod/my-zone-cloudflare-zone",
        "version": 1,
        "name": "my-zone-cf",
        "type": "Opaque",
        "annotations": None,
        "labels": None,
    })
    # Unmanaged namespace ER specs must be ignored
    raw["namespaces"].append({
        "name": "unmanaged-er-ns",
        "path": "/services/other/namespaces/unmanaged.yml",
        "delete": False,
        "managedExternalResources": False,
        "cluster": {"name": "backplanep05ue1"},
        "environment": {"name": "production", "servicePhase": "prod"},
        "app": {
            "name": "other",
            "appCode": "APP-OT01",
            "serviceOwners": [],
            "escalationPolicy": {"name": "other-esc"},
        },
        "openshiftResources": [
            {
                "provider": "vault-secret",
                "path": "app-sre/integrations-output/external-resources/backplanep05ue1/unmanaged-er-ns/ignored-db-rds",
                "version": 1,
                "name": "ignored-db-rds",
                "type": "Opaque",
                "annotations": None,
                "labels": None,
            }
        ],
        "sharedResources": [],
        "externalResources": [
            {
                "provider": "aws",
                "provisioner": {"name": "other-aws"},
                "resources": [
                    {
                        "provider": "rds",
                        "identifier": "ignored-db",
                        "output_resource_name": None,
                        "managed_by_erv2": True,
                        "delete": False,
                    }
                ],
            }
        ],
    })

    records = {
        r.vault_path: r
        for r in build_inventory(
            _sample_gql_data(raw), vault_instance="https://vault.devshift.net"
        )
    }
    cf = records[
        "app-sre/integrations-output/external-resources/backplanep05ue1/backplane-prod/my-zone-cloudflare-zone"
    ]
    assert cf.owners == ("backplane",)
    assert cf.owner_source == "graphql-er-spec"
    assert cf.producer == "erv2"

    ignored = records[
        "app-sre/integrations-output/external-resources/backplanep05ue1/unmanaged-er-ns/ignored-db-rds"
    ]
    assert ignored.owner_source != "graphql-er-spec"


def test_filter_metrics_rows_and_markdown() -> None:
    records = build_inventory(
        _sample_gql_data(), vault_instance="https://vault.devshift.net"
    )

    filtered = filter_inventory(records, mount="osd-sre", only_gaps=True)
    assert [r.vault_path for r in filtered] == ["osd-sre/ims/ims-prod"]

    # app filter matches both owner roles and consuming apps
    by_owner = filter_inventory(records, app="sre")
    assert [r.vault_path for r in by_owner] == ["osd-sre/ims/ims-prod"]
    by_consumer = filter_inventory(records, app="backplane")
    assert len(by_consumer) == 4
    assert filter_inventory(records, app="nonexistent-app") == []

    buckets = compute_metric_buckets(records)
    assert (
        buckets[
            SecretInventoryMetricBucket(
                mount="osd-sre",
                kv_version="kv-v2",
                owner_source="vault-rbac-write",
                classified="false",
                shared="false",
            )
        ]
        == 1
    )
    assert (
        buckets[
            SecretInventoryMetricBucket(
                mount="app-sre",
                kv_version="kv-v1",
                owner_source="graphql-er-spec",
                classified="true",
                shared="false",
            )
        ]
        == 1
    )
    assert (
        buckets[
            SecretInventoryMetricBucket(
                mount="app-sre",
                kv_version="kv-v1",
                owner_source="vault-rbac-write",
                classified="false",
                shared="true",
            )
        ]
        == 1
    )

    rows = to_cli_rows(records)
    assert len(rows) == 4
    assert rows[0]["consumer_app_count"] == "1"
    md = render_markdown_report(records, vault_instance="https://vault.devshift.net")
    assert "# Vault Secret Inventory Report" in md
    assert "Internal use only" in md
    tables = _extract_json_tables(md)
    assert any(
        item["vault_path"] == "osd-sre/ims/ims-prod"
        for item in tables["Secret Paths"]["items"]
    )
    for section_name, table in tables.items():
        assert table["fields"], section_name
        assert all(f["sortable"] is True for f in table["fields"]), section_name
    for filterable_section in (
        "Coverage by Vault Mount",
        "Service / AppCode Scorecard",
        "Secret Paths",
    ):
        assert tables[filterable_section]["filter"] is True


def _extract_json_tables(md: str) -> dict[str, dict[str, Any]]:
    pattern = re.compile(
        r"^## (?P<section>[^\n]+)\n\n```json:table\n(?P<body>[\s\S]*?)\n```",
        re.MULTILINE,
    )
    return {
        m.group("section"): json.loads(m.group("body")) for m in pattern.finditer(md)
    }


def test_shared_blast_radius_section_and_all_human_writers() -> None:
    raw = _sample_raw_gql_data()
    raw["roles"].append({
        "name": "tenant-superuser",
        "description": "Tenant-wide superuser",
        "expirationDate": None,
        "oidc_permissions": [
            {
                "name": "tenant-superuser-vault",
                "service": "vault",
                "instance": {
                    "address": "https://vault.devshift.net",
                },
                "vault_policies": [{"name": "osd-sre-ims-rw"}],
            }
        ],
        "users": [{"org_username": "carol"}],
    })
    raw["namespaces"].append({
        "name": "other-app-prod",
        "path": "/services/other-app/namespaces/prod.yml",
        "delete": False,
        "managedExternalResources": False,
        "cluster": {"name": "appsrep09ue1"},
        "environment": {"name": "production", "servicePhase": "prod"},
        "app": {
            "name": "other-app",
            "appCode": "APP-OT01",
            "serviceOwners": [],
            "escalationPolicy": {"name": "other-esc"},
        },
        "openshiftResources": [
            {
                "provider": "vault-secret",
                "path": "app-sre/creds/sast",
                "version": 2,
                "name": "sast-creds",
                "type": None,
                "annotations": None,
                "labels": None,
            }
        ],
        "sharedResources": [],
        "externalResources": [],
    })

    records = build_inventory(
        _sample_gql_data(raw),
        vault_instance="https://vault.devshift.net",
    )
    by_path = {r.vault_path: r for r in records}

    ims = by_path["osd-sre/ims/ims-prod"]
    assert ims.owners == ("app-sre", "sre", "tenant-superuser")
    assert ims.write_rbac_roles == ("app-sre", "sre", "tenant-superuser")

    md = render_markdown_report(records, vault_instance="https://vault.devshift.net")
    tables = _extract_json_tables(md)
    assert "Top Shared Secrets (Blast Radius)" in tables
    shared_table = tables["Top Shared Secrets (Blast Radius)"]
    assert shared_table["filter"] is True
    assert shared_table["items"] == [
        {
            "vault_path": "app-sre/creds/sast",
            "kv_version": "kv-v1",
            "env_scope": "prod-only",
            "rotation_ring": "unclassified",
            "rotation_path": "self-service-vault-rbac",
            "rotation_readiness": "auto-sync (manual restart)",
            "owners": "app-sre",
            "consuming_apps": 2,
            "clusters": 2,
            "total_refs": 2,
            "credential_type": "unknown",
        }
    ]


def test_environment_scope_cluster_blast_radius_and_service_scorecard() -> None:
    raw = _sample_raw_gql_data()
    # Add a stage namespace on a second cluster consuming both a prod secret
    # (creating a prod+non-prod secret) and a stage-only secret (non-prod).
    raw["namespaces"].append({
        "name": "billing-stage",
        "path": "/services/billing/namespaces/billing-stage.yml",
        "delete": False,
        "managedExternalResources": False,
        "cluster": {"name": "appsres09ue1"},
        "environment": {"name": "atlas-stage", "servicePhase": "stage"},
        "app": {
            "name": "billing",
            "appCode": "APP-BL01",
            "serviceOwners": [
                {"name": "Billing Owners", "email": "billing@example.com"},
            ],
            "escalationPolicy": {"name": "billing-esc"},
        },
        "openshiftResources": [
            {
                "provider": "vault-secret",
                "path": "osd-sre/ims/ims-prod",
                "version": 3,
                "name": "ims-stage",
                "type": "Opaque",
                "annotations": None,
                "labels": None,
            },
            {
                "provider": "vault-secret",
                "path": "osd-sre/ims/stage-only",
                "version": 1,
                "name": "stage-only",
                "type": "Opaque",
                "annotations": None,
                "labels": None,
            },
        ],
        "sharedResources": [],
        "externalResources": [],
    })

    records = build_inventory(
        _sample_gql_data(raw), vault_instance="https://vault.devshift.net"
    )
    by_path = {r.vault_path: r for r in records}

    assert by_path["osd-sre/ims/ims-prod"].env_scope == "prod+non-prod"
    assert by_path["osd-sre/ims/ims-prod"].clusters == (
        "appsres09ue1",
        "backplanep05ue1",
    )
    assert by_path["osd-sre/ims/stage-only"].env_scope == "non-prod"
    assert by_path["app-sre/creds/sast"].env_scope == "prod-only"

    rows = {row["vault_path"]: row for row in to_cli_rows(records)}
    assert rows["osd-sre/ims/ims-prod"]["env_scope"] == "prod+non-prod"
    assert rows["osd-sre/ims/ims-prod"]["cluster_count"] == "2"
    assert rows["osd-sre/ims/stage-only"]["env_scope"] == "non-prod"
    assert rows["osd-sre/ims/stage-only"]["cluster_count"] == "1"

    md = render_markdown_report(records, vault_instance="https://vault.devshift.net")
    assert re.search(r"\|\s*Distinct clusters affected\s*\|\s*2\s*\|\s*-\s*\|", md)
    tables = _extract_json_tables(md)

    env_table = tables["Coverage by Environment Scope"]
    assert all(f["sortable"] is True for f in env_table["fields"])
    assert env_table["items"] == [
        {
            "env_scope": "prod-only",
            "paths": 3,
            "share_pct": 60.0,
            "clusters": 1,
            "apps": 1,
            "kv1": 3,
            "opaque": 1,
            "opaque_pct": 33.3,
            "unknown_pickup": 3,
        },
        {
            "env_scope": "prod+non-prod",
            "paths": 1,
            "share_pct": 20.0,
            "clusters": 2,
            "apps": 2,
            "kv1": 0,
            "opaque": 1,
            "opaque_pct": 100.0,
            "unknown_pickup": 1,
        },
        {
            "env_scope": "non-prod",
            "paths": 1,
            "share_pct": 20.0,
            "clusters": 1,
            "apps": 1,
            "kv1": 0,
            "opaque": 1,
            "opaque_pct": 100.0,
            "unknown_pickup": 1,
        },
    ]

    service_table = tables["Service / AppCode Scorecard"]
    assert service_table["filter"] is True
    assert all(f["sortable"] is True for f in service_table["fields"])
    # backplane has 4 prod paths vs billing 0 prod paths -> backplane must appear first
    assert [item["app"] for item in service_table["items"]] == [
        "backplane",
        "billing",
    ]
    assert service_table["items"][0] == {
        "app": "backplane",
        "app_code": "APP-BP01",
        "service_owners": "Backplane Team (bp@example.com)",
        "escalation_policy": "bp-escalation",
        "paths": 4,
        "prod_paths": 4,
        "clusters": 1,
        "shared": 3,
        "mr_pinned": 1,
        "auto_recycle": 0,
        "erv1": 0,
        "erv2": 1,
        "kv1": 3,
        "opaque": 2,
        "opaque_pct": 50.0,
    }
    assert service_table["items"][1] == {
        "app": "billing",
        "app_code": "APP-BL01",
        "service_owners": "Billing Owners (billing@example.com)",
        "escalation_policy": "billing-esc",
        "paths": 2,
        "prod_paths": 0,
        "clusters": 1,
        "shared": 1,
        "mr_pinned": 2,
        "auto_recycle": 0,
        "erv1": 0,
        "erv2": 0,
        "kv1": 0,
        "opaque": 2,
        "opaque_pct": 100.0,
    }


def test_markdown_escapes_pipe_characters_and_serializes_json_tables() -> None:
    raw = _sample_raw_gql_data()
    raw["roles"][1]["name"] = 'sre|ops "quoted"'
    records = build_inventory(
        _sample_gql_data(raw), vault_instance="https://vault.devshift.net"
    )
    md = render_markdown_report(records, vault_instance="https://vault.devshift.net")
    tables = _extract_json_tables(md)
    ims_row = next(
        item
        for item in tables["Secret Paths"]["items"]
        if item["vault_path"] == "osd-sre/ims/ims-prod"
    )
    assert 'sre|ops "quoted"' in ims_row["owners"]


def test_empty_inventory_reports_zero_percent() -> None:
    md = render_markdown_report([], vault_instance="https://vault.devshift.net")
    assert re.search(r"\|\s*Unique Vault paths\s*\|\s*0\s*\|\s*0\.0%\s*\|", md)
    assert "100.0%" not in md


def test_query_inventory_data_returns_typed_qenerate_model() -> None:
    raw = _sample_raw_gql_data()

    def fake_query(q: str) -> dict[str, Any]:
        assert "query VaultSecretInventory" in q
        return raw

    result = query_inventory_data(fake_query)
    assert isinstance(result, VaultSecretInventoryQueryData)
    assert len(result.namespaces or []) == 1


def test_erv1_requires_exact_configured_prefix_without_suffix_fallback() -> None:
    raw = _sample_raw_gql_data()
    raw["namespaces"][0]["externalResources"][0]["resources"].append({
        "provider": "rds",
        "identifier": "legacy-db",
        "output_resource_name": "legacy-db-rds",
        "managed_by_erv2": False,
        "delete": False,
    })
    raw["namespaces"][0]["openshiftResources"].extend([
        {
            "provider": "vault-secret",
            "path": "app-sre/integrations-output/terraform-resources/backplanep05ue1/backplane-prod/legacy-db-rds",
            "version": 1,
            "name": "legacy-db-rds",
            "type": "Opaque",
            "annotations": None,
            "labels": None,
        },
        {
            "provider": "vault-secret",
            "path": "other/terraform-resources/backplanep05ue1/backplane-prod/legacy-db-rds",
            "version": 1,
            "name": "unrelated-db-rds",
            "type": "Opaque",
            "annotations": None,
            "labels": None,
        },
    ])

    records = {
        r.vault_path: r
        for r in build_inventory(
            _sample_gql_data(raw),
            vault_instance="https://vault.devshift.net",
            erv1_vault_output_path="app-sre/integrations-output",
        )
    }
    exact = records[
        "app-sre/integrations-output/terraform-resources/backplanep05ue1/backplane-prod/legacy-db-rds"
    ]
    assert exact.owners == ("backplane",)
    assert exact.owner_source == "graphql-er-spec"
    assert exact.producer == "terraform-resources"

    # Different prefix sharing only the terraform-resources/... suffix must not match ERv1
    unrelated = records[
        "other/terraform-resources/backplanep05ue1/backplane-prod/legacy-db-rds"
    ]
    assert unrelated.owner_source != "graphql-er-spec"

    # Without erv1_vault_output_path configured, ERv1 outputs are not guessed by suffix
    no_prefix_records = {
        r.vault_path: r
        for r in build_inventory(
            _sample_gql_data(raw),
            vault_instance="https://vault.devshift.net",
        )
    }
    assert (
        no_prefix_records[
            "app-sre/integrations-output/terraform-resources/backplanep05ue1/backplane-prod/legacy-db-rds"
        ].owner_source
        != "graphql-er-spec"
    )


def test_erv2_checks_managed_by_erv2_delete_and_outputs_secret_sync() -> None:
    raw = _sample_raw_gql_data()
    raw["external_resources_modules"].append({
        "provision_provider": "aws",
        "provider": "kms",
        "outputs_secret_sync": False,
    })
    raw["namespaces"][0]["externalResources"][0]["resources"].extend([
        {
            "provider": "rds",
            "identifier": "not-erv2-db",
            "output_resource_name": "not-erv2-db-rds",
            "managed_by_erv2": False,
            "delete": False,
        },
        {
            "provider": "rds",
            "identifier": "deleted-db",
            "output_resource_name": "deleted-db-rds",
            "managed_by_erv2": True,
            "delete": True,
        },
        {
            "provider": "kms",
            "identifier": "nosync-key",
            "output_resource_name": "nosync-key-kms",
            "managed_by_erv2": True,
            "delete": False,
        },
    ])
    base = (
        "app-sre/integrations-output/external-resources/backplanep05ue1/backplane-prod"
    )
    for secret_name in ("not-erv2-db-rds", "deleted-db-rds", "nosync-key-kms"):
        raw["namespaces"][0]["openshiftResources"].append({
            "provider": "vault-secret",
            "path": f"{base}/{secret_name}",
            "version": 1,
            "name": secret_name,
            "type": "Opaque",
            "annotations": None,
            "labels": None,
        })

    records = {
        r.vault_path: r
        for r in build_inventory(
            _sample_gql_data(raw), vault_instance="https://vault.devshift.net"
        )
    }
    assert records[f"{base}/backplane-db-rds"].owner_source == "graphql-er-spec"
    assert records[f"{base}/not-erv2-db-rds"].owner_source != "graphql-er-spec"
    assert records[f"{base}/deleted-db-rds"].owner_source != "graphql-er-spec"
    assert records[f"{base}/nosync-key-kms"].owner_source != "graphql-er-spec"


def test_mismatched_consumer_vault_instance_raises() -> None:
    data = _sample_gql_data()

    # Scoped mismatch raises instead of returning an empty inventory
    with pytest.raises(ValueError, match="does not match configured consumer"):
        build_inventory(
            data,
            vault_instance="https://vault.stage.devshift.net",
            consumer_vault_instance="https://vault.devshift.net",
        )

    # Unscoped single-instance mismatch also raises instead of returning empty
    single_raw = _sample_raw_gql_data()
    single_raw["vault_secret_engines"] = [
        e
        for e in single_raw["vault_secret_engines"]
        if e["instance"]["address"] == "https://vault.devshift.net"
    ]
    single_raw["vault_policies"] = [
        p
        for p in single_raw["vault_policies"]
        if p["instance"]["address"] == "https://vault.devshift.net"
    ]
    single_raw["vault_roles"] = [
        r
        for r in single_raw["vault_roles"]
        if r["instance"]["address"] == "https://vault.devshift.net"
    ]
    for role in single_raw["roles"]:
        role["oidc_permissions"] = [
            p
            for p in role["oidc_permissions"]
            if p["instance"]["address"] == "https://vault.devshift.net"
        ]
    with pytest.raises(ValueError, match="does not match configured consumer"):
        build_inventory(
            _sample_gql_data(single_raw),
            consumer_vault_instance="https://vault.stage.devshift.net",
        )

    # Equivalent normalized URLs (default port, uppercase, trailing slash) match
    prod_records = build_inventory(
        data,
        vault_instance="https://vault.devshift.net:443",
        consumer_vault_instance="HTTPS://VAULT.DEVSHIFT.NET/",
    )
    assert len(prod_records) == 4


def test_normalize_vault_address_and_scoped_validation() -> None:
    assert (
        normalize_vault_address("HTTPS://Vault.Example.COM:443/")
        == "https://vault.example.com"
    )
    assert normalize_vault_address("http://vault.local:80/") == "http://vault.local"
    assert (
        normalize_vault_address("https://vault.example.com:8200/")
        == "https://vault.example.com:8200"
    )
    assert (
        validate_scoped_consumer_vault(
            "https://vault.example.com:443", "https://vault.example.com"
        )
        == "https://vault.example.com"
    )
    with pytest.raises(ValueError, match=r"requires a configured vault\.server"):
        validate_scoped_consumer_vault("https://vault.example.com", None)
    with pytest.raises(ValueError, match="does not match configured"):
        validate_scoped_consumer_vault(
            "https://vault.stage.example.com", "https://vault.example.com"
        )
    assert (
        validate_scoped_vault_output_path(
            "https://vault.example.com", "/app-sre/integrations-output/"
        )
        == "app-sre/integrations-output"
    )
    assert validate_scoped_vault_output_path(None, "") is None
    with pytest.raises(ValueError, match="requires --vault-output-path"):
        validate_scoped_vault_output_path("https://vault.example.com", "")
    with pytest.raises(ValueError, match="requires --vault-output-path"):
        validate_scoped_vault_output_path("https://vault.example.com", "/")


def test_erv1_ignores_delete_and_preserves_s3_even_with_managed_by_erv2() -> None:
    raw = _sample_raw_gql_data()
    raw["namespaces"][0]["externalResources"][0]["resources"].extend([
        {
            "provider": "rds",
            "identifier": "erv1-del-db",
            "output_resource_name": "erv1-del-db-rds",
            "managed_by_erv2": False,
            "delete": True,
        },
        {
            "provider": "s3",
            "identifier": "my-bucket",
            "output_resource_name": "my-bucket-s3",
        },
    ])
    base_v1 = (
        "app-sre/integrations-output/terraform-resources/backplanep05ue1/backplane-prod"
    )
    raw["namespaces"][0]["openshiftResources"].extend([
        {
            "provider": "vault-secret",
            "path": f"{base_v1}/erv1-del-db-rds",
            "version": 1,
            "name": "erv1-del-db-rds",
            "type": "Opaque",
            "annotations": None,
            "labels": None,
        },
        {
            "provider": "vault-secret",
            "path": f"{base_v1}/my-bucket-s3",
            "version": 1,
            "name": "my-bucket-s3",
            "type": "Opaque",
            "annotations": None,
            "labels": None,
        },
    ])

    records = {
        r.vault_path: r
        for r in build_inventory(
            _sample_gql_data(raw),
            vault_instance="https://vault.devshift.net",
            erv1_vault_output_path="app-sre/integrations-output",
        )
    }
    assert records[f"{base_v1}/erv1-del-db-rds"].owner_source == "graphql-er-spec"
    assert records[f"{base_v1}/erv1-del-db-rds"].producer == "terraform-resources"
    assert records[f"{base_v1}/my-bucket-s3"].owner_source == "graphql-er-spec"
    assert records[f"{base_v1}/my-bucket-s3"].producer == "terraform-resources"


def test_erv1_excludes_aws_iam_role_managed_by_erv2() -> None:
    raw = _sample_raw_gql_data()
    base_v1 = (
        "app-sre/integrations-output/terraform-resources/backplanep05ue1/backplane-prod"
    )
    raw["vault_policies"].append({
        "name": "sre-role-rw",
        "instance": {"address": "https://vault.devshift.net"},
        "rules": f'path "{base_v1}/flagged-role-iam" {{ capabilities = ["update"] }}',
    })
    raw["roles"][1]["oidc_permissions"][0]["vault_policies"].append({
        "name": "sre-role-rw",
    })
    raw["namespaces"][0]["externalResources"][0]["resources"].extend([
        {
            "provider": "aws-iam-role",
            "identifier": "flagged-role",
            "output_resource_name": "flagged-role-iam",
            "managed_by_erv2": True,
        },
        {
            "provider": "aws-iam-role",
            "identifier": "unflagged-role",
            "output_resource_name": "unflagged-role-iam",
            "managed_by_erv2": False,
        },
    ])
    raw["namespaces"][0]["openshiftResources"].extend([
        {
            "provider": "vault-secret",
            "path": f"{base_v1}/flagged-role-iam",
            "version": 1,
            "name": "flagged-role-iam",
            "type": "Opaque",
            "annotations": None,
            "labels": None,
        },
        {
            "provider": "vault-secret",
            "path": f"{base_v1}/unflagged-role-iam",
            "version": 1,
            "name": "unflagged-role-iam",
            "type": "Opaque",
            "annotations": None,
            "labels": None,
        },
    ])

    records = {
        r.vault_path: r
        for r in build_inventory(
            _sample_gql_data(raw),
            vault_instance="https://vault.devshift.net",
            erv1_vault_output_path="app-sre/integrations-output",
        )
    }
    # Flagged aws-iam-role is excluded by ERv1 and unsupported by ERv2, so RBAC owners are preserved
    flagged = records[f"{base_v1}/flagged-role-iam"]
    assert flagged.owner_source == "vault-rbac-write"
    assert flagged.owners == ("app-sre", "sre")

    # Unflagged aws-iam-role remains attributed to ERv1 terraform-resources
    unflagged = records[f"{base_v1}/unflagged-role-iam"]
    assert unflagged.owner_source == "graphql-er-spec"
    assert unflagged.producer == "terraform-resources"
    assert unflagged.owners == ("backplane",)


def test_machine_roles_preserve_mount_and_approle_token_policies_precedence() -> None:
    raw = _sample_raw_gql_data()
    raw["vault_policies"].append({
        "name": "deny-ims-prod",
        "instance": {"address": "https://vault.devshift.net"},
        "rules": 'path "osd-sre/data/ims/ims-prod" { capabilities = ["deny"] }',
    })
    raw["vault_roles"].extend([
        {
            "name": "sync",
            "type": "kubernetes",
            "mount": {"_path": "k8s-writer/"},
            "instance": {"address": "https://vault.devshift.net"},
            "options": {
                "_type": "kubernetes",
                "bound_service_account_names": ["sync"],
                "bound_service_account_namespaces": ["ns-a"],
                "token_policies": [{"name": "osd-sre-ims-rw"}],
            },
        },
        {
            "name": "sync",
            "type": "kubernetes",
            "mount": {"_path": "k8s-denied/"},
            "instance": {"address": "https://vault.devshift.net"},
            "options": {
                "_type": "kubernetes",
                "bound_service_account_names": ["sync"],
                "bound_service_account_namespaces": ["ns-b"],
                "token_policies": [{"name": "deny-ims-prod"}],
            },
        },
        {
            "name": "ci-ro",
            "type": "approle",
            "mount": {"_path": "approle/"},
            "instance": {"address": "https://vault.devshift.net"},
            "options": {
                "_type": "approle",
                "policies": [{"name": "osd-sre-ims-rw"}],
                "token_policies": [{"name": "backplane-ro"}],
            },
        },
        {
            "name": "legacy-rw",
            "type": "approle",
            "mount": {"_path": "approle/"},
            "instance": {"address": "https://vault.devshift.net"},
            "options": {
                "_type": "approle",
                "policies": [{"name": "osd-sre-ims-rw"}],
                "token_policies": [],
            },
        },
    ])

    records = {
        r.vault_path: r
        for r in build_inventory(
            _sample_gql_data(raw), vault_instance="https://vault.devshift.net"
        )
    }
    ims = records["osd-sre/ims/ims-prod"]
    assert "kubernetes:k8s-writer/sync" in ims.machine_write_roles
    assert "kubernetes:k8s-denied/sync" not in ims.machine_write_roles
    assert "approle:approle/ci-ro" not in ims.machine_write_roles
    assert "approle:approle/legacy-rw" in ims.machine_write_roles


def test_tied_wildcard_patterns_break_tie_lexicographically() -> None:
    hcl = """
    path "osd-sre/data/+/key" {
      capabilities = ["deny"]
    }
    path "osd-sre/data/+/+" {
      capabilities = ["update"]
    }
    """
    # Same first_wild (13), both no_trailing_star (1), and equal priority tie-breaks
    # deterministically to the lexicographically winning pattern rather than merging.
    rules = parse_vault_policy_hcl("pol", hcl)
    assert policy_grants_write(rules, "osd-sre/ims/key") is False

    # Compare two matching equal-priority wildcards on osd-sre/data/a/b/c:
    hcl_equal_tie = """
    path "osd-sre/data/+/+/c" {
      capabilities = ["update"]
    }
    path "osd-sre/data/+/b/+" {
      capabilities = ["deny"]
    }
    """
    # "osd-sre/data/+/b/+" > "osd-sre/data/+/+/c" lexicographically ('b' > '+') -> deny wins
    tie_rules = parse_vault_policy_hcl("pol", hcl_equal_tie)
    assert policy_grants_write(tie_rules, "osd-sre/a/b/c") is False

    # Reverse capabilities: lexicographic winner ("osd-sre/data/+/b/+") grants update,
    # so the losing pattern's deny does NOT block it.
    hcl_equal_tie_rev = """
    path "osd-sre/data/+/+/c" {
      capabilities = ["deny"]
    }
    path "osd-sre/data/+/b/+" {
      capabilities = ["update"]
    }
    """
    rev_rules = parse_vault_policy_hcl("pol", hcl_equal_tie_rev)
    assert policy_grants_write(rev_rules, "osd-sre/a/b/c") is True


def test_qontract_cli_get_secret_inventory_smoke(mocker: MockerFixture) -> None:
    raw = _sample_raw_gql_data()
    # Add 3 more consumer apps on osd-sre/ims/ims-prod (4 total) to exercise max_consumers=None in JSON
    for idx in range(3):
        raw["namespaces"].append({
            "name": f"extra-app-{idx}-prod",
            "path": f"/services/extra-app-{idx}/namespaces/prod.yml",
            "delete": False,
            "managedExternalResources": False,
            "cluster": {"name": "appsrep09ue1"},
            "environment": {"name": "production", "servicePhase": "prod"},
            "app": {
                "name": f"extra-app-{idx}",
                "appCode": f"APP-EX0{idx}",
                "serviceOwners": [],
                "escalationPolicy": {"name": "esc"},
            },
            "openshiftResources": [
                {
                    "provider": "vault-secret",
                    "path": "osd-sre/ims/ims-prod",
                    "version": 2,
                    "name": "ims-secret",
                    "type": "Opaque",
                    "annotations": None,
                    "labels": None,
                }
            ],
            "sharedResources": [],
            "externalResources": [],
        })

    mocker.patch.object(qontract_cli.gql, "get_api")
    mocker.patch(
        "tools.cli_commands.secret_inventory.query_inventory_data",
        return_value=_sample_gql_data(raw),
    )
    mocker.patch(
        "tools.cli_commands.secret_inventory.get_configured_vault_server",
        return_value="https://vault.devshift.net",
    )
    mocker.patch(
        "tools.cli_commands.secret_inventory.get_configured_vault_output_path",
        return_value="app-sre/integrations-output",
    )

    runner = CliRunner()
    # Bare invocation (as run by app-interface-output) pulls vault.server and vault.output_path
    # from config and prints the full Markdown report on -o md.
    md_res = runner.invoke(
        qontract_cli.get,
        ["-o", "md", "secret-inventory"],
        obj={},
    )
    assert md_res.exit_code == 0, md_res.output
    assert "# Vault Secret Inventory Report" in md_res.output
    assert "**Vault Instance Scope:** `https://vault.devshift.net`" in md_res.output
    assert "## Coverage Summary" in md_res.output
    assert "## Secret Paths" in md_res.output
    assert '"osd-sre/ims/ims-prod"' in md_res.output

    json_res = runner.invoke(
        qontract_cli.get,
        [
            "-o",
            "json",
            "secret-inventory",
            "--vault-instance",
            "https://vault.devshift.net",
            "--vault-output-path",
            "app-sre/integrations-output",
            "--app",
            "sre",
            "--only-gaps",
        ],
        obj={},
    )
    assert json_res.exit_code == 0, json_res.output
    rows = json.loads(json_res.output)
    assert [row["vault_path"] for row in rows] == ["osd-sre/ims/ims-prod"]
    assert rows[0]["consumer_app_count"] == "4"
    assert (
        rows[0]["consumer_apps"] == "backplane, extra-app-0, extra-app-1, extra-app-2"
    )
    assert "(+1 more)" not in rows[0]["consumer_apps"]

    # Scoped CLI command fails closed when neither --vault-output-path nor vault.output_path is set
    mock_query = mocker.patch(
        "tools.cli_commands.secret_inventory.query_inventory_data"
    )
    mocker.patch(
        "tools.cli_commands.secret_inventory.get_configured_vault_output_path",
        return_value=None,
    )
    missing_prefix_res = runner.invoke(
        qontract_cli.get,
        [
            "secret-inventory",
            "--vault-instance",
            "https://vault.devshift.net",
        ],
        obj={},
    )
    assert missing_prefix_res.exit_code != 0
    assert "--vault-output-path" in missing_prefix_res.output
    mock_query.assert_not_called()

    # Scoped CLI command fails closed when vault.server is unset
    mocker.patch(
        "tools.cli_commands.secret_inventory.get_configured_vault_server",
        return_value=None,
    )
    fail_res = runner.invoke(
        qontract_cli.get,
        [
            "secret-inventory",
            "--vault-instance",
            "https://vault.devshift.net",
            "--vault-output-path",
            "app-sre/integrations-output",
        ],
        obj={},
    )
    assert fail_res.exit_code != 0
    assert "requires a configured vault.server" in fail_res.output
    mock_query.assert_not_called()


def test_get_configured_vault_output_path(mocker: MockerFixture) -> None:
    mocker.patch(
        "tools.cli_commands.secret_inventory.config.get_config",
        return_value={"vault": {"output_path": " /app-sre/integrations-output/ "}},
    )
    assert get_configured_vault_output_path() == "app-sre/integrations-output"

    mocker.patch(
        "tools.cli_commands.secret_inventory.config.get_config",
        return_value={"vault": {"output_path": " / "}},
    )
    assert get_configured_vault_output_path() is None

    mocker.patch(
        "tools.cli_commands.secret_inventory.config.get_config",
        return_value={},
    )
    assert get_configured_vault_output_path() is None


def test_derive_rotation_path_and_ring(caplog: pytest.LogCaptureFixture) -> None:
    assert derive_rotation_path("graphql-er-spec", "erv2", ()) == "appsre-erv2"
    assert (
        derive_rotation_path("graphql-er-spec", "terraform-resources", ())
        == "appsre-erv1"
    )
    assert (
        derive_rotation_path("vault-rbac-write", "cluster-bots", ())
        == "appsre-automation"
    )
    assert (
        derive_rotation_path("vault-rbac-write", "cert-manager", ())
        == "appsre-automation"
    )
    assert (
        derive_rotation_path("vault-rbac-write", "unknown", ())
        == "self-service-vault-rbac"
    )
    assert (
        derive_rotation_path("inferred-single-consumer", "unknown", ("approle:bot",))
        == "appsre-automation"
    )
    assert derive_rotation_path("unowned", "unknown", ()) == "unassigned"

    assert derive_rotation_ring("aws-iam-key", {}) == "P1-Outer"
    assert derive_rotation_ring("rds-password", {}) == "P2-Inner"
    assert derive_rotation_ring("elasticache-auth", {}) == "P2-Inner"
    assert derive_rotation_ring("msk-scram", {}) == "P2-Inner"
    assert derive_rotation_ring("pull-secret", {}) == "P2-Inner"
    assert derive_rotation_ring("ssh-key", {}) == "P2-Inner"
    assert derive_rotation_ring("tls-cert", {}) == "P3-Low"
    assert derive_rotation_ring("unknown", {}) == "unclassified"
    assert derive_rotation_ring("unknown", {"rotationRing": "p1-outer"}) == "P1-Outer"

    caplog.clear()
    with caplog.at_level("WARNING"):
        assert (
            derive_rotation_ring("unknown", {"rotationRing": "unknown"})
            == "unclassified"
        )
        assert (
            derive_rotation_ring("rds-password", {"rotationRing": "P9-Typo"})
            == "P2-Inner"
        )
    assert "Unrecognized declared rotationRing 'unknown'" in caplog.text
    assert "Unrecognized declared rotationRing 'P9-Typo'" in caplog.text


def test_mixed_pinning_unknown_mount_malformed_expiration_and_declared_ring(
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw = _sample_raw_gql_data()
    # Malformed expirationDate on app-sre logs a warning and is treated as active
    raw["roles"][0]["expirationDate"] = "not-a-date"
    # Add a second consumer for osd-sre/ims/ims-prod with version: 0 (mixed pinning)
    # and a secret on an unconfigured mount (kv_version == "unknown").
    raw["namespaces"][0]["openshiftResources"].extend([
        {
            "provider": "vault-secret",
            "path": "osd-sre/ims/ims-prod",
            "version": 0,
            "name": "ims-prod-unpinned",
            "type": "Opaque",
            "annotations": json.dumps({"qontract.recycle": "true"}),
            "labels": None,
        },
        {
            "provider": "vault-secret",
            "path": "unconfigured-mount/app/secret",
            "version": 1,
            "name": "unknown-mount-secret",
            "type": "Opaque",
            "annotations": None,
            "labels": None,
        },
    ])

    class _VaultSecretWithMeta(NamespaceOpenshiftResourceVaultSecretV1):
        metadata: dict[str, Any] | None = None

    gql_data = _sample_gql_data(raw)
    # Exercise merged_declared -> derive_rotation_ring plumbing through build_inventory
    assert gql_data.namespaces is not None
    assert gql_data.namespaces[0].openshift_resources is not None
    gql_data.namespaces[0].openshift_resources.append(
        _VaultSecretWithMeta(
            provider="vault-secret",
            path="osd-sre/ims/declared-ring",
            version=0,
            name="declared-ring",
            type="Opaque",
            annotations=None,
            labels=None,
            metadata={"rotationRing": "p1-outer"},
        )
    )

    caplog.clear()
    with caplog.at_level("WARNING"):
        records = build_inventory(
            gql_data,
            vault_instance="https://vault.devshift.net",
        )
    assert "Role app-sre has unparseable expirationDate 'not-a-date'" in caplog.text
    by_path = {r.vault_path: r for r in records}

    # Mixed pinning: 1 pinned (version=3) + 1 unpinned (version=0), both auto-recycle
    ims = by_path["osd-sre/ims/ims-prod"]
    assert ims.pinned_consumer_count == 1
    assert ims.rotation_readiness == "mixed-pin+recycle"
    assert ims.has_active_vault_writers is True
    assert "no-active-vault-write-users" not in ims.gaps

    # Unknown mount reports unknown-mount-version instead of auto-sync
    unknown_mount = by_path["unconfigured-mount/app/secret"]
    assert unknown_mount.kv_version == "unknown"
    assert unknown_mount.rotation_readiness == "unknown-mount-version"

    # Declared rotationRing flows through _append_consumer -> merged_declared -> rotation_ring
    declared = by_path["osd-sre/ims/declared-ring"]
    assert declared.rotation_ring == "P1-Outer"

    # Mixed pinning without auto-recycle on all refs -> mixed-pin (manual restart)
    raw_manual = _sample_raw_gql_data()
    raw_manual["namespaces"][0]["openshiftResources"].append({
        "provider": "vault-secret",
        "path": "osd-sre/ims/ims-prod",
        "version": 0,
        "name": "ims-prod-unpinned-no-recycle",
        "type": "Opaque",
        "annotations": None,
        "labels": None,
    })
    manual_by_path = {
        r.vault_path: r
        for r in build_inventory(
            _sample_gql_data(raw_manual),
            vault_instance="https://vault.devshift.net",
        )
    }
    assert (
        manual_by_path["osd-sre/ims/ims-prod"].rotation_readiness
        == "mixed-pin (manual restart)"
    )


def test_rotation_readiness_stale_owner_roles_and_report_legend() -> None:
    raw = _sample_raw_gql_data()
    # Mark both human roles that write osd-sre/ims/* as stale:
    # app-sre has an expired date, sre has zero users.
    raw["roles"][0]["expirationDate"] = "2020-01-01"
    raw["roles"][1]["users"] = []
    # Add unpinned KV v2 (version: 0) secrets, a pinned+recycled KV v2 secret,
    # and a KV v1 ERv1 IAM secret (version: 1 is ignored on KV v1 -> auto-sync).
    raw["namespaces"][0]["externalResources"][0]["resources"].append({
        "provider": "aws-iam-service-account",
        "identifier": "bp-iam",
        "output_resource_name": "bp-iam-creds",
    })
    raw["namespaces"][0]["openshiftResources"].extend([
        {
            "provider": "vault-secret",
            "path": "osd-sre/ims/auto-recycled",
            "version": 0,
            "name": "auto-recycled",
            "type": "Opaque",
            "annotations": json.dumps({"qontract.recycle": "true"}),
            "labels": None,
        },
        {
            "provider": "vault-secret",
            "path": "osd-sre/ims/unpinned-manual",
            "version": 0,
            "name": "unpinned-manual",
            "type": "Opaque",
            "annotations": None,
            "labels": None,
        },
        {
            "provider": "vault-secret",
            "path": "osd-sre/ims/pinned-recycled",
            "version": 4,
            "name": "pinned-recycled",
            "type": "Opaque",
            "annotations": json.dumps({"qontract.recycle": "true"}),
            "labels": None,
        },
        {
            "provider": "vault-secret",
            "path": "app-sre/integrations-output/terraform-resources/backplanep05ue1/backplane-prod/bp-iam-creds",
            "version": 1,
            "name": "bp-iam-creds",
            "type": "Opaque",
            "annotations": json.dumps({"qontract.recycle": "true"}),
            "labels": None,
        },
    ])

    records = build_inventory(
        _sample_gql_data(raw),
        vault_instance="https://vault.devshift.net",
        erv1_vault_output_path="app-sre/integrations-output",
    )
    by_path = {r.vault_path: r for r in records}

    auto = by_path["osd-sre/ims/auto-recycled"]
    assert auto.rotation_readiness == "auto-sync+recycle"
    assert auto.has_pinned_consumers is False
    assert auto.has_all_auto_recycle is True
    assert auto.has_active_vault_writers is False
    assert "no-active-vault-write-users" in auto.gaps

    unpinned_manual = by_path["osd-sre/ims/unpinned-manual"]
    assert unpinned_manual.rotation_readiness == "auto-sync (manual restart)"

    pinned_recycled = by_path["osd-sre/ims/pinned-recycled"]
    assert pinned_recycled.rotation_readiness == "mr-pinned+recycle"
    assert pinned_recycled.has_pinned_consumers is True
    assert pinned_recycled.has_all_auto_recycle is True

    iam = by_path[
        "app-sre/integrations-output/terraform-resources/backplanep05ue1/backplane-prod/bp-iam-creds"
    ]
    assert iam.kv_version == "kv-v1"
    assert iam.rotation_path == "appsre-erv1"
    assert iam.rotation_ring == "P1-Outer"
    assert iam.has_pinned_consumers is False
    assert iam.rotation_readiness == "auto-sync+recycle"
    assert "no-active-vault-write-users" not in iam.gaps

    # Active human role prevents no-active-vault-write-users even when another writer is stale
    raw_partial = _sample_raw_gql_data()
    raw_partial["roles"][0]["expirationDate"] = "2020-01-01"
    # roles[1] ("sre") still has active user "alice"
    partial_by_path = {
        r.vault_path: r
        for r in build_inventory(
            _sample_gql_data(raw_partial),
            vault_instance="https://vault.devshift.net",
        )
    }
    assert partial_by_path["osd-sre/ims/ims-prod"].has_active_vault_writers is True
    assert (
        "no-active-vault-write-users"
        not in partial_by_path["osd-sre/ims/ims-prod"].gaps
    )
    assert partial_by_path["app-sre/creds/sast"].has_active_vault_writers is False
    assert "no-active-vault-write-users" in partial_by_path["app-sre/creds/sast"].gaps

    md = render_markdown_report(records, vault_instance="https://vault.devshift.net")
    assert "## How to Read This Report" in md
    assert "<details>" in md
    assert "Column &amp; Term Legend (click to expand)" in md
    assert "no-active-vault-write-users" in md
    assert "## Coverage by Rotation Path" in md
    tables = _extract_json_tables(md)
    rp_items = {
        item["rotation_path"]: item
        for item in tables["Coverage by Rotation Path"]["items"]
    }
    assert rp_items["appsre-erv1"]["paths"] == 1
    assert rp_items["appsre-erv1"]["p1_outer"] == 1
    assert rp_items["appsre-erv1"]["mr_pinned"] == 0
    assert rp_items["appsre-erv1"]["auto_recycle"] == 1
    assert rp_items["appsre-erv2"]["paths"] == 1
    assert rp_items["appsre-erv2"]["p2_inner"] == 1
    assert rp_items["self-service-vault-rbac"]["mr_pinned"] == 2
    assert rp_items["self-service-vault-rbac"]["auto_recycle"] == 3

    service_row = tables["Service / AppCode Scorecard"]["items"][0]
    assert service_row["erv1"] == 1
    assert service_row["erv2"] == 1
    assert service_row["mr_pinned"] == 2
    assert service_row["auto_recycle"] == 4

    rows = {row["vault_path"]: row for row in to_cli_rows(records)}
    assert rows[iam.vault_path]["rotation_ring"] == "P1-Outer"
    assert rows[iam.vault_path]["rotation_path"] == "appsre-erv1"
    assert rows[iam.vault_path]["rotation_readiness"] == "auto-sync+recycle"
