"""Tests for LDAP users API integration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

if TYPE_CHECKING:
    from collections.abc import Generator

import pytest
from qontract_api_client.schemas import (
    FileSyncDelete,
    FileSyncResponse,
    FileSyncStatus,
    FileSyncUpdate,
    LdapUsersCheckResponse,
    LdapUserStatus,
)
from qontract_utils.vcs import Provider

from reconcile.gql_definitions.common.users_with_paths import (
    AppInterfaceSqlQueryV1,
    AWSAccountV1,
    CredentialsRequestV1,
    GabiInstanceV1,
    GabiInstanceV1_UserV1,
    ScheduleV1,
    SRECheckpointV1,
    UsersWithPathsQueryData,
    UserV1,
)
from reconcile.gql_definitions.fragments.vault_secret import VaultSecret
from reconcile.ldap_users_api.integration import (
    LdapUsersApiIntegration,
    LdapUsersApiIntegrationParams,
    _find_vcs_secret,
    transform_users_with_paths,
)
from reconcile.ldap_users_api.models import PathType
from reconcile.ldap_users_api.mr_builder import (
    build_batched_app_interface_file_operations,
)
from reconcile.typed_queries.users_with_paths import get_users_with_paths
from reconcile.typed_queries.vcs import Vcs
from reconcile.utils.mr.labels import SHOW_SELF_SERVICEABLE_IN_REVIEW_QUEUE


def test_transform_users_with_paths() -> None:
    """Test transform_users_with_paths with all 7 path types."""
    user = UserV1(
        path="/path/to/user.yml",
        org_username="testuser",
        requests=[CredentialsRequestV1(path="/path/to/request1.yml")],
        queries=[AppInterfaceSqlQueryV1(path="/path/to/query1.yml")],
        aws_accounts=[AWSAccountV1(path="/path/to/aws1.yml")],
        schedules=[ScheduleV1(path="/path/to/schedule1.yml")],
        sre_checkpoints=[SRECheckpointV1(path="/path/to/checkpoint1.yml")],
    )

    result = transform_users_with_paths(
        UsersWithPathsQueryData(
            users=[user],
            gabi_instances=[
                GabiInstanceV1(
                    path="/path/to/gabi1.yml",
                    users=[GabiInstanceV1_UserV1(path=user.path)],
                    signoffManagers=[],
                ),
            ],
        )
    )

    assert len(result) == 1
    user_paths = result[0]
    assert user_paths.username == "testuser"
    assert len(user_paths.paths) == 7

    path_types = {p.type for p in user_paths.paths}
    assert path_types == {
        PathType.USER,
        PathType.REQUEST,
        PathType.QUERY,
        PathType.GABI,
        PathType.AWS_ACCOUNTS,
        PathType.SCHEDULE,
        PathType.SRE_CHECKPOINT,
    }

    path_dict = {p.type: p.path for p in user_paths.paths}
    assert path_dict[PathType.USER] == "data/path/to/user.yml"
    assert path_dict[PathType.REQUEST] == "data/path/to/request1.yml"
    assert path_dict[PathType.QUERY] == "data/path/to/query1.yml"
    assert path_dict[PathType.GABI] == "data/path/to/gabi1.yml"
    assert path_dict[PathType.AWS_ACCOUNTS] == "data/path/to/aws1.yml"
    assert path_dict[PathType.SCHEDULE] == "data/path/to/schedule1.yml"
    assert path_dict[PathType.SRE_CHECKPOINT] == "data/path/to/checkpoint1.yml"


def test_transform_users_with_paths_none_optionals() -> None:
    """Test transform_users_with_paths with None optional fields."""
    user = UserV1(
        path="/path/to/user.yml",
        org_username="testuser",
        requests=None,
        queries=None,
        aws_accounts=None,
        schedules=None,
        sre_checkpoints=None,
    )

    result = transform_users_with_paths(
        UsersWithPathsQueryData(users=[user], gabi_instances=None)
    )

    assert len(result) == 1
    user_paths = result[0]
    assert user_paths.username == "testuser"
    assert len(user_paths.paths) == 1

    assert user_paths.paths[0].type == PathType.USER
    assert user_paths.paths[0].path == "data/path/to/user.yml"


def test_transform_users_with_paths_multiple_items() -> None:
    """Test transform_users_with_paths with multiple requests/queries/etc."""
    user = UserV1(
        path="/path/to/user.yml",
        org_username="testuser",
        requests=[
            CredentialsRequestV1(path="/path/to/request1.yml"),
            CredentialsRequestV1(path="/path/to/request2.yml"),
        ],
        queries=[
            AppInterfaceSqlQueryV1(path="/path/to/query1.yml"),
            AppInterfaceSqlQueryV1(path="/path/to/query2.yml"),
        ],
        aws_accounts=[AWSAccountV1(path="/path/to/aws1.yml")],
        schedules=None,
        sre_checkpoints=None,
    )

    result = transform_users_with_paths(_query_data(user))

    assert len(result) == 1
    user_paths = result[0]
    assert user_paths.username == "testuser"
    # 1 USER + 2 REQUEST + 2 QUERY + 1 AWS_ACCOUNTS = 6 paths
    assert len(user_paths.paths) == 6

    request_paths = [p for p in user_paths.paths if p.type == PathType.REQUEST]
    query_paths = [p for p in user_paths.paths if p.type == PathType.QUERY]
    aws_paths = [p for p in user_paths.paths if p.type == PathType.AWS_ACCOUNTS]

    assert len(request_paths) == 2
    assert len(query_paths) == 2
    assert len(aws_paths) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("also_listed_as_user", [False, True])
async def test_gabi_signoff_manager_is_cleaned_up_with_user(
    also_listed_as_user: bool,
) -> None:
    user = _make_user("alice")
    gabi_path = "/services/gabi/gabi-instances/example.yml"

    def query(definition: str) -> dict[str, Any]:
        assert "signoffManagers" in definition
        return {
            "users": [user.model_dump()],
            "gabi_instances": [
                {
                    "path": gabi_path,
                    "users": [{"path": user.path}] if also_listed_as_user else [],
                    "signoffManagers": [{"path": user.path}],
                }
            ],
        }

    users = transform_users_with_paths(get_users_with_paths(query_func=query))
    assert [path.path for path in users[0].modify_file_paths] == [f"data{gabi_path}"]

    gabi_users = f"[{{$ref: {user.path}}}]" if also_listed_as_user else "[]"
    get_file = AsyncMock(
        return_value=f"users: {gabi_users}\nsignoffManagers:\n- $ref: {user.path}\n"
    )
    operations = await build_batched_app_interface_file_operations(
        users=users, vcs_get_file=get_file, commit_message="offboard alice"
    )
    assert len(operations) == 2
    assert isinstance(operations[0], FileSyncDelete)
    assert operations[0].path == f"data{user.path}"
    assert operations[1].path == f"data{gabi_path}"
    assert isinstance(operations[1], FileSyncUpdate)
    assert "signoffManagers: []" in operations[1].content


# --- _find_vcs_secret ---


def _make_vcs(name: str, url: str) -> Vcs:
    return Vcs(
        name=name,
        url=url,
        token=VaultSecret(
            path="secret/vcs/token", field="token", version=1, format=None, url=None
        ),
        provider=Provider.GITLAB,
    )


def test_find_vcs_secret_found() -> None:
    """Test _find_vcs_secret finds matching VCS instance by URL prefix."""
    vcs_instances = [
        _make_vcs("gitlab-cee", "https://gitlab.cee.redhat.com"),
        _make_vcs("github", "https://github.com"),
    ]

    secret = _find_vcs_secret(
        "https://vault.example.com",
        vcs_instances,
        "https://gitlab.cee.redhat.com/service/app-interface",
    )

    assert secret.secret_manager_url == "https://vault.example.com"
    assert secret.path == "secret/vcs/token"
    assert secret.field == "token"


def test_find_vcs_secret_not_found() -> None:
    """Test _find_vcs_secret raises ValueError when no match."""
    vcs_instances = [
        _make_vcs("github", "https://github.com"),
    ]

    with pytest.raises(ValueError, match="No VCS instance found"):
        _find_vcs_secret(
            "https://vault.example.com",
            vcs_instances,
            "https://gitlab.cee.redhat.com/service/app-interface",
        )


# --- async_run tests ---

_MOD = "reconcile.ldap_users_api.integration"
_APP_REPO = "https://gitlab.example.com/service/app-interface"
_INFRA_REPO = "https://gitlab.example.com/app-sre/infra"


def _make_user(username: str) -> UserV1:
    return UserV1(
        path=f"/access/users/{username}.yml",
        org_username=username,
        requests=None,
        queries=None,
        aws_accounts=None,
        schedules=None,
        sre_checkpoints=None,
    )


def _query_data(*users: UserV1) -> UsersWithPathsQueryData:
    return UsersWithPathsQueryData(users=list(users), gabi_instances=[])


def _ldap_settings() -> MagicMock:
    settings = MagicMock()
    settings.server_urls = ["ldap://freeipa.example.com", "ldap://replica.example.com"]
    settings.base_dn = "dc=example,dc=com"
    settings.credentials = VaultSecret(
        path="secret/ldap", field="all", version=1, format=None, url=None
    )
    return settings


def _ldap_response(
    users: dict[str, bool],
) -> LdapUsersCheckResponse:
    return LdapUsersCheckResponse(
        users=[
            LdapUserStatus(username=name, exists=exists)
            for name, exists in users.items()
        ]
    )


def _vcs_instances() -> list[Vcs]:
    return [
        _make_vcs("gitlab", "https://gitlab.example.com"),
    ]


@pytest.fixture(autouse=True)
def _patch_secret_manager_url() -> Generator[None]:
    """Patch the secret_manager_url property for all integration instances."""
    with patch.object(
        LdapUsersApiIntegration,
        "secret_manager_url",
        new_callable=lambda: property(lambda self: "https://vault.example.com"),
    ):
        yield


def _make_integration(auto_merge_threshold: int = 10) -> LdapUsersApiIntegration:
    return LdapUsersApiIntegration(
        LdapUsersApiIntegrationParams(
            app_interface_repo_url=_APP_REPO,
            infra_repo_url=_INFRA_REPO,
            infra_paths=["ansible/hosts/group_vars/all"],
            labels=["ldap-users"],
            auto_merge_threshold=auto_merge_threshold,
        )
    )


@pytest.fixture
def integration() -> LdapUsersApiIntegration:
    """Create integration instance with the default auto-merge threshold."""
    return _make_integration()


@pytest.mark.asyncio
@patch(f"{_MOD}.get_feature_toggle_state", return_value=False)
@patch(f"{_MOD}.get_vcs_instances")
@patch(f"{_MOD}.get_ldap_settings")
@patch(f"{_MOD}.get_users_with_paths")
@patch(f"{_MOD}.gql")
@patch(f"{_MOD}.check_ldap_users", new_callable=AsyncMock)
async def test_async_run_safety_check_aborts_when_ldap_empty(
    mock_ldap: AsyncMock,
    mock_gql: MagicMock,
    mock_users: MagicMock,
    mock_settings: MagicMock,
    mock_vcs: MagicMock,
    mock_toggle: MagicMock,
    integration: LdapUsersApiIntegration,
) -> None:
    """If LDAP returns no existing users, abort with RuntimeError."""
    mock_users.return_value = _query_data(_make_user("alice"), _make_user("bob"))
    mock_settings.return_value = _ldap_settings()
    mock_vcs.return_value = _vcs_instances()
    mock_ldap.return_value = _ldap_response({"alice": False, "bob": False})

    with pytest.raises(RuntimeError, match="LDAP returned empty result set"):
        await integration.async_run(dry_run=False)


@pytest.mark.asyncio
@patch(f"{_MOD}.get_feature_toggle_state", return_value=False)
@patch(f"{_MOD}.get_vcs_instances")
@patch(f"{_MOD}.get_ldap_settings")
@patch(f"{_MOD}.get_users_with_paths")
@patch(f"{_MOD}.gql")
@patch(f"{_MOD}.check_ldap_users", new_callable=AsyncMock)
async def test_async_run_no_users_to_delete(
    mock_ldap: AsyncMock,
    mock_gql: MagicMock,
    mock_users: MagicMock,
    mock_settings: MagicMock,
    mock_vcs: MagicMock,
    mock_toggle: MagicMock,
    integration: LdapUsersApiIntegration,
) -> None:
    """If all users exist in LDAP, do nothing."""
    mock_users.return_value = _query_data(_make_user("alice"))
    mock_settings.return_value = _ldap_settings()
    mock_vcs.return_value = _vcs_instances()
    mock_ldap.return_value = _ldap_response({"alice": True})

    await integration.async_run(dry_run=False)


@pytest.mark.asyncio
@patch(f"{_MOD}.vcs_file_sync", new_callable=AsyncMock)
@patch(f"{_MOD}.build_infra_file_operations", new_callable=AsyncMock)
@patch(f"{_MOD}.build_batched_app_interface_file_operations", new_callable=AsyncMock)
@patch(f"{_MOD}.get_feature_toggle_state", return_value=False)
@patch(f"{_MOD}.get_vcs_instances")
@patch(f"{_MOD}.get_ldap_settings")
@patch(f"{_MOD}.get_users_with_paths")
@patch(f"{_MOD}.gql")
@patch(f"{_MOD}.check_ldap_users", new_callable=AsyncMock)
async def test_async_run_dry_run_does_not_call_file_sync(
    mock_ldap: AsyncMock,
    mock_gql: MagicMock,
    mock_users: MagicMock,
    mock_settings: MagicMock,
    mock_vcs: MagicMock,
    mock_toggle: MagicMock,
    mock_build_app: AsyncMock,
    mock_build_infra: AsyncMock,
    mock_file_sync: AsyncMock,
    integration: LdapUsersApiIntegration,
) -> None:
    """In dry-run mode, file-sync endpoint is never called."""
    mock_users.return_value = _query_data(_make_user("alice"))
    mock_settings.return_value = _ldap_settings()
    mock_vcs.return_value = _vcs_instances()
    mock_ldap.return_value = _ldap_response({"alice": False, "bob": True})
    mock_build_app.return_value = [
        FileSyncDelete(path="data/access/users/alice.yml", commit_message="del"),
    ]
    mock_build_infra.return_value = []

    await integration.async_run(dry_run=True)

    mock_file_sync.assert_not_called()


@pytest.mark.asyncio
@patch(f"{_MOD}.vcs_file_sync", new_callable=AsyncMock)
@patch(f"{_MOD}.build_infra_file_operations", new_callable=AsyncMock)
@patch(f"{_MOD}.build_batched_app_interface_file_operations", new_callable=AsyncMock)
@patch(f"{_MOD}.get_feature_toggle_state", return_value=False)
@patch(f"{_MOD}.get_vcs_instances")
@patch(f"{_MOD}.get_ldap_settings")
@patch(f"{_MOD}.get_users_with_paths")
@patch(f"{_MOD}.gql")
@patch(f"{_MOD}.check_ldap_users", new_callable=AsyncMock)
async def test_async_run_calls_file_sync_for_deleted_user(
    mock_ldap: AsyncMock,
    mock_gql: MagicMock,
    mock_users: MagicMock,
    mock_settings: MagicMock,
    mock_vcs: MagicMock,
    mock_toggle: MagicMock,
    mock_build_app: AsyncMock,
    mock_build_infra: AsyncMock,
    mock_file_sync: AsyncMock,
    integration: LdapUsersApiIntegration,
) -> None:
    """Non-dry-run calls file-sync for users not in LDAP."""
    mock_users.return_value = _query_data(_make_user("alice"), _make_user("bob"))
    mock_settings.return_value = _ldap_settings()
    mock_vcs.return_value = _vcs_instances()
    mock_ldap.return_value = _ldap_response({"alice": False, "bob": True})
    mock_build_app.return_value = [
        FileSyncDelete(path="data/access/users/alice.yml", commit_message="del"),
    ]
    mock_build_infra.return_value = []
    mock_file_sync.return_value = FileSyncResponse(
        status=FileSyncStatus.MR_CREATED,
        mr_url="https://gitlab.example.com/mr/1",
    )

    await integration.async_run(dry_run=False)

    mock_file_sync.assert_called_once()
    call_request = mock_file_sync.call_args.args[0]
    assert call_request.repo_url == _APP_REPO
    assert call_request.title == "[create_delete_user_mr] delete user(s)"
    assert len(call_request.file_operations) == 1


@pytest.mark.asyncio
@patch(f"{_MOD}.vcs_file_sync", new_callable=AsyncMock)
@patch(f"{_MOD}.build_infra_file_operations", new_callable=AsyncMock)
@patch(f"{_MOD}.build_batched_app_interface_file_operations", new_callable=AsyncMock)
@patch(f"{_MOD}.get_feature_toggle_state", return_value=False)
@patch(f"{_MOD}.get_vcs_instances")
@patch(f"{_MOD}.get_ldap_settings")
@patch(f"{_MOD}.get_users_with_paths")
@patch(f"{_MOD}.gql")
@patch(f"{_MOD}.check_ldap_users", new_callable=AsyncMock)
async def test_async_run_batches_multiple_users_into_single_mr(
    mock_ldap: AsyncMock,
    mock_gql: MagicMock,
    mock_users: MagicMock,
    mock_settings: MagicMock,
    mock_vcs: MagicMock,
    mock_toggle: MagicMock,
    mock_build_app: AsyncMock,
    mock_build_infra: AsyncMock,
    mock_file_sync: AsyncMock,
    integration: LdapUsersApiIntegration,
) -> None:
    """Multiple deleted users produce a single batched app-interface MR, not one per user."""
    mock_users.return_value = _query_data(
        _make_user("alice"),
        _make_user("bob"),
        _make_user("carol"),
        _make_user("dave"),
    )
    mock_settings.return_value = _ldap_settings()
    mock_vcs.return_value = _vcs_instances()
    mock_ldap.return_value = _ldap_response({
        "alice": False,
        "bob": False,
        "carol": False,
        "dave": True,
    })
    mock_build_app.return_value = [
        FileSyncDelete(path="data/access/users/alice.yml", commit_message="del"),
        FileSyncDelete(path="data/access/users/bob.yml", commit_message="del"),
        FileSyncDelete(path="data/access/users/carol.yml", commit_message="del"),
    ]
    mock_build_infra.return_value = []
    mock_file_sync.return_value = FileSyncResponse(
        status=FileSyncStatus.MR_CREATED,
        mr_url="https://gitlab.example.com/mr/1",
    )

    await integration.async_run(dry_run=False)

    mock_file_sync.assert_called_once()
    call_request = mock_file_sync.call_args.args[0]
    assert len(call_request.file_operations) == 3
    assert "alice" in call_request.description
    assert "bob" in call_request.description
    assert "carol" in call_request.description
    assert "dave" not in call_request.description

    build_app_call = mock_build_app.call_args
    assert {u.username for u in build_app_call.kwargs["users"]} == {
        "alice",
        "bob",
        "carol",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_merge_threshold", [1, 10])
@patch(f"{_MOD}.vcs_file_sync", new_callable=AsyncMock)
@patch(f"{_MOD}.build_infra_file_operations", new_callable=AsyncMock)
@patch(f"{_MOD}.build_batched_app_interface_file_operations", new_callable=AsyncMock)
@patch(f"{_MOD}.get_feature_toggle_state", return_value=True)
@patch(f"{_MOD}.get_vcs_instances")
@patch(f"{_MOD}.get_ldap_settings")
@patch(f"{_MOD}.get_users_with_paths")
@patch(f"{_MOD}.gql")
@patch(f"{_MOD}.check_ldap_users", new_callable=AsyncMock)
async def test_async_run_auto_merge_enabled_below_threshold(
    mock_ldap: AsyncMock,
    mock_gql: MagicMock,
    mock_users: MagicMock,
    mock_settings: MagicMock,
    mock_vcs: MagicMock,
    mock_toggle: MagicMock,
    mock_build_app: AsyncMock,
    mock_build_infra: AsyncMock,
    mock_file_sync: AsyncMock,
    auto_merge_threshold: int,
) -> None:
    """At or below the threshold, auto-merge follows the Unleash toggle and labels are unchanged."""
    integration = _make_integration(auto_merge_threshold=auto_merge_threshold)
    mock_users.return_value = _query_data(_make_user("alice"), _make_user("existing"))
    mock_settings.return_value = _ldap_settings()
    mock_vcs.return_value = _vcs_instances()
    mock_ldap.return_value = _ldap_response({"alice": False, "existing": True})
    mock_build_app.return_value = [
        FileSyncDelete(path="data/access/users/alice.yml", commit_message="del"),
    ]
    mock_build_infra.return_value = []
    mock_file_sync.return_value = FileSyncResponse(
        status=FileSyncStatus.MR_CREATED,
        mr_url="https://gitlab.example.com/mr/1",
    )

    await integration.async_run(dry_run=False)

    call_request = mock_file_sync.call_args.args[0]
    assert call_request.auto_merge is True
    assert call_request.labels == ["ldap-users"]
    assert SHOW_SELF_SERVICEABLE_IN_REVIEW_QUEUE not in call_request.labels


@pytest.mark.asyncio
@patch(f"{_MOD}.vcs_file_sync", new_callable=AsyncMock)
@patch(f"{_MOD}.build_infra_file_operations", new_callable=AsyncMock)
@patch(f"{_MOD}.build_batched_app_interface_file_operations", new_callable=AsyncMock)
@patch(f"{_MOD}.get_feature_toggle_state", return_value=True)
@patch(f"{_MOD}.get_vcs_instances")
@patch(f"{_MOD}.get_ldap_settings")
@patch(f"{_MOD}.get_users_with_paths")
@patch(f"{_MOD}.gql")
@patch(f"{_MOD}.check_ldap_users", new_callable=AsyncMock)
async def test_async_run_auto_merge_suppressed_above_threshold(
    mock_ldap: AsyncMock,
    mock_gql: MagicMock,
    mock_users: MagicMock,
    mock_settings: MagicMock,
    mock_vcs: MagicMock,
    mock_toggle: MagicMock,
    mock_build_app: AsyncMock,
    mock_build_infra: AsyncMock,
    mock_file_sync: AsyncMock,
) -> None:
    """Above the threshold, auto-merge is suppressed and the review-queue label is
    added to both the app-interface and infra MRs, even with the Unleash toggle on.
    """
    integration = _make_integration(auto_merge_threshold=1)
    mock_users.return_value = _query_data(
        _make_user("alice"),
        _make_user("bob"),
        _make_user("existing"),
    )
    mock_settings.return_value = _ldap_settings()
    mock_vcs.return_value = _vcs_instances()
    mock_ldap.return_value = _ldap_response({
        "alice": False,
        "bob": False,
        "existing": True,
    })
    mock_build_app.return_value = [
        FileSyncDelete(path="data/access/users/alice.yml", commit_message="del"),
        FileSyncDelete(path="data/access/users/bob.yml", commit_message="del"),
    ]
    mock_build_infra.return_value = [
        FileSyncDelete(path="ansible/hosts/group_vars/all", commit_message="del"),
    ]
    mock_file_sync.return_value = FileSyncResponse(
        status=FileSyncStatus.MR_CREATED,
        mr_url="https://gitlab.example.com/mr/1",
    )

    await integration.async_run(dry_run=False)

    assert mock_file_sync.call_count == 2
    for call in mock_file_sync.call_args_list:
        request = call.args[0]
        assert request.auto_merge is False
        assert SHOW_SELF_SERVICEABLE_IN_REVIEW_QUEUE in request.labels


@pytest.mark.asyncio
@patch(f"{_MOD}.get_feature_toggle_state", return_value=False)
@patch(f"{_MOD}.get_vcs_instances")
@patch(f"{_MOD}.get_ldap_settings")
@patch(f"{_MOD}.get_users_with_paths")
@patch(f"{_MOD}.gql")
async def test_async_run_no_usernames_returns_early(
    mock_gql: MagicMock,
    mock_users: MagicMock,
    mock_settings: MagicMock,
    mock_vcs: MagicMock,
    mock_toggle: MagicMock,
    integration: LdapUsersApiIntegration,
) -> None:
    """If GraphQL returns no users, return immediately."""
    mock_users.return_value = _query_data()
    mock_settings.return_value = _ldap_settings()
    mock_vcs.return_value = _vcs_instances()

    await integration.async_run(dry_run=False)


@pytest.mark.asyncio
@patch(f"{_MOD}.get_feature_toggle_state", return_value=False)
@patch(f"{_MOD}.get_vcs_instances")
@patch(f"{_MOD}.get_ldap_settings")
@patch(f"{_MOD}.get_users_with_paths")
@patch(f"{_MOD}.gql")
async def test_async_run_missing_ldap_credentials(
    mock_gql: MagicMock,
    mock_users: MagicMock,
    mock_settings: MagicMock,
    mock_vcs: MagicMock,
    mock_toggle: MagicMock,
    integration: LdapUsersApiIntegration,
) -> None:
    """If LDAP credentials are missing, raise RuntimeError."""
    mock_users.return_value = _query_data(_make_user("alice"))
    settings = MagicMock()
    settings.credentials = None
    mock_settings.return_value = settings
    mock_vcs.return_value = _vcs_instances()

    with pytest.raises(RuntimeError, match="LDAP credentials not found"):
        await integration.async_run(dry_run=False)
