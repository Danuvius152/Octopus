"""Explicit offline-only ASGI entrypoint. Never imported by the real bucket."""

import asyncio
import atexit
import json
import os
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from starlette.routing import Mount

from tests.e2e_boundary import OFFLINE_ARGV, install

if os.environ.get("OCTOPUS_E2E_MODE") != "offline":
    raise RuntimeError("The offline E2E backend requires OCTOPUS_E2E_MODE=offline")

audit_path = Path(os.environ["OCTOPUS_E2E_AUDIT_FILE"]).resolve()
fixtures = Path(__file__).with_name("_fixtures").resolve()
# The ACP driver observes settings and login material under HOME before
# opening a connection. Never bind the developer's installation to a peer.
offline_home = TemporaryDirectory(prefix="octopus-offline-home-")
os.environ["HOME"] = offline_home.name


def peer_binary(suffix, script):
    with NamedTemporaryFile(mode="w", dir=audit_path.parent, prefix=audit_path.stem + "-", suffix=suffix, delete=False) as launcher:
        binary = Path(launcher.name)
        launcher.write(f"#!{sys.executable}\nimport sys\n{script}\n")
    binary.chmod(0o700)
    atexit.register(binary.unlink, missing_ok=True)
    return binary


agy_binary = peer_binary(".agy", f"sys.path.insert(0, {str(fixtures)!r})\nfrom fake_agy import main\nmain(offline_ui=True)")
quota_peer = peer_binary(".quota", (fixtures / "quota_cli.py").read_text())
codex_binary = peer_binary(".codex", f"""
import os, runpy
if os.getcwd() == "/" and sys.argv[1:] == ["app-server", "-c", 'cli_auth_credentials_store="file"']:
    runpy.run_path({str(quota_peer)!r}, run_name="__main__")
else:
    sys.argv[1:] = [os.getcwd(), 'offline_ui']
    runpy.run_path({str(fixtures / 'fake_app_server.py')!r}, run_name="__main__")
""")
app_binary = peer_binary(".app", """
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/api/held":
            Path("held-request-entered").touch()
            while not Path("release-held-request").exists():
                time.sleep(0.01)
        elif self.path != "/api/ping":
            self.send_error(404)
            return
        body = b"Offline application backend"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
""")
os.environ["OCTOPUS_ANTIGRAVITY_CLI_BINARY"] = str(agy_binary)
os.environ["OCTOPUS_CODEX_APP_SERVER_BINARY"] = str(codex_binary)
record = install(audit_path, agy_binary=agy_binary, codex_binary=codex_binary, app_binary=app_binary)

# The guard is active before the app, lifespan or harness registry is imported.
from server import app_backends, applications, fork_git, fork_helpers
from server.harness import OneshotAdapter, all_backends, get_harness
from server.harness.claude_code import ClaudeDriver
from server.harness.codex_app_server import build_argv as codex_argv


def offline_codex_argv(context):
    argv, options = codex_argv(context)
    # The offline peer writes its native history next to its wire fixtures.
    options["env"]["CODEX_HOME"] = context.working_dir
    return argv, options

product_backend_script = applications.backend_script


def offline_backend_script(app_dir: str, name: str) -> str | None:
    # A marker provisions the fixed loopback peer. App files are never executed
    # by this fixture. Any normal executable still faces the subprocess guard.
    if name == "start.sh" and (Path(app_dir) / ".offline-test-backend").is_file():
        return str(app_binary)
    return product_backend_script(app_dir, name)


applications.backend_script = offline_backend_script
app_backends.backend_script = offline_backend_script


class OfflineClaudeDriver(ClaudeDriver):
    async def send_input(self, io, text, **kwargs):
        # Only pass the fixture selection through the real stdin writer.
        selection = "children" if text.endswith("fixture Claude children") else "ordinary"
        if text.endswith("fixture fold steps"):
            selection = "steps"
        return await super().send_input(io, selection, **kwargs)


def offline_argv(ctx):
    # Do not pass credentials, MCP configuration or prompt to the test program.
    return list(OFFLINE_ARGV), {"cwd": ctx.working_dir, "env": {"OCTOPUS_E2E_OFFLINE": "1"}}


def offline_claude_argv(ctx):
    argv, kwargs = offline_argv(ctx)
    kwargs["env"]["OCTOPUS_E2E_CLAUDE"] = "1"
    return argv, kwargs


def offline_oneshot_argv(ctx):
    argv, kwargs = offline_argv(ctx)
    # The producer receives only canned text selected by the test references.
    replies = {
        "请打开 plan.md": {"message": "Which plan did you mean?"},
        "the implementation plan.md": {"path": "plan.md"},
        "the report from v1.2": {"path": "plan.md"},
    }
    reference = next((line.removeprefix("User reference: ") for line in ctx.prompt.splitlines()
                      if line.startswith("User reference: ")), "")
    reply = replies.get(reference)
    kwargs["env"]["OCTOPUS_E2E_ONESHOT_REPLY"] = json.dumps(reply) if reply is not None else "Offline UI"
    return argv, kwargs


async def offline_git(*args, **kwargs):
    # The UI fixture is a non-Git workspace. Do not execute repository hooks
    # or other child programs while collecting an optional turn/fork anchor.
    return fork_git.GitResult(None, "", "Offline UI workspace has no Git repository")


fork_helpers._git = offline_git


for backend in all_backends():
    if backend == "antigravity-cli":
        continue
    harness = get_harness(backend)
    if backend == "codex":
        # Admission records the transport before the turn config is captured.
        # Use the same App Server profile for admission and the actual launch.
        harness.profile = replace(harness.profile, discover_model_settings=None,
                                  build_turn_argv=offline_codex_argv,
                                  oneshot=OneshotAdapter.strict(offline_oneshot_argv, str.strip))
        continue
    assert backend == "claude-code"
    harness.profile = replace(
        harness.profile,
        binary=OFFLINE_ARGV[0],
        build_turn_argv=offline_claude_argv,
        oneshot=OneshotAdapter.strict(offline_oneshot_argv, str.strip),
        new_driver=OfflineClaudeDriver,
        premature_exit_recovery=False,
    )

from server.main import app as app
from tests.e2e_wiki_cards import install as install_wiki_cards

# Keep the test-only API ahead of the product SPA catch-all.
spa = next((route for route in app.router.routes if isinstance(route, Mount) and route.name == "spa"), None)
if spa is not None:
    app.router.routes.remove(spa)
install_wiki_cards(app)
if spa is not None:
    app.router.routes.append(spa)

product_lifespan = app.router.lifespan_context


@asynccontextmanager
async def offline_lifespan(application):
    if not isinstance(asyncio.get_running_loop(), asyncio.BaseEventLoop):
        record("violation", reason="unsupported_event_loop")
        raise RuntimeError("Offline E2E requires the guarded stdlib asyncio loop")
    async with product_lifespan(application) as state:
        yield state


app.router.lifespan_context = offline_lifespan
record("offline_ready")
