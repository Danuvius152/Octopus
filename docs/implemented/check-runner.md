# Check runner, evidence ledgers and check retirement

> **Status:** implemented — Hermetic gate execution, whole-gate backend and Vitest ledgers, execution evidence schemas, failure re-verification and targeted check retirement for `scripts/check.sh`.

Verification policy, test tiers and regression selection live in [testing.md](../testing.md). Host paths, proxy settings and live credentials live in [local-wsl.md](../local-wsl.md#本机测试). Shared fixtures and browser partitioning live in [test-fixtures.md](../reference/test-fixtures.md).

## Selecting checks and reusing evidence

Use each runner's native selection and reports. Keep counts in reports and give input verification one owner. Share preparation only under equivalent isolation. Measure the remaining cost before adding a cache or evidence protocol.

Reuse unchanged preparation across read-only variations while keeping every case's assertions and real authorization reads. Use `short_process_shutdown` only when the default exit grace period is outside the tested contract (signals and joins stay real).

Before starting a check, inspect existing results and running checks; assign one executor per routine check on the same candidate/configuration/selection and share its evidence. Vera may run a targeted check for a concrete counterexample, conflict or coverage gap (record the question). Reuse a completed passing check when its summaries/artifacts are intact and its command, selection, code, config, dependencies and environment still apply; link original evidence in the acceptance record.

Before rerunning, record carried-forward evidence, changed inputs or failure hypothesis, and remaining coverage gaps. Read the [execution evidence](#reading-execution-evidence) for each required behavior.

| What the record shows | Next action |
| --- | --- |
| Consumer absent from selection | Select the missing entry and confirm it reaches the changed operation. |
| Selected without confirmed completion | Reconcile collection and completion records. Recover the [remaining coverage](#test-evidence-and-remaining-coverage) where the gap is known. If records are insufficient, re-establish coverage for the uncertain scope. |
| Failed | Preserve the original failure. Diagnose at the failing node or equivalent entry, then verify under the relevant conditions. During parallel review follow [candidate retirement](#retiring-a-candidates-checks) before editing. |
| Passed | Reuse only applicable evidence under the conditions above. A later review alone does not invalidate it. |

Keep the first failed run and write every rerun to a new output directory. For parallel failures, record selection, worker count, distribution, failing node and worker. Use `./scripts/check.sh --release --pytest-target <node> --output <new-dir>` for isolated evidence; to test a concurrency/load hypothesis, match worker count and include neighboring files via `--release --pytest-workers <count>` and multiple `--pytest-target` files (or `--release --gate pytest` if full selection is needed, setting `PYTEST_XDIST_AUTO_NUM_WORKERS` if automatic count differs). Passing in isolation records non-reproduction in isolation and does not erase the original parallel failure.

Command selection via `scripts/check.sh`:
- `--output <new-dir>`: full commit check set (add `--e2e` for Playwright).
- `--gate <id>` (repeatable): run only named checks. `--gate pytest` uses the worktree backend ledger; `--gate vitest-frontend`, `--gate vitest-tooling` or `--gate vitest` verify Vitest projects.
- `--pytest-target <file-or-node-id>` (repeatable): serial hermetic pytest recorded under `pytest-focused` with its own JUnit report (retaining command and evidence errors even when combined with other gates or `--release`).
- `--pytest-input <file>` (repeatable): fingerprint additional Git-ignored helper/data files in the checkout (resolved symlinks must stay inside the checkout; recorded in `source_files` alongside ancestor `conftest.py`).

## Completing the hermetic backend gate

Use `./scripts/check.sh --gate pytest --plan` to preview the first dispatch as JSON. The preview reads the checkout and the worktree ledger under Git's `octopus-check/` directory. It leaves the index, ledger and reports untouched, runs no collection or tests and rejects `--output` and `--fresh`.

- `status=waiting` means another backend check holds the lock. With `status=planned`, `targets` is binary: `[]` indicates a whole-gate reuse hit and `["tests/"]` requests a full offline backend run. `nodes` counts the entire known selection on a hit or is `null` pending collection.
- `reason`, `sources`, `ledger_head`, `inputs_match`, `environment_changed` and `capabilities_changed` explain the decision. `changed_paths` separates checkout changes (`git`) and commit differences (`commits`). Unknown comparisons are `null`. `pending_checks` lists work still needed for a verdict. The preview does not emit `reused_files`, `gaps`, `delivery_parent` or `delivery_workers`. A plan alone grants no coverage.

Run `./scripts/check.sh --gate pytest` for formal coverage. Both this command and the staged backend check recompute the decision under the execution lock (`backend.lock`). A whole-gate hit starts zero pytest processes. Use `--fresh` for a cold run (also supported with `--staged-backend` and `--staged-vitest`; rejected with `--plan`, `--release` and `--ci`) or `--pytest-target` for diagnostics separate from formal coverage. For delivery failure tracking, follow [recording backend failures and re-verification](#recording-backend-failures-and-re-verification).

**Release and CI cold runs.** Both execute the full selected gates. CI leaves local ledgers untouched. A local release revokes a matching backend pass before dispatch. Interruption, failure or incomplete evidence publishes no backend pass. Publication requires matching final inputs, all-green verified evidence and a committed receipt. An optional cache write failure produces a `cache_warning`.

The backend suite consumes the [Vitest evidence reporter](../../web/tests/vitestEvidence.ts). Its path belongs to the [shared backend inputs](../../scripts/backend_inputs.py). Changing, moving or removing it invalidates backend coverage, including when the change exists only in the staged candidate. Other gates compare their own inputs.

**Whole-gate backend coverage.** The runner checks native phases, JUnit, worker exits, cleanup, timing and failure-stream completeness. Only a complete, all-green offline run publishes `backend.json` (format version 5), indexing the latest pass's input digest, environment/capability fingerprint, file set, node count and native report proof. Missing, corrupt or legacy (`< v5`) ledgers are ignored and trigger an automatic cold run.

- Any test failure, setup error, unexpected teardown exception (including those masked by `@pytest.mark.xfail`), interruption, input drift or missing evidence prevents publishing coverage. Editing even one independent offline backend test triggers a full offline backend rerun.
- `classify_worker_crash` distinguishes `collection_worker_lost` (incomplete collection; rerun full collection after fixing) from `named_case_crash` (worker crashed during a named test case; retain the node, inferred phase and original failure evidence for re-verification).
- The runner retains the exclusive `backend.lock` (without WAL recovery logs or external history checkpoints), checkout import isolation, subprocess/process-group retirement, selection/collection verification, timing/failure streams and native JUnit/execution reports. Unrecorded interruptions, deleted ledgers or rolled-back local history are not automatically reconstructed; no separate local history protocol is maintained.

To check the gate itself, run the [opt-in gate self-tests](../testing.md#test-coverage). For a focused run, use `.venv/bin/pytest --run-gate-selftests tests/test_check_selection.py -q` with the relevant file or node. This tier covers [staged hooks and plans](../../tests/test_check_hooks.py), [collection and recovery](../../tests/test_check_selection.py), [whole-gate reuse and streams](../../tests/test_check_reuse.py), [release settlement](../../tests/test_check_release.py) and [focused diagnostics and Vitest evidence](../../tests/test_check_evidence.py).

Production sources, shared fixtures, config, dependencies, cross-directory backend inputs, historical case-import baseline modules (`scripts/test-case-imports-baseline.json`) and offline test files invalidate the whole-gate pass. `check_test_imports.py` inspects test files before dispatch. Formal pytest rejects nonempty `PYTEST_ADDOPTS`, `PYTEST_PLUGINS` or `PYTEST_DISABLE_PLUGIN_AUTOLOAD` and binds an empty dotenv before import (tests may still supply their own dotenv).

Formal pytest fingerprints the environment it launches. It sets a fixed UTF-8 locale, isolates Git configuration and drops host proxy variables, account MCP credentials, service process variables (`WEB_CONCURRENCY`, `UVICORN_*`, `INVOCATION_ID`) and Vitest report destinations. Offline proxy tests supply their own settings. The search path includes fixture tools and standard system directories, merges equivalent system aliases and preserves lookup order for same-name executables including fallbacks. Tool fingerprints resolve actual executable paths/inodes, shebang interpreters, `env` lookups, static shell forwarding (`exec`) targets and Python `.venv` configuration/site-packages rather than relying on version strings alone. Unverifiable or dynamic forwarding targets fail closed. [Backend input rules](../../scripts/backend_inputs.py)

Vite's optimizer, ESLint (`lint` vs `lint:cold`) and TypeScript (`typecheck` vs `typecheck:cold`) write incremental caches under `web/.cache/` (accounts browser keeps its own optimizer cache there) so `web/node_modules` stays immutable during combined gates. Release and CI run `lint:cold` and `typecheck:cold`.

## Recording backend failures and re-verification

Offline backend gates no longer splice cross-run partial passes or maintain a local failure-history checkpoint (`octopus-backend-history`), lock WAL or `scripts/backend_delivery.py` verifier. Instead, keep the native run output directory and record the following directly in the delivery/acceptance record whenever an offline backend failure or crash occurs:

- The failed node ID(s), failing phase (`setup`, `call`, `teardown`, or inferred crash phase), `worker_crash` classification if any, worker count and distribution (`loadfile`/`worksteal`), and original report path (`results.json`, `pytest.xml`, `pytest-execution.json`, `pytest-execution-timing.jsonl`, `pytest-execution-failures.jsonl`).
- The original test revision/content and candidate fingerprint where the failure was observed.
- Re-verification evidence in a new output directory under matching conditions (worker count, distribution and original assertions/barriers), noting any test changes and why the original scenario remains preserved.

After fixing a failure, obtain a complete all-green `./scripts/check.sh --gate pytest` (or `--release --gate pytest` for release candidates) before claiming formal offline backend coverage. Codex live node-level follow-up verification remains separate and uses [`scripts/codex_live_evidence.py`](../../scripts/codex_live_evidence.py) as described in [test evidence and remaining coverage](#test-evidence-and-remaining-coverage).

## Completing the Vitest project gates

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

Pre-commit binds both projects to the active index (including removals/renames), verifies the index again after completion, and fails listing paths if checkout bytes differ or extra source files exist. `tooling` includes `server/app_agent_client.js`, shared fixtures, Playwright runner/config and native collection resources; shared fixtures imported across projects (including `web/src/lib/wsProducerFixtures.json`) invalidate both `frontend` and `tooling`. [Project input rules](../../scripts/vitest_project.py)

Combined runs capture and verify both projects together. Staged checks publish only after final index verification. Outer verification owns cancellation and retirement. Tooling child fixtures run without targeted Playwright reservation.

## Reading execution evidence

Write evidence to a new directory outside the worktree (preferably the account workspace) or a Git-ignored path inside it. Keep each original directory when [reusing evidence](#selecting-checks-and-reusing-evidence). The runner replaces `results.json` atomically at startup, during progress and at shutdown. Each version uses `format_version: 3`. After a write failure the last successful replacement remains visible, so check the command's actual exit status too.

Read the run and its gates separately.

- **Outcome.** A fixed-input pass requires `state=complete`, `success=true`, `exit_code=0` and `inputs_changed=false`. A complete run can fail. Check `evidence_errors` and individual gates. An `incomplete` run has `success=false` and `exit_code=null` even if an error ended the run and set `finished_at`. An `interrupted` run retains observed results and the cancellation code.
- **Inputs.** Use `head`, `dirty`, `inputs_sha256` and `env_sha256` when available. Vitest-only runs may have just per-project `inputs`. Any observed drift makes `inputs_changed` true (see `changed_paths` and reasons in `evidence_errors`). Only matching final checks of all required inputs yield false. Otherwise the value is null, including after partial verification or a failed probe. Matching fingerprints later cannot supply a missing final check.
- **Gate decisions.** Compare native `returncode` with `status`, `execution_error` and `evidence_error`. Ordinary failures allow independent gates to continue. For formal backend tests, read `action` (`run`, `reuse` or `skip`), `reason`, `executed_files`, `reused_files`, `worker_crash` (when present) and any `cache_warning` (`retest_report` applies only to Vitest projects). Ordinary commands record `argv` and `cwd`. Focused rows identify targets in `scope`, overrides in `selection_environment` and observed paths in `source_files` even before dispatch.

Follow the absolute paths in the gate row. Progress can show expected paths. At shutdown `report`, `execution_context` and `failure_log` link only to existing files, with `null` for absent files. Reuse can pass without a new report. Missing required evidence fails the gate. Vitest retains its `diagnostics` directory and live reports retain their native execution details.

For pytest, open `execution_context` for node and worker details. Use the recorded path for each run. The controller appends one JSONL record per failure or worker crash to `failure_log` and writes the execution detail on completion or fatal termination. Ordinary focused diagnostics are optional. Release and formal pytest require the detail. The controller streams setup, call and teardown durations and timestamps to `<gate>-execution-timing.jsonl`. Publishing new local coverage requires `complete: true` in `<gate>-execution-timing.json`. Incomplete timing leaves coverage pending and preserves the native verdict.

Sequential gates require Linux subreaper support, default `SIGCHLD` handling and no preexisting runner children. On success, failure or cancellation, the runner terminates and reaps remaining descendants (including orphans and inner sessions) before deleting its private gate directory and restoring the subreaper setting; unconfirmed retirement fails the run. Account tests delete their directory after teardown and report teardown/removal errors alongside test errors (including xfail). Cancellation marks `interrupted` and skips later gates. Log/result I/O errors fail the runner; final ledger write failure warns and preserves the verified outcome.

## Retiring a candidate's checks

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

If a parallel check fails during review, preserve candidate and evidence and wait for Vera's verdict before changing it. When review requires edits, soft-stop remaining checks, poll `status` until retirement is recorded (an interrupted report or background-task status alone is insufficient), then pin the replacement, rerun failures/affected paths first, and follow [ticket review reuse/replacement rules](../agents/issue-tracker.md#review-stages).

## Test evidence and remaining coverage

For live Codex pytest, run `.venv/bin/python -m scripts.codex_live_evidence <original-results.json> [<follow-up-results.json> ...]` from the repository root on the original
selection and its targeted follow-ups. Keep the native reports, node results,
network audits and wrapper receipts together. Verify selection, CLI identities,
login, source and environment stability and process retirement. Only proven
nodes from a fully recorded run can count. Missing, failed or unexecuted nodes
require matching evidence. Browser results remain separate. Release and CI
run their selected scopes cold.

For storage admission, use [service ownership and startup](../../tests/test_service_runtime.py)
for unfinished publication refusal and committed WAL preservation,
[main format](../../tests/test_database_format.py) and [Wiki format](../../tests/test_wiki_format_admission.py)
for refusal before writes, and [publication](../../tests/test_storage_publication.py)
for full retained-data inspection. [Account transfer](../../tests/test_storage_publication_account_transfer.py)
covers export before and during the source pause. [Submission recovery](../../tests/test_submission_recovery.py)
checks that archived report receipts remain readable without dispatch.
Record local publisher results separately from [managed-service validation](../testing.md#release-and-documentation-checks).

Evidence mode emits JUnit for pytest and native JSON for Vitest in the same run. Release pytest records workers started, failed nodes and worker IDs; worker crashes, empty selection, or missing/invalid reports fail the gate even if pytest exits 0.

Direct diagnostic commands (separate from formal fixed-input evidence):
```sh
OCTOPUS_VITEST_EVIDENCE_DIR="$diagnostics" bun run test:frontend --reporter=default --reporter=json --outputFile="$report"
OCTOPUS_E2E_EVIDENCE_DIR="$e2e_dir" bun run test:e2e:fast
```
Focused release diagnostics also refuse `PYTEST_PLUGINS` / `PYTEST_DISABLE_PLUGIN_AUTOLOAD`; focused runs with inherited `PYTEST_ADDOPTS` mark scope uncertified. Keep source fixed during validation (edits trigger Vite reloads) and reuse installed tools/browsers/caches.

**Focused ticket evidence only.** If only obsolete test-specific fixtures failed and product and shared inputs are unchanged, fix those fixtures and run every consuming module in full. Link still-valid passes by test identity to the original report. After interruption, target just the unproven or in-flight nodes only when collection and completion records establish the exact gap and the candidate still applies.

Focused results cannot be assembled into a formal gate pass. [Formal offline backend coverage](#completing-the-hermetic-backend-gate) requires a valid whole-gate hit or a complete passing run. Keep [commit checks](../testing.md#full-checks-before-code-commits) and cold release and CI runs for their selected scopes.

## Verifying staged backend coverage

`backend-evidence` checks the active Git index using the same ledger as `--gate pytest`. Stage backend inputs before committing: full coverage runs 0 pytest; gaps run automatically. It validates renames, partial staging, untracked/ignored fixtures, merge conflicts, symlinks, Git checkout filters and index changes through finalization (`web/dist` remains a fingerprinted worktree input; unrelated unstaged edits are allowed).

Both staged evidence hooks look for Git in the caller chain. Once identified,
the hook opens a pidfd, rechecks the original process through its open proc
file and verifies the watch before detaching. Exit, PID reuse or inability
to monitor that Git process stops dispatch. A standalone invocation without
an identified Git caller needs no watch.

Set `OCTOPUS_PYTEST_OUTPUT` to retain evidence at a chosen path. The native gate caps xdist at 8 workers, defaults to `loadfile`, disables worker restarts, and retires processes/temp dirs on Git cancellation. [Hook regression tests](../../tests/test_check_hooks.py)
