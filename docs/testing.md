# Testing and verification

Verification policy for this repository: what each tier proves, how to keep tests meaningful without bloat, and what gates apply at commit and release. Daily commands live in [AGENTS.md](../AGENTS.md#common-commands); runner internals, shared fixtures and domain-specific regression rules live in the [owned references](#owned-references).

## Verification

Run affected checks during development and the full gate at the delivery batch's code-commit boundary. Gate self-tests, knowledge evaluation and Wiki performance are independent opt-in tiers outside commit and release gates.

**Offline correctness covers Claude Code, Codex and Antigravity.** Include each backend's affected configuration, protocol, session lifecycle and simulated-process cases when changing shared behavior, and keep all three in the full hermetic gate via controlled fixtures, fake CLI subprocesses or local HTTP mocks (no real provider CLI, model call or login). Excluding Claude from live checks must never become a filename filter or skip in the offline gate.

**Routine live validation remains Codex only** (pytest and browser E2E). Do not probe, install or authenticate Claude for routine checks. Report offline and live coverage separately; unexecuted checks are not passes, and Claude live checks are not a pending gate here.

## Fast checks during development

Start with the smallest check that exercises the change:

- **Backend:** `.venv/bin/pytest <affected-files-or-node-ids> -m "not real and not knowledge_eval and not wiki_perf and not gate_selftest" -q`, then `.venv/bin/ruff check <changed-files>` and `.venv/bin/mypy`.
- **Frontend:** `(cd web && bun run test <affected-test-files>)`, `bun run lint` (incremental ESLint cache; cold release/CI runs `lint:cold`), and `bun run typecheck` (incremental `tsc -b` across app, tooling and E2E; cold release/CI runs `typecheck:cold` with `--force`).
- **Integration:** use [offline regression evidence](#choosing-regression-evidence) to demonstrate the changed behavior through the affected entry point, such as an API, browser, CLI or installed package. During development, use live checks when the question requires the installed provider CLI or the provider itself. The [release matrix](#release-and-documentation-checks) still applies.

Verify each ticket against its acceptance criteria, then run focused regressions for shared behavior after integrating related tickets.

### Choosing regression evidence

Start with the existing case most likely to expose a broken promise, especially a supported caller outside the edited code. Confirm that it ran, reached the changed operation and observed the effect. Pair a new rejection with input that must still succeed. When possible, reproduce the defect through the public entry before fixing it. If a known defect stays green, check selection, setup, fault timing and assertions first.

Reuse, strengthen or replace the closest regression. One scenario may prove several obligations through distinct assertions. For example, a save followed by a failed refresh can prove both the persisted write and the visible refresh error. A mock that returns success without storing anything proves only the caller's response to that reply. Keep independent evidence for distinct conversions, commit points, recovery outcomes and required real environments.

Before pinning, Octo removes superseded cases and unused setup within scope. Keep temporary probes in task materials. Whoever proposes removing coverage identifies the replacement assertion and why it catches the same defect, or the obligation that ended. Keep the case if equivalence is unclear. Whoever requests a new permanent case identifies a failure the nearest existing evidence would miss. Sufficient coverage can require zero new cases.

Mock only expensive or non-deterministic boundaries (provider CLIs, external networks, clocks) and keep downstream storage, state, permissions and retirement real. Controlled peers prove only the boundary they exercise, not live providers, crash recovery or deployment. Put feature- or bug-specific regression lists in their owning `docs/implemented/` contract rather than appending them here.

## Full checks before code commits

Complete formal acceptance and commit in the same worktree. Run [`scripts/check.sh`](../scripts/check.sh) once on the final candidate before the delivery batch's code commit (add `--e2e` for Playwright). Frontend checks, generated contracts and documentation indexes run before the full backend suite. Assign one executor per check and [reuse applicable evidence](implemented/check-runner.md#selecting-checks-and-reusing-evidence). If you must change worktrees, preview the destination with `./scripts/check.sh --gate pytest --plan`. Never copy ledgers between worktrees.

Keep `contracts`, `vitest-evidence` and `backend-evidence` enabled at commit, even after a passing run. The [contract trigger](../scripts/contract_inputs.py) checks staged changes across the entire server package, including removals and both sides of renames. The [Vitest](implemented/check-runner.md#completing-the-vitest-project-gates) and [backend](implemented/check-runner.md#verifying-staged-backend-coverage) hooks verify the active index; a complete evidence hit starts zero test processes.

For other [hook commands](../lefthook.yml), use `LEFTHOOK_EXCLUDE` with comma-separated names only when you can link passing evidence for their actual inputs. Keep uncovered checks enabled. In the acceptance record distinguish commands excluded by name, conditions that did not apply, checks executed and passed, and verified evidence hits (`action=reuse`). For any user-directed exception, record the exact instruction, the remaining verification gap and its impact.

Install hooks via `./scripts/setup-hooks.sh` (`--check` verifies without modifying). Hooks source `scripts/toolchain-env.sh`. The `python-pins` gate checks runtime + `test` + `dev` against `constraints-python.txt` (dependency rebuilds live in [local-wsl.md](local-wsl.md#环境重建)).

## Release and documentation checks

| When | Required validation |
|------|---------------------|
| Before release on this Codex installation | All commit gates, **offline E2E**, **Codex browser E2E** and any required **live Codex pytest** capabilities below, plus `--supervisor` if managed-service behavior changed. Then follow [自动发布](local-wsl.md#自动发布). |
| Documentation only | Affected links, index and diff checks; follow [repository action policy](../AGENTS.md#repository-and-upstream-maintenance). |

With the [selected Codex login](local-wsl.md#live-凭据与网络) configured, run `./scripts/check.sh --release --output <new-directory>`:
- Add `--codex-live-target <file-or-node>` for affected provider-dependent capabilities (native questions, app generation, image output, history migration, long MCP waits); each target must match at least one case.
- Add `--codex-live-full` for Codex CLI/model changes, shared protocol changes, uncertain impact, or full compatibility checks.
- Add `--supervisor` for managed-service changes (`real and supervisor`, >=1 passed case).
- For scoped reruns reusing prior passing evidence, select release `--gate` IDs (`pytest`, `offline-e2e`, `codex-live-pytest`, `codex-live-browser`; selecting `codex-live-pytest` with no targets runs the full live matrix).

Release reports list all selected stages from startup, record fingerprints/raw links, list changed paths on drift, and keep running independent stages after a test failure. For `offline-e2e`, `run.json` records planned partitions and `result.json` updates per partition and on handled stops (publishing totals only when every planned partition has valid counts). Failure screenshots are saved by default; traces stay off except for the 5 [`chat-presentation.spec.ts`](../web/e2e/chat-presentation.spec.ts) cases (use `--trace=on` on a targeted spec with a fresh output dir when needed). Playwright rejects `.only`. Live Codex gates retain native reports, logs and network audits, printing elapsed progress every 15s. Use fresh output dirs for follow-ups and link them to the first run.

For documentation changes, verify local links/anchors, `.venv/bin/python scripts/gen-docs-index.py --check` and `git diff --check`; do not run product suites, builds, model calls or deployment for docs-only changes.

Once the release matrix passes, the delivery owner commits, pushes and follows the publication procedure with the same evidence (no extra approval round).

## Test Coverage

Use `.venv/bin/pytest tests/ --collect-only -q` with the relevant marker/opt-in flags for exact counts. Commands start at repo root; see [local-wsl.md](local-wsl.md#本机测试) for PATH/proxy setup.

| Suite | Command | Scope and execution boundary |
|-------|---------|------------------------------|
| Backend hermetic | `./scripts/check.sh --gate pytest` | Full correctness for **Claude Code, Codex and Antigravity** (simulated CLIs, Wiki, permissions, transactions, recovery). No live model/external network; guards block real model CLIs and callback port 8000. |
| Gate self-tests (opt-in) | `.venv/bin/pytest tests/ --run-gate-selftests -m gate_selftest -n 8 --dist loadfile -q` | Tests the runner, Git hooks, evidence, import checks, tier selection and live CLI probes using isolated fixtures. The gates themselves still run at their usual entry points. |
| Wiki performance (opt-in) | `.venv/bin/pytest tests/ --run-wiki-perf -m wiki_perf -v -s` | Large-dataset projection/grant cost measurements. Outside commit/release gates. |
| Live Codex pytest | `.venv/bin/python scripts/codex_live.py --suite pytest --output "$CODEX_EVIDENCE_DIR"` | Full live Codex selection with `CODEX_HOME` and new evidence dir ([live setup](local-wsl.md#live-凭据与网络)); excludes device auth and optional tiers. |
| Supervisor integration | `.venv/bin/pytest tests/ --run-real -m "real and supervisor" -v` | Isolated systemd user units: ownership, env/token handling, retirement, managed restart. No provider CLI or production mutation. |
| Frontend unit | `./scripts/check.sh --gate vitest-frontend` | Native jsdom frontend project (`bun run test:frontend` in `web/` for diagnostics). |
| Tooling unit | `./scripts/check.sh --gate vitest-tooling` | Native Node tooling project for `web/tests/` (`bun run test:tooling` in `web/` for diagnostics). |
| Offline browser E2E | `cd web && bun run test:e2e:fast` | Isolated Playwright mock + backend projects with offline audit on backend projects. |
| Codex browser E2E | `.venv/bin/python scripts/codex_live.py --suite browser --output "$CODEX_EVIDENCE_DIR"` | Real Codex creation, streaming, receipt dedup, reload resume, personal Usage and administrator Monitor (`--suite all` runs pytest + browser serially). |

## Markers, providers and isolation

- **`real` requires `--run-real`** (`real_claude`/`real_codex` require signed-in CLI; `claude_bin`/`codex_bin` require the binary). Probes run at setup in `tests/conftest.py`, keeping collection and hermetic checks CLI-free.
- **`native_codex`** checks the configured App Server binary (`real_codex` retained for release selection; protocol mismatch fails in product path, not a version gate). Report live cases as passed/skipped/failed/unexecuted; skipped cases do not establish acceptance.
- **Persistent state stays in temporary test roots** (hermetic pytest isolates `HOME` per test). Live tests reference existing selected credentials without copying secrets. Before installation/migration/supervisor write tests, resolve all resources and loaded `EnvironmentFiles` outside managed installation and account workspaces.
- **Browser E2E buckets:** `@llm` selects live cases (run Codex browser with 1 worker); offline excludes `@llm`; `bun run test:e2e` needs both providers—use release selection instead.
- **Default Codex live checks use `low` effort** (`tests/conftest.py`). Assert protocol events, tool data and persisted effects (never grade Wiki prose or require optional reasoning records).
- **Opt-in switches are cumulative.** Each optional marker requires its own switch. Use `--run-real` for `real`, `--run-knowledge-evals` for `knowledge_eval`, `--run-wiki-perf` for `wiki_perf` and `--run-gate-selftests` for `gate_selftest`. The default backend gate and pre-commit exclude all four.

Coverage measurement is opt-in and diagnostic only (no percentage threshold); treat uncovered lines as dead-code candidates first rather than reasons to bolt on low-value tests. See [local-wsl.md](local-wsl.md#离线覆盖率采样) for the sampling commands.

## Optional resource experiments

Explicitly commissioned resource, input-cost and quality baselines run outside ordinary development, commit and release gates using synthetic files and isolated native homes. Fix source, CLI, dependency versions, model configuration, workload, budget and stop conditions first; retain raw inputs, frames and tool responses (measure before redacting) in a new directory per run alongside environment metadata, keeping peer transport evidence separate from live semantic review. Evaluation, unknown usage and original-resource cleanup follow [Wiki evaluation](wiki-evaluation.md#model-evidence-and-retirement).

## Owned references

| Topic | Owner |
| --- | --- |
| Check runner, ledgers, evidence schemas, failure re-verification and retirement | [check-runner.md](implemented/check-runner.md) |
| Browser partitioning, isolation and shared test fixtures | [test-fixtures.md](reference/test-fixtures.md) |
| Fixed candidates and parallel acceptance handoff | [issue-tracker.md](agents/issue-tracker.md#fixed-candidates-and-parallel-acceptance) |
| Usage/Monitor live verification and native evidence capture | [codex-performance-monitor.md](implemented/codex-performance-monitor.md#usage-live-verification) |
| Transport adaptation and manual compact regressions | [harness-layer.md](implemented/harness-layer.md#existing-tests-when-adding-a-transport) |
| Native protocol fixture scope (Codex App Server) | [codex-backend.md](implemented/codex-backend.md#native-protocol-fixture-scope) |
| Math-rendering compatibility and KaTeX pin | [frontend-transcript-view.md](implemented/frontend-transcript-view.md#math-rendering-compatibility) |
| Local paths, proxy, live credentials and opt-in coverage sampling | [local-wsl.md](local-wsl.md#本机测试) |
