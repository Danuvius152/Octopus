# Testing and verification

Authoritative verification policy. [AGENTS.md](../AGENTS.md#verification) holds the everyday summary; this file owns complete requirements and commands.

## Verification

Run affected checks during development and the full gate at the delivery batch's code-commit boundary. `knowledge_eval` and `wiki_perf` are independent opt-in tiers outside commit and release gates.

**Offline correctness covers Claude Code, Codex and Antigravity.** Include each backend's affected configuration, protocol, session lifecycle and simulated-process cases when changing shared behavior, and keep all three in the full hermetic gate via controlled fixtures, fake CLI subprocesses or local HTTP mocks (no real provider CLI, model call or login). Excluding Claude from live checks must never become a filename filter or skip in the offline gate.

**Routine live validation remains Codex only** (pytest and browser E2E). Do not probe, install or authenticate Claude for routine checks. Report offline and live coverage separately; unexecuted checks are not passes, and Claude live checks are not a pending gate here.

## Existing tests when adding a transport

Fixtures preserve the business assertion and the boundary that owns it. Fault injection must reach that boundary; refusal during unrelated setup is not evidence for rollback or retirement. Isolated installation tests bind the real producer identity and restore only their own copies.

The transport matrix covers Claude stream-JSON, Codex App Server, the Codex exec leaf/text worker, and Antigravity ACP. Choose each test's fixture from what it proves:

| Test intent | Adaptation and evidence |
|---|---|
| Shared request, Owner, persistence, notification or retirement | Keep original public assertions. Synthetic profiles isolate capability/ownership combinations but do not establish wire behavior; App Server adds controlled-stdio cases through the original Run, Owner and SQLite. |
| Claude or exec wire behavior | Keep original wire fixtures; replace retired Harness setup (`StdinMode`, old helper names) with the actual driver and public operation. Preserve acceptance, UUID, no-send and cleanup assertions ([Harness core](../tests/test_harness_core.py), [Claude](../tests/test_harness_claude.py), [Codex](../tests/test_harness_codex.py)). |
| Native App Server RPC and races | Use [native submission](../tests/test_codex_app_server_submission.py), steering, questions, output and completion peers covering acceptance vs processing, original target/generation, late proof/items, blocked storage, budgets, complete-item integrity and process-group cleanup. Never substitute an exec event parser. |
| Stored/wire shape | Update additive fields or declared format only with validity and old-record coverage. Keep byte/association/integrity checks; [recording replay](../web/src/lib/recordingReplay.json) checks backend snapshots against frontend replay. |
| Reply consumers and UI | Preserve legacy rendering, then check root/child interleaving, commentary vs final, empty/bad references and reload. [Native result consumers](../tests/test_codex_app_server_results.py) hit actual App and named-delegation entry points. |

Move timing barriers with their owning boundary without skipping or globally converting old tests to App Server; keep exec leaf/text worker coverage. Synthetic peers declare real driver/capabilities via `tests/harness_profiles.py::process_profile` (replacing argv alone cannot turn a native profile into an argv peer).

Manual compact regressions (`tests/test_codex_compact.py`, `tests/test_claude_compact.py`, `tests/test_queued_compact.py`) use public session/admission/control APIs, authenticated HTTP/WS and the original Owner, SQLite and Harness with controlled stdio peers. They distinguish ACK/root/effect/terminal (including a Codex root outliving lost-ACK RPC deadline, pre-write proof, late Stop effects, recording failure and non-replay after restart) as offline protocol checks, not live-provider evidence. Composer/result tests verify original-ID GET confirmation, account/session/draft protection and attachments without duplicating server state. Claude fixtures consume saved 2.1.319 frame shapes (documented successful no-op is conditional synthetic evidence); `tests/claude_runtime.py` keeps the real `ClaudeDriver`. Terminal/EOF-before-Owner barriers verify Stop saves the finite boundary, invalidation and effect under the original input. Shared queue cases cover steer, native rejection, human questions, process retirement, independent BG returns, claim/cancel and paused quota. `queued-compaction.spec.ts` checks browser reconciliation against a mocked authoritative server, not provider I/O.

## Fast checks during development

Start with the smallest check that exercises the change:

- **Backend:** `.venv/bin/pytest <affected-files-or-node-ids> -m "not real and not knowledge_eval and not wiki_perf" -q`, then `.venv/bin/ruff check <changed-files>` and `.venv/bin/mypy`.
- **Frontend:** `(cd web && bun run test <affected-test-files>)`, `bun run lint` (incremental ESLint cache; cold release/CI runs `lint:cold`), and `bun run typecheck` (incremental `tsc -b` across app, tooling and E2E; cold release/CI runs `typecheck:cold` with `--force`).
- **Integration:** add an offline API/browser regression for the changed boundary; run live checks only when the question requires the installed CLI or provider.

Verify each ticket against its acceptance criteria, then run focused regressions for shared behavior after integrating related tickets.

### Fixed candidates and parallel acceptance

Pin a recoverable candidate in a dedicated execution checkout before formal review and focused checks, recording revision/snapshot, checkout/cwd paths and any extra inputs Git does not track. Keep inputs fixed throughout execution; before/after hashes detect drift.

Use the same candidate for [ticket review](agents/issue-tracker.md#ticket-review) and focused checks. Record which checks block review and which run in parallel.

- Run affected Ruff, ESLint, docs indexes and `test-imports` (static dependencies on test case modules; separate from pytest collection) before formal review by default, reusing valid passing evidence. For docs-only edits, run [documentation checks](#release-and-documentation-checks) and inspect real consumers.
- Fix mechanical blockers before review (type errors, import/collection failures, contract mismatches affecting reviewed behavior).
- Longer type checks, contract checks and behavior regressions may run alongside Vera when no known failure undermines review; record reason and executor in the acceptance record and finish before acceptance.

Octo owns routine check results and briefs Vera with completed evidence plus pending check locations. Vera returns her verdict from available evidence while noting any judgments waiting on pending checks; Octo sends back only results that could change or resolve those judgments. Review and applicable checks must pass on the integrated candidate before the [full commit gate](#full-checks-before-code-commits) or [release checks](#release-and-documentation-checks).

### Selecting checks and reusing evidence

Reuse unchanged preparation across read-only variations while keeping every case's assertions and real authorization reads. Use `short_process_shutdown` only when the default exit grace period is outside the tested contract (signals and joins stay real).

Before starting a check, inspect existing results and running checks; assign one executor per routine check on the same candidate/configuration/selection and share its evidence. Vera may run a targeted check for a concrete counterexample, conflict or coverage gap (record the question). Reuse a completed passing check when its summaries/artifacts are intact and its command, selection, code, config, dependencies and environment still apply; link original evidence in the acceptance record.

Before rerunning, record carried-forward evidence, changed inputs or failure hypothesis, and remaining coverage gaps. Reproduce and repair failures at pytest node IDs, then run the formal gate for affected consumers.

Keep the first failed run and write every rerun to a new output directory. For parallel failures, record selection, worker count, distribution, failing node and worker. Use `./scripts/check.sh --release --pytest-target <node> --output <new-dir>` for isolated evidence; to test a concurrency/load hypothesis, match worker count and include neighboring files via `--release --pytest-workers <count>` and multiple `--pytest-target` files (or `--release --gate pytest` if full selection is needed, setting `PYTEST_XDIST_AUTO_NUM_WORKERS` if automatic count differs). Passing in isolation records non-reproduction in isolation and does not erase the original parallel failure.

Command selection via `scripts/check.sh`:
- `--output <new-dir>`: full commit check set (add `--e2e` for Playwright).
- `--gate <id>` (repeatable): run only named checks. `--gate pytest` uses the worktree backend ledger; `--gate vitest-frontend`, `--gate vitest-tooling` or `--gate vitest` verify Vitest projects.
- `--pytest-target <file-or-node-id>` (repeatable): serial hermetic pytest recorded under `pytest-focused` with its own JUnit report (retaining command and evidence errors even when combined with other gates or `--release`).
- `--pytest-input <file>` (repeatable): fingerprint additional Git-ignored helper/data files in the checkout (resolved symlinks must stay inside the checkout; recorded in `source_files` alongside ancestor `conftest.py`).

### Completing the hermetic backend gate

Run `./scripts/check.sh --gate pytest` for formal offline backend coverage. Each worktree keeps a private ledger under `.git/octopus-check/`. The gate reuses passing files for current inputs and passes only missing/changed files to one native pytest controller (full hit starts 0 pytest). Use `--gate pytest --fresh` to clear local coverage and run cold; use `--pytest-target` for diagnostics separate from formal coverage.

**Release and CI cold runs:** `--release` and `--ci` always execute the full selected gate. Only a **local `--release`** can settle the worktree ledgers. Settlement requires a completed run, a final input sample with zero drift and no run-level evidence error. Each test gate settles independently after validating its own evidence and rechecking its inputs under that ledger's lock. Reports retain the original outcome of each run.

- A gate-local evidence error preserves that gate's ledger. Other eligible gates can still settle. CI preserves the local ledgers.
- Results for the same inputs take effect in ledger commit order. A pass that finished testing earlier can publish after a later failure if it commits last and its inputs still match.
- Soft stop is ordered against the atomic replacement or deletion for each ledger. A registered stop prevents pending commits, and already committed changes remain effective. The runner writes an interrupted summary, including when the last recheck skips the pending operation due to drift.

**Backend settlement** requires confirming native test phases, JUnit, worker exits and complete timing:

- A clean `pytest` pass publishes all observed files to `backend.json` so an immediately following `git commit` or `--gate pytest` reuses it with 0 duplicate pytest runs.
- A confirmed partial assertion failure fails the release and publishes reusable passing files and failed files to the single backend ledger. This write can replace a record from another execution environment. The next matching staged or local gate reruns the failed files and reports `⚠ FLAKY` if they pass on unchanged inputs.
- If every file fails, or confirmed `setup` or `call` errors make the run ineligible for file reuse, the release retains the failed files and nodes in its report and revokes a ledger only if its shared input identity still matches. The check uses the file set of the actual record under lock and the execution environment of the settling run.
- The final backend recheck probes the environment before sampling source inputs and compares additions, modifications and removals over the backend scope. Drift, worker crashes, inconsistent or missing reports and incomplete timing leave the prior record in place. Ledger write failures are reported as `cache_warning`.

[Cold-run and staged regression tests](../tests/test_check_hooks.py)

Production sources, shared fixtures, config, dependencies, cross-directory backend inputs, historical case-import baseline modules (`scripts/test-case-imports-baseline.json`) and non-offline test files invalidate the full selection. `check_test_imports.py` inspects changed independent test files before caching. Additions, deletions, renames, a file dropping to 0 selected cases, or switching to a revision with different backend inputs rebuild the selection. Formal pytest rejects nonempty `PYTEST_ADDOPTS`, `PYTEST_PLUGINS` or `PYTEST_DISABLE_PLUGIN_AUTOLOAD` and binds an empty dotenv before import (tests may still supply their own dotenv).

Before pytest starts, pending passes are revoked only from a ledger that matches the current shared inputs. A full run for different shared inputs can replace the older pass when it produces reusable coverage for at least one file. An interrupted run, unusable evidence or all-failed run leaves the unmatched pass available for its own inputs. The all-failed result remains in its run receipt. `--fresh` explicitly clears local coverage. Publication requires complete native results, clean teardown and process retirement, temp-dir cleanup and matching final inputs. Ordinary assertion failures retain coverage for other completed files. A pass reports `⚠ FLAKY` with original node IDs and report links when the ledger holds the matching failure.

Formal pytest launches and fingerprints the same environment. It uses a fixed UTF-8 locale and a search path made from directories providing fixture tools and standard system directories. Standard system aliases share one entry. Within the retained directories, all executable entries with the same name keep their lookup order, including fallback entries. Other directory order is stable across equivalent inputs. The tool fingerprint includes fixture launch paths, executable targets and Python virtual environment configuration. Account MCP credentials and Vitest report destinations stay outside pytest. Dependencies and settings consumed by the suite remain fingerprinted. [Backend input rules](../scripts/backend_inputs.py)

Vite's optimizer, ESLint (`lint` vs `lint:cold`) and TypeScript (`typecheck` vs `typecheck:cold`) write incremental caches under `web/.cache/` (accounts browser keeps its own optimizer cache there) so `web/node_modules` stays immutable during combined gates. Release and CI run `lint:cold` and `typecheck:cold`.

### Completing the Vitest project gates

`frontend` and `tooling` projects (`web/vite.config.ts`) reuse complete project passes from the worktree's Git directory based on project source, shared config, installed dependencies, effective runtime settings and command selection. `--fresh` replaces local passes. The local cold-release rules above apply to each project ledger (`vitest-frontend.json`, `vitest-tooling.json`).

- A clean exit and agreeing native JSON and run-end reports qualify a passing project to publish.
- A confirmed test failure revokes the old pass for matching project inputs. Both reports must agree on the project, complete selection and completion, and confirm an attributable test failure. A coordinator shutdown error alone, incomplete results or disagreeing reports preserve the pass. The next staged check runs only projects without usable evidence.

Pre-commit binds both projects to the active index (including removals/renames), verifies the index again after completion, and fails listing paths if checkout bytes differ or extra source files exist. `tooling` includes `server/app_agent_client.js`, shared fixtures, Playwright runner/config and native collection resources; the two shared fixtures imported by component tests also invalidate `frontend`. [Project input rules](../scripts/vitest_project.py)

Stale passes are revoked before local non-release execution. Combined runs capture and verify both projects together. After a staged pass and final index verification, an optional ledger write failure emits `cache_warning` in the terminal and final `results.json`. The gate passes if the mandatory receipt is saved. Outer verification owns cancellation and retirement. Tooling child fixtures run without targeted Playwright reservation.

### Reading execution evidence

Write evidence to a new directory outside the worktree (preferably the account workspace) or a Git-ignored path inside it. Formal `results.json` records compact fingerprints, gate statuses, executed/reused counts, reasons and links to logs and native reports; ordinary failures let independent gates run.

For pytest with execution diagnostics, the controller appends each failure or worker crash as one JSONL line to `<gate>-execution-failures.jsonl` (`failure_log`), writes `<gate>-execution.json` on completion/fatal termination, and streams setup/call/teardown durations and timestamps to `<gate>-execution-timing.jsonl` + summary `<gate>-execution-timing.json` (`complete: true` required to publish new local coverage; incomplete timing leaves coverage pending while keeping native verdict).

`results.json` starts `incomplete`, updates atomically per gate, and becomes `complete` only after final input capture. A `complete`, fixed-input run with `success=true` and exit 0 proves every listed gate passed; reuse still-valid passing gates across reruns and keep each original evidence directory.

Sequential gates require Linux subreaper support, default `SIGCHLD` handling and no preexisting runner children. On success, failure or cancellation, the runner terminates and reaps remaining descendants (including orphans and inner sessions) before deleting its private gate directory and restoring the subreaper setting; unconfirmed retirement fails the run. Account tests delete their directory after teardown and report teardown/removal errors alongside test errors (including xfail). Cancellation marks `interrupted` and skips later gates. Log/result I/O errors fail the runner; final ledger write failure warns and preserves the verified outcome.

### Retiring a candidate's checks

Wrap focused checks that may need retirement under the coordinator from the execution checkout:

```sh
# Use an unused absolute path for the control directory.
.venv/bin/python -m scripts.targeted_check run "$control" -- ./scripts/check.sh --gate mypy
# From another terminal in the same checkout:
.venv/bin/python -m scripts.targeted_check stop "$control"
.venv/bin/python -m scripts.targeted_check status "$control"
```

Pass `PYTHONPATH=/path/to/checkout` when running from outside repo root (e.g. direct Bun from `web/`). Use a fresh control directory and separate report directories per run. The coordinator holds the runner through toolchain setup, direct Bun entry points and final input capture; `stop` prevents further gate/partition dispatch.

After the runner and descendants retire, the coordinator records child PID and exit code before releasing the reservation (`130` for `SIGINT`, `143` for `SIGTERM`/soft stop; unconfirmed retirement leaves reservation intact and exits `1`). Cleanup errors after recording retirement keep the exit code and record; retry `.venv/bin/python -m scripts.targeted_check cleanup "$control"` if Playwright cleanup remains pending.

If a parallel check fails during review, preserve candidate and evidence and wait for Vera's verdict before changing it. When review requires edits, soft-stop remaining checks, poll `status` until retirement is recorded (an interrupted report or background-task status alone is insufficient), then pin the replacement, rerun failures/affected paths first, and follow [ticket review reuse/replacement rules](agents/issue-tracker.md#review-stages).

### Test evidence and remaining coverage

Evidence mode emits JUnit for pytest and native JSON for Vitest in the same run. Release pytest records workers started, failed nodes and worker IDs; worker crashes, empty selection, or missing/invalid reports fail the gate even if pytest exits 0.

Direct diagnostic commands (separate from formal fixed-input evidence):
```sh
OCTOPUS_VITEST_EVIDENCE_DIR="$diagnostics" bun run test:frontend --reporter=default --reporter=json --outputFile="$report"
OCTOPUS_E2E_EVIDENCE_DIR="$e2e_dir" bun run test:e2e:fast
```
Focused release diagnostics also refuse `PYTEST_PLUGINS` / `PYTEST_DISABLE_PLUGIN_AUTOLOAD`; focused runs with inherited `PYTEST_ADDOPTS` mark scope uncertified. Keep source fixed during validation (edits trigger Vite reloads) and reuse installed tools/browsers/caches.

When a full run fails only in obsolete test-specific fixtures and product/shared inputs are unchanged, fix the fixtures, run every consuming module in full, combine still-valid passes by test identity and link the original report. After an interrupted suite, run only unproven/in-flight nodes if collection and completion records establish the exact remaining set and the candidate still applies; once focused checks and Vera pass, close any wider unproven suite at its commit/release gate. Update or remove tests with the behavior they cover; preserve independent guarantees.

### Browser ownership and execution

Bundle assets locally and mark model-dependent cases `@llm`. [`e2eSelection.test.ts`](../web/tests/e2eSelection.test.ts) checks collection without servers; `typecheck` covers `tsconfig.e2e.json`.

Each real-account attempt/worker gets an isolated account (read bearer at call time via `current-account.ts`; signed-in tests may start with registration bearer; auth tests exercise login/logout/expiry/revocation). Cleanup uses creation receipts/IDs (never names) and checks inventories/mutations, keeping both body and cleanup errors; archived sessions stay in the isolated runtime.

Mock chat provisions only its page/context and fails on unmatched API/WS/message traffic (even when swallowed; Vite HMR uses a distinct socket). Independent `chat-follow-output` cases run parallel within 2 workers. [`MessageBubble.rendering.test.tsx`](../web/src/components/MessageBubble.rendering.test.tsx) covers the math source-to-glyph matrix; browser tests cover selection, fonts and fraction glyphs. Default warm presentation runs 1 round trip (`bun run test:e2e:chat-performance` in `web/` runs 10 with compositor JPEGs and percentiles).

[`web/e2e/run.ts`](../web/e2e/run.ts) collects natively via Playwright, then executes each selected [scope](../web/playwright.config.ts) in its own child:

| Phase | Preparation and ownership |
| --- | --- |
| `mock` | One Vite server and browser offline guard; 0 backend processes, 0 account setup/audit. |
| Ordinary `chromium` | Parallel workers and one isolated backend across repeats. |
| Main `installation` | One worker and its own backend for global connector config, memory guards and Wiki worker (restores empty connector config; pins stay account-local). |
| Empty `accounts` | First-account stories only; fresh pair per repeat, no ordinary services. |

Headless main projects share one runner-owned Vite server while each native phase owns its backend, account and offline audit. `test:e2e:ui` opens each selected phase once and closes services between phases (every Setup cycle needs a complete offline audit; [`e2eUI.test.ts`](../web/tests/e2eUI.test.ts) tests up to the GUI boundary). Mutable state uses `~/.cache/octopus-tests` with short temp paths (Chromium socket limit); normal teardown cleans up runtime dirs while preserving account cleanup errors. See [offline browser setup](local-wsl.md#离线目录与浏览器).

## Full checks before code commits

Run [`scripts/check.sh`](../scripts/check.sh) once on the final candidate before the delivery batch's code commit (add `--e2e` for Playwright). Choose one executor (combined script or hook + uncovered checks) and reuse still-valid results under the policy above.

To skip hook commands that already have valid passing evidence for the exact candidate, use `LEFTHOOK_EXCLUDE=<comma-separated-command-names> git commit ...` (names from [`lefthook.yml`](../lefthook.yml)) and link that evidence in the acceptance record. Leave uncovered commands and `backend-evidence` enabled so active-index coverage stays verified.

Install hooks via `./scripts/setup-hooks.sh` (`--check` verifies without modifying). Hooks source `scripts/toolchain-env.sh`. Python edits under `scripts/` trigger backend lint, tests and import checks; frontend checks cover E2E/tooling tests, imported JSON fixtures, root config and cross-directory inputs. The `python-pins` gate checks runtime + `test` + `dev` against `constraints-python.txt` (for runtime-only installs, run from the verification venv with `--python <service-python>`; dependency rebuilds belong to [environment recovery](local-wsl.md#环境重建)).

### Verifying staged backend coverage

`backend-evidence` checks the active Git index using the same ledger as `--gate pytest`. Stage backend inputs before committing: full coverage runs 0 pytest; gaps run automatically. It validates renames, partial staging, untracked/ignored fixtures, merge conflicts, symlinks, Git checkout filters and index changes through finalization (`web/dist` remains a fingerprinted worktree input; unrelated unstaged edits are allowed).

Set `OCTOPUS_PYTEST_OUTPUT` to retain evidence at a chosen path. The native gate caps xdist at 8 workers, defaults to `loadfile`, disables worker restarts, and retires processes/temp dirs on Git cancellation. [Hook regression tests](../tests/test_check_hooks.py)

## Release and documentation checks

| When | Required validation |
|------|---------------------|
| Before release on this Codex installation | All commit gates, **offline E2E**, **Codex browser E2E** and any required **live Codex pytest** capabilities below, plus `--supervisor` if managed-service behavior changed. Then follow [自动发布](local-wsl.md#自动发布). |
| Documentation only | Affected links, index and diff checks; follow [repository action policy](../AGENTS.md#repository-and-upstream-maintenance). |

With the [selected Codex login](local-wsl.md#live-凭据与网络) configured, run `./scripts/check.sh --release --output <new-directory>`:
- Add `--codex-live-target <file-or-node>` for affected provider-dependent capabilities (native questions, app generation, research, image output, history migration, long MCP waits); each target must match at least one case.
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
| Wiki performance (opt-in) | `.venv/bin/pytest tests/ --run-wiki-perf -m wiki_perf -v -s` | Large-dataset projection/grant cost measurements. Outside commit/release gates. |
| Live Codex pytest | `.venv/bin/python scripts/codex_live.py --suite pytest --output "$CODEX_EVIDENCE_DIR"` | Full live Codex selection with `CODEX_HOME` and new evidence dir ([live setup](local-wsl.md#live-凭据与网络)); excludes device auth and optional tiers. |
| Supervisor integration | `.venv/bin/pytest tests/ --run-real -m "real and supervisor" -v` | Isolated systemd user units: ownership, env/token handling, retirement, managed restart. No provider CLI or production mutation. |
| Frontend unit | `./scripts/check.sh --gate vitest-frontend` | Native jsdom frontend project (`bun run test:frontend` in `web/` for diagnostics). |
| Tooling unit | `./scripts/check.sh --gate vitest-tooling` | Native Node tooling project for `web/tests/` (`bun run test:tooling` in `web/` for diagnostics). |
| Offline browser E2E | `cd web && bun run test:e2e:fast` | Isolated Playwright mock + backend projects with offline audit on backend projects. |
| Codex browser E2E | `.venv/bin/python scripts/codex_live.py --suite browser --output "$CODEX_EVIDENCE_DIR"` | Real Codex creation, streaming, Monitor, receipt dedup and reload resume (`--suite all` runs pytest + browser serially). |

## Topic regression entry points

Select the smallest check that can disprove the changed behavior; domain contracts own detailed counterexamples:

| Changed boundary | Contract | Representative checks |
| --- | --- | --- |
| E2E ownership and runner selection | [Browser ownership](#browser-ownership-and-execution) | `resource-isolation.spec.ts`, `e2eOwnership.test.ts`, `e2eExecution.test.ts`, `e2eUI.test.ts` |
| Secure browser IDs and archive recovery | [Original-operation confirmation](implemented/frontend-session-observation.md#归档恢复的原操作确认), `web/eslint.config.js` | `secureIdLint.test.ts`, archive recovery & direct-navigation tests |
| Native start, delivery and recovery | [Codex](implemented/codex-backend.md), [input evidence](implemented/input-reliability.md#codex-native-input-evidence) | `test_codex_app_server_submission.py`, `test_codex_native_recovery.py` |
| Antigravity ACP and offline dispatch | [Harness](implemented/harness-layer.md), [input evidence](implemented/input-reliability.md#native-compaction-requests) | `test_antigravity_acp_*.py` ([ACP fixtures](../tests/agy_acp_support.py)), `antigravity-models.spec.ts` (`OCTOPUS_ANTIGRAVITY_CLI_BINARY`), `test_e2e_boundary.py` |
| Context sample, native compact and busy selection | [Samples](implemented/model-reasoning.md#上下文样本与配置绑定), [compact Owner](implemented/input-reliability.md#native-compaction-requests), [Claude](implemented/harness-layer.md#claude-native-compaction) | `test_session_context.py`, `test_claude_context.py`, `test_codex_compact.py`, `test_claude_compact.py`, `test_queued_compact.py`, `context-meter.spec.ts`, `queued-compaction.spec.ts` |
| Original request settlement and failure takeover | [Completion](implemented/input-reliability.md#原请求完成与失败交接) | `test_terminal_recording.py`, `test_session_owner_failure.py` |
| App/build/schedule/Wiki/delegation completion | [Result selection](implemented/input-reliability.md#原请求结果读取) | `test_codex_app_server_results.py`, `test_unattended_domain_consumers.py` |
| Native output, images and child details | [Codex items](implemented/codex-backend.md#native-questions-and-output), [children](implemented/native-subagents.md), [Monitor](implemented/codex-performance-monitor.md) | `test_codex_native_items.py`, `native-output.spec.ts`, `native-items.spec.ts` |
| Native file-change Result | [Transcript view](implemented/frontend-transcript-view.md), [rewind](implemented/session-rewind.md) | `test_browser_messages.py`, `test_codex_app_server_fork.py`, `MessageBubble.test.tsx`, `archived-session-restoration.spec.ts` |
| Chat file links, `/showme` and file reading | [Viewer interaction](implemented/frontend-interaction-state.md#文件查看意图), [authorized sources](implemented/multi-tenancy.md#viewer-file-access) | `test_file_viewer.py`, `test_showme_ai.py`, `ChatView.showme.test.tsx`, `FileViewerDialog.test.tsx`, `FileViewerDialog.tabs.test.tsx`, `markdown-preview.spec.ts`, `pdf-preview.spec.ts` |
| Sign-out and reauthentication | [Account sign-out](implemented/frontend-interaction-state.md#账户注销) | `App.signOut.test.tsx`, `accounts.spec.ts` |
| Fork/rewind, creation uncertainty and file attribution | [Fork](implemented/session-fork.md), [rewind](implemented/session-rewind.md), [storage](implemented/current-storage-format.md) | `test_session_fork.py`, `test_session_owner_rewind_retirement.py` |
| Reads, WS, reconnect and deletion | [Frontend](implemented/frontend-list-reconciliation.md), [socket delivery](implemented/multi-tenancy.md#websocket-delivery) | `test_ws_delivery.py`, `test_browser_session_restoration.py`, `sessionList.test.ts`, `ArchivedSessionsDialog.test.tsx`, `ChatView.test.tsx`, `session-deletion.spec.ts` |
| Focused failure evidence and retirement | [Fixed candidates](#fixed-candidates-and-parallel-acceptance), [retirement](#retiring-a-candidates-checks) | `test_check_runner.py`, `test_check_hooks.py`, `test_targeted_check.py`, `e2eEvidence.test.ts` |
| MCP original-command/waiter retirement | [MCP retirement](implemented/harness-layer.md#mcp-question-retirement) | `test_mcp_question_cancellation.py`, `test_ask_mcp.py` |
| Exact cancelled-input exception and root presentation | [Root completion](implemented/codex-backend.md#root-completion-and-selected-answer) | `test_mcp_input_completion.py`, `test_codex_app_server_completion.py` |
| Page question draft and answer association | [Question drafts](implemented/frontend-interaction-state.md#页面问题草稿与原回执), [settlement](implemented/input-reliability.md#问题结算) | `QuestionLifecycle.test.tsx`, `test_question_resolution.py`, `question-interaction.spec.ts` |
| Interaction policy, deadline, pause and missing decision | [Original-work policy](implemented/input-reliability.md#原工作交互策略与等待), [parent opportunity](implemented/agent-collaboration.md#unattended-questions) | `test_work_interaction_policy.py`, `test_unattended_parent_questions.py` |
| App response timeout and served client | [App access](implemented/app-agent-access.md) | `test_app_response_recovery.py`, `web/tests/appAgentClient.test.ts` |
| Wiki HTTP lifecycle and effect recovery | [Wiki](implemented/wiki-development-summary.md#恢复与效果核验) | `test_wiki_test_runtime.py` and the changed operation's API/job tests |
| Wiki byte refusal and stale projections | [Resource policy](implemented/wiki-development-summary.md#文档字节支持与资源拒绝) | `test_wiki_document_budget.py`, `test_wiki_search_resource_state.py` |
| Return admission, original work and installation drain | [Returns](implemented/input-reliability.md#公共返回接管), [BG](implemented/background-tasks.md), [installation](implemented/installation-lifecycle.md) | `test_return_admission.py`, `test_installation_drain.py` |
| Permanent deletion, source publication and question settlement | [Delegation](implemented/agent-collaboration.md#reply-delivery-the-original-request-completion), [Research](implemented/native-deep-research.md#researchmanager-async-job-like-bgdelegationsscheduler) | `test_work_publication.py`, `test_return_admission_lifecycle.py`, `test_research_manager.py`, `test_delegation_return_retry.py`, `test_unattended_parent_questions.py` |

Controlled peers/fixtures prove only the boundary they exercise (not live providers, deployment, or real 300s waits). Keep initial failures and targeted passes distinct when composing evidence.

## Shared fixtures and protocol evidence

For a new transport, choose the [boundary the test exercises](#existing-tests-when-adding-a-transport).
The [controlled ACP tests](../tests/test_antigravity_acp_compaction.py)
show that a withdrawn root command prevents a write and that a returned
request can leave the effect unknown. See [native compaction](implemented/input-reliability.md#native-compaction-requests)
for the evidence the driver accepts and [steering eligibility](implemented/inline-steering.md#current-capability-and-delivery)
for the separate live requirements on a new session.

Use [`tests/accounts.py`](../tests/accounts.py) for already-owned business tests (reuses one password hash per worker while isolating DB record, default agent, DEK, workspace and bearer; auth/registration/KDF tests exercise account APIs directly). Non-key/non-migration fixtures may opt into `stable_test_master_key` / `_worker_master_key` to avoid per-test `master.key` fsync + 200k-round PBKDF2 while keeping real key tests untouched.

- Import support modules directly, never case modules (`tests/native_app_server.py`, `tests/session_runtime.py`, `tests/session_fork_support.py`, `tests/session_held_process.py`, `tests/wiki_api.py`). `scripts/check_test_imports.py` enforces this against `scripts/test-case-imports-baseline.json` (`--prune-baseline` removes retired exceptions only).
- `tests/_fixtures/jsonl_frames.py` splits on byte newlines before UTF-8/JSON decoding; `test_native_protocol_framing.py` uses real pipe/RPC barriers without sleeps (proves framing only; see [native protocol fixture scope](#native-protocol-fixture-scope)).
- Frontend read tests share Promise preparation via `web/src/test-support/deferred.ts` and WS lifecycle via [`Socket`](../web/src/test-support/socket.ts); callers own ordering, store resets and observable DOM waits (no sleeps).
- Short steer-ACK / idle-budget tests start budgets after root prep or acceptance commit and must wake the Owner when altering idle budgets; retirement tests keep real process-group cleanup.
- `tests/wiki_job_runtime.py::active_worker` returns exact headers/task/scope and registers retirement before creation waits (`db.close()` drains turns and joins Owners; store-only `tests/wiki_jobs.py` does not replace HTTP accounts).
- Connector diagnostic tests use long non-colliding credential values and assert on the Connector's own logger with cause context and masking alongside unchanged storage/retired work.
- `tests/joint_recovery_process.py` guards `Popen.__init__`, evaluates the actual MCP process annotation and tests subprocess + model-CLI rejection guards.
- `tests/byte_reads.py` observes binary `read()` on real file handles (not `Path.read_bytes`) when verifying byte budgets, version consistency or history locks.

## Native protocol fixture scope

- Ordinary App Server has no transport opt-in; `OCTOPUS_CODEX_APP_SERVER_BINARY` selects the [native executable](implemented/codex-backend.md#opt-in-app-server-start-and-precise-resume). Live exec-origin history is seeded externally and resumed via product path (no ordinary exec fallback).
- The native question smoke enables `features.default_mode_request_user_input` only inside that test; its evidence does not imply Default-mode availability or replace HTTP MCP question tests. The live Default-mode fixture carries `isBlocking:false` (assert optional delivery); blocking/idle suspension is verified synthetically in `test_work_interaction_policy.py`.
- [`codex-app-server-0.166-contracts.json`](../tests/fixtures/codex-app-server-0.166-contracts.json) comes from `app-server generate-json-schema --experimental`. Schema replay and pinned HTTP 503 probes are offline protocol/fault evidence, not live model calls or outages.

## App, login and delegation ownership regressions

Use public entry points, controlled peers and real SQLite/files:
- App/Wiki request-lifetime tests cover target loss, capacity, effects, `202` handoff, failed cleanup, retirement before replacement and weakref non-accumulation.
- `test_codex_login.py` places barriers at publication COMMIT (distinct from key/read commits), covering observer cancellation, overlap, disable/delete, labels, whole-group exit, compensation/reentry, drain blockers, `os.stat`/`os.lstat` errors and `HarnessPage` guards.
- `test_delegation_restart_deletion.py` retains accepted/unknown input responsibility, typed-refusal rollback and previous question writers; only confirmed resource-free unadmitted setup retires on deletion.

These prove process-local offline ownership, not provider auth, crash recovery or deployment; a `202`, UI label or cancelled waiter is never a substitute for an effect/retirement receipt.

## Optional resource experiments

Resource measurements use synthetic files and isolated native homes outside default gates. Fix source, CLI, dependency versions, workload and stop conditions first; retain raw inputs, responses, failures and environment metadata.

实际输入成本与质量基线同属明确委托的可选测量，不进日常/提交/发布门禁。固定源码、CLI/依赖、模型配置、预算与样本条件；受控 peer 的传输证据与 live 语义评阅分别保留（未做 live 不宣称质量不退化）。记录原始帧与工具响应，先计量再脱敏，每次输出用新目录不覆盖旧报告，同版证据复用。质量评阅、未知用量及原资源收尾遵循 [评测方法](wiki-evaluation.md#model-evidence-and-retirement)。

## Math-rendering compatibility

[`MarkdownMath.test.tsx`](../web/src/components/MarkdownMath.test.tsx) tests inline/display math and inherited-trust rejection in both chat and file preview. Keep KaTeX pinned at `0.18.2` ([GHSA-238p-pmpm-9mq7](https://github.com/KaTeX/KaTeX/security/advisories/GHSA-238p-pmpm-9mq7)) via package override (upgrading `rehype-katex` and `micromark-extension-math`'s `0.16.x` dependency) until upstream ranges support it. [`math-rendering.spec.ts`](../web/e2e/math-rendering.spec.ts) verifies browser math, layout and local fonts (file preview via `/showme`).

Import shared JSON fixtures as data (never widen Vite filesystem roots for external `?raw`); `vite-filesystem` checks Vite rejects backend files outside web roots. Keep Vitest and its V8 provider pinned identically. After transitive security updates, audit every locked hoisted/nested copy, prefer compatible parent updates, and verify contract generation, frontend tests and production build.

## Coverage measurement (opt-in)

Diagnostic only (no percentage threshold). Backend measures `server/` with branch coverage across workers/subprocesses (`pyproject.toml` activates branch/subprocess hooks only when requested); frontend measures unexecuted `src/` TS/TSX excluding tests/support/contracts (browser E2E excluded).

```bash
octopus_test_base="$HOME/.cache/octopus-tests"
mkdir -p "$octopus_test_base"
octopus_coverage_root=$(mktemp -d "$octopus_test_base/coverage.XXXXXX")
mkdir "$octopus_coverage_root/tmp"
export TMPDIR="$octopus_coverage_root/tmp"
export COVERAGE_FILE="$octopus_coverage_root/.coverage"
.venv/bin/pytest tests/ -m "not real and not knowledge_eval and not wiki_perf" \
  -n 4 --dist=loadfile --max-worker-restart=0 -q --cov=server --cov-branch \
  --cov-report=term --cov-report=json:"$octopus_coverage_root/backend.json" \
  --cov-report=html:"$octopus_coverage_root/backend"
(cd web && bun run test:coverage --coverage.reportsDirectory="$octopus_coverage_root/frontend")
```

Record revision, dependency versions, selection and excluded fixtures alongside coverage artifacts.

## Markers, providers and isolation

- **`real` requires `--run-real`** (`real_claude`/`real_codex` require signed-in CLI; `claude_bin`/`codex_bin` require the binary). Probes run at setup in `tests/conftest.py`, keeping collection and hermetic checks CLI-free.
- **`native_codex`** checks the configured App Server binary (`real_codex` retained for release selection; protocol mismatch fails in product path, not a version gate). Report live cases as passed/skipped/failed/unexecuted; skipped cases do not establish acceptance.
- **Persistent state stays in temporary test roots** (hermetic pytest isolates `HOME` per test). Live tests reference existing selected credentials without copying secrets. Before installation/migration/supervisor write tests, resolve all resources and loaded `EnvironmentFiles` outside managed installation and account workspaces.
- **Browser E2E buckets:** `@llm` selects live cases (run Codex browser with 1 worker); offline excludes `@llm`; `bun run test:e2e` needs both providers—use release selection instead.
- **Default Codex live checks use `low` effort** (`tests/conftest.py`). Assert protocol events, tool data and persisted effects (never grade Wiki prose or require optional reasoning records).
- **Opt-in switches are cumulative:** `real`, `knowledge_eval` and `wiki_perf` require `--run-real`, `--run-knowledge-evals` and `--run-wiki-perf` respectively, and optional tiers stay out of `scripts/check.sh` and pre-commit.

## Wiki evaluation method

Explicitly commissioned Wiki quality/cost work follows [Wiki evaluation](wiki-evaluation.md), outside ordinary development, commit and release gates; retain source/version, semantic review, actual usage and original-resource cleanup evidence. Routine selection stays in [Test Coverage](#test-coverage).
