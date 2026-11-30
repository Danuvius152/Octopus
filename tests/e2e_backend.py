"""Explicit offline-only ASGI entrypoint. Never imported by the real bucket."""

import asyncio
import atexit
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from starlette.routing import Mount

from tests.e2e_boundary import OFFLINE_ARGV, install

if os.environ.get("OCTOPUS_E2E_MODE") != "offline":
    raise RuntimeError("The offline E2E backend requires OCTOPUS_E2E_MODE=offline")

audit_path = Path(os.environ["OCTOPUS_E2E_AUDIT_FILE"]).resolve()
fixtures = Path(__file__).with_name("_fixtures").resolve()
with NamedTemporaryFile(mode="w", dir=audit_path.parent, prefix=audit_path.stem + "-", suffix=".agy", delete=False) as launcher:
    agy_binary = Path(launcher.name)
    launcher.write(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(fixtures)!r})\n"
                   "from fake_agy import main\nmain(offline_ui=True)\n")
agy_binary.chmod(0o700)
atexit.register(agy_binary.unlink, missing_ok=True)
os.environ["OCTOPUS_ANTIGRAVITY_CLI_BINARY"] = str(agy_binary)
record = install(audit_path, agy_binary=agy_binary)

# The guard is active before the app, lifespan or harness registry is imported.
from server import fork_git, fork_helpers
from server.harness import OneshotAdapter, all_backends, get_harness
from server.harness.claude_code import CLAUDE_CODE
from server.harness.driver import ArgvDriver
from tests.harness_profiles import process_profile


def offline_argv(ctx):
    # Do not pass credentials, MCP configuration or prompt to the test program.
    return list(OFFLINE_ARGV), {"cwd": ctx.working_dir, "env": {"OCTOPUS_E2E_OFFLINE": "1"}}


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
    harness.profile = process_profile(
        harness.profile,
        binary=OFFLINE_ARGV[0],
        build_turn_argv=offline_argv,
        oneshot=OneshotAdapter.strict(offline_oneshot_argv, str.strip),
        new_event_parser=CLAUDE_CODE.new_event_parser,
        new_driver=ArgvDriver,
        premature_exit_recovery=False,
        activity_observer=None,
        prepare_resume=None,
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
