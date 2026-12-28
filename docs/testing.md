# Testing and verification

Authoritative verification policy. [AGENTS.md](../AGENTS.md#verification) holds the everyday summary; this file owns complete requirements and commands.

## Verification

Run affected checks during development and the full gate at the delivery batch's code-commit boundary. Gate self-tests, knowledge evaluation and Wiki performance are independent opt-in tiers outside commit and release gates.

**Offline correctness covers Claude Code, Codex and Antigravity.** Include each backend's affected configuration, protocol, session lifecycle and simulated-process cases when changing shared behavior, and keep all three in the full hermetic gate via controlled fixtures, fake CLI subprocesses or local HTTP mocks (no real provider CLI, model call or login). Excluding Claude from live checks must never become a filename filter or skip in the offline gate.

**Routine live validation remains Codex only** (pytest and browser E2E). Do not probe, install or authenticate Claude for routine checks. Report offline and live coverage separately; unexecuted checks are not passes, and Claude live checks are not a pending gate here.

## Existing tests when adding a transport

Fixtures preserve the business assertion and the boundary that owns it. Fault injection must reach that boundary; refusal during unrelated setup is not evidence for rollback or retirement. Isolated installation tests bind the real producer identity and restore only their own copies.

The transport matrix covers Claude stream-JSON, Codex App Server, the Codex text worker, and Antigravity ACP. Choose each test's fixture from what it proves:

| Test intent | Adaptation and evidence |
|---|---|
| Shared request, Owner, persistence, notification or retirement | Keep original public assertions. Synthetic profiles isolate capability/ownership combinations but do not establish wire behavior; App Server adds controlled-stdio cases through the original Run, Owner and SQLite. |
| Claude wire behavior | Keep original wire fixtures; replace retired Harness setup (`StdinMode`, old helper names) with the actual driver and public operation. Preserve acceptance, UUID, no-send and cleanup assertions ([Harness core](../tests/test_harness_core.py), [Claude](../tests/test_harness_claude.py), [Codex](../tests/test_harness_codex.py)). |
| Native App Server RPC and races | Use [native submission](../tests/test_codex_app_server_submission.py), steering, questions, output and completion peers covering acceptance vs processing, original target/generation, late proof/items, blocked storage, budgets, complete-item integrity and process-group cleanup. Never substitute an exec event parser. |
| Stored/wire shape | Update additive fields or declared format only with validity and old-record coverage. Keep byte/association/integrity checks; [recording replay](../web/src/lib/recordingReplay.json) checks backend snapshots against frontend replay. |
| Reply consumers and UI | Preserve legacy rendering, then check root/child interleaving, commentary vs final, empty/bad references and reload. [Native result consumers](../tests/test_codex_app_server_results.py) hit actual App and named-delegation entry points. |

Move timing barriers with their owning boundary without skipping or globally converting old tests to App Server; keep text worker coverage. Synthetic peers declare real driver/capabilities via `tests/harness_profiles.py::process_profile` (replacing argv alone cannot turn a native profile into an argv peer).

Manual compact regressions (`tests/test_codex_compact.py`, `tests/test_claude_compact.py`, `tests/test_queued_compact.py`) use public session/admission/control APIs, authenticated HTTP/WS and the original Owner, SQLite and Harness with controlled stdio peers. They distinguish ACK/root/effect/terminal (including a Codex root outliving lost-ACK RPC deadline, pre-write proof, late Stop effects, recording failure and non-replay after restart) as offline protocol checks, not live-provider evidence. Composer/result tests verify original-ID GET confirmation, account/session/draft protection and attachments without duplicating server state. Claude fixtures consume saved 2.1.319 frame shapes (documented successful no-op is conditional synthetic evidence); `tests/claude_runtime.py` keeps the real `ClaudeDriver`. Terminal/EOF-before-Owner barriers verify Stop saves the finite boundary, invalidation and effect under the original input. Shared queue cases cover steer, native rejection, human questions, process retirement, independent BG returns, claim/cancel and paused quota. `queued-compaction.spec.ts` checks browser reconciliation against a mocked authoritative server, not provider I/O.

## Fast checks during development

Start with the smallest check that exercises the change:

- **Backend:** `.venv/bin/pytest <affected-files-or-node-ids> -m "not real and not knowledge_eval and not wiki_perf and not gate_selftest" -q`, then `.venv/bin/ruff check <changed-files>` and `.venv/bin/mypy`.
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

Use `./scripts/check.sh --gate pytest --plan` to preview the first dispatch as JSON. The preview reads the checkout and the worktree ledger under Git's `octopus-check/` directory. It leaves the index, ledger and reports untouched, runs no collection or tests and rejects `--output` and `--fresh`.

- `status=waiting` means another backend check holds the lock. With `status=planned`, `targets` is binary: `[]` indicates a whole-gate reuse hit and `["tests/"]` requests a full offline backend run. `nodes` counts the entire known selection on a hit or is `null` pending collection.
- `reason`, `sources`, `ledger_head`, `inputs_match`, `environment_changed` and `capabilities_changed` explain the decision. `changed_paths` separates checkout changes (`git`) and commit differences (`commits`). Unknown comparisons are `null`. `pending_checks` lists work still needed for a verdict. The preview does not emit `reused_files`, `gaps`, `delivery_parent` or `delivery_workers`. A plan alone grants no coverage.

Run `./scripts/check.sh --gate pytest` for formal coverage. Both this command and the staged backend check recompute the decision under the execution lock (`backend.lock`). A whole-gate hit starts zero pytest processes. Use `--fresh` for a cold run (also supported with `--staged-backend` and `--staged-vitest`; rejected with `--plan`, `--release` and `--ci`) or `--pytest-target` for diagnostics separate from formal coverage. For delivery failure tracking, follow [recording backend failures and re-verification](#recording-backend-failures-and-re-verification).

**Release and CI cold runs.** Both execute the full selected gates. CI leaves local ledgers untouched. A local release revokes a matching backend pass before dispatch. Interruption, failure or incomplete evidence publishes no backend pass. Publication requires matching final inputs, all-green verified evidence and a committed receipt. An optional cache write failure produces a `cache_warning`.

The backend suite consumes the [Vitest evidence reporter](../web/tests/vitestEvidence.ts). Its path belongs to the [shared backend inputs](../scripts/backend_inputs.py). Changing, moving or removing it invalidates backend coverage, including when the change exists only in the staged candidate. Other gates compare their own inputs.

**Whole-gate backend coverage.** The runner checks native phases, JUnit, worker exits, cleanup, timing and failure-stream completeness. Only a complete, all-green offline run publishes `backend.json` (format version 5), indexing the latest pass's input digest, environment/capability fingerprint, file set, node count and native report proof. Missing, corrupt or legacy (`< v5`) ledgers are ignored and trigger an automatic cold run.

- Any test failure, setup error, unexpected teardown exception (including those masked by `@pytest.mark.xfail`), interruption, input drift or missing evidence prevents publishing coverage. Editing even one independent offline backend test triggers a full offline backend rerun.
- `classify_worker_crash` distinguishes `collection_worker_lost` (incomplete collection; rerun full collection after fixing) from `named_case_crash` (worker crashed during a named test case; retain the node, inferred phase and original failure evidence for re-verification).
- The runner retains the exclusive `backend.lock` (without WAL recovery logs or external history checkpoints), checkout import isolation, subprocess/process-group retirement, selection/collection verification, timing/failure streams and native JUnit/execution reports. Unrecorded interruptions, deleted ledgers or rolled-back local history are not automatically reconstructed; no separate local history protocol is maintained.

To check the gate itself, run the [opt-in gate self-tests](#test-coverage). For a focused run, use `.venv/bin/pytest --run-gate-selftests tests/test_check_selection.py -q` with the relevant file or node. This tier covers [staged hooks and plans](../tests/test_check_hooks.py), [collection and recovery](../tests/test_check_selection.py), [whole-gate reuse and streams](../tests/test_check_reuse.py), [release settlement](../tests/test_check_release.py) and [focused diagnostics and Vitest evidence](../tests/test_check_evidence.py).

Production sources, shared fixtures, config, dependencies, cross-directory backend inputs, historical case-import baseline modules (`scripts/test-case-imports-baseline.json`) and offline test files invalidate the whole-gate pass. `check_test_imports.py` inspects test files before dispatch. Formal pytest rejects nonempty `PYTEST_ADDOPTS`, `PYTEST_PLUGINS` or `PYTEST_DISABLE_PLUGIN_AUTOLOAD` and binds an empty dotenv before import (tests may still supply their own dotenv).

Formal pytest fingerprints the environment it launches. It sets a fixed UTF-8 locale, isolates Git configuration and drops host proxy variables, account MCP credentials, service process variables (`WEB_CONCURRENCY`, `UVICORN_*`, `INVOCATION_ID`) and Vitest report destinations. Offline proxy tests supply their own settings. The search path includes fixture tools and standard system directories, merges equivalent system aliases and preserves lookup order for same-name executables including fallbacks. Tool fingerprints resolve actual executable paths/inodes, shebang interpreters, `env` lookups, static shell forwarding (`exec`) targets and Python `.venv` configuration/site-packages rather than relying on version strings alone. Unverifiable or dynamic forwarding targets fail closed. [Backend input rules](../scripts/backend_inputs.py)

Vite's optimizer, ESLint (`lint` vs `lint:cold`) and TypeScript (`typecheck` vs `typecheck:cold`) write incremental caches under `web/.cache/` (accounts browser keeps its own optimizer cache there) so `web/node_modules` stays immutable during combined gates. Release and CI run `lint:cold` and `typecheck:cold`.

### Recording backend failures and re-verification

Offline backend gates no longer splice cross-run partial passes or maintain a local failure-history checkpoint (`octopus-backend-history`), lock WAL or `scripts/backend_delivery.py` verifier. Instead, keep the native run output directory and record the following directly in the delivery/acceptance record whenever an offline backend failure or crash occurs:

- The failed node ID(s), failing phase (`setup`, `call`, `teardown`, or inferred crash phase), `worker_crash` classification if any, worker count and distribution (`loadfile`/`worksteal`), and original report path (`results.json`, `pytest.xml`, `pytest-execution.json`, `pytest-execution-timing.jsonl`, `pytest-execution-failures.jsonl`).
- The original test revision/content and candidate fingerprint where the failure was observed.
- Re-verification evidence in a new output directory under matching conditions (worker count, distribution and original assertions/barriers), noting any test changes and why the original scenario remains preserved.

After fixing a failure, obtain a complete all-green `./scripts/check.sh --gate pytest` (or `--release --gate pytest` for release candidates) before claiming formal offline backend coverage. Codex live node-level follow-up verification remains separate and uses [`scripts/codex_live_evidence.py`](../scripts/codex_live_evidence.py) as described in [test evidence and remaining coverage](#test-evidence-and-remaining-coverage).

### Completing the Vitest project gates

Inspect changes per project. The report exposes dimensions and permitted
variable names while keeping values private. Missing historical dimensions
are unknown. PATH, locale, nondefault Git directories, package script search
paths, interpreter/shell forwarding targets and `.venv` metadata can change
the executed tool. Unverified tool selection forces a cold run and prevents
publishing a pass or clearing a prior failure; relative `PATH` entries in
`tooling` also force cold runs without simulating internal fixture topologies.
Keep its native reports for diagnosis.

`frontend` and `tooling` projects (`web/vite.config.ts`) reuse complete project passes from the worktree's Git directory based on project source, shared config, installed dependencies, effective runtime settings and command selection. `--fresh` replaces local passes (including with `--staged-vitest`). The local cold-release rules above apply to each project ledger (`vitest-frontend.json`, `vitest-tooling.json`).

- A clean exit and agreeing native JSON and run-end reports qualify a passing project to publish.
- Before running a project, the gate removes its matching pass. A shutdown error or incomplete evidence leaves the project pending. Confirmed failures remain tied to their inputs until the complete project passes with the original cases accounted for. The next staged check runs only projects without usable evidence.

Pre-commit binds both projects to the active index (including removals/renames), verifies the index again after completion, and fails listing paths if checkout bytes differ or extra source files exist. `tooling` includes `server/app_agent_client.js`, shared fixtures, Playwright runner/config and native collection resources; shared fixtures imported across projects (including `web/src/lib/wsProducerFixtures.json`) invalidate both `frontend` and `tooling`. [Project input rules](../scripts/vitest_project.py)

Combined runs capture and verify both projects together. Staged checks publish only after final index verification. Outer verification owns cancellation and retirement. Tooling child fixtures run without targeted Playwright reservation.

### Reading execution evidence

Write evidence to a new directory outside the worktree (preferably the account workspace) or a Git-ignored path inside it. Keep each original directory when [reusing evidence](#selecting-checks-and-reusing-evidence). The runner replaces `results.json` atomically at startup, during progress and at shutdown. Each version uses `format_version: 3`. After a write failure the last successful replacement remains visible, so check the command's actual exit status too.

Read the run and its gates separately.

- **Outcome.** A fixed-input pass requires `state=complete`, `success=true`, `exit_code=0` and `inputs_changed=false`. A complete run can fail. Check `evidence_errors` and individual gates. An `incomplete` run has `success=false` and `exit_code=null` even if an error ended the run and set `finished_at`. An `interrupted` run retains observed results and the cancellation code.
- **Inputs.** Use `head`, `dirty`, `inputs_sha256` and `env_sha256` when available. Vitest-only runs may have just per-project `inputs`. Any observed drift makes `inputs_changed` true (see `changed_paths` and reasons in `evidence_errors`). Only matching final checks of all required inputs yield false. Otherwise the value is null, including after partial verification or a failed probe. Matching fingerprints later cannot supply a missing final check.
- **Gate decisions.** Compare native `returncode` with `status`, `execution_error` and `evidence_error`. Ordinary failures allow independent gates to continue. For formal backend tests, read `action` (`run`, `reuse` or `skip`), `reason`, `executed_files`, `reused_files`, `worker_crash` (when present) and any `cache_warning` (`retest_report` applies only to Vitest projects). Ordinary commands record `argv` and `cwd`. Focused rows identify targets in `scope`, overrides in `selection_environment` and observed paths in `source_files` even before dispatch.

Follow the absolute paths in the gate row. Progress can show expected paths. At shutdown `report`, `execution_context` and `failure_log` link only to existing files, with `null` for absent files. Reuse can pass without a new report. Missing required evidence fails the gate. Vitest retains its `diagnostics` directory and live reports retain their native execution details.

For pytest, open `execution_context` for node and worker details. Use the recorded path for each run. The controller appends one JSONL record per failure or worker crash to `failure_log` and writes the execution detail on completion or fatal termination. Ordinary focused diagnostics are optional. Release and formal pytest require the detail. The controller streams setup, call and teardown durations and timestamps to `<gate>-execution-timing.jsonl`. Publishing new local coverage requires `complete: true` in `<gate>-execution-timing.json`. Incomplete timing leaves coverage pending and preserves the native verdict.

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

After the runner and descendants retire, the coordinator writes `retirement.json` (format 1) with `runner_pid`, raw child `returncode` and `stop_requested` before releasing the reservation. The coordinator exits `130` for `SIGINT` or `143` for `SIGTERM` or a soft stop. A child killed by `SIGTERM` can have `returncode=-15` even after writing an interrupted report with `exit_code=143`. Unconfirmed retirement leaves the reservation intact and exits `1`. Cleanup errors preserve the retirement record. Retry `.venv/bin/python -m scripts.targeted_check cleanup "$control"` if Playwright cleanup remains pending.

If a parallel check fails during review, preserve candidate and evidence and wait for Vera's verdict before changing it. When review requires edits, soft-stop remaining checks, poll `status` until retirement is recorded (an interrupted report or background-task status alone is insufficient), then pin the replacement, rerun failures/affected paths first, and follow [ticket review reuse/replacement rules](agents/issue-tracker.md#review-stages).

### Test evidence and remaining coverage

For live Codex pytest, run `.venv/bin/python -m scripts.codex_live_evidence <original-results.json> [<follow-up-results.json> ...]` from the repository root on the original
selection and its targeted follow-ups. Keep the native reports, node results,
network audits and wrapper receipts together. Verify selection, CLI identities,
login, source and environment stability and process retirement. Only proven
nodes from a fully recorded run can count. Missing, failed or unexecuted nodes
require matching evidence. Browser results remain separate. Release and CI
run their selected scopes cold.

For storage admission, use [service ownership and startup](../tests/test_service_runtime.py)
for unfinished publication refusal and committed WAL preservation,
[main format](../tests/test_database_format.py) and [Wiki format](../tests/test_wiki_format_admission.py)
for refusal before writes, and [publication](../tests/test_storage_publication.py)
for full retained-data inspection. [Account transfer](../tests/test_storage_publication_account_transfer.py)
covers export before and during the source pause. [Submission recovery](../tests/test_submission_recovery.py)
checks that archived report receipts remain readable without dispatch.
Record local publisher results separately from [managed-service validation](#release-and-documentation-checks).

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

Browser application proxy stories opt into a runner-owned loopback HTTP peer.
The process guard admits the exact writer registration command with a pipe
descriptor and the fixed peer as its only target, without peer arguments.
It audits the dispatch. The application's normal authorization, supervisor and proxy handle
requests to that peer. Scripts from application directories remain subject to
the process guard.

## Full checks before code commits

Complete formal acceptance and commit in the same worktree. Run [`scripts/check.sh`](../scripts/check.sh) once on the final candidate before the delivery batch's code commit (add `--e2e` for Playwright). Frontend checks, generated contracts and documentation indexes run before the full backend suite. Assign one executor per check and [reuse applicable evidence](#selecting-checks-and-reusing-evidence). If you must change worktrees, preview the destination with `./scripts/check.sh --gate pytest --plan`. Use the selection recomputed under the execution lock. Never copy ledgers between worktrees.

Keep `contracts`, `vitest-evidence` and `backend-evidence` enabled at commit, even after a passing run. The [contract trigger](../scripts/contract_inputs.py) checks staged changes across the entire server package, including removals and both sides of renames. When triggered, it regenerates types from the staged snapshot and compares them with staged `contracts.ts`. The [Vitest](#completing-the-vitest-project-gates) and [backend](#verifying-staged-backend-coverage) hooks check the active index. A complete evidence hit starts zero test processes.

For other [hook commands](../lefthook.yml), use `LEFTHOOK_EXCLUDE` with comma-separated names only when you can link passing evidence for their actual inputs. Keep uncovered checks enabled. In the acceptance record distinguish commands excluded by name, conditions that did not apply, checks executed and passed, and verified evidence hits (`action=reuse`). For any user-directed exception, record the exact instruction, the remaining verification gap and its impact.

Install hooks via `./scripts/setup-hooks.sh` (`--check` verifies without modifying). Hooks source `scripts/toolchain-env.sh`. Python edits under `scripts/` trigger Ruff and backend coverage verification. The backend checks test imports before dispatching pytest. Frontend checks cover E2E/tooling tests, imported JSON fixtures, root config and cross-directory inputs. The `python-pins` gate checks runtime + `test` + `dev` against `constraints-python.txt`. For runtime-only installs, run from the verification venv with `--python <service-python>`. Dependency rebuilds belong to [environment recovery](local-wsl.md#环境重建).

### Verifying staged backend coverage

`backend-evidence` checks the active Git index using the same ledger as `--gate pytest`. Stage backend inputs before committing: full coverage runs 0 pytest; gaps run automatically. It validates renames, partial staging, untracked/ignored fixtures, merge conflicts, symlinks, Git checkout filters and index changes through finalization (`web/dist` remains a fingerprinted worktree input; unrelated unstaged edits are allowed).

Both staged evidence hooks look for Git in the caller chain. Once identified,
the hook opens a pidfd, rechecks the original process through its open proc
file and verifies the watch before detaching. Exit, PID reuse or inability
to monitor that Git process stops dispatch. A standalone invocation without
an identified Git caller needs no watch.

Set `OCTOPUS_PYTEST_OUTPUT` to retain evidence at a chosen path. The native gate caps xdist at 8 workers, defaults to `loadfile`, disables worker restarts, and retires processes/temp dirs on Git cancellation. [Hook regression tests](../tests/test_check_hooks.py)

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

## Usage live verification

The routine Codex browser case uses its two ordinary turns for Usage,
administrator health and dedicated diagnostics. Keep the [login and network
controls](local-wsl.md#live-凭据与网络) in force. The following selections are
separate live checks in isolated accounts. They require an authorized CLI and
a private environment exposing only that provider's selected login.

| Provider | Entry point from the checkout root | What to verify |
| --- | --- | --- |
| `codex` | Prefix the Codex browser command above with `OCTOPUS_E2E_USAGE_PROVIDER=codex` and select a file-backed ChatGPT login | Response usage, TPS, tier evidence and full subscription reads |
| `claude-code` | Set `CLAUDE_CONFIG_DIR` and run `.venv/bin/python -m scripts.usage_live claude-code --output <new-directory>` | Two consecutive results, process totals, cache reads and writes, no Claude quota source |
| `antigravity-cli` | Run `.venv/bin/python -m scripts.usage_live antigravity-cli --output <new-directory>` | Two different inputs with cold resume, `gemini-4-hydrogen` at `low`, shared quota windows |

These commands require Linux and `bwrap`. Each launcher selects the spec,
prepares the audit proxy and arranges a read-only login mount. Setting the
provider alone permits Playwright collection only. Both the runner and the
Playwright configuration check execution prerequisites before service startup.
For direct runs the launcher owns the browser databases, account state and CLI
homes under its private runtime until service descendants retire. A surrounding
targeted check retains ownership of its own Playwright runtime. The global
teardown hook runs before service shutdown and leaves both to their owners.
The offline suite excludes all live cases. Its account switch test uses a
controlled private quota and checks that the next account retains only shared
sources in the API and on screen.

### Capture native evidence before cleanup

The launchers keep `result.json`, the proxy audit (`network.jsonl`), the
browser log and the Playwright report (`browser.json`) for completed runs.
The report's JSON attachments contain API and screen observations. Direct
runs discard the browser runtime after retirement, including Codex rollouts.
For an independent field comparison, prepare the following **before launch**.

1. Use a private workspace outside the checkout and runtime. Record the fixed
   tree, CLI version, effective settings, login type and time range. Prepare
   a per-run wrapper that invokes the selected launcher and then exports
   evidence. Keep the proxy, read-only mounts and retirement checks intact.
2. Arrange an observer at the test service's CLI boundary. Verify it runs
   inside the isolated service environment. The launchers restrict inherited
   variables. Save only allowlisted fields as frames arrive, using run-local
   ordinals for process, connection, session, input and reply identities.
   Exclude message content, credentials and raw identifiers.
   - For Codex, match the account and full rate-limit replies on one
     connection. Save identity and routing match results, window values
     and receipt time.
   - For Claude, bind each result to its input. Keep `usage` including
     cache creation lifetimes, `model_usage_since_last_result` and cumulative
     `modelUsage` separately.
   - For AGY, capture the ACP peer version, resume and root prompt matches,
     `result.usage` and separate `usage_update` notifications. Record quota
     `command.data` windows, receipt time and turn counts. Start the reachable
     control server and process tracing before the first quota read.
3. Run the wrapper under the [coordinator](#retiring-a-candidates-checks)
   with `.venv/bin/python -m scripts.targeted_check run "$control" -- "$wrapper"`.
   Inside the wrapper, wait for the launcher and check that
   `execution.browser.retired` is true in `result.json`. **Before the wrapper
   exits**, read the runtime path from
   `$OCTOPUS_TARGETED_CHECK_DIR/playwright-runtime.json`. Open the partition's
   `metrics.db` read-only and export the matching `usage_observations` counts,
   timing and pricing fields with request ordinals.
   For Codex, also extract turn and response ordinals, timestamps, counts
   and actual `token_usage_record.service_tier` when present from
   `.codex/sessions/**/rollout-*.jsonl`. Keep the sanitized exports in the
   workspace. Preserve the launcher's failure status and leave runtime
   cleanup to the coordinator. Check `$control/retirement.json` after it exits.

### Reconcile the readings

Decode the JSON attachment bodies from base64, starting with the initial
readings. Compare sanitized native evidence to per-turn account
summaries and visible backend, model and Agent rows. Recompute cache share and
weighted speed over their respective valid pairs. Check latest time and price
coverage. Confirm no double count on resume or reread, no new model turns on
open or refresh, empty personal history after switching to the fresh admin,
member 403 and the correct admin request counts.

Compare quota windows against the same complete native reply, including
remaining percentage, reset and receipt time. Check login continuity without
saving credentials or provider identifiers. For AGY, verify control server
reachability before and after the probe. Check process launches, connections
and exits through the last descendant to exclude shared server use.
Keep the browser verdict separate from this independent process evidence.
Record unavailable branches and missing evidence explicitly. A skip or fixture
cannot establish a live result.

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
| Focused failure evidence and retirement | [Fixed candidates](#fixed-candidates-and-parallel-acceptance), [retirement](#retiring-a-candidates-checks) | `test_check_runner.py`, `test_check_evidence.py`, `test_targeted_check.py`, `e2eEvidence.test.ts` |
| MCP original-command/waiter retirement | [MCP retirement](implemented/harness-layer.md#mcp-question-retirement) | `test_mcp_question_cancellation.py`, `test_ask_mcp.py` |
| Exact cancelled-input exception and root presentation | [Root completion](implemented/codex-backend.md#root-completion-and-selected-answer) | `test_mcp_input_completion.py`, `test_codex_app_server_completion.py` |
| Page question draft and answer association | [Question drafts](implemented/frontend-interaction-state.md#页面问题草稿与原回执), [settlement](implemented/input-reliability.md#问题结算) | `QuestionLifecycle.test.tsx`, `test_question_resolution.py`, `question-interaction.spec.ts` |
| Interaction policy, deadline, pause and missing decision | [Original-work policy](implemented/input-reliability.md#原工作交互策略与等待), [parent opportunity](implemented/agent-collaboration.md#unattended-questions) | `test_work_interaction_policy.py`, `test_unattended_parent_questions.py` |
| App response timeout and served client | [App access](implemented/app-agent-access.md) | `test_app_response_recovery.py`, `web/tests/appAgentClient.test.ts` |
| Wiki HTTP lifecycle and effect recovery | [Wiki](implemented/wiki-development-summary.md#恢复与效果核验) | `test_wiki_test_runtime.py` and the changed operation's API/job tests |
| Wiki byte refusal and stale projections | [Resource policy](implemented/wiki-development-summary.md#文档字节支持与资源拒绝) | `test_wiki_document_budget.py`, `test_wiki_search_resource_state.py` |
| Return admission, original work and installation drain | [Returns](implemented/input-reliability.md#公共返回接管), [BG](implemented/background-tasks.md), [installation](implemented/installation-lifecycle.md) | `test_return_admission.py`, `test_installation_drain.py` |
| Permanent deletion, source publication and question settlement | [Delegation](implemented/agent-collaboration.md#reply-delivery-the-original-request-completion) | `test_work_publication.py`, `test_return_admission_lifecycle.py`, `test_delegation_return_retry.py`, `test_unattended_parent_questions.py` |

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
- Both [native question tests](../tests/test_codex_app_server_real.py) enable `features.default_mode_request_user_input` locally and ask Codex to find `message_user.request_user_input` through tool search if needed. This leaves product defaults unchanged. The live human question uses `isBlocking:false` to verify optional delivery. Keep separate coverage for HTTP MCP questions and for blocking and idle suspension in `test_work_interaction_policy.py`.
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
.venv/bin/pytest tests/ -m "not real and not knowledge_eval and not wiki_perf and not gate_selftest" \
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
- **Opt-in switches are cumulative.** Each optional marker requires its own switch. Use `--run-real` for `real`, `--run-knowledge-evals` for `knowledge_eval`, `--run-wiki-perf` for `wiki_perf` and `--run-gate-selftests` for `gate_selftest`. The default backend gate and pre-commit exclude all four.

## Wiki evaluation method

Explicitly commissioned Wiki quality/cost work follows [Wiki evaluation](wiki-evaluation.md), outside ordinary development, commit and release gates; retain source/version, semantic review, actual usage and original-resource cleanup evidence. Routine selection stays in [Test Coverage](#test-coverage).
