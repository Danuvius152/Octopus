# Octopus Development Rules

Read only relevant [contracts](docs/README.md). Follow [docs/AGENTS.md](docs/AGENTS.md)
for documentation, persona and memory work and [documentation timing](docs/AGENTS.md#writing-and-maintenance)
during implementation.

## Scope and completion

Octo reads [defensive-patterns.md](docs/agents/defensive-patterns.md) before changing packages, dependencies,
build artifacts, interfaces, state or execution. Vera applies it independently during review.

For material changes to ownership, concurrency, lifecycle, authorization,
persistence or protocols, identify writers, commit points, consumers and
failure boundaries up front. Seek Vera's early review of consequential decisions.
Revisit contradicted assumptions before adding state, retries or fallbacks.

Complete the authorized behavior for real consumers, including relevant failure,
cancellation, recovery and cleanup. Retire replaced paths once compatibility,
authorization and recovery obligations end. Preserve concurrent work, user data
and saved agent settings. Design and review alone grant no implementation or
production authority. Record external blockers or open scope in the owning plan.

Stop when the delivered candidate meets the agreed criteria, applicable checks
and required independent review. Report unresolved obligations.

## Project Structure

- `server/` owns the backend. Find owners and entry points in [components](docs/architecture.md#components).
- `web/src/` owns React, zustand, WebSocket handling and unit tests. `web/e2e/test.ts` is the offline Playwright entry.
- `tests/` covers backend behavior and integration tiers. `scripts/` holds checks and generators.
- `docs/` holds guides, contracts, plans and the [roadmap](docs/roadmap.md).

For completion or Owner takeover, read [original requests](docs/implemented/input-reliability.md#原请求完成与失败交接).
For execution and exit proof, read [observations](docs/implemented/input-reliability.md#原执行的观察),
[process retirement](docs/implemented/harness-layer.md#execution-and-resources) or
[MCP retirement](docs/implemented/harness-layer.md#mcp-question-retirement) as applicable.
Follow [storage and publication](docs/implemented/current-storage-format.md) for persistence.
New persistent types, relationships or roots also require [account transfer](docs/backup-and-migrate.md#account-export-and-import)
collection, exclusion, restoration and verification updates in the same change.

<a id="test-coverage"></a><a id="backend-validation-scope"></a>
## Verification

Follow [docs/testing.md](docs/testing.md) for development checks, commits and releases.

## Common commands

```bash
.venv/bin/pytest <affected-files-or-node-ids> -m "not real and not knowledge_eval and not wiki_perf and not gate_selftest" -q
.venv/bin/ruff check <changed-python-files>
.venv/bin/mypy
(cd web && bun run test <affected-test-files>)
(cd web && bun run lint && bun run typecheck)
.venv/bin/python scripts/gen-docs-index.py --check
git diff --check
./scripts/check.sh  # full code-commit gate
```

Run from the repository root. For isolated [local development](docs/local-wsl.md#本机测试),
use separate state and provider homes. Build `web/dist/` with `(cd web && bun run build)`
before serving it via `.venv/bin/uvicorn server.main:app --no-proxy-headers`.
Use `(cd web && bun dev)` for Vite HMR on 5173. Managed services run a separate
snapshot. Restarting cannot publish edits. Follow [installation lifecycle](docs/implemented/installation-lifecycle.md)
and [service management](docs/local-wsl.md#服务管理).

## Conventions

- Read known paths directly. Use scoped `rg` for discovery, including hidden or ignored files only as needed.
- Python 3.12+, type hints and async/await. Use the existing venv and pip, not uv.
- React 19, strict TypeScript and zustand. Subscribe with selectors, read once in callbacks with `useSessionStore.getState()` and match effect dependencies to behavior.
- Keep fixed application assets local. Use installed test tools and fail clearly on missing dependencies.

## Agent skills

### Issue tracker

Read [local conventions](docs/agents/issue-tracker.md) before fetching or publishing
specs, tickets or maps. Routine work needs no ticket. Follow [ticket implementation](docs/agents/issue-tracker.md#implement-tickets)
for claims, resolution, handoffs and resumption.

### Triage labels

Use the [five triage labels](docs/agents/triage-labels.md).

### Domain docs

Follow [domain guidance](docs/agents/domain.md) for `GLOSSARY.md`, `docs/implemented/`
and `docs/plans/`. Keep current rules and rationale with their owners and execution evidence in task records.

### Local tasks

Only grill documents and derived specs, tickets and maps use `.scratch/<task>/`.
Use the account workspace for other temporary files, logs, scripts, experiments
and isolated source worktrees. Edit deliverables in the selected checkout.
Preserve active paths until processes and references can move safely.
[Test state](docs/testing.md#markers-providers-and-isolation) has separate roots.
Keep general development files out of the test cache.
Skills operate within existing authorization.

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
