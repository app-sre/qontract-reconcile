"""Unit tests for ManagedSsoClientService."""

from unittest.mock import MagicMock, patch

import pytest
from qontract_utils.keycloak_api import (
    ManagedKeycloakClient,
    ManagedKeycloakProtocolMapper,
)
from qontract_utils.secret_reader import SecretNotFoundError
from structlog.testing import capture_logs

from qontract_api.cache.base import CacheBackend
from qontract_api.config import Settings
from qontract_api.integrations.managed_sso_client.domain import (
    KeycloakInstanceRef,
    ManagedSsoClientDesiredState,
    ManagedSsoClientManagementSecret,
    OidcDesiredState,
    ProtocolMapperDesiredState,
)
from qontract_api.integrations.managed_sso_client.keycloak_workspace_client import (
    KeycloakWorkspaceClient,
)
from qontract_api.integrations.managed_sso_client.schemas import (
    ManagedSsoClientActionCreate,
    ManagedSsoClientActionDelete,
    ManagedSsoClientActionMoveTenantSecret,
    ManagedSsoClientActionUpdate,
)
from qontract_api.integrations.managed_sso_client.service import (
    ManagedSsoClientService,
)
from qontract_api.models import Secret, TaskStatus


@pytest.fixture
def mock_settings() -> Settings:
    from qontract_api.config import SecretSettings, VaultSettings

    return Settings(
        secrets=SecretSettings(
            providers=[VaultSettings(url="https://vault.example.com")],
            default_provider_url="https://vault.example.com",
        ),
    )


@pytest.fixture
def mock_cache() -> MagicMock:
    return MagicMock(spec=CacheBackend)


@pytest.fixture
def mock_keycloak() -> MagicMock:
    return MagicMock(spec=KeycloakWorkspaceClient)


@pytest.fixture
def mock_workspace_client_factory(mock_keycloak: MagicMock) -> MagicMock:
    return MagicMock(
        return_value={
            "https://sso.example.com/auth/realms/redhat-external": mock_keycloak
        }
    )


@pytest.fixture
def mock_secret_manager() -> MagicMock:
    mock = MagicMock()
    mock.list.return_value = []
    return mock


@pytest.fixture
def service(
    mock_secret_manager: MagicMock,
    mock_cache: MagicMock,
    mock_settings: Settings,
    mock_workspace_client_factory: MagicMock,
) -> ManagedSsoClientService:
    return ManagedSsoClientService(
        secret_manager=mock_secret_manager,
        cache=mock_cache,
        settings=mock_settings,
        workspace_client_factory=mock_workspace_client_factory,
    )


def _keycloak_instance() -> KeycloakInstanceRef:
    return KeycloakInstanceRef(
        url="https://sso.example.com/auth/realms/redhat-external",
        initial_access_token=Secret(
            secret_manager_url="https://vault.example.com",
            path="app-sre/keycloak/iat",
            field="token",
        ),
    )


def _desired(
    client_id: str = "my-app-ci-bot", **oidc_overrides: object
) -> ManagedSsoClientDesiredState:
    return ManagedSsoClientDesiredState(
        client_id=client_id,
        keycloak_instance=_keycloak_instance(),
        oidc=OidcDesiredState(
            redirect_uris=["https://example.com/callback"], **oidc_overrides
        ),
    )


def _management(
    client_id: str = "my-app-ci-bot", **overrides: object
) -> ManagedSsoClientManagementSecret:
    defaults: dict[str, object] = {
        "client_id": client_id,
        "client_secret": "s3cr3t",
        "registration_access_token": "reg-token",
        "issuer": "https://sso.example.com/auth/realms/redhat-external",
        # matches ManagedSsoClientSettings.default_output_vault_path_prefix's
        # real default - must stay in sync so tests that don't set `output`
        # don't spuriously trigger tenant-secret-path drift detection.
        "tenant_secret_path": (
            f"app-sre/integrations-throughput/managed-sso-client/output/{client_id}"
        ),
    }
    return ManagedSsoClientManagementSecret(**{**defaults, **overrides})


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


