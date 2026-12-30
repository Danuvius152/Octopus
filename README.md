# Octopus

Octopus is a personal agent platform for Claude Code, Codex and Antigravity CLI.
Agents run on your own machine and are reachable from your phone or any browser.

One install can serve more than one trusted person. Each **account** owns its
agents, sessions, applications, credentials, memory and workspace. This is
application-level account scoping on a shared host; native tools execute with
the server's OS authority. See the [trust boundary](docs/implemented/multi-tenancy.md)
and [remaining hardening](docs/plans/multi-tenancy-gaps.md). Signup is invite-only, and the
first account (created with the installation's setup proof) is the admin who mints
the invites. Accounts have separate business state; cross-account collaboration
is outside the product's scope.

Each agent keeps its own persistent setup (prompt, model, tools, schedules,
connectors), keeps work running in the background across turns, and can reach
real third-party APIs. Ordinary conversations run through a local CLI using
Claude stream-JSON, Codex App Server or Antigravity's Agent Client Protocol (ACP).

## How It Works

```
Phone / Browser
  → REST + WebSocket → FastAPI (web UI + API on one port)
      → Agent  (prompt · model · optional credential binding · tool policy · connectors)
          → backend: Claude stream-JSON, Codex App Server or Antigravity ACP
          → MCP tools: bg · ask · ask_agent · schedule · connectors
                       (served in-process at /mcp/<name>, not spawned per session)
```

## Features

- All three backends share the chat interface and use the
  [agent's memory directory](docs/implemented/memory.md). Open sessions pick up
  applicable agent settings on the next turn. See the
  [Harness contract](docs/implemented/harness-layer.md) for backend capabilities.
  Antigravity negotiates [human steering](docs/implemented/inline-steering.md#current-capability-and-delivery)
  on each new or resumed ACP connection. Managed returns queue in admission order.
- Accounts use invite-only signup, password authentication, account-scoped
  records, workspace selection and concurrency quotas. Credentials and connector
  tokens are encrypted under an account key wrapped by the installation master
  key. An invalid explicit credential binding fails instead of switching to the
  host login. See [account boundaries](docs/implemented/multi-tenancy.md) and
  [connector setup](docs/connectors-setup.md) for GitHub, Gmail and custom OAuth2 APIs.
- Conversations stream over WebSocket, reconnect after browser disconnects,
  support interruption and queued input, and load long histories on demand.
  `/showme` opens local files in a browser viewer. `/rewind` branches from a prior
  message. `/fork` copies the current workspace and branches the conversation.
  Claude copies the native transcript and Codex forks the native thread.
  Octopus replays saved messages for Antigravity, for a parent without a native
  session ID or when the parent Claude transcript file is missing.
  Side effects and capability limits are covered by the
  [rewind](docs/implemented/session-rewind.md) and
  [fork](docs/implemented/session-fork.md) contracts.
- Background commands return across turns. Scheduled prompts use a live origin
  session when available or a temporary session otherwise. Structured questions
  and named-agent delegations connect work back to its caller; follow-up rounds
  can reuse the delegated session. See [background work](docs/implemented/background-tasks.md),
  [schedules](docs/implemented/scheduled-runs.md) and
  [collaboration](docs/implemented/agent-collaboration.md) for delivery and cancellation.
- [Native helper cards](docs/implemented/native-subagents.md)
  expose status and token observations from the model runtime.
- Applications render browser-loadable static pages and can use a supervised
  backend for server work. Rebuilds preserve their separate data directory;
  running apps can converse with agents using an application-scoped token.
  See [applications](docs/implemented/applications.md),
  [backend lifecycle](docs/implemented/application-backends.md) and
  [agent access](docs/implemented/app-agent-access.md).
- The Codex context meter shows the latest valid native root sample, keeping
  stale or unknown readings explicit. The operator's Monitor shows request,
  model-performance, process and database observations. See the
  [performance contract](docs/implemented/codex-performance-monitor.md).
- SQLite persists business state across restarts. Local CLI handoff imports
  Claude sessions, and pull exports supported captured history. One port serves
  API and UI; Cloudflare Tunnel provides optional remote HTTPS access.

## Quick Start

Python 3.12 is the declared minimum. Octopus requires FastAPI 0.133.0 or later
and Starlette 1.7.0 or later for attachment request limits and malformed upload
responses. Octopus requires APScheduler 3.11.3 or later for correct scheduling
across daylight saving transitions. The recommended constraints below target
CPython 3.14.4 on Linux x86_64. If you use a different Python version or
platform, resolve and verify its own snapshot using the
[environment guide](docs/local-wsl.md#环境重建).

```bash
# Clone and set up
git clone https://github.com/Danuvius152/Octopus.git && cd Octopus
python3 -m venv .venv
PIP_CONSTRAINT="$PWD/constraints-python.txt" .venv/bin/pip install \
  -c constraints-python.txt -c constraints-wiki.txt -e "."
cp .env.example .env          # set your own OCTOPUS_AUTH_TOKEN setup proof

# Build the frontend (the server serves web/dist/)
cd web && bun install && bun run build && cd ..

# Run (API + UI on port 8000)
octopus serve
```

Open `http://localhost:8000`. On an empty installation, **Create the first
account** asks for the setup proof from your `.env`, a username and a password.
It creates one administrator, an owned **Octo** agent and the account's
directories. Missing setup configuration or retained business data blocks
setup. The setup proof grants no API or WebSocket business access and is not
saved as a browser login.

From then on, sign in with your username and password; the admin mints **invite
codes** for anyone else who should have their own account. If setup committed
but its response was lost, sign in with the same credentials. Login also
completes missing account directories after a filesystem failure; it preserves
the original account and DEK. Then pick **Octo**, create a session and start
chatting. For standalone phone access, install `cloudflared` and use
`octopus serve --tunnel` for a public HTTPS URL. An existing managed service can
instead use a separate tunnel to its local port; see this installation's
[manual phone access](docs/user-guide.md#6-手机远程访问cloudflare-tunnel).

Claude Code and Codex use the host CLI login by default. You can also attach a
compatible credential under **Credentials**. Antigravity uses the `agy` login
of the OS account running Octopus. All Octopus accounts using Antigravity on
that service share this login. Its [settings](docs/implemented/model-reasoning.md#runtime-metadata-and-validation)
have no credential picker.

Install development dependencies with
`PIP_CONSTRAINT="$PWD/constraints-python.txt" .venv/bin/pip install -c constraints-python.txt -c constraints-wiki.txt -e '.[test,dev]'`.
`pyproject.toml` owns direct runtime, test and checking-tool requirements.
The [Wiki constraints](constraints-wiki.txt) pin the parsing baseline, including
JustHTML for anchors in complete HTML documents. The generated
`constraints-python.txt` records the verified resolved combination. The build
constraint also applies inside pip's isolated build. Install into an isolated
environment when a running service shares the existing venv.

For a managed Linux/WSL installation, start with
`scripts/setup-services.sh` in preview mode and follow the
[installation lifecycle](docs/implemented/installation-lifecycle.md) and
[local service procedure](docs/local-wsl.md#服务管理) before applying it. An
existing installation requires validation, natural drain and confirmation that
old execution has ended. Managed installations use their configured unit and
reject direct ASGI, reload and multiple-worker launches. Startup compatibility,
retained evidence and recovery follow the
[storage contract](docs/implemented/current-storage-format.md).

Compatibility bounds live in `pyproject.toml`, including `mcp>=1.30,<2` for
the supported FastMCP API. Validate dependency updates in a separate virtual
environment with `pip check`, server import and MCP/account isolation tests.

### Development mode

These commands are for a separate standalone development environment. First
configure isolated database, Wiki, uploads, applications, keys, workspace and
provider homes (including `CODEX_HOME`, `CLAUDE_CONFIG_DIR`, per-credential
homes and the host profile used by `agy`) using
the [environment guide](docs/local-wsl.md#环境重建). Never point a reload server
at the managed installation's state or provider homes.

```bash
# Terminal 1 — backend (hot-reload)
.venv/bin/uvicorn server.main:app --no-proxy-headers --host 0.0.0.0 --port 8000 --reload

# Terminal 2 — frontend (Vite proxies /api + /ws to the backend)
cd web && bun dev
```

Open `http://localhost:5173` for the hot-reloading dev server.

## CLI

```bash
octopus serve                  # Start server (API + UI on port 8000)
octopus serve --tunnel         # ... with a public Cloudflare Tunnel (HTTPS)
octopus handoff --token-file /private/octopus.token
octopus pull <session-id> --token-file /private/octopus.token
```

Handoff imports a local Claude Code session. Pull exports a session as JSONL.
Supply one Octopus token in an owner-only file (mode 600) or use `--token`
if exposure in process arguments is acceptable. Neither command follows
redirects. If a handoff response is lost, check for the imported session
before retrying. Pull has a shared 120-second deadline across pages.

Pull reads the complete captured history and verifies it before replacing a
local transcript. Supported formats and failure boundaries are described in the
[transcript export contract](docs/implemented/harness-layer.md#complete-typed-transcript-export-and-local-pull).

## Tech Stack

**Backend**: Python 3.12+ · FastAPI · `claude`, `codex` and `agy` CLI subprocesses ·
aiosqlite · APScheduler · cryptography (Fernet) · MCP namespaces served
in-process over streamable-HTTP
**Frontend**: React 19 · TypeScript (strict) · Vite · zustand · Tailwind v4 · Radix

## Testing

Offline correctness covers all three backends. Routine live validation uses
Codex only. Check the [provider policy](docs/testing.md#verification) and
[local credentials and network](docs/local-wsl.md#live-凭据与网络) before
running live tests. Report offline and live coverage separately.

Use the [testing guide](docs/testing.md#test-coverage) for suite commands.
Live pytest needs both `--run-real` and the appropriate
[marker selection](docs/testing.md#markers-providers-and-isolation).
`./scripts/check.sh` runs the [code-commit gates](docs/testing.md#full-checks-before-code-commits).
For focused work, start with the [backend gate](docs/implemented/check-runner.md#completing-the-hermetic-backend-gate),
[browser tests](docs/reference/test-fixtures.md#browser-ownership-and-execution) or
[protocol fixtures](docs/reference/test-fixtures.md#shared-fixtures-and-protocol-evidence).
Documentation-only work checks affected links, both generated indexes and
`git diff --check`.

### Pre-commit hooks (optional)

Install [lefthook](https://github.com/evilmartians/lefthook) and run
`./scripts/setup-hooks.sh`. Commits then run the same gates `./scripts/check.sh`
does, scoped to what you staged: ruff + mypy + the hermetic pytest tier for
Python, eslint + `tsc` + vitest for web, and the generated-contract and
docs-index checks when they could have drifted. See
[execution evidence](docs/implemented/check-runner.md#reading-execution-evidence) and
[staged backend coverage](docs/implemented/check-runner.md#verifying-staged-backend-coverage)
to check which results apply to the active index.

## Architecture

See the [documentation index](docs/README.md) for all documentation and the
[roadmap](docs/roadmap.md) for upcoming choices and dependencies. Start with
[docs/architecture.md](docs/architecture.md) for system design, data flow, and
the WebSocket protocol. [docs/implemented/](docs/implemented/) owns current
contracts and their reasons; [docs/plans/](docs/plans/) holds unfinished changes.
