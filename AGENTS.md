# Octopus Development Rules

## Scope and completion

Complete the behavior the user authorized, including its real consumers and
relevant failure, cancellation and recovery paths. Finish required behavior and
cleanup in the same delivery. Remove replaced paths only when they no longer
serve a supported compatibility, authorization or recovery obligation.

For material changes to ownership, concurrency, lifecycle, authorization,
persistence or external protocols, briefly identify the affected facts,
writers, commit points, consumers and failure boundaries before implementation.
Revise that model when evidence contradicts it, before adding another state,
retry or fallback. Routine local edits need no new plan.

Completion requires the agreed acceptance criteria, applicable checks and any
required independent review to be satisfied for the delivered candidate. Stop
when those conditions are met. Additional polish or speculative future needs
stay outside the authorized scope.

Preserve concurrent work, current user data and saved agent configuration.
Design and review requests do not authorize implementation or production
changes. Record genuine external prerequisites or undecided scope in their
owning plan, and report unresolved obligations accurately.

## Project Structure

```text
server/
  sessions/             SessionOwner: input, questions, execution and retirement
  session_manager.py    Session entry points, cross-session quota and registration
  harness/              Runtime profiles, subprocess I/O, event normalization, login
  db/ + database.py     SQLite persistence, current schema and transactions
  routers/              REST and WebSocket entry points
  wiki/                 Shared Markdown knowledge, retrieval and assigned maintenance
  research/             Cross-turn research orchestration and isolated model leaves
  mcp_servers/          Agent tools; mcp_http.py + mcp_identity.py own HTTP scopes
  delegations.py        Named-agent work rounds and parent result delivery
  scheduler.py          Scheduled runs; bg_tasks.py owns background shell tasks
  agent_manager.py      Saved agent configuration; agent_memory.py owns memory paths
  applications.py       Application build sessions and completion projection
  app_agent.py          Running applications' conversations with agents
  app_backends.py       Supervised application processes and code/data/runtime roots
  connectors/           Providers; connector_manager.py owns login and refresh
  users.py + crypto.py  Accounts, owned keys and credentials
  workspace.py          Account paths; portability.py owns offline account transfer
  cli.py                Serving, session handoff/pull and account export/import
web/src/                React UI, zustand state, WebSocket handling and unit tests
web/e2e/                Playwright; test.ts is the shared offline entry
tests/                  Backend correctness and explicitly selected integration tiers
scripts/                Checks, generated contracts and documentation index
docs/                   Current guides, contracts, unfinished plans and version references
.scratch/               Grill drafts, specs and tickets; see local task conventions
```

