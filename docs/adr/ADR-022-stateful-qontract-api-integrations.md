# ADR-022: Stateful qontract-api Integrations

**Status:** Proposed
**Date:** 2026-10-29
**Authors:** a-sinclaire
**Supersedes:** N/A
**Superseded by:** N/A

## Context

Some qontract-api integrations must reconcile against an external system that has **no list-all API** (or equivalent). The integration still needs **durable persisted state** (for example a managed-key set) so create/update/delete diffs stay correct across runs.

`ldap-groups-api` ([APPSRE-13597](https://issues.redhat.com/browse/APPSRE-13597)) is the **first** qontract-api integration with this requirement. Review on [PR #5846](https://github.com/app-sre/qontract-reconcile/pull/5846) explored **client-owned** S3 state (`managed_groups`, client-side task recovery). That splits ownership with qontract-api and complicates cutover (separate `ldap-groups-api` vs legacy `ldap-groups` keys).

Reviewers proposed moving durable state to qontract-api with a **generic** pattern reusable by later migrations ([APPSRE-12896](https://issues.redhat.com/browse/APPSRE-12896)). See [PR #5846 comment](https://github.com/app-sre/qontract-reconcile/pull/5846#issuecomment-6333155181).

### Constraints

- External HTTP to third-party APIs stays in qontract-api per ADR-013.
- Integration layout stays ADR-014 (L1 utils, L2 workspace client, L3 router/service/tasks).
- New HTTP `operation_id`s require OPA when policies are enabled (ADR-021).
- **Legacy S3 keys:** Cutover and rollback may require StateRef to keep using an **existing** legacy object (not only `state/<integration>-api/...`) so the pre-`-api` job can read the same bytes again; the integration doc names that key and on-disk format. Example: ldap-groups rollback expects `state/ldap-groups/managed_groups` to remain authoritative.
- **Cutover:** While server-owned integration state is active for a StateRef, the legacy integration (ADR-007 / ADR-008 feature flag) must not write the same S3 object. Cutover docs disable legacy jobs before `-api` owns the state; only the StateStore path writes under the per-StateRef lock.
- **Rollback:** Re-enable legacy only after the `-api` integration is disabled and in-flight qontract-api tasks for that StateRef have finished; integration doc documents drain steps.
- **Reconcile sharding:** Multiple reconcile `-api` deployments may run in parallel (app-interface `sharding`). App-interface shard keys only split desired-state fetching across reconcile jobs; they do not by themselves pick global vs partitioned StateStore layout — the integration doc does. StateStore behavior is chosen per integration (below).
    - **Global state (default for flat managed sets):** One StateRef is owned by exactly one reconcile task, and that task must receive the complete desired set for that state (if app-interface sharding splits desired state across tasks, use **partitioned state** instead). One S3 object holds the full managed set; under the per-StateRef lock the owner loads, reconciles, reduces **applied actions**, and saves — concurrent POSTs serialize, not multiple tasks posting partial sets.
    - **Partitioned state (when the integration doc selects it):** Registration includes a partition field name (`shard_by` in `state_ref`; client does not send partition values). qontract-api derives values from desired state, resolves one StateRef and S3 key per value, and locks per ref. Use a stable field in the payload (not static reconcile shard id). Reject or fan out mixed partition values in one request (e.g. ldap-groups may use a group id prefix; other integrations may use a `namespace/name`-style composite key when the integration doc enables partitioned mode).
- **Partition lifecycle (partitioned mode):** Desired state in a POST is authoritative for that StateRef: entities omitted from the payload are removed from that partition's persisted state. **Stopping POSTs for a partition does not retire it** — silence does not infer that the partition or its reconcile deployment is gone. Retiring a partition requires an integration-defined path: typically **reconcile-to-empty** for that partition value (drain in-flight tasks, run the normal apply path with an empty desired set, then drop persisted state and registry), and/or the client compares the desired partition set to a **read-only partition inventory** from the server (with source revision so stale retire requests are rejected). App-interface shard removal alone does not reconcile partition state to empty. HTTP APIs, cadence, tombstones, and cutover from a legacy single object belong in the **integration migration doc**, not this ADR checklist. Each integration doc chooses global vs partitioned layout (e.g. ldap-groups v1 stays **global**: one StateRef, full managed set, until that doc opts into partitioning).

## Decision

Adopt a **server-owned integration state** model for qontract-api integrations that need durable state between runs:

1. **Client contract:** Reconcile `-api` integrations send **`state_ref`**, **desired state**, **`desired_state_source_revision`** (source revision for the desired-state snapshot at materialization, for example from GraphQL; not client wall clock at fetch completion), and **`dry_run`**; persisted integration state lives on the server (no client state I/O). StateStore rejects **apply** POSTs when `desired_state_source_revision` is **lower than** **`latest_unaccepted_source_revision`** for the request's **snapshot scope**, or **lower than `in_flight_source_revision`** when that field is set (item 3). `latest_unaccepted_source_revision` is always **≥** `latest_accepted_source_revision`. Two apply POSTs with the same `desired_state_source_revision` in one scope MUST carry the same canonical desired state. Revision definition, comparison, and canonicalization are defined in the integration migration doc and OpenAPI.
2. **StateRef:** Each integration registers a fixed server-side reference mapped to a stable persistence key (typically an S3 object path). **Default for greenfield integrations:** `state/<integration>-api/...`. Map StateRef to a **legacy S3 key** only when cutover or rollback requires that object (e.g. `ldap-groups.managed_groups` → `state/ldap-groups/managed_groups`; other integrations document their mapping in the integration doc). **Legacy-mapped keys:** bytes written to that object MUST remain parseable by the legacy integration on rollback (same schema/fields the legacy reader expects). If qontract-api uses a different persisted shape, the integration migration doc defines conversion back to the legacy format before rollback is allowed.
3. **StateStore:** qontract-api **load/save** for integration state, **per-StateRef write locking** on the apply path (worker sequencing: Decision item 4), and **source-revision guard metadata** enforced with item 1. Details:
   - **Scope:** One persistence key per StateRef by default; shared key ⇒ shared write lock and **snapshot scope** (revision fields are per scope).
   - **Revision metadata (persisted per scope):** **`latest_accepted_source_revision`** (last successful apply); **`latest_unaccepted_source_revision`** (monotonic floor: highest source revision that has reached the **first external mutation** on an apply attempt); **`in_flight_source_revision`** while the current attempt is past that point (see item 4 for when the worker sets or clears fields). Invariant: latest unaccepted **≥** latest accepted.
   - **Partial apply:** External reconcile may run ahead of latest accepted until save succeeds; latest unaccepted records how far apply-side work has advanced so lower revisions cannot apply after a failed higher revision (same-revision retry and newer revisions per item 1). Clearing **`in_flight_source_revision`** does not roll back external mutations (forward recovery: Decision item 6). Optional **`accepted_at`** (wall time of last successful apply).
   - **Lock and save:** Bounded lease; **save** only while the holder still owns the lock (renewal, stale-holder recovery, and fencing in StateStore implementation). External mutations started under the lock must not commit after lease loss; implementation defines cancel, ignore, or revision-check of in-flight calls.
4. **Worker flow:** **Apply** (`dry_run` false): acquire per-StateRef **write** lock → load persisted state → reconcile with external mutations → **reduce** applied actions → save → release lock. Immediately **before the first external mutation** for revision **R**, persist **`in_flight_source_revision` = R** and **`latest_unaccepted_source_revision` = max(stored, R)**. On **successful save** at **R**, set **`latest_accepted_source_revision`** and **`latest_unaccepted_source_revision`** to **R** and clear **`in_flight_source_revision`**. If the attempt ends **without** save (failure, lock release, or fenced lease expiry), clear **`in_flight_source_revision`** only; do **not** lower **`latest_unaccepted_source_revision`** (unchanged if no external mutation ran). **Dry-run** (`dry_run` true): load persisted state **without** the write lock → read-only reconcile (no external mutations, no reduce/save, no revision metadata updates) → return planned actions; persisted state unchanged. Dry-runs may run concurrently with each other and with apply workers; they use a point-in-time snapshot and do not take the writer slot.
5. **Reducer:** Each integration defines a pure function `(old_state, applied_actions) → new_state`. **Applied actions** are those that succeeded against the external API in that run when `dry_run` is false. Transitions depend on that integration's action model and state schema (a sorted managed-key set is a common shape; see **Implementation Guidelines**).
6. **Crash safety:** Use two-phase state updates when a crash mid-task could confuse the next run. **Creates:** update persisted state **before** the external create (next run re-checks before creating again). **Deletes:** update persisted state **after** the external delete succeeds. **Updates:** no special ordering unless the integration doc says otherwise. Integration docs define pending-state or idempotent lookup for create recovery and state cleanup when delete succeeded but save failed. Document crash recovery in the integration doc (see **Implementation Guidelines**).

### Apply vs dry-run

| Concern | Apply (`dry_run` false) | Dry-run (`dry_run` true) |
| --- | --- | --- |
| Per-StateRef write lock | Acquire for load → reconcile → save | Do not acquire |
| External API | Create / update / delete as planned | Read-only reconcile |
| Reducer and save persisted state | Yes, from **applied actions** | No |
| `applied_actions` in the task result | Non-empty when mutations succeed | Always empty |
| Persisted integration state | Updated on successful save | Unchanged |
| Latest accepted source revision (per snapshot scope) | On successful apply, set to request's `desired_state_source_revision` | Unchanged |
| Latest unaccepted source revision (per snapshot scope) | Before first external mutation, set to max(stored, request revision); on successful apply, set to request revision; never decreased when `in_flight_source_revision` clears | Unchanged |
| Reject apply when request source revision is lower than `latest_unaccepted_source_revision` | Yes | No |
| `in_flight_source_revision` | Set before first external mutation (with latest unaccepted); cleared on successful save or failed attempt end (item 4) | No |
| Reject apply when revision is lower than `in_flight_source_revision` (while set) | Yes | No |
| Same source revision as stored but different canonical desired state | Reject | No |

### Registration and ownership

**Registration:** Each state is registered by `(integration, state_name)` with schema/type, reducer, backend, persistence key template, lock TTL/lease policy, optional partition fields, and permitted reconcile endpoints. Registrations must not point unrelated StateRefs at the same persistence key unless the integration doc says they share state on purpose.

**Router resolution:** On each reconcile POST, the router looks up that registration from `state_ref` (integration + state name, and partition field names only — not partition values). **State settings** (or equivalent registry) returns the backend, persistence key template, reducer binding, lock TTL, and permitted partition fields. The router derives the concrete StateRef from registration plus desired-state payload, returns **4xx** when the ref is unknown or not bound to this HTTP endpoint, then authorizes and enqueues a task. OPA (ADR-021) authorizes integration access; it does not substitute for registration binding.

**Ownership:** The reconcile `-api` client owns desired state and sends only `state_ref` plus payload; qontract-api owns the registered definition, persisted state, backend credentials, lock, reducer, and load/save.

### End-to-end reconcile flow

Illustrates Decision items 1–4 and registration and ownership: one stateful reconcile POST from the `-api` client through router enqueue, worker apply vs dry-run paths, state load/save, and external reconcile. Client result retrieval follows ADR-003 (POST returns a task id; client polls GET for completion).

```mermaid
sequenceDiagram
    participant C as reconcile -api client
    participant R as qontract-api router
    participant A as OPA
    participant S as State settings
    participant W as Celery worker
    participant L as State lock
    participant B as S3 state backend
    participant E as External API
    C->>R: POST reconcile
    Note right of C: state_ref, desired_state, desired_state_source_revision, dry_run
    R->>A: authorize
    A-->>R: allow
    R->>S: resolve state definition
    S-->>R: backend, key template, lock TTL
    R->>R: resolve StateRef from registration and payload
    R->>W: enqueue task
    R-->>C: 202 Accepted + task_id
    Note over C,W: Client polls while worker runs
    C->>R: GET task status
    alt dry_run
        W->>B: load state
        W->>E: read-only reconcile
    else apply
        W->>L: acquire lock
        W->>B: load state
        W->>E: apply actions
        W->>W: reducer(state, applied_actions)
        W->>B: save state
        W->>L: release lock
    end
    R-->>C: result when complete
```

**Boundaries** (read against the sequence):

- **Client:** `state_ref`, desired state, `desired_state_source_revision`, and `dry_run`.
- **qontract-api (router):** **Router resolution** above (sequence: authorize → State settings → derive StateRef → enqueue); does not take the per-StateRef write lock.
- **Worker (apply):** per-StateRef **write** lock spans load → reconcile → reduce → save.
- **Worker (dry-run):** load persisted state without the write lock; read-only reconcile; no save. Snapshot may lag an in-flight apply; dry-run does not take the writer slot.

### Key Points

- **Server-owned state:** qontract-api loads, updates, and saves integration state.
- **One writer per StateRef (apply):** On the apply path, a per-StateRef **write** lock covers load → reconcile → reduce → save so concurrent apply workers cannot corrupt the same persisted state. Dry-run does not acquire that lock.
- **Applied actions only:** New persisted state is produced only from actions that actually succeeded in that run (integration-specific reducer).

## Alternatives Considered

### Alternative 1: Client-owned state (reconcile `-api` client)

The reconcile client loads and saves integration state in S3, sends managed resource keys with desired state, and handles async task recovery on the client.

**Pros:**

- Does not require new qontract-api platform work (StateStore, locks, registration).
- Reuses existing reconcile `State` patterns.

**Cons:**

- Two owners for the same logical state during cutover.
- Extra client complexity (recovery polling, stale task refs, dual S3 keys).
- Each new stateful integration may copy the same client-side machinery.

### Alternative 2: No durable state (full discovery each run)

Reconcile derives current managed resources from the external API on every run without persisted state.

**Pros:**

- No integration state object in S3.

**Cons:**

- Requires a list-all API or equivalent full discovery each run (see Context).

### Alternative 3: Server-owned StateStore and reducer (Selected)

qontract-api owns integration state: StateRef registration, StateStore load/save, per-StateRef locking, and an integration reducer over **applied** actions. Reconcile `-api` clients send `state_ref`, desired state, `desired_state_source_revision`, and `dry_run`.

**Pros:**

- Single owner and one persistence path per integration state.
- Reusable platform pattern for later APPSRE-12896 migrations.
- Legacy S3 keys can remain canonical where rollback requires it.
- Crash-safe state update rules live with the worker that mutates external systems.

**Cons:**

- Requires new qontract-api components (StateStore, locks, registration).
- Lock contention if many workers hit the same store infrastructure.
  - **Mitigation:** Per-StateRef locks; monitor lock duration and queue depth.

## Consequences

### Positive

- **Simpler clients:** Reconcile `-api` jobs send `state_ref`, desired state, `desired_state_source_revision`, and `dry_run`.
- **One platform pattern:** Later stateful migrations reuse StateStore.
- **One place to look:** Persisted state lives in qontract-api; cutover docs name the StateRef and S3 key.
- **Crash rules with the worker:** State update ordering runs in the Celery task that calls the external API.

### Negative

- **More platform to run:** StateStore, locks, and registration are owned and operated like other qontract-api infrastructure.
  - **Mitigation:** Operate StateStore and locks like other qontract-api infra; alert on lock lease duration and wait time.
- **Per-integration design:** Each integration documents its state shape, reducer, and which operations need two-phase updates.
  - **Mitigation:** Integration doc defines state schema, reducer, two-phase rules, and cutover/rollback (checklist items).
- **Concurrency limits:** Heavy load on one StateRef can queue Celery workers behind the per-StateRef lock.
  - **Mitigation:** Per-StateRef lock serializes apply writers; use **partitioned state** when app-interface sharding splits desired sets across tasks; monitor Celery queue depth for hot StateRefs.

## Implementation Guidelines

### When to use this pattern

- Integration needs durable state that **cannot** be derived from a full list API on each run.
- State must survive process restarts and be consistent under concurrent Celery workers.

### When not to use

- Ephemeral, reconstructible state with no durable persistence requirement.
- Typical CRUD integrations where desired state is complete each run (list APIs).

### Reducer example (managed-key set)

Persisted state is a set of managed keys (often stored sorted for stable diffs). **Applied actions** are successful **create** and **delete** outcomes from the L3 reconcile pass when `dry_run` is false. The reducer is pure over loaded state and those actions (no external I/O):

```python
def reduce_managed_keys(old: set[str], applied: list[AppliedAction]) -> set[str]:
    keys = set(old)
    for action in applied:
        if action.kind == "create":
            keys.add(action.key)
        elif action.kind == "delete":
            keys.discard(action.key)
    return keys
```

Other integrations use different state shapes; Decision item 5 and the integration doc define the reducer for each registration.

### Checklist

- [ ] Register each state by `(integration, state_name)` → persistence key; document mapping, global vs partitioned layout, and permitted endpoints in the integration doc.
- [ ] **Celery task:** implement **Apply vs dry-run** (lock, external calls, reduce/save, applied actions, latest accepted source revision).
- [ ] **L3 service** returns **applied actions** from reconcile (ADR-014); reducer is pure over `(state, applied_actions)`.
- [ ] Document two-phase state rules for crash-sensitive operations, if any (Decision item 6).
- [ ] Add or change routes/models, then regenerate OpenAPI and `qontract_api_client` (do not hand-edit generated files).
- [ ] Add OPA policies for new `operation_id`s (ADR-021).
- [ ] Tests cover reducer logic and dry-run.
- [ ] **reconcile `-api` client (ADR-008):** `reconcile/<integration>_api.py`, GraphQL desired state (ADR-002), POST `state_ref`, desired payload, `desired_state_source_revision` at materialization, and `dry_run`, poll task status (ADR-003).
- [ ] **Integration doc:** StateRef → key, rollback, cutover (legacy job off and in-flight task drain before shared key), crash recovery and two-phase rules (Decision item 6).
- [ ] **StateStore implementation:** lock lease, stale-holder rejection on save, bounds on external mutations after lease expiry, **Apply vs dry-run** source-revision, `latest_unaccepted_source_revision`, and `in_flight_source_revision` rules (item 3), reject duplicate source revision with mismatched desired state, tests for concurrent workers, expired lock holders, partial apply + same-revision retry, lower revision blocked after partial external mutate, and out-of-order apply.

## References

- Related: [ADR-002](ADR-002-client-side-graphql-fetching.md) - Client-side GraphQL fetching
- Related: [ADR-003](ADR-003-async-only-api-with-blocking-get.md) - Async tasks and blocking GET for status
- Related: [ADR-007](ADR-007-no-reconcile-changes-migrate-utils.md) - Legacy integration unchanged for rollback
- Related: [ADR-008](ADR-008-qontract-api-client-integration-pattern.md) - Reconcile `*_api` client integrations
- Related: [ADR-013](ADR-013-centralize-external-api-calls.md) - External API calls via qontract-api
- Related: [ADR-014](ADR-014-three-layer-architecture-for-external-apis.md) - L1/L2/L3 layout
- Related: [ADR-021](ADR-021-opa-authorization.md) - OPA authorization
- Design discussion: [PR #5846 comment](https://github.com/app-sre/qontract-reconcile/pull/5846#issuecomment-6333155181)
- PR: [app-sre/qontract-reconcile#5846](https://github.com/app-sre/qontract-reconcile/pull/5846)
