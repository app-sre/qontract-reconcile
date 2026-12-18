# Qontract-Reconcile Integrations

This directory contains documentation for qontract-api integrations - server-side reconciliation integrations that follow the client-server architecture pattern.

## Architecture

qontract-api integrations follow a split architecture:

- **Client-Side** (`reconcile/<name>_api.py`): Fetches desired state from App-Interface GraphQL API
- **Server-Side** (`qontract_api/integrations/<name>/`): Fetches current state and performs reconciliation

## Integrations

Available integrations:

- [GitHub Owners](github-owners.md) - Manage GitHub organization admin (owner) membership based on App-Interface roles with add-only safety semantics
- [GitHub Username Sync](github-username-sync.md) - Sync App-Interface `github_username` from LDAP's Rover-linked GitHub account, validated against the GitHub API for existence and canonical casing
- [GitLab Members](gitlab-members.md) - Manage GitLab group membership from App-Interface roles and PagerDuty on-call schedules/escalation policies
- [GitLab Owners](gitlab-owners.md) - Approve GitLab merge requests from OWNERS files and `/lgtm` comments, with cached owners maps and group lookups
- [GitLab Projects](gitlab-projects.md) - Create GitLab projects declared in App-Interface, cross-validated against codeComponents
- [Glitchtip](glitchtip.md) - Manage Glitchtip organizations, teams, projects, and users across instances with LDAP group enrichment
- [Glitchtip Project Alerts](glitchtip-project-alerts.md) - Manage Glitchtip project alert configurations across instances with email/webhook recipients and Jira integration
- [LDAP Users](ldap-users.md) - Remove orphaned users from app-interface and infra repos when no longer in LDAP (client-orchestrated pattern)
- [Managed SSO Client](managed-sso-client.md) - Let tenants declaratively request OIDC clients on Keycloak, reconciled via live create/update/delete against the client-registration API
- [OCM Groups](ocm-groups.md) - Reconcile OCM cluster group memberships (dedicated-admins, cluster-admins) by diffing App-Interface roles against live OCM state
- [OCM Machine Pools](ocm-machine-pools.md) - Reconcile OCM machine pools and node pools (replicas, autoscaling, instance types, labels, taints) against App-Interface cluster definitions, with all legacy safety guards
- [OCM OIDC Identity Provider](ocm-oidc-idp.md) - Reconcile OCM OIDC identity providers for RHIDP-enabled clusters against the SSO client secrets sso-client-api writes to Vault
- [OpenShift Namespaces](openshift-namespaces.md) - Reconcile Kubernetes/OpenShift namespaces across clusters with cached existence checks and idempotent create/delete
- [Quay Robot Accounts](quay-robot-accounts.md) - Manage Quay organization robot accounts, team membership, and repository permissions
- [RHIDP SSO Client](rhidp-sso-client.md) - Manage Keycloak SSO clients for RHIDP-enabled OCM clusters, discovered via OCM labels and qontract-api's external OCM endpoint
- [Slack Usergroups](slack-usergroups.md) - Manage Slack usergroups across workspaces with automatic membership from roles, schedules, git ownership, and PagerDuty

## Documentation Template

New integrations should follow the standard template: [integration-template.md](../integration-template.md)

Use the `/document-api-integration` slash command to generate documentation for existing integrations.