Read the relevant part of [architecture.md](docs/architecture.md) for component
relationships. Use [the roadmap](docs/roadmap.md) for future priorities and
dependencies, and [the documentation index](docs/README.md) to find a topic.
For completion consumers or Owner failure takeover, read
[original-request completion](docs/implemented/input-reliability.md#原请求完成与失败交接).
For captured execution/exit proof, read
[execution observation](docs/implemented/input-reliability.md#原执行的观察);
for process or MCP-call retirement, read
[Harness resources](docs/implemented/harness-layer.md#execution-and-resources) or
[MCP retirement](docs/implemented/harness-layer.md#mcp-question-retirement).
These contracts distinguish business outcome, notification delivery and resource retirement.

Persistence changes follow [current storage and publication handoff](docs/implemented/current-storage-format.md).
New persistent types, relationships or roots must also update
[account portability](docs/backup-and-migrate.md#account-export-and-import)
collection, exclusions, restoration and verification in the same change.

## Verification

Start with the target regression and affected checks. Run the
[delivery batch's full gate](docs/testing.md#full-checks-before-code-commits) before committing code.
Before release, apply the [release matrix](docs/testing.md#release-and-documentation-checks).
Documentation-only changes need links, index and diff checks.

Before a rerun, read the [execution evidence](docs/testing.md#reading-execution-evidence)
and apply the [reuse rules](docs/testing.md#selecting-checks-and-reusing-evidence)
to identify remaining coverage. Give each check one executor.
Use [`--gate pytest`](docs/testing.md#completing-the-hermetic-backend-gate) for
formal offline backend coverage. The [pre-commit backend check](docs/testing.md#verifying-staged-backend-coverage)
uses the same worktree ledger and compares backend inputs with the active Git
index.

For [ticket review](docs/agents/issue-tracker.md#ticket-review), use the same
[fixed candidate](docs/testing.md#fixed-candidates-and-parallel-acceptance)
for review and checks. Before replacing it,
[retire its checks](docs/testing.md#retiring-a-candidates-checks).

Use native selection and reports at test entry points. Give input verification
one owner and reuse preparation when the consumers' isolation is equivalent.
Measure the remaining cost before introducing another cache or evidence protocol.

### Test Coverage

Use [test coverage](docs/testing.md#test-coverage) for suite commands and
changed-boundary regressions. For E2E fixtures or selection, check
[browser ownership](docs/testing.md#browser-ownership-and-execution).
For transport tests, check [shared fixtures and protocol evidence](docs/testing.md#shared-fixtures-and-protocol-evidence).
Keep counts in execution reports.

### Backend validation scope

For backend coverage and live-provider selection, follow the
[verification policy](docs/testing.md) and
[local credential setup](docs/local-wsl.md#live-凭据与网络).

## Common commands

```bash
# Focused development checks
.venv/bin/pytest <affected-files-or-node-ids> -m "not real and not knowledge_eval and not wiki_perf and not gate_selftest" -q
.venv/bin/ruff check <changed-python-files>
.venv/bin/mypy
(cd web && bun run test <affected-test-files>)
(cd web && bun run lint)
(cd web && bun run typecheck)

# Documentation-only checks
.venv/bin/python scripts/gen-docs-index.py --check
git diff --check

# Full code-commit gates; reuse existing passing evidence
./scripts/check.sh

# Standalone development with isolated state and provider homes
# Prepare the environment described in docs/local-wsl.md first.
.venv/bin/uvicorn server.main:app
(cd web && bun run build)
(cd web && bun dev)
```

Commands start at the repository root. The backend serves `web/dist/`, so
frontend source edits need the build command above for backend-served previews;
Vite HMR uses port 5173. For a managed installation, follow
[the installation lifecycle](docs/implemented/installation-lifecycle.md) and
[service management](docs/local-wsl.md#服务管理); direct ASGI/reload commands
are for isolated standalone development. The running release is a separate
snapshot: restarting the service does not publish the development tree.

## Conventions

- Read known paths directly. When a path is uncertain or stale, discover it
  with a scoped `rg --files` or content search before reading; broaden to
  hidden or ignored files only when the task needs them.
- Python 3.12+, type hints and async/await; React 19, strict TypeScript and zustand.
- Use selectors to subscribe to state needed by rendering. Use
  `useSessionStore.getState()` for a one-time current-state read in an event or
  imperative callback; keep effect dependencies tied to the behavior they drive.
- Use the existing Python venv and pip, not uv. Keep fixed application assets
  local; use installed test tools and fail clearly when a dependency is missing.
- Use [local test setup](docs/local-wsl.md#本机测试) for toolchain PATH, proxies and
  credential isolation, and [service management](docs/local-wsl.md#服务管理) for operations.
- Read only task-relevant references. For implementation tasks, follow
  [documentation update timing](docs/AGENTS.md#writing-and-maintenance).
  For documentation, persona or memory changes, read those documentation rules
  and use the existing [documentation index](docs/README.md) to find the owner.

## Agent skills

### Issue tracker

This project uses local Markdown files as its issue tracker. Grill documents
and their derived specs/tickets stay in `.scratch/<task>/`. All other temporary
artifacts, including grill logs and scripts, use the account workspace. Read
[local task conventions](docs/agents/issue-tracker.md) before publishing or
fetching specs, tickets or maps. Routine work does not require tickets.
For ticketed `implement` work, follow the
[ticket implementation procedure](docs/agents/issue-tracker.md#implement-tickets)
when claiming or resolving a ticket, moving to the next one or resuming a batch.

### Triage labels

Use the five default triage labels in
[triage-labels.md](docs/agents/triage-labels.md).

### Domain docs

Use the root `GLOSSARY.md`, current contracts in `docs/implemented/` and
unfinished formal plans in `docs/plans/`. Read
[domain.md](docs/agents/domain.md) for consumption and decision placement.

### Local tasks

Use the account workspace for temporary artifacts, experiments and isolated
source worktrees; only grill documents and their derived specs/tickets use
the `.scratch/` exception above. Edit deliverable code in the selected
repository checkout or worktree.
Test runtime state follows its separate isolation rules; the test cache is not
a general development directory.

Current contracts and necessary rationale belong in existing `docs/` owners;
task reports retain execution evidence. Preserve active tasks at their current
paths until their processes and references can be retired or updated safely.
Skills support the task's scope and existing authorization.

## Repository and Upstream Maintenance

`origin` is the independently maintained `Danuvius152/Octopus`; `upstream` is
`archeryue/Octopus` for requested updates. Released milestone tags are immutable.

- Keep secrets, runtime data and unrelated or concurrent work out of commits.
  For implementation tasks, commit/push the authorized, verified code and its
  required documentation to `origin` in focused commits, unless the user asks
  to leave the work uncommitted. Include documentation corrections completed
  after the code commit in that delivery.
- For documentation-only tasks, including designs, specs, reviews, local
  tickets and agent guidance, complete the applicable documentation checks
  and leave changes uncommitted by default. Commit or push only when the user
  explicitly requests that action; reuse authorization already given for the
  same task. These tasks do not trigger application builds, full product
  suites, model calls, restarts or deployment.
- After pushing validated `main` code, follow [自动发布](docs/local-wsl.md#自动发布)
  without another confirmation: prepare the candidate, wait for natural drain,
  switch matching backend/assets and retire the old worktree. Preserve running
  or pending work and keep the old service if preparation fails.
- On a user-requested upstream sync, protect uncommitted work, fetch and inspect
  changes, then merge `upstream/main`. Preserve local behavior and configuration;
  do not hard reset or blindly resolve conflicts. Use the same validation and
  deployment flow for the resulting code.
