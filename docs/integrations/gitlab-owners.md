# GitLab Owners

Last Updated: 2026-11-30

## Description

Evaluates open GitLab merge requests against the repository's `OWNERS` files and
adds or removes the `bot/approved` label based on `/lgtm` comments. When a merge
request is not fully approved, the integration posts a Markdown report naming the
approvers and reviewers still needed.

## Features

* Evaluates every changed path against root and nested `OWNERS` files.
* Resolves `OWNERS_ALIASES` before matching comments.
* Accepts an LGTM from a named approver or from a member of an approver group.
* Adds `bot/approved` when every changed path has an approving LGTM.
* Removes `bot/approved` when a later commit invalidates the approval.
* Deletes stale `[OWNERS]` reports created before the latest commit.
* Suppresses a report when an identical current report already exists.
* Honours `gitlabRepoOwners.persistentLgtm`, which accepts LGTMs made before the
  latest commit.

## Desired State Details

The client selects the single `gitlabinstance_v1` configured in App-Interface and
every code component where `gitlabRepoOwners.enabled` is true and the repository
URL starts with the instance URL. Only repository URLs and the
`persistentLgtm` flag are sent to qontract-api. The token reference is sent as a
Vault secret reference; the token value is resolved server-side.

Duplicate enabled code components for the same repository URL are collapsed into
one repository entry. If any duplicate sets `persistentLgtm` to true, the
repository keeps persistent LGTMs enabled.

## Architecture

### Client-Side

The client in
[gitlab_owners_api.py](../../reconcile/gitlab_owners_api.py) performs these
steps:

* Queries the GitLab instance and code components from App-Interface.
* Builds the desired instance configuration.
* Calls `POST /api/v1/integrations/gitlab-owners/reconcile`.
* In dry-run, polls for the result and raises `IntegrationError` when the task
  reports errors.

### Server-Side

The server package in
[gitlab_owners](../../qontract_api/qontract_api/integrations/gitlab_owners/)
performs these steps:

* Resolves the default branch and its current commit SHA. Repositories without
  a default branch, such as archived or empty projects, are skipped.
* Builds and caches the recursive OWNERS map keyed by that commit SHA.
* Lists open merge requests, changed paths, commits, and notes.
* Reads changed paths from GitLab's paginated `/diffs` endpoint. A capped
  `changes_count` of `1000+`, an unpopulated count, or a diff list shorter than
  the count is an error, so approval is never calculated from a partial path
  list.
* Computes approval status and the report for each merge request.
* Applies label and comment actions when `dry_run` is false.

## API Endpoints

### Queue Reconciliation Task

```http
POST /api/v1/integrations/gitlab-owners/reconcile
Authorization: Bearer <JWT_TOKEN>
Content-Type: application/json
```

#### Request Body

```json
{
  "instances": [
    {
      "name": "gitlab-cee",
      "url": "https://gitlab.example.com",
      "ssl_verify": true,
      "token": {
        "secret_manager_url": "https://vault.example.com",
        "path": "secret/gitlab/token",
        "field": "token",
        "version": 1
      },
      "repos": [
        {
          "url": "https://gitlab.example.com/group/project",
          "persistent_lgtm": false
        }
      ]
    }
  ],
  "dry_run": true
}
```

#### Response

202 Accepted with `id`, `status`, and `status_url`.

### Get Task Result

```http
GET /api/v1/integrations/gitlab-owners/reconcile/{task_id}?timeout=30
Authorization: Bearer <JWT_TOKEN>
```

Returns the calculated actions, applied actions, applied count, and errors.

## Actions

| Action | Fields | Description |
| ------ | ------ | ----------- |
| `add_label` | `repo_url`, `merge_request_iid`, `label` | Add `bot/approved` to an approved MR |
| `remove_label` | `repo_url`, `merge_request_iid`, `label` | Remove `bot/approved` from an MR that is no longer approved |
| `create_comment` | `repo_url`, `merge_request_iid`, `body` | Post the approval report |
| `delete_comment` | `repo_url`, `merge_request_iid`, `note_id` | Delete a stale report from the bot |

## Limits and Constraints

The integration only changes labels and comments. It never merges, closes, or
edits merge request content.

### Safety

* The API request defaults `dry_run` to `true`.
* The CLI defaults `--dry-run` to false; use
  `qontract-reconcile --dry-run gitlab-owners-api` for a non-mutating run.
* Reviewer LGTMs clear reviewer entries in the report but never affect
  approval.
