# Test fixtures and browser execution reference

Verification policy and test tiers live in [testing.md](../testing.md). Gate execution, ledgers and evidence schemas live in [check-runner.md](../implemented/check-runner.md). Transport-specific adaptation rules live in [Harness layer](../implemented/harness-layer.md#existing-tests-when-adding-a-transport) and [Codex backend](../implemented/codex-backend.md#native-protocol-fixture-scope).

## Browser ownership and execution

Bundle assets locally and mark model-dependent cases `@llm`. [`e2eSelection.test.ts`](../../web/tests/e2eSelection.test.ts) checks collection without servers; `typecheck` covers `tsconfig.e2e.json`.

Each real-account attempt/worker gets an isolated account (read bearer at call time via `current-account.ts`; signed-in tests may start with registration bearer; auth tests exercise login/logout/expiry/revocation). Cleanup uses creation receipts/IDs (never names) and checks inventories/mutations, keeping both body and cleanup errors; archived sessions stay in the isolated runtime.

Mock chat provisions only its page/context and fails on unmatched API/WS/message traffic (even when swallowed; Vite HMR uses a distinct socket). Independent `chat-follow-output` cases run parallel within 2 workers. [`MessageBubble.rendering.test.tsx`](../../web/src/components/MessageBubble.rendering.test.tsx) covers the math source-to-glyph matrix; browser tests cover selection, fonts and fraction glyphs. Default warm presentation runs 1 round trip (`bun run test:e2e:chat-performance` in `web/` runs 10 with compositor JPEGs and percentiles).

[`web/e2e/run.ts`](../../web/e2e/run.ts) collects natively via Playwright, then executes each selected [scope](../../web/playwright.config.ts) in its own child:

| Phase | Preparation and ownership |
| --- | --- |
| `mock` | One Vite server and browser offline guard; 0 backend processes, 0 account setup/audit. |
| Ordinary `chromium` | Parallel workers and one isolated backend across repeats. |
| Main `installation` | One worker and its own backend for global connector config, memory guards and Wiki worker (restores empty connector config; pins stay account-local). |
| Empty `accounts` | First-account stories only; fresh pair per repeat, no ordinary services. |

Headless main projects share one runner-owned Vite server while each native phase owns its backend, account and offline audit. `test:e2e:ui` opens each selected phase once and closes services between phases (every Setup cycle needs a complete offline audit; [`e2eUI.test.ts`](../../web/tests/e2eUI.test.ts) tests up to the GUI boundary). Mutable state uses `~/.cache/octopus-tests` with short temp paths (Chromium socket limit); normal teardown cleans up runtime dirs while preserving account cleanup errors. See [offline browser setup](../local-wsl.md#离线目录与浏览器).

Browser application proxy stories opt into a runner-owned loopback HTTP peer.
The process guard admits the exact writer registration command with a pipe
descriptor and the fixed peer as its only target, without peer arguments.
It audits the dispatch. The application's normal authorization, supervisor and proxy handle
requests to that peer. Scripts from application directories remain subject to
the process guard.

## Shared fixtures and protocol evidence

For a new transport, choose the [boundary the test exercises](../implemented/harness-layer.md#existing-tests-when-adding-a-transport).
The [controlled ACP tests](../../tests/test_antigravity_acp_compaction.py)
show that a withdrawn root command prevents a write and that a returned
request can leave the effect unknown. See [native compaction](../implemented/input-reliability.md#native-compaction-requests)
for the evidence the driver accepts and [steering eligibility](../implemented/inline-steering.md#current-capability-and-delivery)
for the separate live requirements on a new session.

Use [`tests/accounts.py`](../../tests/accounts.py) for already-owned business tests (reuses one password hash per worker while isolating DB record, default agent, DEK, workspace and bearer; auth/registration/KDF tests exercise account APIs directly). Non-key/non-migration fixtures may opt into `stable_test_master_key` / `_worker_master_key` to avoid per-test `master.key` fsync + 200k-round PBKDF2 while keeping real key tests untouched.

- Import support modules directly, never case modules (`tests/native_app_server.py`, `tests/session_runtime.py`, `tests/session_fork_support.py`, `tests/session_held_process.py`, `tests/wiki_api.py`). `scripts/check_test_imports.py` enforces this against `scripts/test-case-imports-baseline.json` (`--prune-baseline` removes retired exceptions only).
- `tests/_fixtures/jsonl_frames.py` splits on byte newlines before UTF-8/JSON decoding; `test_native_protocol_framing.py` uses real pipe/RPC barriers without sleeps (proves framing only; see [native protocol fixture scope](../implemented/codex-backend.md#native-protocol-fixture-scope)).
- Frontend read tests share Promise preparation via `web/src/test-support/deferred.ts` and WS lifecycle via [`Socket`](../../web/src/test-support/socket.ts); callers own ordering, store resets and observable DOM waits (no sleeps).
- Short steer-ACK / idle-budget tests start budgets after root prep or acceptance commit and must wake the Owner when altering idle budgets; retirement tests keep real process-group cleanup.
- `tests/wiki_job_runtime.py::active_worker` returns exact headers/task/scope and registers retirement before creation waits (`db.close()` drains turns and joins Owners; store-only `tests/wiki_jobs.py` does not replace HTTP accounts).
- Connector diagnostic tests use long non-colliding credential values and assert on the Connector's own logger with cause context and masking alongside unchanged storage/retired work.
- `tests/joint_recovery_process.py` guards `Popen.__init__`, evaluates the actual MCP process annotation and tests subprocess + model-CLI rejection guards.
- `tests/byte_reads.py` observes binary `read()` on real file handles (not `Path.read_bytes`) when verifying byte budgets, version consistency or history locks.
