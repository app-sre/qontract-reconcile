# GitLab Owners

Last Updated: 2026-12-07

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

The client requires exactly one `gitlabinstance_v1` configured in App-Interface
and selects every code component where `gitlabRepoOwners.enabled` is true and
the repository URL starts with the instance URL. Zero instances or more than one
fail the run before a request is sent. Only repository URLs and the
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
* The CLI applies changes by default. Pass `--dry-run` to
  `qontract-reconcile gitlab-owners-api` for a non-mutating run.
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
* The integration only manages the `bot/approved` label and `[OWNERS]` comments
  created by the bot.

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

| Model | Run serialization |
| --- | --- |
| Legacy | Single-replica loop, one instance, post-run sleep |
| Current qontract-api | One instance per task, Redis lock, blocking acquisition, 600 second TTL |

#### Legacy serialization

The legacy integration ran as a single-replica Deployment. [run_integration.py](https://github.com/app-sre/qontract-reconcile/blob/62f2504678156ed2a18d764a527cea2607700a4c/reconcile/run_integration.py)
called the integration, waited for the run to finish, slept for
`sleepDurationSecs`, then started the next run. The app-interface definition
uses a post-run sleep, currently 120 seconds in production and 600 seconds in
stage. A long run therefore delayed the next start instead of overlapping with
it.

The legacy client selected one GitLab instance and filtered code components to
that instance in [queries.py](https://github.com/app-sre/qontract-reconcile/blob/62f2504678156ed2a18d764a527cea2607700a4c/reconcile/queries.py).
It had no Redis task lock and no task deduplication. Within one run,
[gitlab_owners.py](https://github.com/app-sre/qontract-reconcile/blob/62f2504678156ed2a18d764a527cea2607700a4c/reconcile/gitlab_owners.py)
processed repositories with a 10-thread pool.

#### Current qontract-api serialization

The client in [gitlab_owners_api.py](../../reconcile/gitlab_owners_api.py)
sends one instance per request. It raises `AppInterfaceSettingsError` with
`No gitlab instance found!` or `More than one gitlab instance found!` when
App-Interface contains zero or more than one `gitlabinstance_v1`.

The request schema and Celery task also enforce exactly one instance. The
request model keeps the list shape so multi-instance support can be added later,
but enabling it requires per-instance lock acquisition first.

The task uses `deduplicated_task` with the single instance lock key and a 600
second timeout in [tasks.py](../../qontract_api/qontract_api/integrations/gitlab_owners/tasks.py).
The cache lock in [redis.py](../../qontract_api/qontract_api/cache/redis.py)
uses a fixed TTL, has no renewal, and acquires with `blocking=True` and no
`blocking_timeout`.

The current consequences are:

* A duplicate task for the same instance waits for the lock instead of
  returning `SKIPPED`.
* If a run exceeds 600 seconds, the lock expires while the first task is still
  running. Another task can then acquire the lock and write to the same merge
  requests.
* Overlapping instance sets cannot be submitted while the single-instance
  invariant is enforced.
* Dry runs bypass the task lock and do not mutate GitLab.

The lock TTL, renewal, and acquisition behaviour are still to be decided. The
single-instance limit is deliberate until per-instance locking exists.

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
member lists and bypass the member cache. A missing group can still remain
negative-cached for ten minutes. Reconciliation scheduling, queue wait, and task
execution also add to approval delay. Size the missing-group cache TTL against
the approval-delay target. The group-members cache TTL affects group
administration traffic only.

The request counters
`qontract_reconcile_external_api_gitlab_projects_requests_total{method="get_group_members"}`
and `{method="group_exists"}` include both cached administration reads and
uncached approval reads, so they cannot isolate cache savings. Approval reads
scale with reconciliation frequency, evaluated merge requests, and distinct
groups checked, not with the group-members cache TTL. Task duration is visible
in
`qontract_reconcile_worker_task_execution_elapsed_seconds{name="gitlab-owners.reconcile"}`.

No metric currently measures approval delay or cache age. If end-to-end
evidence is needed, compare merge request resource label event timestamps for
`bot/approved` with the `/lgtm` note timestamps on MRs approved by group
members.

## References

### Code

* Server: [gitlab_owners](../../qontract_api/qontract_api/integrations/gitlab_owners/)
* Client: [gitlab_owners_api.py](../../reconcile/gitlab_owners_api.py)
* Legacy: [gitlab_owners.py](https://github.com/app-sre/qontract-reconcile/blob/62f2504678156ed2a18d764a527cea2607700a4c/reconcile/gitlab_owners.py)

### External

* [GitLab merge requests API](https://docs.gitlab.com/ee/api/merge_requests.html)
* [GitLab repository files API](https://docs.gitlab.com/ee/api/repository_files.html)
