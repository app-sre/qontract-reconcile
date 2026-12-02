# OpenShift Secret deletion safety: revision 2

## Why this control is important

App-Interface MR `!215615` removed the managed Secret
`auth-psk-config-manager` while a surviving Pod still referenced it. The normal
`openshift-vault-secrets` reconciliation path treated the absent desired resource
as deletable, causing an outage. A dry-run and the production reconciler both need
to reject that state before deleting the live Secret.

Qontract-reconcile PR
[#5891](https://github.com/app-sre/qontract-reconcile/pull/5891), merged as
`fa21933730e781faa83a084de31b20e3063001cf`, introduced that protection. It also
expanded the shared `OCCli.get_resources_used_in_pod_spec()` helper with projected
volumes, in-tree storage plugins, ephemeral containers, and `imagePullSecrets`.

That shared helper is also policy input for
`openshift_base.validate_planned_data()`, used by
`openshift-saas-deploy-change-tester`. Its broader result made the preflight
require the `thanos-querier` image pull Secret `quayio` on integration clusters
where it is legitimately absent. App-Interface MR `!217561` was blocked, and PR
[#5912](https://github.com/app-sre/qontract-reconcile/pull/5912), merged as
`713d77fe32dd5f896b7f74d88effb1b5f804954d`, reverted #5891.

The protection remains important, but revision 2 must not reapply #5891 unchanged.

## What is different in revision 2

Revision 2 separates the two consumer contracts:

- `OCCli.get_resources_used_in_pod_spec()` is unchanged. Planned-resource
  validation and Pod recycling therefore retain their historical behavior.
- `openshift-vault-secrets` owns a dedicated
  `get_secret_references_for_deletion_guard()` detector.
- The detector is passed to generic reconciliation through a narrow
  `ResourceDeletionGate` protocol; unrelated integrations do not enable it.
- The selected OpenShift client is passed into the gate, so the final Pod list is
  performed immediately before the corresponding `oc delete` without another
  client lookup or unrelated external I/O.
- Inventory, RBAC, or supported-reference parsing failures fail closed and register
  an integration error. Error logs retain resource context without raw provider
  details.
- Both ordinary deletion and the Secret immutable delete/recreate recovery path
  invoke the same gate.
- A referenced Secret is omitted while later independently verified Secrets still
  receive their own checks. A failed prerequisite stops later mutations in that
  realization item.

## Consumer contract matrix

| Consumer | Purpose | Reference forms | Failure behavior |
| --- | --- | --- | --- |
| Planned-resource validation | Reject deployable objects whose required mounted/env data is unavailable | Direct Secret/ConfigMap volumes, `envFrom`, and `env.valueFrom`; non-optional only | Register a validation error; preserve cluster/RBAC exceptions |
| Pod recycling | Find workloads affected by a changed managed dependency | Existing historical helper contract | Preserve current rollout behavior |
| Vault Secret deletion guard | Block deletion when the final Pod inventory snapshot contains a supported Secret reference | Every path below | Fail closed on observed references and inventory/RBAC/parser errors |

Any change to this matrix requires caller-level tests before implementation.

## Deletion-detector path matrix

Optional references are included because they still express a configured
dependency when the Secret exists.

- `volumes[].secret.secretName`
- `volumes[].projected.sources[].secret.name`
- `volumes[].azureFile.secretName`
- `volumes[].cephfs.secretRef.name`
- `volumes[].cinder.secretRef.name`
- `volumes[].flexVolume.secretRef.name`
- `volumes[].iscsi.secretRef.name`
- `volumes[].rbd.secretRef.name`
- `volumes[].scaleIO.secretRef.name`
- `volumes[].storageos.secretRef.name`
- `volumes[].csi.nodePublishSecretRef.name`
- `containers[].envFrom[].secretRef.name`
- `containers[].env[].valueFrom.secretKeyRef.name`
- `initContainers[].envFrom[].secretRef.name`
- `initContainers[].env[].valueFrom.secretKeyRef.name`
- `ephemeralContainers[].envFrom[].secretRef.name`
- `ephemeralContainers[].env[].valueFrom.secretKeyRef.name`
- `imagePullSecrets[].name`

Adding or removing a path requires updating this matrix, the detector, its
parameterized tests, and caller-level gate tests in the same changeset.

## Proof boundary and concurrency contract

Trusted inputs are Kubernetes Pod objects returned by the target cluster. A
present supported form with an invalid shape or missing name is ambiguous and
blocks deletion. Terminal Pods (`Succeeded` and `Failed`) do not block; all other
or missing phases do.

Inline CSI `nodePublishSecretRef` is a same-namespace `LocalObjectReference` and
is included. Secret references owned by a PersistentVolume have a different,
cluster-scoped lifecycle and are outside this Pod-spec detector.

The control is snapshot-based, not atomic. Kubernetes provides no transaction
that both lists Pods and deletes a Secret, so a Pod may be admitted after the
final inventory and before deletion. The supported guarantee is:

> Deletion is blocked when the last successful Pod inventory immediately before
> the delete contains a non-terminal Pod with a supported reference to the Secret.

Continuous protection would require an admission or coordination mechanism that
orders Pod admission against Secret deletion. A finalizer or delete precondition
alone does not close that race.

## Retained regression evidence

The repository tests retain:

- every detector path, optional references, malformed supported inputs, terminal
  and non-terminal Pods, unrelated resources, and inventory failures;
- ordinary deletion and immutable replacement ordering and denial;
- the App-Interface MR `!215615` base/head replay showing baseline deletion and
  revision-2 blocking;
- the #5912 `thanos-querier`/`quayio` replay plus the complete negative matrix for
  reference forms that planned-resource validation must continue to ignore;
- positive controls proving planned-resource validation still recognizes direct
  volumes and regular/init-container `envFrom` and `env.valueFrom` references.

Production readiness still requires the complete repository gates, App-Interface
change-tester validation, all affected `openshift-vault-secrets` shard dry-runs,
and the normal post-merge staged promotion and observation workflow.
