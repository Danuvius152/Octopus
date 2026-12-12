"""Antigravity's ordinary host-native ACP profile."""

from __future__ import annotations

import os
from typing import Any

from ..backend_metadata import BACKEND_CREDENTIAL_STYLES
from ..config import settings
from ..submission_models import (
    AcpNativeInputEvidence,
    decode_native_input,
    native_input_allows_requeue,
)
from .antigravity_acp import AntigravityDriver
from .antigravity_execution import capture_execution_binding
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


def _proves_unsent_input(submission: dict[str, Any], attempt_id: str) -> bool:
    if submission["delivery_state"] != "none":
        return False
    try:
        inputs = [decode_native_input(item) for item in submission["native_inputs"]]
    except (ValueError, TypeError):
        return False
    return all(item.state in {"not_sent", "rejected"} for item in inputs) and any(
        isinstance(item, AcpNativeInputEvidence) and item.attempt_id == attempt_id
        and item.kind in {"start", "compact"} and native_input_allows_requeue(item)
        for item in inputs
    )


ANTIGRAVITY_CLI = RuntimeProfile(
    backend="antigravity-cli",
    display_name="Antigravity",
    binary="agy",
    turn_binary=ordinary_binary,
    tools_prompt=("When provided, use Octopus MCP tools for questions, managed background tasks, "
                  "named agent work, schedules, shared Wiki and connected services."),
    credential_style=BACKEND_CREDENTIAL_STYLES["antigravity-cli"],
    premature_exit_recovery=False,
    new_driver=AntigravityDriver,
    build_turn_argv=build_argv,
    idle_timeout_seconds=1800,
    idle_warning_seconds=300,
    attempt_metric_kind="antigravity_attempt",
    # The headless permission settings still let project hooks and MCP discovery run.
    unavailable_oneshot_isolation="permission_denied_headless",
    model_settings=lambda _: ModelSettings(reasoning_effort_support="unknown"),
    discover_model_settings=discover_models,
    model_discovery_identity=lambda cwd, *, executable=None: discovery_identity(executable or ordinary_binary(), cwd),
    capture_execution_binding=capture_execution_binding,
    native_input_transport="antigravity-acp",
    proves_unsent_input=_proves_unsent_input,
    resume_input_proof=AcpResumeInputProof(),
    handoff_opening="submitted_input",
    binds_working_directory=True,
    validates_model_on_connection=True,
    retry_unwritten_transient_only=True,
    report_preparation_detail=True,
    inline_large_inputs=True,
    # The ACP driver derives steering from the release recipe of the live run.
    can_steer=False,
    session_scoped_steering=True,
    can_compact=True,
    # Usage updates have no verified current root-context semantics.
    can_observe_context=False,
    can_fork=True,
    injects_memory_prompt=True,
)

register(Harness(ANTIGRAVITY_CLI))
