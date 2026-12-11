# AGENTS.md

## Project Overview

**qontract-reconcile** is a comprehensive infrastructure reconciliation tool developed by Red Hat's App-SRE Team. It manages 80+ integrations across AWS, OpenShift, GitHub, GitLab, and other platforms, following a declarative "desired state vs current state" reconciliation pattern.

## Workspace Structure

Four packages in a uv workspace with strict boundaries:

| Package                | Role                             | Imports from                            |
| ---------------------- | -------------------------------- | --------------------------------------- |
| `reconcile/`           | 158+ CLI integrations (original) | `qontract_utils`, `qontract_api_client` |
| `qontract_api/`        | FastAPI REST service             | `qontract_utils`, `qontract_api_client` |
| `qontract_api_client/` | Auto-generated API client        | nothing (standalone)                    |
| `qontract_utils/`      | Shared utilities library         | nothing (standalone)                    |

### Import Rules (ADR-007)

- `qontract_api/` MUST NOT import from `reconcile/`
- `reconcile/` MUST NOT import from `qontract_api/`
- Shared code goes to `qontract_utils/` — migrated from `reconcile/utils/` with refactoring, type hints, tests (>80% coverage)
- `reconcile/` is a read-only reference implementation for qontract-api development

### Generated Files — NEVER Edit Manually

1. **`qontract_api/openapi.json`** — generated from FastAPI code via `cd qontract_api && make generate-openapi-spec`
2. **`qontract_api_client/qontract_api_client/`** — generated from openapi.json via `cd qontract_api_client && make generate-client`
3. **`reconcile/gql_definitions/**/*.py`** — generated from `.gql` files via `make gql-query-classes`

Change the SOURCE, then regenerate. Never edit these files.

### Key Directories

- `reconcile/` — Original CLI integrations (read-only reference for qontract-api work)
- `reconcile/gql_definitions/` — Auto-generated GraphQL dataclasses
- `qontract_api/qontract_api/integrations/` — API-based integration services (Layer 3)
- `qontract_api/qontract_api/routers/` — FastAPI route definitions
- `qontract_api/qontract_api/tasks/` — Celery task definitions
- `qontract_api/qontract_api/cache/` — Distributed cache backends
- `qontract_utils/qontract_utils/vcs/` — VCS clients (GitHub, GitLab — Layer 1)
- `qontract_utils/qontract_utils/secret_reader/` — Vault secret readers
- `tools/` — CLI utilities and standalone tools
- `docs/adr/` — Architecture Decision Records (binding, read before architectural changes)
- `docs/patterns/` — Implementation pattern documentation
- `helm/qontract-reconcile/` — Helm chart for deployment

## Development Environment

### Prerequisites

- **Python 3.14** (exact pin, `requires-python = "==3.14.*"` in pyproject.toml — PEP 758 applies: unparenthesized `except A, B:` tuples are valid and ruff enforces them)
- **uv** (0.13.7, see .tool-versions) for dependency management
- **Docker/Podman** for containerized development

### Setup

```bash
uv sync -U               # Install dependencies
```

## Essential Commands

### Code Quality

```bash
make format              # Auto-fix: ruff check --fix + ruff format
make linter-test         # Lint: ruff check --no-fix + ruff format --check
make types-test          # Type check: mypy strict (disallow_untyped_defs, pydantic plugin)
make unittest            # Tests: pytest with coverage (>60% required)
make all-tests           # ALL: linter-test + types-test + qenerate-test + helm-test + unittest
```

Sub-packages have their own `make test` (in `qontract_api/`, `qontract_api_client/`, `qontract_utils/`).

### Regeneration Workflows

After changing FastAPI routes/models:

```bash
cd qontract_api && make generate-openapi-spec   # → updates openapi.json
cd qontract_api_client && make generate-client   # → regenerates client from openapi.json
```

After changing GraphQL schema:

```bash
make gql-introspection     # Fetch schema from localhost:4000/graphql
make gql-query-classes     # Generate Pydantic models from .gql files
# or combined:
make qenerate
```

### Development Workflows

```bash
make dev-reconcile-loop  # Start containerized development environment
```

## Tooling Stack

- **Package manager**: uv, workspace with 4 members
- **Linting/formatting**: ruff (line-length=88, auto-fix enabled via `fix = true` in pyproject.toml — plain `ruff check` rewrites files, not just reports)
- **Type checking**: mypy strict (disallow_untyped_defs, pydantic plugin)
- **Testing**: pytest + pytest-mock + moto (AWS mocking) + responses (HTTP mocking)
- **GraphQL codegen**: qenerate
- **API client codegen**: openapi-python-client with custom templates
- **Build backend**: hatchling + uv-dynamic-versioning (git tags)
- **CI/CD**: Tekton pipelines (.tekton/), separate pipelines per package
- **Container**: podman/docker, multi-stage Dockerfile

