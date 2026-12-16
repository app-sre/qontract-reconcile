from __future__ import annotations

import enum
import inspect
import typing

import pydantic
from clientele.schemas import ListResponse  # noqa


class AccessType(str, enum.Enum):
    CONFIDENTIAL = "confidential"
    PUBLIC = "public"
    BEARER_ONLY = "bearer-only"


class ChatRequest(pydantic.BaseModel):
    channel: str | None = None
    icon_emoji: str | None = None
    icon_url: str | None = None
    resolve_mentions: bool = False
    secret: Secret
    text: str
    thread_ts: str | None = None
    user: str | None = None
    username: str | None = None
    workspace_name: str


class ChatTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus | None = None
    status_url: str


class ChatTaskResult(pydantic.BaseModel):
    actions: list[str] = []
    applied_count: int = 0
    channel: str | None = None
    errors: list[str] = []
    status: TaskStatus
    thread_ts: str | None = None
    ts: str | None = None


class ClusterNamespaces(pydantic.BaseModel):
    automation_token: Secret
    cluster_name: str
    insecure_skip_tls_verify: bool = False
    namespaces: list[DesiredNamespace] | None = None
    server_url: str


class ClusterType(str, enum.Enum):
    OSD = "osd"
    ROSA = "rosa"
    HYPERSHIFT = "hypershift"


class CreateNamespaceAction(pydantic.BaseModel):
    action_type: typing.Literal["create_namespace"] = "create_namespace"
    cluster: str
    namespace: str


class DeleteNamespaceAction(pydantic.BaseModel):
    action_type: typing.Literal["delete_namespace"] = "delete_namespace"
    cluster: str
    namespace: str


class DesiredClusterMachinePools(pydantic.BaseModel):
    cluster_id: str
    cluster_type: ClusterType
    name: str
    pools: list[DesiredMachinePool | DesiredNodePool] | None = None


class DesiredMachinePool(pydantic.BaseModel):
    autoscaling: DesiredMachinePoolAutoscaling | None | None = None
    id: str
    instance_type: str
    labels: dict[str, typing.Any] | None = None
    replicas: int | None = None
    taints: list[OcmTaint] | None = None


class DesiredMachinePoolAutoscaling(pydantic.BaseModel):
    max_replicas: int
    min_replicas: int


class DesiredNamespace(pydantic.BaseModel):
    delete: bool = False
    name: str


class DesiredNodePool(pydantic.BaseModel):
    autoscaling: DesiredNodePoolAutoscaling | None | None = None
    aws_node_pool: OcmNodePoolAws
    id: str
    labels: dict[str, typing.Any] | None = None
    replicas: int | None = None
    subnet: str | None = None
    taints: list[OcmTaint] | None = None


class DesiredNodePoolAutoscaling(pydantic.BaseModel):
    max_replica: int
    min_replica: int


class Entity(pydantic.BaseModel):
    id: str
    type_: EntityType = pydantic.Field(alias="type")

    model_config = pydantic.ConfigDict(populate_by_name=True)


class EntityType(str, enum.Enum):
    USER = "user"
    SERVICEACCOUNT = "serviceaccount"
    DELETEDUSER = "deleteduser"


class EscalationPolicyUsersResponse(pydantic.BaseModel):
    users: list[PagerDutyUser]


class FileSyncCreate(pydantic.BaseModel):
    action: typing.Literal["create"] = "create"
    commit_message: str
    content: str
    path: str


class FileSyncDelete(pydantic.BaseModel):
    action: typing.Literal["delete"] = "delete"
    commit_message: str
    path: str


class FileSyncRequest(pydantic.BaseModel):
    auto_merge: bool = False
    description: str = ""
    file_operations: list[
        typing.Annotated[
            FileSyncCreate | FileSyncUpdate | FileSyncDelete,
            pydantic.Field(discriminator="action"),
        ]
    ]
    labels: list[str] | None = None
    repo_url: str
    target_branch: str
    title: str
    token: Secret


class FileSyncResponse(pydantic.BaseModel):
    mr_url: str | None = None
    status: FileSyncStatus


class FileSyncStatus(str, enum.Enum):
    MR_CREATED = "mr_created"
    MR_EXISTS = "mr_exists"


class FileSyncUpdate(pydantic.BaseModel):
    action: typing.Literal["update"] = "update"
    commit_message: str
    content: str
    path: str


class GIInstance(pydantic.BaseModel):
    automation_user_email: Secret
    console_url: str
    max_retries: int = 3
    name: str
    organizations: list[GIOrganization] = []
    read_timeout: int = 30
    token: Secret


class GIOrganization(pydantic.BaseModel):
    name: str
    projects: list[GIProject] = []
    teams: list[GlitchtipTeam] = []
    users: list[GlitchtipUser] = []


class GIProject(pydantic.BaseModel):
    event_throttle_rate: int = 0
    name: str
    platform: str | None = None
    slug: str
    teams: list[str] = []


class GetFileResponse(pydantic.BaseModel):
    content: str


class GithubAccountType(str, enum.Enum):
    USER = "User"
    ORGANIZATION = "Organization"
    BOT = "Bot"