def test_reconcile_creates_new_client(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
    mock_settings: Settings,
) -> None:
    mock_secret_manager.list.return_value = []
    mock_keycloak.register_client.return_value = ManagedKeycloakClient(
        client_id="my-app-ci-bot",
        secret="s3cr3t",
        registration_access_token="reg-token",
        redirect_uris=["https://example.com/callback"],
    )

    result = service.reconcile([_desired()], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    assert result.applied_count == 1
    action = result.applied_actions[0]
    assert isinstance(action, ManagedSsoClientActionCreate)
    assert action.tenant_secret_path == (
        f"{mock_settings.managed_sso_client.default_output_vault_path_prefix}"
        "/my-app-ci-bot"
    )
    mock_keycloak.register_client.assert_called_once()
    # two writes: AppSRE-owned management secret + tenant-facing secret
    assert mock_secret_manager.write.call_count == 2


def test_create_succeeds_for_real_public_client(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    """A genuinely public client never gets a secret from Keycloak.

    That's expected, not a failure, and must not crash on write.
    """
    mock_secret_manager.list.return_value = []
    mock_keycloak.register_client.return_value = ManagedKeycloakClient(
        client_id="my-app-ci-bot",
        secret=None,
        public_client=True,
        registration_access_token="reg-token",
        redirect_uris=["https://example.com/callback"],
    )

    result = service.reconcile([_desired(access_type="public")], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    assert result.applied_count == 1
    written_data = [call.args[1] for call in mock_secret_manager.write.call_args_list]
    assert all("client_secret" not in data for data in written_data)


def test_create_still_raises_when_confidential_client_gets_no_secret(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    """A missing secret is still an error for a non-public client."""
    mock_secret_manager.list.return_value = []
    mock_keycloak.register_client.return_value = ManagedKeycloakClient(
        client_id="my-app-ci-bot",
        secret=None,
        public_client=False,
        registration_access_token="reg-token",
        redirect_uris=["https://example.com/callback"],
    )

    result = service.reconcile([_desired()], dry_run=False)

    assert result.status == TaskStatus.FAILED
    assert result.applied_count == 0
    assert "did not return a client_secret" in result.errors[0]


def test_create_rolls_back_keycloak_registration_on_vault_write_failure(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    mock_secret_manager.list.return_value = []
    mock_secret_manager.write.side_effect = RuntimeError("vault unreachable")
    mock_keycloak.register_client.return_value = ManagedKeycloakClient(
        client_id="my-app-ci-bot",
        secret="s3cr3t",
        registration_access_token="reg-token",
        redirect_uris=["https://example.com/callback"],
    )

    result = service.reconcile([_desired()], dry_run=False)

    assert result.status == TaskStatus.FAILED
    assert result.applied_count == 0
    mock_keycloak.delete_client.assert_called_once_with(
        client_id="my-app-ci-bot", registration_access_token="reg-token"
    )


def test_create_rolls_back_management_secret_and_keycloak_on_tenant_secret_write_failure(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
    mock_settings: Settings,
) -> None:
    """A failed tenant-secret write must not leave a client Vault can't self-heal.

    If the management secret write succeeds but the tenant secret write then
    fails, the client must not be left half-created: the next reconcile would
    otherwise see the management secret's recorded tenant_secret_path already
    matching desired, believe everything is fine, and never retry.
    """
    mock_secret_manager.list.return_value = []
    mock_secret_manager.write.side_effect = [None, RuntimeError("vault unreachable")]
    mock_keycloak.register_client.return_value = ManagedKeycloakClient(
        client_id="my-app-ci-bot",
        secret="s3cr3t",
        registration_access_token="reg-token",
        redirect_uris=["https://example.com/callback"],
    )

    result = service.reconcile([_desired()], dry_run=False)

    assert result.status == TaskStatus.FAILED
    assert result.applied_count == 0
    management_path = (
        f"{mock_settings.managed_sso_client.vault_path_prefix}/my-app-ci-bot"
    )
    mock_secret_manager.delete.assert_called_once()
    assert mock_secret_manager.delete.call_args.args[0].path == management_path
    mock_keycloak.delete_client.assert_called_once_with(
        client_id="my-app-ci-bot", registration_access_token="reg-token"
    )


def test_create_reports_keycloak_bad_request_error_without_rollback(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    """A 400 registering a client is reported as a task error, not swallowed.

    Interpreting *why* Keycloak returned 400 (e.g. a clientId collision) is
    qontract_utils.keycloak_api's job (KeycloakBadRequestError's message) -
    this only verifies the error surfaces through to the caller and that
    nothing was rolled back, since register_client itself never succeeded.
    """
    from qontract_utils.keycloak_api import KeycloakBadRequestError

    mock_secret_manager.list.return_value = []
    mock_keycloak.register_client.side_effect = KeycloakBadRequestError(
        "Keycloak rejected registration of client 'my-app-ci-bot' with 400 Bad "
        "Request; the most common cause is that this clientId is already "
        "registered on Keycloak. Keycloak response: {}"
    )

    result = service.reconcile([_desired()], dry_run=False)

    assert result.status == TaskStatus.FAILED
    assert result.applied_count == 0
    assert "already registered on Keycloak" in result.errors[0]
    mock_keycloak.delete_client.assert_not_called()


# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------


def test_reconcile_no_changes_produces_no_actions(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    desired = _desired()
    assert desired.oidc is not None
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.return_value = _management(
        desired.client_id
    ).model_dump()
    mock_keycloak.get_client.return_value = desired.oidc.to_managed_keycloak_client(
        client_id=desired.client_id, enabled=desired.enabled
    )

    result = service.reconcile([desired], dry_run=True)

    assert result.actions == []
    assert result.status == TaskStatus.SUCCESS


@pytest.mark.parametrize("dry_run", [True, False])
def test_reconcile_empty_logout_uris_with_omitted_live_attribute(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
    dry_run: bool,
) -> None:
    desired = _desired(post_logout_redirect_uris=[])
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.return_value = _management().model_dump()
    # Keycloak removes the empty attribute sent by to_raw().
    raw = desired.to_managed_keycloak_client().to_raw()
    mock_keycloak.get_client.return_value = ManagedKeycloakClient.from_raw(
        raw.model_copy(update={"attributes": {}})
    )

    result = service.reconcile([desired], dry_run=dry_run)

    assert result.status == TaskStatus.SUCCESS
    assert result.errors == []
    assert result.actions == []
    assert result.applied_count == 0
    mock_keycloak.update_client.assert_not_called()
    mock_secret_manager.write.assert_not_called()


def test_reconcile_detects_drift_and_updates(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    desired = _desired(web_origins=["https://new-origin.example.com"])
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.return_value = _management(
        desired.client_id
    ).model_dump()
    # current state on Keycloak has no web_origins - drift detected
    mock_keycloak.get_client.return_value = ManagedKeycloakClient(
        client_id=desired.client_id,
        redirect_uris=["https://example.com/callback"],
    )
    mock_keycloak.update_client.return_value = ManagedKeycloakClient(
        client_id=desired.client_id,
        redirect_uris=["https://example.com/callback"],
        registration_access_token="new-reg-token",
    )

    result = service.reconcile([desired], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    assert len(result.applied_actions) == 1
    action = result.applied_actions[0]
    assert isinstance(action, ManagedSsoClientActionUpdate)
    mock_keycloak.update_client.assert_called_once()
    mock_secret_manager.write.assert_called_once()
    _written_path, written_data = mock_secret_manager.write.call_args.args
    assert written_data["registration_access_token"] == "new-reg-token"
    assert written_data["client_secret"] == "s3cr3t"  # unchanged by update


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("other_field_changed", [True, False])
@pytest.mark.parametrize("mapper_drift", [True, False])
def test_unrelated_update_omits_all_mappers(
    mock_secret_manager: MagicMock,
    mock_cache: MagicMock,
    mock_settings: Settings,
    dry_run: bool,
    other_field_changed: bool,
    mapper_drift: bool,
) -> None:
    mapper = ManagedKeycloakProtocolMapper(
        name="audience",
        protocol_mapper="oidc-audience-mapper",
        config={"access.token.claim": "true", "id.token.claim": "false"},
    )
    desired = _desired(
        web_origins=["https://new-origin.example.com"],
        protocol_mappers=[
            ProtocolMapperDesiredState.model_validate(mapper.model_dump())
        ],
    )
    live_mapper = mapper.model_copy(
        update={
            "config": {
                **mapper.config,
                "included.custom.audience": "retained-api",
                "access.token.claim": "false" if mapper_drift else "true",
            }
        }
    )
    current = desired.to_managed_keycloak_client().model_copy(
        update={
            "protocol_mappers": [
                live_mapper,
                ManagedKeycloakProtocolMapper(
                    name="Client ID",
                    protocol_mapper="oidc-usersessionmodel-note-mapper",
                    config={"user.session.note": "clientId", "claim.name": "clientId"},
                ),
            ],
            "web_origins": []
            if other_field_changed
            else ["https://new-origin.example.com"],
        }
    )
    mock_cache.get_obj.return_value = current
    api = MagicMock()
    api.url = desired.keycloak_instance.url
    api.update_client.return_value = current.model_copy(
        update={
            "web_origins": ["https://new-origin.example.com"],
            "registration_access_token": "new-reg-token",
        }
    )
    workspace = KeycloakWorkspaceClient(api, mock_cache, mock_settings)
    service = ManagedSsoClientService(
        secret_manager=mock_secret_manager,
        cache=mock_cache,
        settings=mock_settings,
        workspace_client_factory=MagicMock(return_value={api.url: workspace}),
    )
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.return_value = _management().model_dump()

    result = service.reconcile([desired], dry_run=dry_run)

    assert result.status == (
        TaskStatus.FAILED if dry_run and mapper_drift else TaskStatus.SUCCESS
    )
    assert len(result.errors) == (1 if dry_run and mapper_drift else 0)
    assert result.actions == (
        [ManagedSsoClientActionUpdate(client_id=desired.client_id)]
        if other_field_changed
        else []
    )
    if dry_run or not other_field_changed:
        assert result.applied_count == 0
        api.update_client.assert_not_called()
        mock_secret_manager.write.assert_not_called()
    else:
        assert result.applied_count == 1
        sent = api.update_client.call_args.kwargs["data"]
        assert sent.web_origins == ["https://new-origin.example.com"]
        assert "protocolMappers" not in sent.to_raw().model_dump(exclude_none=True)
        api.get_client.assert_not_called()
        written_data = mock_secret_manager.write.call_args.args[1]
        assert written_data["registration_access_token"] == "new-reg-token"
        assert written_data["client_secret"] == "s3cr3t"
        mock_cache.get_obj.return_value = api.update_client.return_value

        assert service.reconcile([desired], dry_run=False).actions == []
        api.update_client.assert_called_once()


def test_update_reports_keycloak_bad_request_error(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    """A 400 updating a client is reported as a task error, not swallowed.

    Interpreting *why* Keycloak returned 400 (e.g. an invalid field value) is
    qontract_utils.keycloak_api's job (KeycloakBadRequestError's message) -
    this only verifies the error surfaces through to the caller.
    """
    from qontract_utils.keycloak_api import KeycloakBadRequestError

    desired = _desired(web_origins=["https://new-origin.example.com"])
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.return_value = _management(
        desired.client_id
    ).model_dump()
    mock_keycloak.get_client.return_value = ManagedKeycloakClient(
        client_id=desired.client_id,
        redirect_uris=["https://example.com/callback"],
    )
    mock_keycloak.update_client.side_effect = KeycloakBadRequestError(
        f"Keycloak rejected the update of client {desired.client_id!r} with "
        "400 Bad Request. Keycloak response: Invalid web origin"
    )

    result = service.reconcile([desired], dry_run=False)

    assert result.status == TaskStatus.FAILED
    assert result.applied_count == 0
    assert "Invalid web origin" in result.errors[0]


def test_reconcile_detects_order_only_list_drift_as_no_change(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    """Keycloak returns list fields from a Set - order-only diffs are not drift."""
    desired = _desired(
        web_origins=[
            "https://a.example.com",
            "https://b.example.com",
        ]
    )
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.return_value = _management(
        desired.client_id
    ).model_dump()
    assert desired.oidc is not None
    mock_keycloak.get_client.return_value = desired.oidc.to_managed_keycloak_client(
        client_id=desired.client_id, enabled=desired.enabled
    ).model_copy(
        update={
            "web_origins": [
                "https://b.example.com",
                "https://a.example.com",
            ]
        }
    )

    result = service.reconcile([desired], dry_run=True)

    assert result.actions == []
    assert result.status == TaskStatus.SUCCESS
    mock_keycloak.update_client.assert_not_called()


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("mapper_drift", [True, False])
def test_reconcile_reports_error_when_optional_client_scopes_change(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
    dry_run: bool,
    mapper_drift: bool,
) -> None:
    """Scope changes on an existing client must fail loudly, not loop forever.

    Keycloak's registration API silently ignores scope changes on PUT - an
    ordinary update action would never actually apply and would re-trigger
    every reconcile.
    """
    desired = _desired(
        optional_client_scopes=["groups"],
        protocol_mappers=[
            ProtocolMapperDesiredState(
                name="audience", protocol_mapper="oidc-audience-mapper"
            )
        ]
        if mapper_drift
        else None,
    )
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.return_value = _management(
        desired.client_id
    ).model_dump()
    mock_keycloak.get_client.return_value = ManagedKeycloakClient(
        client_id=desired.client_id,
        redirect_uris=["https://example.com/callback"],
        optional_client_scopes=["offline_access"],
    )

    result = service.reconcile([desired], dry_run=dry_run)

    assert result.status == TaskStatus.FAILED
    assert result.actions == []
    assert len(result.errors) == 1
    assert result.errors[0].startswith(f"{desired.client_id}: ")
    assert "optional_client_scopes" in result.errors[0]
    assert "delete and recreate" in result.errors[0].lower()
    mock_keycloak.update_client.assert_not_called()


def test_reconcile_reports_error_when_default_client_scopes_change(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    desired = _desired(default_client_scopes=["email"])
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.return_value = _management(
        desired.client_id
    ).model_dump()
    mock_keycloak.get_client.return_value = ManagedKeycloakClient(
        client_id=desired.client_id,
        redirect_uris=["https://example.com/callback"],
        default_client_scopes=["profile"],
    )

    result = service.reconcile([desired], dry_run=True)

    assert result.status == TaskStatus.FAILED
    assert len(result.errors) == 1
    assert "default_client_scopes" in result.errors[0]
    mock_keycloak.update_client.assert_not_called()


def test_reconcile_allows_mutable_field_drift_alongside_unchanged_scopes(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    """A mutable field change must still produce an ordinary update action.

    Scope drift blocks updates; mutable settings reconcile normally.
    """
    desired = _desired(
        web_origins=["https://new-origin.example.com"],
        optional_client_scopes=["groups"],
    )
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.return_value = _management(
        desired.client_id
    ).model_dump()
    mock_keycloak.get_client.return_value = ManagedKeycloakClient(
        client_id=desired.client_id,
        redirect_uris=["https://example.com/callback"],
        optional_client_scopes=["groups"],
    )
    mock_keycloak.update_client.return_value = ManagedKeycloakClient(
        client_id=desired.client_id,
        redirect_uris=["https://example.com/callback"],
        registration_access_token="new-reg-token",
    )

    result = service.reconcile([desired], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    assert len(result.applied_actions) == 1
    assert isinstance(result.applied_actions[0], ManagedSsoClientActionUpdate)
    mock_keycloak.update_client.assert_called_once()


def test_update_token_persist_failure_raises_distinct_error(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    desired = _desired(web_origins=["https://new-origin.example.com"])
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.return_value = _management(
        desired.client_id
    ).model_dump()
    mock_keycloak.get_client.return_value = ManagedKeycloakClient(
        client_id=desired.client_id, redirect_uris=["https://example.com/callback"]
    )
    mock_keycloak.update_client.return_value = ManagedKeycloakClient(
        client_id=desired.client_id,
        redirect_uris=["https://example.com/callback"],
        registration_access_token="new-reg-token",
    )
    mock_secret_manager.write.side_effect = RuntimeError("vault down")

    result = service.reconcile([desired], dry_run=False)

    assert result.status == TaskStatus.FAILED
    assert result.applied_count == 0
    assert any("INCONSISTENT" in e for e in result.errors)


# ---------------------------------------------------------------------------
# Output path migration
# ---------------------------------------------------------------------------


def test_diff_detects_output_path_drift_even_when_keycloak_matches(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    """Changing `output` alone must not be a silent no-op."""
    custom_output = Secret(
        secret_manager_url="https://vault.example.com",
        path="app-interface/app-sre/glitchtip/dev",
    )
    desired = ManagedSsoClientDesiredState(
        client_id="my-app-ci-bot",
        keycloak_instance=_keycloak_instance(),
        oidc=OidcDesiredState(redirect_uris=["https://example.com/callback"]),
        output=custom_output,
    )
    mock_secret_manager.list.return_value = ["my-app-ci-bot"]
    mock_secret_manager.read_all.return_value = _management(
        "my-app-ci-bot"
    ).model_dump()
    # Keycloak-side config matches exactly - only output differs
    assert desired.oidc is not None
    mock_keycloak.get_client.return_value = desired.oidc.to_managed_keycloak_client(
        client_id=desired.client_id, enabled=desired.enabled
    )

    result = service.reconcile([desired], dry_run=True)

    assert len(result.actions) == 1
    action = result.actions[0]
    assert isinstance(action, ManagedSsoClientActionMoveTenantSecret)
    assert action.tenant_secret_path == "app-interface/app-sre/glitchtip/dev"


def test_update_moves_tenant_secret_without_touching_keycloak(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    """An output-path-only change must migrate the secret, not rotate Keycloak."""
    custom_output = Secret(
        secret_manager_url="https://vault.example.com",
        path="app-interface/app-sre/glitchtip/dev",
    )
    desired = ManagedSsoClientDesiredState(
        client_id="my-app-ci-bot",
        keycloak_instance=_keycloak_instance(),
        oidc=OidcDesiredState(redirect_uris=["https://example.com/callback"]),
        output=custom_output,
    )
    old_management = _management("my-app-ci-bot")
    mock_secret_manager.list.return_value = ["my-app-ci-bot"]
    mock_secret_manager.read_all.return_value = old_management.model_dump()
    assert desired.oidc is not None
    mock_keycloak.get_client.return_value = desired.oidc.to_managed_keycloak_client(
        client_id=desired.client_id, enabled=desired.enabled
    )

    result = service.reconcile([desired], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    mock_keycloak.update_client.assert_not_called()
    # get_client is called exactly once, during _diff_client - an
    # output-path-only update must not re-fetch or re-compare live state.
    mock_keycloak.get_client.assert_called_once()

    written = {
        call.args[0].path: call.args[1]
        for call in mock_secret_manager.write.call_args_list
    }
    assert written["app-interface/app-sre/glitchtip/dev"]["client_secret"] == "s3cr3t"
    management_writes = [d for d in written.values() if "tenant_secret_path" in d]
    assert len(management_writes) == 1
    assert management_writes[0]["tenant_secret_path"] == (
        "app-interface/app-sre/glitchtip/dev"
    )

    mock_secret_manager.delete.assert_called_once()
    deleted_secret = mock_secret_manager.delete.call_args.args[0]
    assert deleted_secret.path == old_management.tenant_secret_path


def test_update_moves_tenant_secret_and_updates_keycloak_when_both_changed(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
    mock_settings: Settings,
) -> None:
    """Output-path migration and Keycloak drift are independent - both can fire."""
    custom_output = Secret(
        secret_manager_url="https://vault.example.com",
        path="app-interface/app-sre/glitchtip/dev",
    )
    desired = ManagedSsoClientDesiredState(
        client_id="my-app-ci-bot",
        keycloak_instance=_keycloak_instance(),
        oidc=OidcDesiredState(
            redirect_uris=["https://example.com/callback"],
            web_origins=["https://new-origin.example.com"],
        ),
        output=custom_output,
    )
    old_management = _management("my-app-ci-bot")
    mock_secret_manager.list.return_value = ["my-app-ci-bot"]
    mock_secret_manager.read_all.return_value = old_management.model_dump()
    # current state on Keycloak has no web_origins - drift detected
    mock_keycloak.get_client.return_value = ManagedKeycloakClient(
        client_id="my-app-ci-bot",
        redirect_uris=["https://example.com/callback"],
    )
    mock_keycloak.update_client.return_value = ManagedKeycloakClient(
        client_id="my-app-ci-bot",
        redirect_uris=["https://example.com/callback"],
        registration_access_token="new-reg-token",
    )

    result = service.reconcile([desired], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    # two independent, explicit actions - the move always ordered before the update
    assert [type(a) for a in result.applied_actions] == [
        ManagedSsoClientActionMoveTenantSecret,
        ManagedSsoClientActionUpdate,
    ]
    mock_keycloak.update_client.assert_called_once()

    # exactly one write to the new tenant path (no accidental duplicate write)
    tenant_secret_writes = [
        call
        for call in mock_secret_manager.write.call_args_list
        if call.args[0].path == "app-interface/app-sre/glitchtip/dev"
    ]
    assert len(tenant_secret_writes) == 1
    assert tenant_secret_writes[0].args[1]["client_secret"] == "s3cr3t"

    written = {
        call.args[0].path: call.args[1]
        for call in mock_secret_manager.write.call_args_list
    }
    assert any(
        d.get("registration_access_token") == "new-reg-token" for d in written.values()
    )

    # the OLD tenant secret is deleted, not left behind and not overwritten
    mock_secret_manager.delete.assert_called_once()
    deleted_secret = mock_secret_manager.delete.call_args.args[0]
    assert deleted_secret.path == old_management.tenant_secret_path
    assert old_management.tenant_secret_path not in written

    # _update_client's own write (carrying the new token) must not revert the
    # tenant-secret-path migration that already happened via the move action.
    management_path = (
        f"{mock_settings.managed_sso_client.vault_path_prefix}/my-app-ci-bot"
    )
    assert written[management_path]["registration_access_token"] == "new-reg-token"
    assert written[management_path]["tenant_secret_path"] == (
        "app-interface/app-sre/glitchtip/dev"
    )


def test_move_tenant_secret_logs_but_does_not_raise_when_old_delete_fails(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    """A failed cleanup of the orphaned old secret must not fail the action."""
    custom_output = Secret(
        secret_manager_url="https://vault.example.com",
        path="app-interface/app-sre/glitchtip/dev",
    )
    desired = ManagedSsoClientDesiredState(
        client_id="my-app-ci-bot",
        keycloak_instance=_keycloak_instance(),
        oidc=OidcDesiredState(redirect_uris=["https://example.com/callback"]),
        output=custom_output,
    )
    mock_secret_manager.list.return_value = ["my-app-ci-bot"]
    mock_secret_manager.read_all.return_value = _management(
        "my-app-ci-bot"
    ).model_dump()
    mock_secret_manager.delete.side_effect = RuntimeError("vault down")
    assert desired.oidc is not None
    mock_keycloak.get_client.return_value = desired.oidc.to_managed_keycloak_client(
        client_id=desired.client_id, enabled=desired.enabled
    )

    result = service.reconcile([desired], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    assert result.applied_count == 1
    assert result.errors == []


def test_check_for_update_missing_management_secret_is_reported_as_error(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
) -> None:
    desired = _desired()
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.side_effect = SecretNotFoundError

    result = service.reconcile([desired], dry_run=True)

    assert result.status == TaskStatus.FAILED
    assert any(
        e.startswith(f"{desired.client_id}: expected an existing management secret")
        for e in result.errors
    )


def test_check_for_update_unresolvable_instance_error_is_prefixed_with_client_id(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
) -> None:
    # same realm as recorded (no keycloakInstance change), but the
    # mock_workspace_client_factory fixture never built a client for it
    other_instance = KeycloakInstanceRef(
        url="https://sso.example.com/auth/realms/other-realm",
        initial_access_token=Secret(
            secret_manager_url="https://vault.example.com",
            path="app-sre/keycloak/iat",
            field="token",
        ),
    )
    desired = ManagedSsoClientDesiredState(
        client_id="my-app-ci-bot",
        keycloak_instance=other_instance,
        oidc=OidcDesiredState(redirect_uris=["https://example.com/callback"]),
    )
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.return_value = _management(
        desired.client_id, issuer=other_instance.url
    ).model_dump()

    result = service.reconcile([desired], dry_run=True)

    assert result.status == TaskStatus.FAILED
    assert any(
        e.startswith(f"{desired.client_id}: could not build a Keycloak client")
        for e in result.errors
    )


def test_check_for_update_rejects_changed_keycloak_instance(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_workspace_client_factory: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    """Changing keycloakInstance on an existing client must fail clearly, not obscurely.

    The management secret's registration_access_token was issued by the OLD
    realm - authenticating a GET against the NEW realm with it would fail
    with a confusing low-level error, and neither the old client/secrets nor
    a new registration would ever get cleaned up or created. Reject it
    explicitly instead.
    """
    new_instance = KeycloakInstanceRef(
        url="https://sso.example.com/auth/realms/new-realm",
        initial_access_token=Secret(
            secret_manager_url="https://vault.example.com",
            path="app-sre/keycloak/iat",
            field="token",
        ),
    )
    desired = ManagedSsoClientDesiredState(
        client_id="my-app-ci-bot",
        keycloak_instance=new_instance,
        oidc=OidcDesiredState(redirect_uris=["https://example.com/callback"]),
    )
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.return_value = _management(
        desired.client_id
    ).model_dump()
    # the new realm is resolvable - the mismatch must still be caught
    mock_workspace_client_factory.return_value = {
        "https://sso.example.com/auth/realms/redhat-external": mock_keycloak,
        new_instance.url: MagicMock(),
    }

    result = service.reconcile([desired], dry_run=True)

    assert result.status == TaskStatus.FAILED
    assert any(
        e.startswith(f"{desired.client_id}: ") and "keycloakInstance" in e
        for e in result.errors
    )
    mock_keycloak.get_client.assert_not_called()


def test_check_for_update_fetch_failure_error_is_prefixed_with_client_id(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    """Every failure inside _check_for_update must be debuggable by client_id."""
    desired = _desired()
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.return_value = _management(
        desired.client_id
    ).model_dump()
    mock_keycloak.get_client.side_effect = RuntimeError("keycloak unreachable")

    result = service.reconcile([desired], dry_run=True)

    assert result.status == TaskStatus.FAILED
    assert any(
        e.startswith(f"{desired.client_id}: ") and "keycloak unreachable" in e
        for e in result.errors
    )


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


def test_reconcile_deletes_client_absent_from_desired_state(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
    mock_settings: Settings,
) -> None:
    management = _management("my-app-old-bot")
    mock_secret_manager.list.return_value = ["my-app-old-bot"]
    mock_secret_manager.read_all.return_value = management.model_dump()

    result = service.reconcile([], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    assert isinstance(result.applied_actions[0], ManagedSsoClientActionDelete)
    mock_keycloak.delete_client.assert_called_once_with(
        client_id="my-app-old-bot", registration_access_token="reg-token"
    )
    deleted_paths = {
        call.args[0].path for call in mock_secret_manager.delete.call_args_list
    }
    expected_management_path = (
        f"{mock_settings.managed_sso_client.vault_path_prefix}/my-app-old-bot"
    )
    assert expected_management_path in deleted_paths
    assert management.tenant_secret_path in deleted_paths


def test_delete_builds_throwaway_client_when_realm_absent_from_keycloak_instances(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_workspace_client_factory: MagicMock,
) -> None:
    """Deleting the last desired client for a realm must not KeyError.

    keycloak_instances is built only from currently-desired clients' realms -
    if the client being deleted was the only one referencing its realm, that
    realm has no entry. management.issuer is a plain issuer URL, not a Vault
    secret ref, so there's no way to rebuild a real client with the realm's
    initial_access_token. delete_client's own auth never uses that token
    though (only register_client does), so a throwaway client works for this
    one call.
    """
    management = _management("my-app-old-bot")
    mock_secret_manager.list.return_value = ["my-app-old-bot"]
    mock_secret_manager.read_all.return_value = management.model_dump()
    mock_workspace_client_factory.return_value = {}

    with patch(
        "qontract_api.integrations.managed_sso_client.service.KeycloakApi"
    ) as mock_api_cls:
        result = service.reconcile([], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    mock_api_cls.assert_called_once_with(
        url=management.issuer,
        initial_access_token="",
        require_https=True,
        proxy=None,
    )
    mock_api_cls.return_value.delete_client.assert_called_once_with(
        client_id="my-app-old-bot", registration_access_token="reg-token"
    )
    mock_api_cls.return_value.close.assert_called_once()


def test_delete_treats_404_as_already_deleted(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    import httpx2

    management = _management("my-app-old-bot")
    mock_secret_manager.list.return_value = ["my-app-old-bot"]
    mock_secret_manager.read_all.return_value = management.model_dump()
    response = MagicMock()
    response.status_code = httpx2.codes.NOT_FOUND
    mock_keycloak.delete_client.side_effect = httpx2.HTTPStatusError(
        "not found", request=MagicMock(), response=response
    )

    result = service.reconcile([], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    assert mock_secret_manager.delete.call_count == 2


def test_delete_401_reraises_and_keeps_secrets(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    """A 401 must keep the vault secrets.

    A 401 means the registration access token is invalid, not that the
    client is gone. The vault secrets must survive so the client can be
    reconciled again once the token issue is resolved. Deleting the secrets
    here orphans the Keycloak client.
    """
    import httpx2

    management = _management("my-app-old-bot")
    mock_secret_manager.list.return_value = ["my-app-old-bot"]
    mock_secret_manager.read_all.return_value = management.model_dump()
    response = MagicMock()
    response.status_code = httpx2.codes.UNAUTHORIZED
    mock_keycloak.delete_client.side_effect = httpx2.HTTPStatusError(
        "unauthorized", request=MagicMock(), response=response
    )

    result = service.reconcile([], dry_run=False)

    assert result.status == TaskStatus.FAILED
    mock_secret_manager.delete.assert_not_called()


def test_delete_reraises_non_404_errors(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    import httpx2

    management = _management("my-app-old-bot")
    mock_secret_manager.list.return_value = ["my-app-old-bot"]
    mock_secret_manager.read_all.return_value = management.model_dump()
    response = MagicMock()
    response.status_code = httpx2.codes.INTERNAL_SERVER_ERROR
    mock_keycloak.delete_client.side_effect = httpx2.HTTPStatusError(
        "server error", request=MagicMock(), response=response
    )

    result = service.reconcile([], dry_run=False)

    assert result.status == TaskStatus.FAILED
    mock_secret_manager.delete.assert_not_called()


# ---------------------------------------------------------------------------
# Rename safety
# ---------------------------------------------------------------------------


def test_rename_produces_delete_old_and_create_new(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    """Renaming must not be special-cased - it should fall out naturally.

    The server has no concept of "rename" at all (client_id is opaque, taken
    as-is) - if the caller sends a different client_id than what's currently
    in Vault, that mechanically produces a delete of the old id plus a
    create of the new one, purely as a side effect of the Vault-key diff.
    """
    old_management = _management("my-app-old-name")
    mock_secret_manager.list.return_value = ["my-app-old-name"]
    mock_secret_manager.read_all.return_value = old_management.model_dump()
    mock_keycloak.register_client.return_value = ManagedKeycloakClient(
        client_id="my-app-new-name",
        secret="new-secret",
        registration_access_token="new-token",
        redirect_uris=["https://example.com/callback"],
    )

    renamed = _desired(client_id="my-app-new-name")
    result = service.reconcile([renamed], dry_run=True)

    action_types = {(a.action_type, a.client_id) for a in result.actions}
    assert ("delete", "my-app-old-name") in action_types
    assert ("create", "my-app-new-name") in action_types


# ---------------------------------------------------------------------------
# Custom output path
# ---------------------------------------------------------------------------


def test_output_path_used_when_set(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    custom_output = Secret(
        secret_manager_url="https://vault.example.com",
        path="my-app/creds/sso-client",
    )
    desired = ManagedSsoClientDesiredState(
        client_id="my-app-ci-bot",
        keycloak_instance=_keycloak_instance(),
        oidc=OidcDesiredState(redirect_uris=["https://example.com/callback"]),
        output=custom_output,
    )
    mock_secret_manager.list.return_value = []
    mock_keycloak.register_client.return_value = ManagedKeycloakClient(
        client_id="my-app-ci-bot",
        secret="s3cr3t",
        registration_access_token="reg-token",
        redirect_uris=["https://example.com/callback"],
    )

    result = service.reconcile([desired], dry_run=False)

    written_paths = {
        call.args[0].path for call in mock_secret_manager.write.call_args_list
    }
    assert "my-app/creds/sso-client" in written_paths
    action = result.applied_actions[0]
    assert isinstance(action, ManagedSsoClientActionCreate)
    assert action.tenant_secret_path == "my-app/creds/sso-client"


def test_default_output_path_used_when_not_set(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
    mock_settings: Settings,
) -> None:
    mock_secret_manager.list.return_value = []
    mock_keycloak.register_client.return_value = ManagedKeycloakClient(
        client_id="my-app-ci-bot",
        secret="s3cr3t",
        registration_access_token="reg-token",
        redirect_uris=["https://example.com/callback"],
    )

    service.reconcile([_desired()], dry_run=False)

    written_paths = {
        call.args[0].path for call in mock_secret_manager.write.call_args_list
    }
    expected = (
        f"{mock_settings.managed_sso_client.default_output_vault_path_prefix}"
        "/my-app-ci-bot"
    )
    assert expected in written_paths


def test_reconcile_reports_error_when_management_path_is_not_writable(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
    mock_settings: Settings,
) -> None:
    """A missing ACL on the AppSRE-owned management path must be caught.

    Caught in dry-run - before a Keycloak client is ever registered.
    """
    mock_secret_manager.list.return_value = []
    mock_secret_manager.can_write.return_value = False

    result = service.reconcile([_desired()], dry_run=True)

    assert result.status == TaskStatus.FAILED
    assert not any(
        isinstance(action, ManagedSsoClientActionCreate) for action in result.actions
    )
    assert len(result.errors) == 1
    assert result.errors[0].startswith("my-app-ci-bot: ")
    assert (
        f"{mock_settings.managed_sso_client.vault_path_prefix}/my-app-ci-bot"
        in result.errors[0]
    )
    mock_keycloak.register_client.assert_not_called()
    # management is checked first - the tenant secret path is never reached
    mock_secret_manager.can_write.assert_called_once()


def test_reconcile_reports_error_when_output_path_is_not_writable(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    """A tenant-supplied output path with no Vault ACL must be caught.

    Caught in dry-run - before a Keycloak client is ever registered.
    """
    custom_output = Secret(
        secret_manager_url="https://vault.example.com",
        path="my-app/creds/sso-client",
    )
    desired = ManagedSsoClientDesiredState(
        client_id="my-app-ci-bot",
        keycloak_instance=_keycloak_instance(),
        oidc=OidcDesiredState(redirect_uris=["https://example.com/callback"]),
        output=custom_output,
    )
    mock_secret_manager.list.return_value = []
    # management path is writable, the tenant output path is not
    mock_secret_manager.can_write.side_effect = [True, False]

    result = service.reconcile([desired], dry_run=True)

    assert result.status == TaskStatus.FAILED
    assert not any(
        isinstance(action, ManagedSsoClientActionCreate) for action in result.actions
    )
    assert len(result.errors) == 1
    assert result.errors[0].startswith("my-app-ci-bot: ")
    assert "my-app/creds/sso-client" in result.errors[0]
    mock_keycloak.register_client.assert_not_called()


def test_reconcile_checks_management_and_default_output_path_permission(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
    mock_settings: Settings,
) -> None:
    """Both the management secret and the default output path are checked.

    Never assume either is writable - it doesn't hurt to verify.
    """
    mock_secret_manager.list.return_value = []
    mock_keycloak.register_client.return_value = ManagedKeycloakClient(
        client_id="my-app-ci-bot",
        secret="s3cr3t",
        registration_access_token="reg-token",
        redirect_uris=["https://example.com/callback"],
    )

    service.reconcile([_desired()], dry_run=True)

    expected_management = Secret(
        secret_manager_url=mock_settings.secrets.default_provider_url,
        path=f"{mock_settings.managed_sso_client.vault_path_prefix}/my-app-ci-bot",
    )
    expected_output = Secret(
        secret_manager_url=mock_settings.secrets.default_provider_url,
        path=(
            f"{mock_settings.managed_sso_client.default_output_vault_path_prefix}"
            "/my-app-ci-bot"
        ),
    )
    assert mock_secret_manager.can_write.call_count == 2
    mock_secret_manager.can_write.assert_any_call(expected_management)
    mock_secret_manager.can_write.assert_any_call(expected_output)


def test_create_proceeds_when_output_path_is_writable(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    custom_output = Secret(
        secret_manager_url="https://vault.example.com",
        path="my-app/creds/sso-client",
    )
    desired = ManagedSsoClientDesiredState(
        client_id="my-app-ci-bot",
        keycloak_instance=_keycloak_instance(),
        oidc=OidcDesiredState(redirect_uris=["https://example.com/callback"]),
        output=custom_output,
    )
    mock_secret_manager.list.return_value = []
    mock_secret_manager.can_write.return_value = True
    mock_keycloak.register_client.return_value = ManagedKeycloakClient(
        client_id="my-app-ci-bot",
        secret="s3cr3t",
        registration_access_token="reg-token",
        redirect_uris=["https://example.com/callback"],
    )

    result = service.reconcile([desired], dry_run=False)

    assert result.status == TaskStatus.SUCCESS
    assert result.applied_count == 1
    assert mock_secret_manager.can_write.call_count == 2
    mock_secret_manager.can_write.assert_any_call(custom_output)


# ---------------------------------------------------------------------------
# Client cleanup
# ---------------------------------------------------------------------------


def test_keycloak_clients_are_closed_even_on_error(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
) -> None:
    mock_secret_manager.list.side_effect = RuntimeError("boom")

    with pytest.raises(RuntimeError):
        service.reconcile([_desired()], dry_run=True)

    mock_keycloak.close.assert_called_once()


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def test_reconcile_exposes_managed_clients_gauge(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
) -> None:
    from qontract_api.integrations.managed_sso_client.metrics import (
        INTEGRATION_NAME,
        managed_sso_clients_managed,
    )

    mock_secret_manager.list.return_value = ["client-1", "client-2", "client-3"]

    service.reconcile([_desired()], dry_run=True)

    assert managed_sso_clients_managed.labels(INTEGRATION_NAME)._value.get() == 3


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    "change", ["missing", "added", "renamed", "provider", "config"]
)
def test_mapper_drift_fails_only_dry_run_without_writes(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
    *,
    dry_run: bool,
    change: str,
) -> None:
    from qontract_api.integrations.managed_sso_client.metrics import (
        INTEGRATION_NAME,
        managed_sso_client_reconcile_errors,
    )

    mapper = ProtocolMapperDesiredState(
        name="audience",
        protocol_mapper="oidc-audience-mapper",
        config={"included.custom.audience": "my-api", "access.token.claim": "true"},
    )
    current = _desired(protocol_mappers=[mapper]).to_managed_keycloak_client()
    match change:
        case "missing":
            current = current.with_protocol_mappers(None)
            declarations = [mapper]
        case "added":
            declarations = [
                mapper,
                mapper.model_copy(update={"name": "second-audience"}),
            ]
        case "renamed":
            declarations = [mapper.model_copy(update={"name": "renamed-audience"})]
        case "provider":
            declarations = [
                mapper.model_copy(update={"protocol_mapper": "oidc-full-name-mapper"})
            ]
        case _:
            declarations = [
                mapper.model_copy(
                    update={"config": {"included.custom.audience": "new-api"}}
                )
            ]
    desired = _desired(protocol_mappers=declarations)
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.return_value = _management().model_dump()
    mock_keycloak.get_client.return_value = current

    error_counter = managed_sso_client_reconcile_errors.labels(INTEGRATION_NAME)
    previous_errors = error_counter._value.get()
    with capture_logs() as logs:
        result = service.reconcile([desired], dry_run=dry_run)

    assert result.status == (TaskStatus.FAILED if dry_run else TaskStatus.SUCCESS)
    assert result.actions == []
    assert result.applied_count == 0
    warnings = [entry["event"] for entry in logs if entry["log_level"] == "warning"]
    assert len(warnings) == 1
    assert (
        f"{desired.client_id}: protocol_mappers cannot be updated in place"
        in warnings[0]
    )
    assert "Existing mappers are left unchanged" in warnings[0]
    assert "Create a new OIDC client" in warnings[0]
    assert result.errors == (warnings if dry_run else [])
    assert error_counter._value.get() == previous_errors + (1 if dry_run else 0)
    mock_keycloak.register_client.assert_not_called()
    mock_keycloak.update_client.assert_not_called()
    mock_keycloak.delete_client.assert_not_called()
    mock_secret_manager.write.assert_not_called()
    mock_secret_manager.delete.assert_not_called()


@pytest.mark.parametrize("failure", ["keycloak", "vault"])
def test_mapper_warning_does_not_hide_update_failures(
    service: ManagedSsoClientService,
    mock_secret_manager: MagicMock,
    mock_keycloak: MagicMock,
    failure: str,
) -> None:
    desired = _desired(
        protocol_mappers=[
            ProtocolMapperDesiredState(
                name="audience", protocol_mapper="oidc-audience-mapper"
            )
        ],
        web_origins=["https://changed.example.com"],
    )
    mock_secret_manager.list.return_value = [desired.client_id]
    mock_secret_manager.read_all.return_value = _management().model_dump()
    mock_keycloak.get_client.return_value = _desired().to_managed_keycloak_client()
    mock_keycloak.update_client.return_value = desired.to_managed_keycloak_client()
    if failure == "keycloak":
        mock_keycloak.update_client.side_effect = RuntimeError("Keycloak unavailable")
    else:
        mock_secret_manager.write.side_effect = RuntimeError("Vault unavailable")

    with capture_logs() as logs:
        result = service.reconcile([desired], dry_run=False)

    assert result.status == TaskStatus.FAILED
    assert result.applied_count == 0
    assert len(result.errors) == 1
    assert "unavailable" in result.errors[0]
    assert "protocol_mappers" not in result.errors[0]
    assert any(
        entry["log_level"] == "warning" and "protocol_mappers" in entry["event"]
        for entry in logs
    )


@pytest.mark.parametrize("dry_run", [True, False])
def test_create_sends_mapper_configuration(
    service: ManagedSsoClientService,
    mock_keycloak: MagicMock,
    *,
    dry_run: bool,
) -> None:
    config = {"included.custom.audience": "my-api", "access.token.claim": "true"}
    desired = _desired(
        protocol_mappers=[
            ProtocolMapperDesiredState(
                name="audience", protocol_mapper="oidc-audience-mapper", config=config
            ),
        ]
    )
    mock_keycloak.register_client.return_value = ManagedKeycloakClient(
        client_id=desired.client_id,
        secret="client-secret",
        registration_access_token="reg-token",
    )
    result = service.reconcile([desired], dry_run=dry_run)
    assert result.status == TaskStatus.SUCCESS
    assert len(result.actions) == 1
    assert isinstance(result.actions[0], ManagedSsoClientActionCreate)
    if dry_run:
        mock_keycloak.register_client.assert_not_called()
        assert result.applied_count == 0
    else:
        assert result.applied_count == 1
        sent = (
            mock_keycloak.register_client.call_args
            .args[0]
            .to_raw()
            .model_dump(exclude_none=True)
        )
        assert sent["protocolMappers"] == [
            {
                "name": "audience",
                "protocol": "openid-connect",
                "protocolMapper": "oidc-audience-mapper",
                "config": config,
            }
        ]