### Ruff Config Differences

- **Root** (`reconcile/`, `tools/`): Selected rule sets (E, W, F, I, PL, UP, SIM, B, PERF, etc.)
- **qontract_api/** and **qontract_utils/**: `select = ["ALL"]` with pragmatic ignores
- All exclude `reconcile/gql_definitions` from linting

### Key Entry Points

- `qontract-reconcile` → `reconcile.cli:integration`
- `qontract-cli` → `tools.qontract_cli:root`
- `run-integration` → `reconcile.run_integration:main`

## Architecture

### Core Reconciliation Pattern

1. **Fetch desired state** from App-Interface GraphQL API
2. **Discover current state** from target systems (AWS, OpenShift, etc.)
3. **Calculate diff** between desired and current state
4. **Apply changes** to reconcile the difference

**Plan-and-Apply**: Build complete diff/plan FIRST, then execute. Check `dry_run` only at execution point. Same log output in both modes.

### Three-Layer Architecture (ADR-014)

For all external API integrations:

- **Layer 1: API Client** (`qontract_utils/`) — Stateless, returns Pydantic models, handles retries/timeouts. No caching, no business logic.
- **Layer 2: Workspace Client** (`qontract_api/`) — Uses Layer 1. Adds distributed cache (Redis) with TTL, distributed locking (double-check pattern), compute helpers.
- **Layer 3: Service/Tasks** (`qontract_api/qontract_api/integrations/`) — Uses Layer 2. Pure business logic, dry-run, orchestration. No direct API calls.

**Rule:** Tasks MUST use Layer 2 (workspace client), never Layer 1 directly.

### Architectural Decisions (ADRs)

All ADRs are documented in `docs/adr/` and are binding. Always choose the "Selected" alternative. Treat examples as examples — adapt them to the current context.

### GraphQL Data Binding

- Uses `qenerate` to generate type-safe Python dataclasses from GraphQL schemas
- All data fetching uses generated Pydantic models for type safety
- Schema changes require running `make gql-query-classes`
- **NEVER use dict-based GQL queries** — this is an absolute no-go for new or changed integrations
- Always create proper `.gql` query files under `reconcile/gql_definitions/<integration>/`
- Run `make gql-query-classes` (or `qenerate code`) to generate typed Pydantic models from `.gql` files
- Do NOT reuse other integrations' query methods — each integration should have its own dedicated queries, except established shared query/model families. All Glitchtip integrations and tooling deliberately reuse `reconcile/gql_definitions/glitchtip/` classes; update that shared family rather than introducing duplicate Glitchtip API classes. Shared fragments in `gql_definitions/fragments/` are fine to reuse.

### Integration Structure

CLI integrations follow this pattern:

```python
def run(dry_run: bool, thread_pool_size: int = 10) -> None:
    """Main entry point for integration"""
    # 1. Fetch desired state from GraphQL
    # 2. Discover current state from target system
    # 3. Calculate diffs
    # 4. Apply changes (unless dry_run=True)
```

API-backed integrations (ADR-008) use:

```python
class MyIntegrationApi(QontractReconcileApiIntegration):
    async def async_run(self, dry_run: bool) -> None:
        # Uses self.qontract_api_client for API calls
```

### qontract-api Integration File Layout

New server-side integrations in `qontract_api` follow a standard module structure:

```text
qontract_api/qontract_api/integrations/<name>/
  __init__.py       # empty
  domain.py         # Pure domain models (internal business logic types), frozen=True
  schemas.py        # API request/response Pydantic schemas (TaskResult subclass)
  service.py        # Core reconciliation logic, uses diff_iterables
  router.py         # FastAPI router, mounts endpoints
  tasks.py          # Celery task definition, acks_late=True, deduplicated_task
  metrics.py        # (optional) Prometheus counters/gauges with environment-scoped labels
```

Client-side (in the `reconcile/` package):

```text
reconcile/<name>_api.py   # Simple integrations: single file inheriting QontractReconcileApiIntegration
reconcile/<name>_api/     # Complex integrations: package with __init__.py, models, MR builders, etc.
```

Do NOT create a barrel re-export `models.py` — import directly from `domain.py` and `schemas.py`.

## Coding Conventions

- Prefer walrus operator (`if value := expression:`) over `value = expression; if value:`
- Use typed Pydantic models everywhere — never use plain dicts for structured data
- Raise exceptions on invalid state — never set empty-string fallbacks when config is always populated
- Don't add hard-coded fallback values for fields that are always set via configuration
- Don't import from legacy integration modules (e.g. `reconcile/ocm_groups.py`). If a utility is needed elsewhere, move it to `qontract_utils/`
- **Shared framework code under `reconcile/utils/` must not import concrete classes from `reconcile/gql_definitions/`** (not even from shared `fragments/`), including in `TYPE_CHECKING`-only imports. Define a local `typing.Protocol` describing exactly the attributes the framework needs instead — the real generated classes satisfy it structurally, with zero import. Integration-specific code (`reconcile/<integration>/`, `reconcile/<integration>_api.py`) and test fixtures are NOT subject to this rule — they routinely construct and import concrete generated classes directly, which is expected. When a union-typed GraphQL interface needs a discriminator (e.g. distinguishing provider variants), prefer selecting the discriminator field at the interface level in the `.gql` query (so every variant inherits it) and dispatching on its string value, over `isinstance`/`match` against the generated subclasses — see `reconcile/utils/membershipsources/` (`MembershipProviderSource` Protocol + `resolver.get_resolver_for_provider_source()` dispatching on `source.provider`) for the reference implementation.
- Role-membership consumers use the public `resolve_role_members` entry points in `reconcile/utils/membershipsources/resolver.py` (sync) and `async_resolver.py` (async), not a typed-query wrapper. They return lists of adapted roles: original GQL types by default, or integration-owned custom types supplied through `role_cls` when generated users are unsuitable. No caller assignment loops, dictionaries of users, or `.role` wrappers. Shared membership models contain Protocols only, not concrete role/user classes. Native `role.bots` remain unchanged; providers resolve users only and bots never enter `role.users`. Project provider fields, supply `None` for missing required nullable fields, validate by Python field name, and silently skip individual users rejected by the target model without reserving their deduplication key. Provider failures and unresolved groups still fail closed. LDAP members include `name` from the person's `cn`. Preserve sync client cleanup, async runner ownership, injectable dependencies and comparison-bundle `query_func`. Keep early exit enabled for source-backed roles: comparison-bundle dry-run checks decide whether app-interface configuration changed, not whether LDAP drifted. Include `memberSources` in raw snapshots; existing `fetch_desired_state()` reuse with cached LDAP responses is acceptable. See `docs/patterns/gql-data-binding.md` for membership-source handling and rollout prerequisites.
- IAM membership resolution is not IAM-user provisioning. Preserve explicit `aws_username` overrides and use the typed `qontract_utils.aws_api_typed` IAM inventory in the infrastructure-access consumer's read-only prerequisite check before source-backed grants. Missing IAM users must fail the complete plan before mutations; retain the identity/PGP data required by `terraform-users`. `aws-iam-password-reset` and its GraphQL migration are out of scope for this rollout.
- **Membership sources must be transparent to integration business logic.** GraphQL fetch helpers return roles with fully resolved users, or typed containers holding them. Downstream compilers and reconciliation logic use normal `role.users` without inspecting providers or performing membership I/O; provider selection, connectivity, and source-error handling belong to the shared membership layer.
- GovCloud FIPS endpoint selection belongs to the shared `qontract_utils.aws_api_typed` AWS client, using SDK partition detection for the configured session region. Integrations do not repeat this transport policy or pass manual FIPS flags; commercial client defaults remain unchanged.
- **LDAP multi-server failover:** Follow [the LDAP failover decision](qontract_utils/qontract_utils/ldap_api/README.md). App-interface owns `ldap.serverUrls` with shared `baseDn`/credentials; integrations submit `server_urls`, not qontract-api endpoint settings. Use `ServerPool` with `ROUND_ROBIN`, `active=False`, `exhaust=False`, and a `SAFE_SYNC` connection; hooks own bounded retries across connection, TLS, bind, and the complete lookup. Preserve pool selection state across attempts, reset the failed server's native address-availability cache before retrying, reconnect after eligible failures, restart interrupted pagination without partial results, preserve iterable inputs across retries, and retain fail-closed semantics. Connection-establishment regression tests must exercise native ldap3 address selection/opening with mocked DNS/socket I/O, not only a mocked `open`. OPA must authorize every `secret.server_urls` entry. Do not add nested pool/restartable retries. Quorum counts each hostname once, ignoring case and a trailing DNS dot; different URL spellings, ports, or transports on the same host cannot add votes or disable configured verification.
- Resolve and validate every role in the collection supplied by the existing source-independent query/execution scope before normal business filtering and desired-state construction. This does not require fetching every role in app-interface. Do not add or move role, permission, namespace, or cluster exclusions before resolution merely to avoid source I/O or errors. Missing or unresolved source groups fail the complete integration before mutations, even when supplied roles have explicit users or would later be ignored by ordinary business logic. Confirmed-empty groups remain valid.
- Keep raw configuration snapshots source-aware and current-bundle `change_owners` validation separate from comparison-bundle membership authorization. Slack role-permission and cluster-access paths both resolve membership sources while preserving Gov Slack identities and cluster-tagging overrides.
- Slack membership collectors and internal desired state use canonical `org_username` values only. Translate to `gov_slack_email_local_part or org_username` once when constructing the client-side qontract-api POST request, using the full app-interface user list. Preserve unknown usernames, native bot separation and tagging precedence; build new payload objects without mutating internal desired state. Do not add Gov Slack identity selection or separate normalized-user models to fetch helpers or compilers.
- **Template rendering caches:** Share lookup/query caches only within a run (and separately per comparison bundle); copy cached mutable query results before annotation or patching.
- **OpenShift resource settings:** OpenShift resource fetching, Prometheus/resource-template testers, query validation, and their CLI commands share `reconcile/gql_definitions/openshift_resources/settings.gql`, selecting only `repoUrl` and `vault`. Fetch these typed settings once at the entry point, create one secret reader, and pass the reader and explicit `repo_url` from `fetch_data()` downward or from direct callers. Resource helpers must not fetch settings, construct readers, forward settings dictionaries, or fall back to a hard-coded repository URL.

## Service Layer Patterns

- Use `qontract_utils.differ.diff_iterables` for state comparison — never hand-roll set operations
- All metrics should include environment/scope labels (e.g. `["integration", "ocm_environment"]`) for per-environment dashboards
- Fatal errors (auth failures, timeouts, 500s) must be appended to the `errors` list — the task must report FAILURE, not SUCCESS, when clusters are silently skipped
- Implement defensive desired-state handling: distinguish transient failures (Vault secret pending) from genuine misconfigurations. A transient failure should not cause deletions
- OpenShift integrations that need custom cleanup credentials pass a `PrivilegeResolver` as `privilege_resolver` to `openshift_base.realize_data()`. Its thread-safe `resolve()` method selects the client after ownership/caller checks and before recording or executing an eligible deletion, including dry runs. It must not perform mutations. Without a resolver, deletions use the ordinary client; apply still uses the desired state's `use_admin_token` map.
- Per-cluster error isolation: one failed cluster should not abort reconciliation for others. This does not apply to membership-source validation failures, which abort the complete integration before mutations.
- **Carve-out for externally-imposed, self-healing throttling** (e.g. a shared API rate limit): report SUCCESS with a warning log instead of FAILURE, and do not append to `errors`. Unlike a generic transient failure, the reset time is known upfront, there is no action an operator can take before it, and the alert that FAILURE would trigger is not actionable. Only applies when the condition is detected via a typed exception (not inferred from a generic error) — see `github-owners`'s `GithubRateLimitExceededError` handling in `qontract_api/qontract_api/integrations/github_owners/service.py` for the reference implementation

## Testing Guidelines

- Unit tests use pytest functions (no classes)
- Use `@pytest.fixture` for reusable test data
- Use `@pytest.mark.parametrize` for multiple inputs
- Mock ALL external dependencies — no live network calls
- Test both `dry_run=True` and `dry_run=False`
- Use `moto` for AWS mocking, `responses` for HTTP mocking
- All tests must pass for CI/CD pipeline
- Both client-side and server-side tests are required for new qontract-api integrations
- Target >80% coverage for new integration code
- Client-side tests go in `reconcile/test/test_<name>_api.py` (or `reconcile/test/<name>_api/` for complex integrations)
- Server-side tests go in `qontract_api/tests/integrations/<name>/`
- **E2E tests** (marked `@pytest.mark.e2e`) run real PostgreSQL containers via docker or podman. They live in `reconcile/test/<integration>/test_e2e*.py` next to the unit tests — split per operating mode when an integration has more than one (database-access-manager: `test_e2e_legacy.py` and `test_e2e_owner_role.py`, each with a human-readable use-case table in `#` comments at the top mapping every test function to the guarantee it proves). The coding agent that changes the code MUST run them before pushing (they are not skipped by default); review bots that cannot execute code are not expected to run them and rely on the author's reported run — they catch SQL syntax and privilege bugs that string-presence assertions cannot. If no container engine is available, the conftest skips them with a clear message; in that case report the skip, do not claim the SQL templates are verified. Test all supported PostgreSQL versions (currently 13–18).

## PR and Review Conventions

- Use incremental commits during review — do NOT force-push or squash after opening a PR. Force-pushing makes re-review very difficult
- Keep PR comments and review thread replies up to date — the PR is documentation for the future
- Each review fix should be a separate, clearly described commit on top of the existing history

## Important Notes

- **Never edit** generated files (see [Generated Files](#generated-files--never-edit-manually))
- Always test integrations in dry-run mode first
- Use type hints consistently — MyPy enforcement is strict
- Follow existing patterns for error handling and logging

## Maintaining This Document

When introducing new patterns, coding conventions, or architectural decisions, update this file to reflect the change. AGENTS.md is the primary reference for both human and AI contributors — keeping it current prevents recurring review feedback on established conventions.
