"""Antigravity's ordinary host-native ACP profile."""

from __future__ import annotations

import os
from typing import Any

from ..config import settings
from .antigravity_acp import AntigravityDriver
from .antigravity_models import ACP_ARGS, discover, discovery_identity
from .antigravity_resume import AcpResumeInputProof
from .events import HarnessCredential
from .harness import Harness
from .model_settings import ModelSettings
from .profile import (
    ManagedProbeRunner,
    RuntimeProfile,
    SpawnAuthorizer,
    TurnContext,
)
from .registry import register


def ordinary_binary() -> str:
    binary = os.path.expanduser(settings.antigravity_cli_binary)
    if os.path.dirname(binary) and not os.path.isabs(binary):
        return os.path.join(os.getcwd(), binary)
    return binary


def build_argv(context: TurnContext) -> tuple[list[str], dict[str, Any]]:
    return [ordinary_binary(), *ACP_ARGS], {
        "cwd": context.working_dir,
    }


async def discover_models(
    credential: HarnessCredential | None, working_dir: str | None, model: str | None, probe: ManagedProbeRunner,
    authorize_spawn: SpawnAuthorizer | None, *, defaults_only: bool = False,
) -> ModelSettings:
    return await discover(ordinary_binary(), model, working_dir, probe, authorize_spawn, defaults_only=defaults_only)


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
    idle_timeout_seconds=900,
    idle_warning_seconds=300,
    attempt_metric_kind="antigravity_attempt",
    # The headless permission settings still let project hooks and MCP discovery run.
    unavailable_oneshot_isolation="permission_denied_headless",
    model_settings=lambda _: ModelSettings(reasoning_effort_support="unknown"),
    discover_model_settings=discover_models,
    model_discovery_identity=lambda cwd, *, executable=None: discovery_identity(executable or ordinary_binary(), cwd),
    native_input_transport="antigravity-acp",
    resume_input_proof=AcpResumeInputProof(),
    handoff_opening="submitted_input",
    binds_working_directory=True,
    validates_model_on_connection=True,
    retry_unwritten_transient_only=True,
    report_preparation_detail=True,
    inline_large_inputs=True,
    # Opening requires near-boundary traces and tool authorization evidence
    # for the actual recipe, including verified child isolation or child support.
    can_steer=False,
    can_compact=True,
    # Usage updates have no verified current root-context semantics.
    can_observe_context=False,
    can_fork=True,
    injects_memory_prompt=True,
)

register(Harness(ANTIGRAVITY_CLI))
