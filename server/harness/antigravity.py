"""Antigravity's ordinary host-native ACP profile."""

from __future__ import annotations

import os
from typing import Any

from ..config import settings
from .antigravity_acp import AntigravityDriver
from .antigravity_models import ACP_ARGS, discover, discovery_identity
from .events import HarnessCredential
from .harness import Harness
from .model_settings import ModelSettings
from .profile import (
    EventParser,
    ManagedProbeRunner,
    ParseOutput,
    RuntimeProfile,
    TurnContext,
)
from .registry import register


def ordinary_binary() -> str:
    binary = os.path.expanduser(settings.antigravity_cli_binary)
    return os.path.abspath(binary) if os.path.dirname(binary) else binary


def build_argv(context: TurnContext) -> tuple[list[str], dict[str, Any]]:
    return [ordinary_binary(), *ACP_ARGS], {
        "cwd": context.working_dir,
    }


async def discover_models(
    credential: HarnessCredential | None, working_dir: str | None, model: str | None, probe: ManagedProbeRunner,
) -> ModelSettings:
    return await discover(ordinary_binary(), model, probe)


class AcpEventParser(EventParser):
    def parse(self, obj: dict[str, Any]) -> ParseOutput:
        # ACP frames require the connection's request and session identities.
        raise RuntimeError("Antigravity output requires its managed ACP connection")


ANTIGRAVITY_CLI = RuntimeProfile(
    backend="antigravity-cli",
    display_name="Antigravity",
    binary="agy",
    turn_binary=ordinary_binary,
    tools_prompt=("When provided, use Octopus MCP tools for questions, managed background tasks, "
                  "named agent work, schedules, shared Wiki and connected services."),
    credential_style="host_native",
    premature_exit_recovery=False,
    new_driver=AntigravityDriver,
    build_turn_argv=build_argv,
    new_event_parser=AcpEventParser,
    # The headless permission settings still let project hooks and MCP discovery run.
    unavailable_oneshot_isolation="permission_denied_headless",
    model_settings=lambda _: ModelSettings(reasoning_effort_support="unknown"),
    discover_model_settings=discover_models,
    model_discovery_identity=lambda cwd: discovery_identity(ordinary_binary(), cwd),
    native_input_transport="antigravity-acp",
    inline_large_inputs=True,
    # Concurrent PromptResponse IDs establish attribution, with insufficient
    # upstream evidence for the acceptance or replacement semantics.
    can_steer=False,
    # Command advertisements and end_turn do not establish compaction.
    can_compact=False,
    # Usage updates have no verified current root-context semantics.
    can_observe_context=False,
    can_fork=True,
    injects_memory_prompt=True,
)

register(Harness(ANTIGRAVITY_CLI))
