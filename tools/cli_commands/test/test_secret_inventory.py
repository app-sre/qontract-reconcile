from __future__ import annotations

import json
import re
from typing import Any

import pytest

from reconcile.gql_definitions.vault_secret_inventory.vault_secret_inventory import (
    VaultSecretInventoryQueryData,
)
from tools.cli_commands.secret_inventory import (
    DEFAULT_ADMIN_ROLE_RE,
    SecretInventoryMetricBucket,
    build_inventory,
    compute_metric_buckets,
    derive_pickup_mode,
    filter_inventory,
    parse_vault_policy_hcl,
    policy_grants_write,
    query_inventory_data,
    render_markdown_report,
    to_cli_rows,
    vault_glob_matches,
)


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
        "namespaces": [
            {
                "name": "backplane-prod",
                "path": "/services/backplane/namespaces/backplane-prod.yml",
                "delete": False,
                "managedExternalResources": True,
                "cluster": {"name": "backplanep05ue1"},
                "environment": {"name": "production"},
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
    assert ims.owners == ("sre",)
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


def test_default_admin_role_regex_is_anchored() -> None:
    for admin_role in (
        "app-sre",
        "app-sre-emeritus",
        "app-sre-vault",
        "app-sre-admin",
        "app-sre-vault-admin",
        "vault-admin",
        "root",
        "qontract-reconcile",
        "vault-manager",
    ):
        assert DEFAULT_ADMIN_ROLE_RE.search(admin_role) is not None, admin_role

    for non_admin_role in (
        "grassroots-team",
        "my-root-role",
        "app-sre-tenant",
        "team-vault-admin-ro",
    ):
        assert DEFAULT_ADMIN_ROLE_RE.search(non_admin_role) is None, non_admin_role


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
    assert ims.owners == ("sre",)
    assert ims.owner_source == "vault-rbac-write"
    assert ims.admin_write_rbac_roles == ("app-sre",)
    assert ims.consumers[0].pickup_mode == "qontract-recycle"
    assert ims.is_opaque_unclassified is True

    sast = records["app-sre/creds/sast"]
    assert sast.kv_version == "kv-v1"
    assert sast.owners == ("app-sre",)
    assert sast.owner_source == "vault-rbac-admin-only"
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
        "environment": {"name": "production"},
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
                owner_source="vault-rbac-admin-only",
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
    assert "`osd-sre/ims/ims-prod`" in md


def test_superuser_role_pattern_and_shared_blast_radius_section() -> None:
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
        "environment": {"name": "production"},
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
        superuser_role_pattern=re.compile(r"^tenant-superuser$"),
    )
    by_path = {r.vault_path: r for r in records}

    ims = by_path["osd-sre/ims/ims-prod"]
    assert ims.owners == ("sre",)
    assert ims.superuser_write_rbac_roles == ("tenant-superuser",)

    md = render_markdown_report(records, vault_instance="https://vault.devshift.net")
    assert "## Top Shared Secrets (Blast Radius)" in md
    assert re.search(
        r"\|\s*`app-sre/creds/sast`\s*\|\s*kv-v1\s*\|\s*app-sre\s*\|\s*2\s*\|\s*2\s*\|\s*`unknown`\s*\|",
        md,
    )


def test_markdown_escapes_pipe_characters() -> None:
    raw = _sample_raw_gql_data()
    raw["roles"][1]["name"] = "sre|ops"
    records = build_inventory(
        _sample_gql_data(raw), vault_instance="https://vault.devshift.net"
    )
    md = render_markdown_report(records, vault_instance="https://vault.devshift.net")
    assert "sre&#124;ops" in md


def test_query_inventory_data_returns_typed_qenerate_model() -> None:
    raw = _sample_raw_gql_data()

    def fake_query(q: str) -> dict[str, Any]:
        assert "query VaultSecretInventory" in q
        return raw

    result = query_inventory_data(fake_query)
    assert isinstance(result, VaultSecretInventoryQueryData)
    assert len(result.namespaces or []) == 1