* A changed path with no approvers in any OWNERS file is never auto-approved,
  and its label is removed if present.
* If planning a merge request fails and `bot/approved` is present, a label
  removal is planned so a stale approval cannot be consumed. The task still
  reports the error.
* The Unleash toggle `gitlab-owners-api-enabled` stops all reconciliation when
  set to false.

### Managed Resources

* Only open merge requests in repositories with `gitlabRepoOwners.enabled`.
* Repositories without a default branch, including archived and empty
  projects, are skipped without failing the task.
* Only the `bot/approved` label and `[OWNERS]` comments created by the bot.

### Caching

* Recursive OWNERS maps use `vcs:owners_map:<repo_url>:<commit_sha>` with a
  12-hour default TTL.
* Group membership uses `gitlab:<url>:group:<name>:members` with a one-hour
  default TTL for group administration. Approval checks bypass the member cache
  and read the current membership.
* Missing groups use `gitlab:<url>:group:<name>:exists` with a ten-minute
  default TTL.
* Merge request state is never cached.

### Concurrency

Repositories are processed sequentially inside one task. Cache hits reduce
GitLab calls, but per-merge-request reads are never cached, so a full run takes
longer than the legacy integration's 10-thread pool. Compare the task duration
with `qontract_reconcile_last_run_seconds` from the legacy integration before
cutover.

## Configuration

### App-Interface Schema

```yaml
$schema: /app-sre/app-1.yml
name: example
codeComponents:
  - url: https://gitlab.example.com/group/project
    gitlabRepoOwners:
      enabled: true
      persistentLgtm: false
```

### Integration Settings

| Setting | Environment Variable | Default | Description |
| ------- | -------------------- | ------- | ----------- |
| Group members cache | `QAPI_GITLAB_PROJECTS__GROUP_MEMBERS_CACHE_TTL` | `3600` | Group member cache TTL in seconds |
| Missing group cache | `QAPI_GITLAB_PROJECTS__GROUP_NOT_FOUND_CACHE_TTL` | `600` | Negative group cache TTL in seconds |
| OWNERS cache | `QAPI_VCS__OWNERS_CACHE_TTL` | `43200` | OWNERS map cache TTL in seconds |

## Client Integration

The client lives in
[gitlab_owners_api.py](../../reconcile/gitlab_owners_api.py). The CLI command is
`qontract-reconcile gitlab-owners-api`, and it takes no integration-specific
arguments. The legacy `gitlab-owners` command remains available until cutover
and decommission.

## Troubleshooting

### A merge request with an LGTM is not approved

Symptom: the merge request keeps losing or never receives `bot/approved`.

Cause: the LGTM author is not in the path's OWNERS chain, or the comment was
made before the latest commit without `persistentLgtm`.

Solution: check the posted report, the path's OWNERS chain, and the
`persistentLgtm` setting.

### Group memberships look stale

Symptom: a new group member's LGTM is ignored.

Cause: the LGTM author is not a current member of the configured approver group,
or the group is still negative-cached as missing.

Solution: check the current group membership in GitLab. Approval checks refresh
member lists, but a missing group can remain negative-cached for ten minutes.
Reconciliation scheduling, queue wait, and task execution also add to approval
delay. Choose a TTL that keeps
the cache contribution within the overall approval-delay target.

To size the cost of a shorter TTL, use
`qontract_reconcile_external_api_gitlab_projects_requests_total{method="get_group_members"}`
and `{method="group_exists"}`. Group member calls are approximately distinct
groups divided by the TTL, so a five-minute TTL can multiply a one-hour TTL's
calls by up to 12. Task duration is visible in
`qontract_reconcile_worker_task_execution_elapsed_seconds{name="gitlab-owners.reconcile"}`.

No metric currently measures approval delay or cache age. If end-to-end
evidence is needed, compare merge request resource label event timestamps for
`bot/approved` with the `/lgtm` note timestamps on MRs approved by group
members.

## References

### Code

* Server: [gitlab_owners](../../qontract_api/qontract_api/integrations/gitlab_owners/)
* Client: [gitlab_owners_api.py](../../reconcile/gitlab_owners_api.py)
* Legacy: [gitlab_owners.py](../../reconcile/gitlab_owners.py)

### External

* [GitLab merge requests API](https://docs.gitlab.com/ee/api/merge_requests.html)
* [GitLab repository files API](https://docs.gitlab.com/ee/api/repository_files.html)