class GithubOrgDesiredState(pydantic.BaseModel):
    base_url: str = "https://api.github.com"
    org_name: str
    owners: list[str]
    token: Secret


class GithubOrgMembersResponse(pydantic.BaseModel):
    members: list[str]


class GithubOwnerActionAddOwner(pydantic.BaseModel):
    action_type: typing.Literal["add_owner"] = "add_owner"
    org_name: str
    username: str


class GithubOwnersReconcileRequest(pydantic.BaseModel):
    dry_run: bool = True
    organizations: list[GithubOrgDesiredState]


class GithubOwnersTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus | None = None
    status_url: str


class GithubOwnersTaskResult(pydantic.BaseModel):
    actions: list[
        typing.Annotated[
            GithubOwnerActionAddOwner,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_actions: list[
        typing.Annotated[
            GithubOwnerActionAddOwner,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_count: int = 0
    errors: list[str] = []
    status: TaskStatus


class GithubUserInfo(pydantic.BaseModel):
    login: str
    type_: GithubAccountType = pydantic.Field(alias="type")

    model_config = pydantic.ConfigDict(populate_by_name=True)


class GithubUsersValidateRequest(pydantic.BaseModel):
    account_type: GithubAccountType | None | None = None
    secret: Secret
    usernames: list[str]


class GithubUsersValidateResponse(pydantic.BaseModel):
    users: list[GithubUserInfo]


class GitlabAccessLevel(str, enum.Enum):
    GUEST = "guest"
    REPORTER = "reporter"
    DEVELOPER = "developer"
    MAINTAINER = "maintainer"
    OWNER = "owner"


class GitlabGroupConfig(pydantic.BaseModel):
    group: str
    projects: list[str] | None = None


class GitlabInstanceConfig(pydantic.BaseModel):
    groups: list[GitlabGroupConfig] | None = None
    name: str
    ssl_verify: bool = True
    token: Secret
    url: str


class GitlabMemberActionAdd(pydantic.BaseModel):
    access_level: GitlabAccessLevel
    action_type: typing.Literal["add_member"] = "add_member"
    group: str
    instance: str
    user_id: int
    username: str


class GitlabMemberActionChangeAccess(pydantic.BaseModel):
    access_level: GitlabAccessLevel
    action_type: typing.Literal["change_access"] = "change_access"
    group: str
    instance: str
    member_id: int
    username: str


class GitlabMemberActionRemove(pydantic.BaseModel):
    action_type: typing.Literal["remove_member"] = "remove_member"
    group: str
    instance: str
    member_id: int
    username: str


class GitlabMemberConfig(pydantic.BaseModel):
    access_level: GitlabAccessLevel
    username: str


class GitlabMembersGroupConfig(pydantic.BaseModel):
    group: str
    members: list[GitlabMemberConfig] | None = None


class GitlabMembersInstanceConfig(pydantic.BaseModel):
    groups: list[GitlabMembersGroupConfig] | None = None
    name: str
    ssl_verify: bool = True
    token: Secret
    url: str


class GitlabMembersReconcileRequest(pydantic.BaseModel):
    dry_run: bool = True
    instances: list[GitlabMembersInstanceConfig]


class GitlabMembersTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus | None = None
    status_url: str


class GitlabMembersTaskResult(pydantic.BaseModel):
    actions: (
        list[
            typing.Annotated[
                GitlabMemberActionAdd
                | GitlabMemberActionRemove
                | GitlabMemberActionChangeAccess,
                pydantic.Field(discriminator="action_type"),
            ]
        ]
        | None
    ) = None
    applied_actions: (
        list[
            typing.Annotated[
                GitlabMemberActionAdd
                | GitlabMemberActionRemove
                | GitlabMemberActionChangeAccess,
                pydantic.Field(discriminator="action_type"),
            ]
        ]
        | None
    ) = None
    applied_count: int = 0
    errors: list[str] = []
    status: TaskStatus


class GitlabProjectActionCreate(pydantic.BaseModel):
    action_type: typing.Literal["create"] = "create"
    group: str
    instance: str
    project_name: str


class GitlabProjectsReconcileRequest(pydantic.BaseModel):
    dry_run: bool = True
    instances: list[GitlabInstanceConfig]


class GitlabProjectsTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus | None = None
    status_url: str


class GitlabProjectsTaskResult(pydantic.BaseModel):
    actions: list[GitlabProjectActionCreate] | None = None
    applied_actions: list[GitlabProjectActionCreate] | None = None
    applied_count: int = 0
    errors: list[str] = []
    status: TaskStatus


class GlitchtipActionAddProjectToTeam(pydantic.BaseModel):
    action_type: typing.Literal["add_project_to_team"] = "add_project_to_team"
    instance: str
    organization: str
    project_slug: str
    team_slug: str


class GlitchtipActionAddUserToTeam(pydantic.BaseModel):
    action_type: typing.Literal["add_user_to_team"] = "add_user_to_team"
    email: str
    instance: str
    organization: str
    pk: int | None = None
    team_slug: str


class GlitchtipActionCreateOrganization(pydantic.BaseModel):
    action_type: typing.Literal["create_organization"] = "create_organization"
    instance: str
    organization: str


class GlitchtipActionCreateProject(pydantic.BaseModel):
    action_type: typing.Literal["create_project"] = "create_project"
    event_throttle_rate: int = 0
    instance: str
    organization: str
    platform: str | None = None
    project_name: str
    teams: list[str] | None = None


class GlitchtipActionCreateTeam(pydantic.BaseModel):
    action_type: typing.Literal["create_team"] = "create_team"
    instance: str
    organization: str
    team_slug: str


class GlitchtipActionDeleteOrganization(pydantic.BaseModel):
    action_type: typing.Literal["delete_organization"] = "delete_organization"
    instance: str
    organization: str


class GlitchtipActionDeleteProject(pydantic.BaseModel):
    action_type: typing.Literal["delete_project"] = "delete_project"
    instance: str
    organization: str
    project_slug: str


class GlitchtipActionDeleteTeam(pydantic.BaseModel):
    action_type: typing.Literal["delete_team"] = "delete_team"
    instance: str
    organization: str
    team_slug: str


class GlitchtipActionDeleteUser(pydantic.BaseModel):
    action_type: typing.Literal["delete_user"] = "delete_user"
    email: str
    instance: str
    organization: str
    pk: int


class GlitchtipActionInviteUser(pydantic.BaseModel):
    action_type: typing.Literal["invite_user"] = "invite_user"
    email: str
    instance: str
    organization: str
    role: str


class GlitchtipActionRemoveProjectFromTeam(pydantic.BaseModel):
    action_type: typing.Literal["remove_project_from_team"] = "remove_project_from_team"
    instance: str
    organization: str
    project_slug: str
    team_slug: str


class GlitchtipActionRemoveUserFromTeam(pydantic.BaseModel):
    action_type: typing.Literal["remove_user_from_team"] = "remove_user_from_team"
    email: str
    instance: str
    organization: str
    pk: int
    team_slug: str


class GlitchtipActionUpdateProject(pydantic.BaseModel):
    action_type: typing.Literal["update_project"] = "update_project"
    event_throttle_rate: int = 0
    instance: str
    name: str
    organization: str
    platform: str | None = None
    project_slug: str


class GlitchtipActionUpdateUserRole(pydantic.BaseModel):
    action_type: typing.Literal["update_user_role"] = "update_user_role"
    email: str
    instance: str
    organization: str
    pk: int
    role: str


class GlitchtipAlertActionCreate(pydantic.BaseModel):
    action_type: typing.Literal["create"] = "create"
    alert_name: str
    instance: str
    organization: str
    project: str


class GlitchtipAlertActionDelete(pydantic.BaseModel):
    action_type: typing.Literal["delete"] = "delete"
    alert_name: str
    instance: str
    organization: str
    project: str


class GlitchtipAlertActionUpdate(pydantic.BaseModel):
    action_type: typing.Literal["update"] = "update"
    alert_name: str
    instance: str
    organization: str
    project: str


class GlitchtipInstance(pydantic.BaseModel):
    console_url: str
    max_retries: int = 3
    name: str
    organizations: list[GlitchtipOrganization] = []
    read_timeout: int = 30
    token: Secret


class GlitchtipOrganization(pydantic.BaseModel):
    name: str
    projects: list[GlitchtipProject] = []


class GlitchtipProject(pydantic.BaseModel):
    alerts: list[GlitchtipProjectAlert] = []
    name: str
    slug: str = ""


class GlitchtipProjectAlert(pydantic.BaseModel):
    name: str
    quantity: int
    recipients: list[GlitchtipProjectAlertRecipient] = []
    timespan_minutes: int


class GlitchtipProjectAlertRecipient(pydantic.BaseModel):
    recipient_type: RecipientType
    url: str = ""


class GlitchtipProjectAlertsReconcileRequest(pydantic.BaseModel):
    dry_run: bool = True
    instances: list[GlitchtipInstance]


class GlitchtipProjectAlertsTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus | None = None
    status_url: str


class GlitchtipProjectAlertsTaskResult(pydantic.BaseModel):
    actions: list[
        typing.Annotated[
            GlitchtipAlertActionCreate
            | GlitchtipAlertActionUpdate
            | GlitchtipAlertActionDelete,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_actions: list[
        typing.Annotated[
            GlitchtipAlertActionCreate
            | GlitchtipAlertActionUpdate
            | GlitchtipAlertActionDelete,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_count: int = 0
    errors: list[str] = []
    status: TaskStatus


class GlitchtipReconcileRequest(pydantic.BaseModel):
    dry_run: bool = True
    instances: list[GIInstance]


class GlitchtipTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus | None = None
    status_url: str


class GlitchtipTaskResult(pydantic.BaseModel):
    actions: list[
        typing.Annotated[
            GlitchtipActionCreateOrganization
            | GlitchtipActionDeleteOrganization
            | GlitchtipActionInviteUser
            | GlitchtipActionDeleteUser
            | GlitchtipActionUpdateUserRole
            | GlitchtipActionCreateTeam
            | GlitchtipActionDeleteTeam
            | GlitchtipActionAddUserToTeam
            | GlitchtipActionRemoveUserFromTeam
            | GlitchtipActionCreateProject
            | GlitchtipActionUpdateProject
            | GlitchtipActionDeleteProject
            | GlitchtipActionAddProjectToTeam
            | GlitchtipActionRemoveProjectFromTeam,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_actions: list[
        typing.Annotated[
            GlitchtipActionCreateOrganization
            | GlitchtipActionDeleteOrganization
            | GlitchtipActionInviteUser
            | GlitchtipActionDeleteUser
            | GlitchtipActionUpdateUserRole
            | GlitchtipActionCreateTeam
            | GlitchtipActionDeleteTeam
            | GlitchtipActionAddUserToTeam
            | GlitchtipActionRemoveUserFromTeam
            | GlitchtipActionCreateProject
            | GlitchtipActionUpdateProject
            | GlitchtipActionDeleteProject
            | GlitchtipActionAddProjectToTeam
            | GlitchtipActionRemoveProjectFromTeam,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_count: int = 0
    errors: list[str] = []
    status: TaskStatus


class GlitchtipTeam(pydantic.BaseModel):
    name: str
    users: list[GlitchtipUser] = []


class GlitchtipUser(pydantic.BaseModel):
    email: str
    role: str = "member"


class Group(pydantic.BaseModel):
    contact_list: str = pydantic.Field(alias="contactList")
    description: str
    display_name: str = pydantic.Field(alias="displayName")
    member_approval_type: str = pydantic.Field(
        default="self-service", alias="memberApprovalType"
    )
    member_of: list[str] | None = pydantic.Field(default=None, alias="memberOf")
    members: list[Entity] = []
    name: str
    namespace: str | None = None
    notes: str | None = None
    owners: list[Entity]
    rover_group_exclusions: list[Entity] | None = pydantic.Field(
        default=None, alias="roverGroupExclusions"
    )
    rover_group_inclusions: list[Entity] | None = pydantic.Field(
        default=None, alias="roverGroupInclusions"
    )
    rover_group_member_query: str | None = pydantic.Field(
        default=None, alias="roverGroupMemberQuery"
    )

    model_config = pydantic.ConfigDict(populate_by_name=True)


class HTTPValidationError(pydantic.BaseModel):
    detail: list[ValidationError]


class HealthResponse(pydantic.BaseModel):
    components: dict[str, typing.Any] | None = None
    service: str
    status: str
    version: str


class HealthStatus(pydantic.BaseModel):
    message: str | None = None
    status: str


class InternalGroupsConnectionSecret(pydantic.BaseModel):
    api_url: str
    client_id: str
    field: str | None = None
    issuer_url: str
    path: str
    secret_manager_url: str
    version: int | None = None


class KeycloakInstanceRef(pydantic.BaseModel):
    initial_access_token: Secret
    url: str


class KeycloakInstanceSecret(pydantic.BaseModel):
    secret: Secret
    url: str


class LdapDirectSecret(pydantic.BaseModel):
    base_dn: str
    field: str | None = None
    path: str
    secret_manager_url: str
    server_urls: list[str]
    version: int | None = None


class LdapGithubUser(pydantic.BaseModel):
    github_username: str
    org_username: str


class LdapGithubUsernamesRequest(pydantic.BaseModel):
    logins: list[str]
    secret: LdapDirectSecret


class LdapGithubUsernamesResponse(pydantic.BaseModel):
    users: list[LdapGithubUser]


class LdapGroupMember(pydantic.BaseModel):
    github_username: str | None = None
    name: str
    org_username: str


class LdapGroupMembersRequest(pydantic.BaseModel):
    groups: list[str]
    include_github_usernames: bool = True
    secret: LdapDirectSecret


class LdapGroupMembersResponse(pydantic.BaseModel):
    groups: list[LdapGroupResult]


class LdapGroupResult(pydantic.BaseModel):
    group: str
    members: list[LdapGroupMember] | None = None


class LdapGroupsActionCreate(pydantic.BaseModel):
    action_type: typing.Literal["create_ldap_group"] = "create_ldap_group"
    members: list[str] | None = None
    name: str
    notes: str | None = None
    owners: list[str] | None = None


class LdapGroupsActionDelete(pydantic.BaseModel):
    action_type: typing.Literal["delete_ldap_group"] = "delete_ldap_group"
    name: str


class LdapGroupsActionUpdate(pydantic.BaseModel):
    action_type: typing.Literal["update_ldap_group"] = "update_ldap_group"
    members: list[str] | None = None
    name: str
    notes: str | None = None
    owners: list[str] | None = None


class LdapGroupsReconcileRequest(pydantic.BaseModel):
    connection: InternalGroupsConnectionSecret
    desired_groups: list[Group]
    dry_run: bool = True
    managed_group_names: list[str] = []


class LdapGroupsTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus | None = None
    status_url: str


class LdapGroupsTaskResult(pydantic.BaseModel):
    actions: (
        list[
            typing.Annotated[
                LdapGroupsActionCreate
                | LdapGroupsActionUpdate
                | LdapGroupsActionDelete,
                pydantic.Field(discriminator="action_type"),
            ]
        ]
        | None
    ) = None
    applied_actions: (
        list[
            typing.Annotated[
                LdapGroupsActionCreate
                | LdapGroupsActionUpdate
                | LdapGroupsActionDelete,
                pydantic.Field(discriminator="action_type"),
            ]
        ]
        | None
    ) = None
    applied_count: int = 0
    errors: list[str] = []
    status: TaskStatus
    updated_managed_groups: list[str] | None = None


class LdapOrgGithubUser(pydantic.BaseModel):
    github_username: str
    org_username: str


class LdapOrgGithubUsernamesRequest(pydantic.BaseModel):
    secret: LdapDirectSecret


class LdapOrgGithubUsernamesResponse(pydantic.BaseModel):
    users: list[LdapOrgGithubUser]


class LdapUserStatus(pydantic.BaseModel):
    exists: bool
    username: str


class LdapUsersCheckRequest(pydantic.BaseModel):
    secret: LdapDirectSecret
    usernames: list[str]


class LdapUsersCheckResponse(pydantic.BaseModel):
    users: list[LdapUserStatus]


class ManagedSsoClientActionCreate(pydantic.BaseModel):
    action_type: typing.Literal["create"] = "create"
    client_id: str
    tenant_secret_path: str


class ManagedSsoClientActionDelete(pydantic.BaseModel):
    action_type: typing.Literal["delete"] = "delete"
    client_id: str


class ManagedSsoClientActionMoveTenantSecret(pydantic.BaseModel):
    action_type: typing.Literal["move_tenant_secret"] = "move_tenant_secret"
    client_id: str
    tenant_secret_path: str


class ManagedSsoClientActionUpdate(pydantic.BaseModel):
    action_type: typing.Literal["update"] = "update"
    client_id: str


class ManagedSsoClientDesiredState(pydantic.BaseModel):
    client_id: str
    enabled: bool = True
    keycloak_instance: KeycloakInstanceRef
    oidc: OidcDesiredState | None | None = None
    output: Secret | None | None = None


class ManagedSsoClientReconcileRequest(pydantic.BaseModel):
    desired_clients: list[ManagedSsoClientDesiredState]
    dry_run: bool = True


class ManagedSsoClientTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus | None = None
    status_url: str


class ManagedSsoClientTaskResult(pydantic.BaseModel):
    actions: list[
        typing.Annotated[
            ManagedSsoClientActionCreate
            | ManagedSsoClientActionUpdate
            | ManagedSsoClientActionMoveTenantSecret
            | ManagedSsoClientActionDelete,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_actions: list[
        typing.Annotated[
            ManagedSsoClientActionCreate
            | ManagedSsoClientActionUpdate
            | ManagedSsoClientActionMoveTenantSecret
            | ManagedSsoClientActionDelete,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_count: int = 0
    errors: list[str] = []
    status: TaskStatus


class NotificationAddUser(pydantic.BaseModel):
    action: typing.Literal["add-user"] = "add-user"
    message: str


class NotificationRemoveUser(pydantic.BaseModel):
    action: typing.Literal["remove-user"] = "remove-user"
    message: str


class OcmClusterInfo(pydantic.BaseModel):
    console_url: str | None = None
    external_auth_enabled: bool = False
    id: str
    labels: dict[str, typing.Any] | None = None
    name: str
    organization_id: str


class OcmClustersResponse(pydantic.BaseModel):
    clusters: list[OcmClusterInfo]


class OcmConnectionParams(pydantic.BaseModel):
    access_token_client_id: str
    access_token_url: str
    field: str | None = None
    ocm_url: str
    path: str
    secret_manager_url: str
    version: int | None = None


class OcmGroupUser(pydantic.BaseModel):
    cluster: str
    group: str
    user: str


class OcmGroupsActionAddUser(pydantic.BaseModel):
    action_type: typing.Literal["add_user_to_group"] = "add_user_to_group"
    cluster: str
    group: str
    user: str


class OcmGroupsActionDeleteUser(pydantic.BaseModel):
    action_type: typing.Literal["delete_user_from_group"] = "delete_user_from_group"
    cluster: str
    group: str
    user: str


class OcmGroupsCluster(pydantic.BaseModel):
    cluster_id: str
    managed_groups: list[str] | None = None
    name: str


class OcmGroupsReconcileRequest(pydantic.BaseModel):
    clusters: list[OcmGroupsCluster]
    desired_state: list[OcmGroupUser]
    dry_run: bool = True
    ocm_connection: OcmConnectionParams
    ocm_environment: str


class OcmGroupsTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus | None = None
    status_url: str


class OcmGroupsTaskResult(pydantic.BaseModel):
    actions: list[
        typing.Annotated[
            OcmGroupsActionAddUser | OcmGroupsActionDeleteUser,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_actions: list[
        typing.Annotated[
            OcmGroupsActionAddUser | OcmGroupsActionDeleteUser,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_count: int = 0
    errors: list[str] = []
    status: TaskStatus


class OcmMachinePoolsActionCreateMachinePool(pydantic.BaseModel):
    action_type: typing.Literal["create_machine_pool"] = "create_machine_pool"
    cluster: str
    pool_id: str


class OcmMachinePoolsActionCreateNodePool(pydantic.BaseModel):
    action_type: typing.Literal["create_node_pool"] = "create_node_pool"
    cluster: str
    pool_id: str


class OcmMachinePoolsActionDeleteMachinePool(pydantic.BaseModel):
    action_type: typing.Literal["delete_machine_pool"] = "delete_machine_pool"
    cluster: str
    pool_id: str


class OcmMachinePoolsActionDeleteNodePool(pydantic.BaseModel):
    action_type: typing.Literal["delete_node_pool"] = "delete_node_pool"
    cluster: str
    pool_id: str


class OcmMachinePoolsActionUpdateMachinePool(pydantic.BaseModel):
    action_type: typing.Literal["update_machine_pool"] = "update_machine_pool"
    cluster: str
    pool_id: str


class OcmMachinePoolsActionUpdateNodePool(pydantic.BaseModel):
    action_type: typing.Literal["update_node_pool"] = "update_node_pool"
    cluster: str
    pool_id: str


class OcmMachinePoolsReconcileRequest(pydantic.BaseModel):
    clusters: list[DesiredClusterMachinePools]
    dry_run: bool = True
    ocm_connection: OcmConnectionParams
    ocm_environment: str


class OcmMachinePoolsTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus | None = None
    status_url: str


class OcmMachinePoolsTaskResult(pydantic.BaseModel):
    actions: list[
        typing.Annotated[
            OcmMachinePoolsActionCreateMachinePool
            | OcmMachinePoolsActionUpdateMachinePool
            | OcmMachinePoolsActionDeleteMachinePool
            | OcmMachinePoolsActionCreateNodePool
            | OcmMachinePoolsActionUpdateNodePool
            | OcmMachinePoolsActionDeleteNodePool,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_actions: list[
        typing.Annotated[
            OcmMachinePoolsActionCreateMachinePool
            | OcmMachinePoolsActionUpdateMachinePool
            | OcmMachinePoolsActionDeleteMachinePool
            | OcmMachinePoolsActionCreateNodePool
            | OcmMachinePoolsActionUpdateNodePool
            | OcmMachinePoolsActionDeleteNodePool,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_count: int = 0
    errors: list[str] = []
    status: TaskStatus


class OcmNodePoolAws(pydantic.BaseModel):
    instance_type: str


class OcmOidcIdpActionCreate(pydantic.BaseModel):
    action_type: typing.Literal["create"] = "create"
    auth_name: str
    cluster_name: str


class OcmOidcIdpActionDelete(pydantic.BaseModel):
    action_type: typing.Literal["delete"] = "delete"
    cluster_name: str
    idp_name: str


class OcmOidcIdpActionUpdate(pydantic.BaseModel):
    action_type: typing.Literal["update"] = "update"
    auth_name: str
    cluster_name: str


class OcmOidcIdpAuth(pydantic.BaseModel):
    enforced: bool
    group_filter_regex: str | None = None
    issuer: str
    name: str
    oidc_enabled: bool


class OcmOidcIdpCluster(pydantic.BaseModel):
    auth: OcmOidcIdpAuth
    cluster_id: str
    name: str
    organization_id: str


class OcmOidcIdpReconcileRequest(pydantic.BaseModel):
    clusters: list[OcmOidcIdpCluster]
    dry_run: bool = True
    ocm_connection: OcmConnectionParams
    ocm_environment: str
    vault_target: Secret


class OcmOidcIdpTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus | None = None
    status_url: str


class OcmOidcIdpTaskResult(pydantic.BaseModel):
    actions: list[
        typing.Annotated[
            OcmOidcIdpActionCreate | OcmOidcIdpActionUpdate | OcmOidcIdpActionDelete,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_actions: list[
        typing.Annotated[
            OcmOidcIdpActionCreate | OcmOidcIdpActionUpdate | OcmOidcIdpActionDelete,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_count: int = 0
    errors: list[str] = []
    status: TaskStatus


class OcmTaint(pydantic.BaseModel):
    effect: str
    key: str
    value: str | None = None


class OidcDesiredState(pydantic.BaseModel):
    access_type: AccessType | None | None = None
    attributes: dict[str, typing.Any] | None = None
    consent_required: bool | None = None
    default_client_scopes: list[str] | None = None
    direct_access_grants_enabled: bool | None = None
    full_scope_allowed: bool | None = None
    optional_client_scopes: list[str] | None = None
    post_logout_redirect_uris: list[str] | None = None
    protocol_mappers: list[ProtocolMapperDesiredState] | None = None
    redirect_uris: list[str]
    service_accounts_enabled: bool | None = None
    web_origins: list[str] | None = None


class OpenShiftNamespacesReconcileRequest(pydantic.BaseModel):
    clusters: list[ClusterNamespaces]
    dry_run: bool = True


class OpenShiftNamespacesTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus
    status_url: str


class OpenShiftNamespacesTaskResult(pydantic.BaseModel):
    actions: list[
        typing.Annotated[
            CreateNamespaceAction | DeleteNamespaceAction,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_actions: list[
        typing.Annotated[
            CreateNamespaceAction | DeleteNamespaceAction,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_count: int = 0
    errors: list[str] = []
    status: TaskStatus


class PagerDutyUser(pydantic.BaseModel):
    username: str


class ProtocolMapperDesiredState(pydantic.BaseModel):
    config: dict[str, typing.Any] = {}
    name: str
    protocol: typing.Literal["openid-connect"] = "openid-connect"
    protocol_mapper: str


class QuayOrgConfig(pydantic.BaseModel):
    automation_token: Secret
    base_url: str
    instance: str
    managed_repos: bool
    mirror: QuayOrgKey | None | None = None
    org_name: str
    repos: list[QuayRepoConfig] | None = None


class QuayOrgDesiredState(pydantic.BaseModel):
    instance_name: str
    instance_url: str
    managed_repos: bool = False
    managed_robot_accounts: bool = False
    managed_teams: list[str] | None = None
    org_name: str
    robots: list[QuayRobotDesiredState] | None = None
    token: Secret


class QuayOrgKey(pydantic.BaseModel):
    instance: str
    org_name: str


class QuayRepoActionCreate(pydantic.BaseModel):
    action_type: typing.Literal["create"] = "create"
    description: str
    instance: str
    org_name: str
    public: bool
    repo_name: str


class QuayRepoActionDelete(pydantic.BaseModel):
    action_type: typing.Literal["delete"] = "delete"
    instance: str
    org_name: str
    repo_name: str


class QuayRepoActionUpdateDescription(pydantic.BaseModel):
    action_type: typing.Literal["update_description"] = "update_description"
    description: str
    instance: str
    org_name: str
    repo_name: str


class QuayRepoActionUpdateVisibility(pydantic.BaseModel):
    action_type: typing.Literal["update_visibility"] = "update_visibility"
    instance: str
    org_name: str
    public: bool
    repo_name: str


class QuayRepoConfig(pydantic.BaseModel):
    description: str = ""
    name: str
    public: bool


class QuayRepoPermission(str, enum.Enum):
    READ = "read"
    WRITE = "write"
    ADMIN = "admin"


class QuayReposReconcileRequest(pydantic.BaseModel):
    dry_run: bool = True
    orgs: list[QuayOrgConfig]


class QuayReposTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus | None = None
    status_url: str


class QuayReposTaskResult(pydantic.BaseModel):
    actions: (
        list[
            QuayRepoActionCreate
            | QuayRepoActionDelete
            | QuayRepoActionUpdateDescription
            | QuayRepoActionUpdateVisibility
        ]
        | None
    ) = None
    applied_actions: (
        list[
            QuayRepoActionCreate
            | QuayRepoActionDelete
            | QuayRepoActionUpdateDescription
            | QuayRepoActionUpdateVisibility
        ]
        | None
    ) = None
    applied_count: int = 0
    errors: list[str] = []
    status: TaskStatus


class QuayRobotAccountsReconcileRequest(pydantic.BaseModel):
    dry_run: bool = True
    organizations: list[QuayOrgDesiredState]


class QuayRobotAccountsTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus | None = None
    status_url: str


class QuayRobotAccountsTaskResult(pydantic.BaseModel):
    actions: list[
        typing.Annotated[
            QuayRobotActionCreate
            | QuayRobotActionDelete
            | QuayRobotActionAddTeam
            | QuayRobotActionRemoveTeam
            | QuayRobotActionSetRepoPermission
            | QuayRobotActionRemoveRepoPermission,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_actions: list[
        typing.Annotated[
            QuayRobotActionCreate
            | QuayRobotActionDelete
            | QuayRobotActionAddTeam
            | QuayRobotActionRemoveTeam
            | QuayRobotActionSetRepoPermission
            | QuayRobotActionRemoveRepoPermission,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_count: int = 0
    errors: list[str] = []
    status: TaskStatus


class QuayRobotActionAddTeam(pydantic.BaseModel):
    action_type: typing.Literal["add_team"] = "add_team"
    instance_name: str
    org_name: str
    robot_name: str
    team: str


class QuayRobotActionCreate(pydantic.BaseModel):
    action_type: typing.Literal["create"] = "create"
    description: str | None = None
    instance_name: str
    org_name: str
    robot_name: str


class QuayRobotActionDelete(pydantic.BaseModel):
    action_type: typing.Literal["delete"] = "delete"
    instance_name: str
    org_name: str
    robot_name: str


class QuayRobotActionRemoveRepoPermission(pydantic.BaseModel):
    action_type: typing.Literal["remove_repo_permission"] = "remove_repo_permission"
    instance_name: str
    org_name: str
    repo: str
    robot_name: str


class QuayRobotActionRemoveTeam(pydantic.BaseModel):
    action_type: typing.Literal["remove_team"] = "remove_team"
    instance_name: str
    org_name: str
    robot_name: str
    team: str


class QuayRobotActionSetRepoPermission(pydantic.BaseModel):
    action_type: typing.Literal["set_repo_permission"] = "set_repo_permission"
    instance_name: str
    org_name: str
    permission: str
    repo: str
    robot_name: str


class QuayRobotDesiredState(pydantic.BaseModel):
    delete: bool = False
    description: str | None = None
    name: str
    repositories: list[QuayRobotRepository] | None = None
    teams: list[str] | None = None


class QuayRobotRepository(pydantic.BaseModel):
    name: str
    permission: QuayRepoPermission


class RecipientType(str, enum.Enum):
    EMAIL = "email"
    WEBHOOK = "webhook"


class RepoOwnersResponse(pydantic.BaseModel):
    approvers: list[str] | None = None
    provider: VCSProvider
    reviewers: list[str] | None = None


class ScheduleUsersResponse(pydantic.BaseModel):
    users: list[PagerDutyUser]


class Secret(pydantic.BaseModel):
    field: str | None = None
    path: str
    secret_manager_url: str
    version: int | None = None


class SlackUsergroup(pydantic.BaseModel):
    config: SlackUsergroupConfig
    handle: str


class SlackUsergroupActionCreate(pydantic.BaseModel):
    action_type: typing.Literal["create"] = "create"
    description: str
    usergroup: str
    users: list[str]
    workspace: str


class SlackUsergroupActionUpdateMetadata(pydantic.BaseModel):
    action_type: typing.Literal["update_metadata"] = "update_metadata"
    channels: list[str]
    description: str
    usergroup: str
    workspace: str


class SlackUsergroupActionUpdateUsers(pydantic.BaseModel):
    action_type: typing.Literal["update_users"] = "update_users"
    notifications: (
        list[
            typing.Annotated[
                NotificationAddUser | NotificationRemoveUser,
                pydantic.Field(discriminator="action"),
            ]
        ]
        | None
    ) = None
    usergroup: str
    users: list[str]
    users_to_add: list[str]
    users_to_remove: list[str]
    workspace: str


class SlackUsergroupConfig(pydantic.BaseModel):
    channels: list[str] = []
    description: str = ""
    notifications: list[
        typing.Annotated[
            NotificationAddUser | NotificationRemoveUser,
            pydantic.Field(discriminator="action"),
        ]
    ] = []
    users: list[str] = []


class SlackUsergroupsReconcileRequest(pydantic.BaseModel):
    dry_run: bool = True
    workspaces: list[SlackWorkspace]


class SlackUsergroupsTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus | None = None
    status_url: str


class SlackUsergroupsTaskResult(pydantic.BaseModel):
    actions: list[
        SlackUsergroupActionCreate
        | SlackUsergroupActionUpdateUsers
        | SlackUsergroupActionUpdateMetadata
    ] = []
    applied_actions: list[
        SlackUsergroupActionCreate
        | SlackUsergroupActionUpdateUsers
        | SlackUsergroupActionUpdateMetadata
    ] = []
    applied_count: int = 0
    errors: list[str] = []
    status: TaskStatus


class SlackWorkspace(pydantic.BaseModel):
    managed_usergroups: list[str]
    name: str
    token: Secret
    usergroups: list[SlackUsergroup]


class SsoClientActionCreate(pydantic.BaseModel):
    action_type: typing.Literal["create"] = "create"
    auth_name: str
    cluster_name: str
    sso_client_id: str


class SsoClientActionDelete(pydantic.BaseModel):
    action_type: typing.Literal["delete"] = "delete"
    sso_client_id: str


class SsoClientAuth(pydantic.BaseModel):
    group_filter_regex: str | None = None
    issuer: str
    name: str


class SsoClientCluster(pydantic.BaseModel):
    auth: SsoClientAuth
    console_url: str | None = None
    name: str
    organization_id: str
    rhidp_enabled: bool


class SsoClientReconcileRequest(pydantic.BaseModel):
    clusters: list[SsoClientCluster]
    dry_run: bool = True
    keycloak_secrets: list[KeycloakInstanceSecret]
    ocm_environment: str
    vault_target: Secret


class SsoClientTaskResponse(pydantic.BaseModel):
    id: str
    status: TaskStatus | None = None
    status_url: str


class SsoClientTaskResult(pydantic.BaseModel):
    actions: list[
        typing.Annotated[
            SsoClientActionCreate | SsoClientActionDelete,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_actions: list[
        typing.Annotated[
            SsoClientActionCreate | SsoClientActionDelete,
            pydantic.Field(discriminator="action_type"),
        ]
    ] = []
    applied_count: int = 0
    errors: list[str] = []
    status: TaskStatus


class TaskStatus(str, enum.Enum):
    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"


class VCSProvider(str, enum.Enum):
    GITHUB = "github"
    GITLAB = "gitlab"


class ValidationError(pydantic.BaseModel):
    ctx: dict[str, typing.Any] | None = None
    input: typing.Any | None = None
    loc: list[str | int]
    msg: str
    type_: str = pydantic.Field(alias="type")

    model_config = pydantic.ConfigDict(populate_by_name=True)


class ResponseLiveness(pydantic.BaseModel):
    pass


def get_subclasses_from_same_file() -> list[type[pydantic.BaseModel]]:
    """
    Due to how Python declares classes in a module,
    we need to update_forward_refs for all the schemas generated
    here in the situation where there are nested classes.
    """
    calling_frame = inspect.currentframe()
    if not calling_frame:
        return []
    else:
        calling_frame = calling_frame.f_back
    module = inspect.getmodule(calling_frame)

    subclasses = []
    for _, c in inspect.getmembers(module):
        if (
            inspect.isclass(c)
            and issubclass(c, pydantic.BaseModel)
            and c != pydantic.BaseModel
        ):
            subclasses.append(c)

    return subclasses


subclasses: list[type[pydantic.BaseModel]] = get_subclasses_from_same_file()
for c in subclasses:
    c.model_rebuild()
