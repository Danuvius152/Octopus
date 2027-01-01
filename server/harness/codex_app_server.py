"""Ordinary single-root Codex App Server stdio protocol.

The driver reports native facts. HarnessRun owns the host and retirement;
the original submission recorder commits input evidence before business I/O.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from ..context_models import (
    ContextInvalidationReason,
    ContextObservation,
    ContextObservationKind,
    ContextReading,
    ContextSource,
)
from ..process_groups import child_environment
from ..runtime_records import CodexRecordSource
from ..session_operations import CompactResult
from ..submission_models import CodexNativeInputEvidence
from ..unicode_text import (
    display_identifier,
    display_text,
    evidence_bytes,
    unique_display_label,
)
from . import codex_rpc
from .codex import (
    _CODEX_ASK,
    _CODEX_RUNTIME,
    _CODEX_TRANSIENT_ERROR_PATTERNS,
    _apply_home_dir,
    _apply_mcp_bearers,
    _mcp_config_args,
)
from .codex_activity import CodexActivityObserver
from .codex_control import controller_message, read_checkpoint, turn_message
from .codex_items import (
    NATIVE_LINE_BYTES,
    ItemObservation,
    diagnostic_frame,
    item_fingerprint,
    observation_frame,
    validate_item,
    validated_item_events,
)
from .codex_output import CodexNativeOutput
from .codex_rpc import NativeProtocolError, NativeRpcError, RpcConnection
from .codex_rpc import encode_frame as _encode_frame
from .driver import (
    ActiveTurnRef,
    InputDispatch,
    InputTarget,
    RunDriver,
    SteerNotAccepted,
)
from .driver_host import (
    BusinessInputScope,
    DriverHost,
    NativeInputRecorder,
    NativeRequest,
)
from .events import (
    HarnessEvent,
    HarnessPreparationError,
    NativeQuestionRef,
    QuestionCleanupTarget,
)
from .harness import PERSONAL_QUOTA_PHRASES, classify_failure
from .profile import ParseOutput, RuntimeProfile, TurnContext
from .rpc_frames import valid_method, valid_response

logger = logging.getLogger(__name__)

# Deltas append output. Only agent text also has a live display projection.
_DELTA_KINDS = {
    "item/agentMessage/delta": "agentMessage",
    "item/commandExecution/outputDelta": "commandExecution",
    "item/fileChange/outputDelta": "fileChange",
    "item/reasoning/summaryTextDelta": "reasoning",
    "item/reasoning/textDelta": "reasoning",
    "item/plan/delta": "plan",
}
_OUTPUT_NOTIFICATIONS = {
    "turn/started", "turn/completed", "item/started", "item/completed", "error",
    "item/mcpToolCall/progress", *_DELTA_KINDS,
}


def turn_start_params(prompt: str, thread_id: str, request_id: str,
                      model: str | None, effort: str | None) -> dict[str, Any]:
    """The actual business input; controller/injection frames have separate budgets."""
    return {"threadId": thread_id, "input": [{"type": "text", "text": prompt}],
        "clientUserMessageId": request_id, "collaborationMode": {"mode": "default", "settings": {
            "model": model, "reasoning_effort": effort, "developer_instructions": None}}}

_METRICS_CLOSE_GRACE = 1.0
_METRICS_PENDING_COUNT = 256
_METRICS_PENDING_BYTES = 1024 * 1024
_INTERRUPT_RPC_ID = "octopus:interrupt"
_REQUIRED_FEATURES = {"features.fast_mode": True, "features.wake_on_agent_messages": False, "features.goals": False,
                "features.sleep_tool": False, "features.unbounded_connection_retries": False, "features.multi_agent": True,
                "features.multi_agent_v2.enabled": True, "features.multi_agent_v2.wait_agent_enabled": True}


def thread_start_params(context: TurnContext, model: str | None, effort: str | None,
                        tier: str) -> dict[str, Any]:
    overrides: dict[str, Any] = {**_REQUIRED_FEATURES, "service_tier": tier}
    if effort:
        overrides["model_reasoning_effort"] = effort
    params: dict[str, Any] = {"cwd": context.working_dir, "model": model,
        "approvalPolicy": "never", "sandbox": "danger-full-access", "config": overrides,
        "developerInstructions": controller_message(context.system_prompt)}
    if context.resume_id:
        params.update(threadId=context.resume_id, excludeTurns=True)
    return params


def ordinary_binary() -> str:
    from ..config import settings

    return settings.codex_app_server_binary


def build_argv(ctx: TurnContext) -> tuple[list[str], dict[str, Any]]:
    argv = [ordinary_binary(), "app-server"]
    for key, value in _REQUIRED_FEATURES.items():
        argv += ["-c", f"{key}={str(value).lower()}"]
    argv += ["-c", "features.retain_client_developer_messages=true"]
    argv += _mcp_config_args(ctx)
    env = child_environment(os.environ, backend="codex")
    _apply_home_dir(env, ctx.credential)
    _apply_mcp_bearers(env, ctx)
    return argv, {"cwd": ctx.working_dir, "env": env}


def profile() -> RuntimeProfile:
    from ..backend_metadata import BACKEND_CREDENTIAL_STYLES
    from .codex import (
        _DeviceLoginDriver,
        build_oneshot_argv,
        discover_models,
        parse_oneshot_stdout,
        read_model_settings,
        select_transport,
    )
    from .codex_history import fork_cleanup, fork_copy
    from .profile import OneshotAdapter

    return RuntimeProfile(
        backend="codex", binary="codex", display_name="Codex",
        model_settings=read_model_settings, discover_model_settings=discover_models,
        separate_turn_instructions=True, premature_exit_recovery=False,
        credential_style=BACKEND_CREDENTIAL_STYLES["codex"], login=_DeviceLoginDriver(),
        oneshot=OneshotAdapter.strict(build_oneshot_argv, parse_oneshot_stdout),
        new_driver=AppServerDriver, build_turn_argv=build_argv,
        select_transport=select_transport, turn_binary=ordinary_binary,
        can_steer=True, native_input_transport="codex-app-server",
        tools_prompt=_CODEX_RUNTIME, ask_instructions=_CODEX_ASK,
        injects_memory_prompt=True, can_fork=True, can_continue=True, can_observe_context=True, can_compact=True,
        transient_error_patterns=_CODEX_TRANSIENT_ERROR_PATTERNS,
        transient_error_codes=("server_overloaded", "native_provider_transient"), inline_large_inputs=True,
        fork_copy=fork_copy, fork_cleanup=fork_cleanup,
        preflight_fork_without_native_id=True,
    )


def _provider_messages(error: dict[str, Any]) -> Iterable[str]:
    for key in ("message", "additionalDetails"):
        if isinstance(value := error.get(key), str):
            yield value


def _provider_error_code(error: dict[str, Any]) -> str:
    """Only the bound provider's typed error can reject its credential."""
    info = error.get("codexErrorInfo")
    if info == "unauthorized":
        return "unauthorized"
    if isinstance(info, dict) and any(
        isinstance(info.get(kind), dict) and info[kind].get("httpStatusCode") == 401
        for kind in ("httpConnectionFailed", "responseStreamConnectionFailed",
                     "responseStreamDisconnected", "responseTooManyFailedAttempts")
    ):
        return "unauthorized"
    if info == "usageLimitExceeded":
        return "usage_limit_exceeded"
    # Explicit personal quota evidence wins over coincident capacity words.
    messages = (value.lower() for value in _provider_messages(error))
    if any(phrase in message for message in messages for phrase in PERSONAL_QUOTA_PHRASES):
        return "usage_limit_exceeded"
    if info == "internalServerError":
        return "native_provider_transient"
    if isinstance(info, dict):
        for kind in ("httpConnectionFailed", "responseStreamConnectionFailed",
                     "responseStreamDisconnected", "responseTooManyFailedAttempts"):
            details = info.get(kind)
            if not isinstance(details, dict):
                continue
            status = details.get("httpStatusCode")
            if status == 400:
                return "invalid_request"
            if status == 403:
                return "permission_denied"
            if status == 404:
                return "not_found_error"
            if status == 429:
                return "rate_limit_exceeded"
            if status is None or isinstance(status, int) and (500 <= status < 600 or status == 408):
                return "native_provider_transient"
    return {"usageLimitExceeded": "usage_limit_exceeded", "rateLimitExceeded": "rate_limit_exceeded",
            "serverOverloaded": "server_overloaded"}.get(info if isinstance(info, str) else "", "native_turn_failed")


def _mcp_conflict(keys: list[str]) -> NativeProtocolError:
    return NativeProtocolError(
        f"Codex native MCP configuration conflicts with Octopus injection: {', '.join(keys)}. "
        "Rename or remove the conflicting native mcp_servers entry in the credential home or project config, "
        "then retry. Octopus does not rewrite native configuration."
    )


def _check_mcp_layers(reply: dict[str, Any], overrides: list[str]) -> None:
    # Inspect only residual fields that change the injected transport, identity
    # or tool set. Native lifecycle policy (for example timeouts) stays native.
    # Reuse rendered invocation paths; arrays replace and tables merge.
    paths = {value.partition("=")[0] for value in overrides if value != "-c"}
    namespaces = {path.split(".")[1] for path in paths}
    effect_fields = {
        "command", "args", "cwd", "url", "environment_id", "env", "env_vars",
        "bearer_token", "bearer_token_env_var", "http_headers", "env_http_headers",
        "http_headers_helper", "oauth", "enabled", "enabled_tools", "disabled_tools",
    }
    neutral = {"enabled": True, "environment_id": "local", "env_vars": [], "disabled_tools": []}
    effective = reply.get("config", {}).get("mcp_servers", {})

    def leaves(value: Any, prefix: str):
        if isinstance(value, dict):
            for key, nested in value.items():
                yield from leaves(nested, f"{prefix}.{key}")
        else:
            yield prefix

    conflicts = set()
    for layer in reply.get("layers") or []:
        if layer.get("disabledReason") or layer.get("name", {}).get("type") == "sessionFlags":
            continue
        entries = layer.get("config", {}).get("mcp_servers", {})
        for key in namespaces & entries.keys():
            for field, value in entries[key].items():
                if field not in effect_fields:
                    continue
                current = effective.get(key, {}).get(field, value)
                if field in neutral and current == neutral[field]:
                    continue
                for path in leaves(value, f"mcp_servers.{key}.{field}"):
                    if not any(path == override or path.startswith(override + ".") for override in paths):
                        conflicts.add(path)
    if conflicts:
        raise _mcp_conflict(sorted(conflicts))


async def initialize_connection(io: DriverHost, scope: BusinessInputScope, working_dir: str,
                                request: Callable[..., Awaitable[dict[str, Any]]],
                                mcp_overrides: list[str] | None = None) -> dict[str, Any]:
    """Shared native handshake and required configuration, without turn state."""
    await request("initialize", {"clientInfo": {"name": "octopus", "version": "1"},
                                  "capabilities": {"experimentalApi": True}})
    async with codex_rpc.rpc_budget() as check:
        await io.write_active_control(scope, b'{"method":"initialized"}\n', verify=check)
    try:
        reply = await request("config/read", {"includeLayers": True, "cwd": working_dir})
    except NativeRpcError as error:
        selected = {value.partition("=")[0].split(".")[1] for value in mcp_overrides or [] if value != "-c"}
        conflicts = selected & set(re.findall(r"mcp_servers\.([\w-]+)", json.dumps(error.error)))
        if conflicts:
            raise _mcp_conflict([f"mcp_servers.{key}" for key in sorted(conflicts)]) from error
        raise
    _check_mcp_layers(reply, mcp_overrides or [])
    config = reply["config"]
    for key, expected in _REQUIRED_FEATURES.items():
        actual: Any = config
        for part in key.split("."):
            actual = actual.get(part) if isinstance(actual, dict) else None
        if actual is not expected:
            raise NativeProtocolError(f"Codex required configuration mismatch: {key}")
    reminder = (config.get("features") or {}).get("current_time_reminder")
    if (isinstance(reminder, dict) and reminder.get("enabled") is True
            and reminder.get("clock_source") == "external"):
        raise NativeProtocolError("Codex external current-time reminders require currentTime/read, which is not supported")
    return config


@dataclass(frozen=True)
class _TurnTarget:
    thread_id: str
    turn_id: str


@dataclass(frozen=True)
class _Question:
    ref: NativeQuestionRef
    request: NativeRequest
    # Only changed labels need a reverse mapping, scoped to this server request.
    original_labels: dict[tuple[str, str], str]

    def selection(self, question_id: str, answer: dict[str, Any]) -> list[str]:
        if answer.get("text"):
            return [answer["text"]]
        return [self.original_labels.get((question_id, option["label"]), option["label"])
                for option in answer["selected"]]


class AppServerDriver(RunDriver):
    input_in_argv = False
    retire_on_incomplete_write = True
    multiplexed = True
    accepts_retirement_requests = True
    stdout_line_limit_bytes = NATIVE_LINE_BYTES

    def __init__(self, profile: RuntimeProfile) -> None:
        super().__init__(profile)
        self._io: DriverHost | None = None
        self._scope: BusinessInputScope | None = None
        self._recorder: NativeInputRecorder | None = None
        self._rpc = RpcConnection()
        self._input: CodexNativeInputEvidence | None = None
        self._buffer: list[tuple[dict[str, Any], NativeRequest | None]] = []
        self._buffer_bytes = 0
        self._terminal: str | None = None
        self._interrupt_target: tuple[str, str] | None = None
        self._interrupt_acknowledged = False
        self._terminal_error: dict[str, Any] | None = None
        self._summary_finals: dict[str, str] = {}
        # Retain original evidence after a waiter times out or is cancelled;
        # a late ACK can still settle only that input on this connection.
        self._steers: dict[str, CodexNativeInputEvidence] = {}
        self._questions: dict[str | int, _Question] = {}
        self._proof_tail: asyncio.Task[None] | None = None
        self._proofs: set[asyncio.Task[None]] = set()
        self._output: CodexNativeOutput | None = None
        # Display-only hints can precede the root acknowledgment. They must
        # never compete with unbound execution frames for buffer capacity.
        self._child_roles: dict[tuple[str, str], str] = {}
        self._items: dict[tuple[str, str, str], ItemObservation] = {}
        self._foreign_child_reported = False
        self._items_changed = asyncio.Event()
        self._started_turns: set[tuple[str, str]] = set()
        self._metrics: dict[str, CodexActivityObserver] = {}
        self._metrics_env: dict[str, str] = {}
        self._metrics_started = time.time()
        self._prepared_at: float | None = None
        self._submitted_at: float | None = None
        self._accepted_at: float | None = None
        self._first_output_at: float | None = None
        self._terminal_at: float | None = None
        self._steer_started: dict[str, float] = {}
        self._metrics_capacity_drops = 0
        self._pending_measurements: list[tuple[HarnessEvent, int]] = []
        self._pending_measurement_bytes = 0
        self._preparation_mode = "not_started"
        self._controls: tuple[str, str | None, str] | None = None
        self._context_seq = 0
        # Candidates belong to one observed compaction interval. They become
        # visible only with that item's verified installation boundary.
        self._context_items: dict[str, ContextObservation | None] = {}
        self._context_signature: str | None = None
        self._context_model_ambiguous = False
        self._compacted_items: set[str] = set()
        # Only committed root evidence releases compact's startup wait. The
        # original RPC acknowledgment remains a separate durable fact.
        self._compact_root_proven = asyncio.Event()
        self._input_history_path: str | None = None
        self._input_history_prompt: str | None = None

    def installed_input_history(self, *, should_stop: Callable[[], bool] | None = None) -> str | None:
        from .input_history import codex_input_installed
        evidence = self._input
        if (evidence is not None and evidence.kind == "start" and evidence.thread_id and evidence.turn_id
                and self._input_history_path is not None and self._input_history_prompt is not None
                and codex_input_installed(self._input_history_path, evidence.thread_id,
                                          evidence.turn_id, self._input_history_prompt,
                                          should_stop=should_stop)):
            return evidence.thread_id
        return None

    def continue_configuration(self, previous: RunDriver) -> None:
        if not isinstance(previous, AppServerDriver):
            raise ValueError("Native recovery cannot change its transport")
        self._controls = previous._controls

    def _save_proof(self, evidence: CodexNativeInputEvidence, completed: Callable[[], None]) -> None:
        io, record = self._io, self._recorder
        assert io is not None and record is not None
        if len(self._proofs) >= 256:
            raise NativeProtocolError("Native input proof handoff exceeded capacity")
        previous = self._proof_tail

        async def save() -> None:
            try:
                if previous is not None:
                    await previous
                await record(evidence)
                completed()
            except Exception as error:
                io.fail_stream("native_input_recording_failed", error)
                protected = self._protected_rpc_proofs()
                if evidence.rpc_id is not None:
                    protected.discard(evidence.rpc_id)
                self._rpc.reject_all(error, exclude=protected)

        task = self._proof_tail = asyncio.create_task(save(), name="native-input-proof")
        self._proofs.add(task)
        task.add_done_callback(self._proofs.discard)

    async def finish_observations(self) -> None:
        if self._proof_tail is not None:
            await asyncio.shield(self._proof_tail)

    async def close_observations(self, *, retired: bool) -> None:
        complete = True
        deadline = asyncio.get_running_loop().time() + _METRICS_CLOSE_GRACE

        async def finish(observer: CodexActivityObserver) -> None:
            nonlocal complete
            try:
                await observer.drain_observations()
            except Exception as error:
                complete = False
                logger.warning("Native response metadata drain failed\n%s",
                               self._io.format_exception(error) if self._io else type(error).__name__)
        try:
            async with asyncio.timeout_at(deadline):
                await asyncio.gather(*(finish(observer) for observer in self._metrics.values()))
        except TimeoutError:
            complete = False
            logger.warning("Native response metadata reached its finite collection deadline")
        finally:
            for observer in self._metrics.values():
                observer.invalidate()
                try:
                    source_closed = await observer.close(deadline=deadline)
                    complete &= source_closed
                    if source_closed:
                        self._observe_measurements(observer.finish_metrics())
                except Exception as error:
                    complete = False
                    logger.warning("Native supplementary observer close failed\n%s",
                                   self._io.format_exception(error) if self._io else type(error).__name__)
        if self._io is None or self._input is None:
            self._metrics.clear()
            self._metrics_env.clear()
            return
        self._flush_measurements(final=True)
        now = time.monotonic()
        started, closed = self._io.started_at, self._io.admission_closed_at

        def elapsed(start: float | None, end: float | None) -> float | None:
            return round(max(0, end - start) * 1000, 3) if start is not None and end is not None else None

        self._io.record_measurement(HarnessEvent(type="model_measurement", raw={
            "kind": "codex_run", "transport": "app-server", "root_thread_id": self._input.thread_id,
            "root_turn_id": self._input.turn_id, "root_turns": int(self._input.turn_id is not None),
            "child_turns": self._output.child_turn_count if self._output is not None else 0,
            "input_state": self._input.state, "native_status": self._terminal,
            "resource_state": "proven" if retired else "failed", "end_reason": self._io.native_end_reason,
            "host_ms": elapsed(started, now), "preparation_ms": elapsed(started, self._prepared_at),
            "spawn_ms": elapsed(started, self._io.spawned_at), "preparation_mode": self._preparation_mode,
            "start_ack_ms": elapsed(self._submitted_at, self._accepted_at),
            "first_output_ms": elapsed(self._submitted_at, self._first_output_at),
            "root_active_ms": elapsed(self._submitted_at, self._terminal_at or closed),
            "retirement_ms": elapsed(closed, now), "metrics_threads": len(self._metrics),
            "metrics_unavailable": sum(observer.metrics_status != "verified" for observer in self._metrics.values()),
            "metrics_capacity_drops": self._metrics_capacity_drops,
            "metrics_collection_complete": complete,
            "retirement_phases": self._io.retirement_phases,
        }), request_id=self._input.input_id, attempt_id=self._input.attempt_id, include_attempt_clock=True)
        self._metrics.clear()
        self._metrics_env.clear()

    def _observe_measurements(self, events: list[HarnessEvent]) -> None:
        assert self._io is not None and self._input is not None
        for event in events:
            assert event.raw is not None
            event.raw["transport"] = "app-server"
            scope = self._measurement_scope(event)
            if scope is not None:
                self._publish_measurement(event, scope)
                continue
            # Rollout persistence can precede the corresponding typed turn.
            # This disposable join buffer never accepts work or delays business
            # output. Unassociated measurements become diagnostic only when the
            # original finite collection ends; capacity loss stays explicit.
            metadata = (event.raw, vars(event.measurement)) if event.measurement is not None else event.raw
            size = len(evidence_bytes(json.dumps(metadata, ensure_ascii=False)))
            if (len(self._pending_measurements) >= _METRICS_PENDING_COUNT
                    or self._pending_measurement_bytes + size > _METRICS_PENDING_BYTES):
                self._metrics_capacity_drops += 1
                continue
            self._pending_measurements.append((event, size))
            self._pending_measurement_bytes += size

    def _measurement_scope(self, event: HarnessEvent) -> str | None:
        assert self._input is not None and event.raw is not None
        thread, turn = event.raw.get("native_thread_id"), event.raw.get("native_turn_id")
        if self._input.turn_id is not None:
            if thread == self._input.thread_id:
                return "root" if turn == self._input.turn_id else "anomalous_root"
            if (self._output is not None and isinstance(thread, str) and isinstance(turn, str)
                    and self._output.contains_turn(thread, turn)):
                return "child"
        return None

    def _publish_measurement(self, event: HarnessEvent, scope: str) -> None:
        assert self._io is not None and self._input is not None and event.raw is not None
        event.raw.update(root_thread_id=self._input.thread_id, root_turn_id=self._input.turn_id, scope=scope)
        if event.measurement is not None:
            event.measurement = replace(event.measurement, scope=scope) if scope in {"root", "child"} else None
        self._io.record_measurement(event, request_id=self._input.input_id, attempt_id=self._input.attempt_id)

    def _flush_measurements(self, *, final: bool = False) -> None:
        pending, self._pending_measurements = self._pending_measurements, []
        self._pending_measurement_bytes = 0
        for event, size in pending:
            scope = self._measurement_scope(event)
            if scope is None and not final:
                self._pending_measurements.append((event, size))
                self._pending_measurement_bytes += size
            else:
                self._publish_measurement(event, scope or "unbound")

    def _metrics_observer(self, thread_id: str, *, path: str | None = None) -> CodexActivityObserver | None:
        if thread_id in self._metrics or len(self._metrics) >= 128:
            if thread_id not in self._metrics:
                self._metrics_capacity_drops += 1
            return self._metrics.get(thread_id)
        observer = CodexActivityObserver(
            self._metrics_env, native_thread_id=thread_id, rollout_path=path, started_at=self._metrics_started,
        )
        observer.set_event_handler(self._observe_measurements)
        self._metrics[thread_id] = observer
        return observer

    @property
    def reply_timeout(self) -> float:
        return min(super().reply_timeout, codex_rpc.RPC_TIMEOUT)

    def question_open(self, ref: NativeQuestionRef) -> bool:
        question = self._questions.get(ref.server_request_id)
        return (not self._terminal and ref.connection_generation == self._rpc.generation
                and question is not None and question.ref == ref)

    def question_sent(self, ref: NativeQuestionRef) -> None:
        self._questions.pop(ref.server_request_id, None)

    async def answer_question(self, io: DriverHost, ref: NativeQuestionRef,
                              answers: list[dict[str, Any]] | None) -> None:
        if not self.question_open(ref):
            return
        question = self._questions[ref.server_request_id]
        result = {"answers": {} if answers is None else {
            question_id: {"answers": question.selection(question_id, answer)}
            for question_id, answer in zip(ref.question_ids, answers, strict=True)}}
        frame = {"id": ref.server_request_id, "result": result}
        await io.write_question(question.request, (json.dumps(frame) + "\n").encode(), ref)

    def _question(self, obj: dict[str, Any], request: NativeRequest) -> ParseOutput:
        assert self._input is not None and self._io is not None
        params = obj.get("params") or {}
        if (params.get("threadId") != self._input.thread_id or params.get("turnId") != self._input.turn_id
                or not isinstance(params.get("itemId"), str)):
            raise NativeProtocolError("Native user question does not belong to the accepted root")
        identifier = request.request_id
        if len(self._questions) >= 64:
            raise NativeProtocolError("Outstanding native questions exceeded capacity")
        questions = params["questions"]
        if (not isinstance(questions, list) or not questions
                or not isinstance(params.get("isBlocking"), bool)
                or any(not isinstance(question, dict) or not isinstance(question.get("id"), str)
                       or not isinstance(question.get("question"), str) for question in questions)
                or len({question["id"] for question in questions}) != len(questions)):
            raise NativeProtocolError("Malformed native question form")
        ref = NativeQuestionRef(uuid.uuid4().hex, self._rpc.generation, identifier, self._input.input_id,
            self._input.attempt_id, params["threadId"], params["turnId"], params["itemId"],
            tuple(question["id"] for question in questions), params["isBlocking"])
        original_labels: dict[tuple[str, str], str] = {}
        shown = list(questions)
        for position, question in enumerate(questions):
            options = question.get("options")
            if not isinstance(options, list):
                continue
            labels = {option["label"] for option in options
                      if isinstance(option, dict) and isinstance(option.get("label"), str)}
            for index, option in enumerate(options):
                if not isinstance(option, dict) or not isinstance(label := option.get("label"), str):
                    continue
                public = unique_display_label(label, index, labels)
                if public != label:
                    labels.add(public)
                    original_labels[question["id"], public] = label
                    if shown[position] is question:
                        shown[position] = {**question, "options": list(options)}
                    shown[position]["options"][index] = {**option, "label": public}
        self._questions[identifier] = _Question(ref, request, original_labels)
        self._io.offer_question(HarnessEvent(type="question_request", tool_use_id=ref.question_id,
            tool_input={"questions": shown}, native_question=ref, raw=obj))
        return ParseOutput()

    @property
    def active_turn(self) -> ActiveTurnRef | None:
        return None if self._terminal else self.observed_root

    @property
    def active_input_target(self) -> InputTarget | None:
        root = self.active_turn
        if root is None or self._input is None:
            return None
        return InputTarget(self._input.input_id, root.attempt_id, root.connection_generation,
                           _TurnTarget(root.thread_id, root.turn_id), "active_turn_checked")

    @property
    def observed_root(self) -> ActiveTurnRef | None:
        evidence = self._input
        if evidence is None or evidence.state != "accepted" or evidence.turn_id is None:
            return None
        assert evidence.thread_id and evidence.turn_id
        return ActiveTurnRef(self._rpc.generation, evidence.attempt_id, evidence.thread_id, evidence.turn_id)

    def mcp_question_cleanup_target(self, identity: dict[str, Any], attempt_id: str) -> QuestionCleanupTarget | None:
        root = self.active_turn
        metadata = identity.get("metadata")
        if (root is None or root.attempt_id != attempt_id or not isinstance(metadata, dict)
                or (identity.get("server"), identity.get("tool")) != ("ask", "user")):
            return None
        turn, call_id = metadata.get("x-codex-turn-metadata"), metadata.get("callId")
        if (not isinstance(turn, dict) or not isinstance(call_id, str) or not call_id
                or (metadata.get("threadId"), turn.get("thread_id"), turn.get("turn_id"))
                    != (root.thread_id, root.thread_id, root.turn_id)):
            return None
        return QuestionCleanupTarget(root.thread_id, root.turn_id, call_id, "mcpToolCall", "ask", "user")

    def mcp_question_cleanup_gaps(self, location: dict[str, Any]) -> tuple[QuestionCleanupTarget, ...]:
        missing = location.get("missing_items")
        root = self.observed_root
        if (root is None or location.get("kind") != "native_collection_incomplete"
                or location.get("origin") != "required_items" or not isinstance(missing, list) or not missing
                or location.get("missing_total") != len(missing)
                or (location.get("root_thread_id"), location.get("root_turn_id")) != (root.thread_id, root.turn_id)):
            return ()
        gaps = []
        for item in missing:
            if (not isinstance(item, dict) or (item.get("thread_id"), item.get("turn_id")) != (root.thread_id, root.turn_id)
                    or (item.get("type"), item.get("server"), item.get("tool")) != ("mcpToolCall", "ask", "user")
                    or not isinstance(identifier := item.get("item_id"), str) or not identifier):
                return ()
            gaps.append(QuestionCleanupTarget(root.thread_id, root.turn_id, identifier, "mcpToolCall", "ask", "user"))
        return tuple(gaps)

    @property
    def native_terminal_status(self) -> str | None:
        return self._terminal

    @property
    def steering_open(self) -> bool:
        return self._input is not None and self._input.kind != "compact" and self.active_turn is not None

    @property
    def compact_result(self) -> CompactResult:
        evidence = self._input
        return CompactResult(
            effect="applied" if self._compacted_items else "not_applied"
                if evidence is None or evidence.state in {"not_sent", "rejected"} else "unknown",
            connection_generation=evidence.connection_generation if evidence else None,
            thread_id=evidence.thread_id if evidence else None, turn_id=evidence.turn_id if evidence else None,
            item_ids=[display_identifier(item) for item in sorted(self._compacted_items)])

    async def steer(self, io: DriverHost, text: str, *, input_id: str | None,
                    target: InputTarget | None) -> InputDispatch:
        scope, record = self._scope, self._recorder
        if (target is None or not isinstance(target.provider, _TurnTarget)
                or self.active_input_target != target or input_id is None or scope is None or record is None
                or io.admission_closed_at is not None):
            raise SteerNotAccepted("The original native target is not active")

        def verify_target() -> None:
            check()
            if self.active_input_target != target:
                raise SteerNotAccepted("The original native target is closed")

        provider = target.provider
        try:
            request = self._rpc.request("turn/steer", {"threadId": provider.thread_id,
                "expectedTurnId": provider.turn_id, "input": [{"type": "text", "text": text}],
                "clientUserMessageId": input_id})
        except ValueError as error:
            raise SteerNotAccepted(str(error)) from error
        identifier = request.identifier
        with request:
            evidence = CodexNativeInputEvidence(input_id=input_id, attempt_id=target.attempt_id, kind="steer",
                connection_generation=target.connection_generation, thread_id=provider.thread_id, target_turn_id=provider.turn_id)
            writing = False
            try:
                await record(evidence)
                evidence = evidence.model_copy(update={"rpc_id": identifier, "state": "unknown"})
                await record(evidence)
                self._steers[identifier] = evidence
                self._steer_started[identifier] = time.monotonic()
                async with codex_rpc.rpc_budget() as check:
                    writing = True
                    try:
                        await io.write_steering_input(scope, request.data, verify=verify_target)
                    except ConnectionError:
                        # A matching reply can own a proof before drain finishes.
                        if identifier not in self._protected_rpc_proofs():
                            raise
                    await request.response
                return InputDispatch(input_id, identifier, "accepted")
            except (SteerNotAccepted, asyncio.CancelledError, TimeoutError) as error:
                if not writing or isinstance(error, SteerNotAccepted):
                    # Only this pre-write boundary can prove no bytes escaped.
                    known = self._steers.get(identifier)
                    if evidence.state == "unknown" and (known is None or known.state != "rejected"):
                        rejected = evidence.model_copy(update={"state": "rejected"})
                        await record(rejected)
                        self._steers[identifier] = rejected
                    raise SteerNotAccepted("Native input was not accepted",
                        submitted=isinstance(error, SteerNotAccepted) and error.submitted) from error
                raise
            finally:
                known = self._steers.get(identifier)
                if known is not None and known.state in {"accepted", "rejected"}:
                    self._steers.pop(identifier)
                    self._steer_started.pop(identifier, None)

    def _accept_steer(self, identifier: str, evidence: CodexNativeInputEvidence, source: str) -> None:
        assert self._io is not None and self._input is not None
        if evidence.state != "accepted":
            began = self._steer_started.pop(identifier, None)
            self._io.record_measurement(HarnessEvent(type="model_measurement",
                duration_ms=(time.monotonic() - began) * 1000 if began is not None else None,
                raw={"kind": "codex_steer", "input_id": evidence.input_id,
                     "native_thread_id": evidence.thread_id, "native_turn_id": evidence.target_turn_id,
                     "state": "accepted", "acceptance_source": source}),
                request_id=self._input.input_id, attempt_id=evidence.attempt_id)
            updated = CodexNativeInputEvidence.model_validate({**evidence.model_dump(), "state": "accepted",
                "turn_id": evidence.target_turn_id, "acceptance_source": source})
            self._steers[identifier] = updated

            def completed() -> None:
                self._rpc.resolve(identifier, {"turnId": evidence.target_turn_id})
                if not self._rpc.waiting(identifier):
                    self._steers.pop(identifier, None)

            self._save_proof(updated, completed)

    def build_argv(self, context: TurnContext) -> tuple[list[str], dict[str, Any]]:
        # Static saves and actual preparation check the known text payloads.
        # _request checks each complete envelope again before any write.
        _encode_frame("validation", "thread/start", {"developerInstructions": controller_message(context.system_prompt)})
        if context.operation == "message":
            # Unknown identities/defaults contribute only their minimum JSON
            # width here. This can reject known oversize input, never certify
            # feasibility; the real bound RPC must still encode its own bytes.
            _encode_frame("", "turn/start", turn_start_params(context.prompt, context.resume_id or "",
                self._input.input_id if self._input is not None else "", context.model or "", context.reasoning_effort or ""))
        if context.turn_instructions:
            _encode_frame("validation", "thread/inject_items", {"items": [{"type": "message", "role": "developer",
                "content": [{"type": "input_text", "text": turn_message(context.turn_instructions)}]}]})
        return super().build_argv(context)

    def validate_replay(self, context: TurnContext) -> None:
        # Codex 0.167.0 ThreadId serializes a UUID (36 ASCII bytes); original
        # product requests use uuid4().hex (32). RPC IDs have a fixed width.
        # Absent product model/effort remain unknown, rather than pretending
        # a home catalog resolves config/read's cwd-dependent layers.
        _encode_frame(codex_rpc.RPC_ID_PLACEHOLDER, "turn/start", turn_start_params(
            context.prompt, "00000000-0000-0000-0000-000000000000", "0" * 32,
            context.model or "", context.reasoning_effort or ""))
        _encode_frame(codex_rpc.RPC_ID_PLACEHOLDER, "thread/start", thread_start_params(
            context, context.model or "", context.reasoning_effort, context.service_tier or "default"))
        if context.turn_instructions:
            _encode_frame(codex_rpc.RPC_ID_PLACEHOLDER, "thread/inject_items", {
                "threadId": "00000000-0000-0000-0000-000000000000", "items": [{
                    "type": "message", "role": "developer", "content": [{
                        "type": "input_text", "text": turn_message(context.turn_instructions)}]}]})

    async def begin_input(self, io: DriverHost, resume_id: str | None, *, operation: Literal["message", "compact"]) -> None:
        self._io = io
        self._recorder = io.capture_input_recorder()
        self._metrics_started = time.time()
        self._preparation_mode = "resume" if resume_id else "new"
        request_id, attempt_id = io.input_identity
        self._input = CodexNativeInputEvidence(input_id=request_id, attempt_id=attempt_id, thread_id=resume_id,
                                          kind="compact" if operation == "compact" else "start",
                                          connection_generation=self._rpc.generation)
        await self._record()

    def bind_launch(self, context: TurnContext, env: dict[str, str]) -> tuple[str, ...]:
        home = env.get("CODEX_HOME") or str(Path(env.get("HOME") or Path.home()) / ".codex")
        self._metrics_env = {"CODEX_HOME": str(Path(context.working_dir) / home)}
        return super().bind_launch(context, env)

    async def _model_metadata(self, model: str | None) -> dict[str, Any]:
        """Resolve the current native default or capability across catalog pages."""
        matches = [item async for item in codex_rpc.list_models(self._request)
                   if (item["model"] == model if model is not None else item.get("isDefault"))]
        if len(matches) != 1:
            raise NativeProtocolError("Codex did not identify one current model or default")
        return matches[0]

    async def _record(self, **changes: Any) -> None:
        assert self._input is not None and self._recorder is not None
        updated = CodexNativeInputEvidence.model_validate({**self._input.model_dump(), **changes})
        await self._recorder(updated)
        self._input = updated

    async def _request(self, method: str, params: dict[str, Any], *, business: bool = False,
                       controller_change: bool = False) -> dict[str, Any]:
        assert self._io is not None and self._scope is not None
        with self._rpc.request(method, params) as request:
            if business:
                await self._record(rpc_id=request.identifier, state="unknown")
                self._submitted_at = time.monotonic()
            elif controller_change:
                await self._record(controller="unknown")
            try:
                async with codex_rpc.rpc_budget() as check:
                    if business:
                        await self._io.write_business_input(self._scope, request.data, verify=check)
                    else:
                        await self._io.write_active_control(self._scope, request.data, verify=check)
                    if business and self._input is not None and self._input.kind == "compact":
                        return await self._wait_compact_start(request.response)
                    return await request.response
            except (Exception, asyncio.CancelledError) as error:
                if business and not self._io.input_may_have_run:
                    if self._input is not None and self._input.state == "unknown":
                        await self._record(state="rejected")
                    if isinstance(error, TimeoutError):
                        raise NativeProtocolError("Native input timed out before writing") from error
                elif business and isinstance(error, TimeoutError):
                    raise NativeProtocolError(
                        "Native input acceptance is unknown; no input will be replayed. "
                        f"Unbound native observations: {self._unbound_diagnostic()}"
                    ) from error
                raise

    async def _wait_compact_start(self, response: asyncio.Future[dict[str, Any]]) -> dict[str, Any]:
        root = asyncio.create_task(self._compact_root_proven.wait(), name="compact-root-proof")
        try:
            await asyncio.wait((response, root), return_when=asyncio.FIRST_COMPLETED)
            return response.result() if response.done() else {}
        finally:
            root.cancel()
            await asyncio.gather(root, return_exceptions=True)

    async def start_input(self, io: DriverHost, context: TurnContext) -> None:
        await self._start(io, context)

    async def start_compact(self, io: DriverHost, context: TurnContext) -> None:
        if not context.resume_id or context.operation != "compact":
            raise ValueError("Compaction requires its exact original native history")
        await self._start(io, context)

    async def _start(self, io: DriverHost, context: TurnContext) -> None:
        assert self._input is not None
        request_id = self._input.input_id
        try:
            self._scope = io.capture_business_input()
            config = await initialize_connection(io, self._scope, context.working_dir, self._request, _mcp_config_args(context))
            controller = controller_message(context.system_prompt)
            # Null product overrides select this invocation's native defaults,
            # rather than the settings persisted in the resumed history.
            metadata = None
            model: str | None
            if self._controls is not None:
                model, effort, tier = self._controls
            else:
                model = context.model or config.get("model")
                if not model:
                    metadata = await self._model_metadata(None)
                    model = metadata.get("model")
                effort = context.reasoning_effort or config.get("model_reasoning_effort")
                tier = context.service_tier or "default"
            if not isinstance(model, str) or not model:
                raise NativeProtocolError("Codex current model could not be resolved")
            if tier == "fast":
                metadata = metadata or await self._model_metadata(model)
                if not any(item.get("id") == "priority" for item in metadata.get("serviceTiers", [])):
                    raise NativeProtocolError("Codex current model does not advertise Fast service")
            # A thread preparation refusal must not let the next attempt
            # resolve a different native default for this logical request.
            self._controls = model, effort, tier
            params = thread_start_params(context, model, effort, tier)
            prepared = await self._request("thread/resume" if context.resume_id else "thread/start", params)
            thread = prepared["thread"]
            thread_id = thread["id"]
            if not isinstance(thread_id, str) or not thread_id or context.resume_id and thread_id != context.resume_id:
                raise NativeProtocolError("Codex returned a different native history")
            if context.resume_id and (prepared.get("collaborationMode") or {}).get("mode") != "default":
                raise NativeProtocolError("Codex collaboration mode must be Default; incompatible or unknown history cannot run")
            if prepared.get("approvalPolicy") != "never" or prepared.get("sandbox", {}).get("type") != "dangerFullAccess":
                raise NativeProtocolError("Codex effective thread permissions differ from the request")
            if prepared.get("model") != model:
                raise NativeProtocolError("Codex effective model differs from the request")
            if effort is not None and prepared.get("reasoningEffort") != effort:
                raise NativeProtocolError("Codex effective reasoning effort differs from the request")
            if prepared.get("cwd") != context.working_dir:
                raise NativeProtocolError("Codex effective working directory differs from the request")
            if prepared.get("serviceTier") != ("priority" if tier == "fast" else tier):
                raise NativeProtocolError("Codex effective service tier differs from the request")
            await self._record(thread_id=thread_id)
            self._input_history_path = thread.get("path")
            self._input_history_prompt = context.prompt
            observer = self._metrics_observer(thread_id, path=thread.get("path"))
            if observer is not None:
                try:
                    async with asyncio.timeout(_METRICS_CLOSE_GRACE):
                        await observer.start()
                except TimeoutError:
                    observer.invalidate("metrics_preparation_cutoff")
                    await observer.close(deadline=asyncio.get_running_loop().time())
            await io.emit_event(HarnessEvent(type="session_started", session_id=thread_id))
            if context.resume_id and context.operation == "message":
                thread_path = thread.get("path")
                checkpoint = None
                if isinstance(thread_path, str) and thread_path:
                    deadline = asyncio.get_running_loop().time() + codex_rpc.RPC_TIMEOUT
                    if context.turn_deadline is not None:
                        deadline = min(deadline, context.turn_deadline)
                    checkpoint = await read_checkpoint(thread_path, thread_id,
                        home=Path(self._metrics_env["CODEX_HOME"]), deadline=deadline)
                if checkpoint != controller:
                    await self._request("thread/inject_items", {"threadId": thread_id, "items": [{
                        "type": "message", "role": "developer", "content": [{"type": "input_text", "text": controller}],
                    }]}, controller_change=True)
                    await self._record(controller="confirmed")
            if context.turn_instructions and context.operation == "message":
                await self._request("thread/inject_items", {"threadId": thread_id, "items": [{
                    "type": "message", "role": "developer", "content": [{"type": "input_text", "text": turn_message(context.turn_instructions)}],
                }]}, controller_change=True)
                await self._record(controller="confirmed")
        except Exception as error:
            io.retire()
            provider = error.provider_error if isinstance(error, NativeRpcError) else {}
            code = _provider_error_code(provider)
            if code == "unauthorized":
                # A preparation RPC can refuse this request, but has no bound
                # root provider evidence that could revoke the main login.
                code = "permission_denied"
            # The display diagnostic can include unrelated RPC data.
            failure = classify_failure(self.profile, _provider_messages(provider), code=code)
            raise HarnessPreparationError(str(error), failure=failure, error_code=
                "native_preparation_failed" if code == "native_turn_failed" else code) from error
        self._prepared_at = time.monotonic()
        if context.operation == "compact":
            await self._request("thread/compact/start", {"threadId": thread_id}, business=True)
            return
        await self._request("turn/start", turn_start_params(
            context.prompt, thread_id, request_id, model, effort), business=True)

    def _bind(self, turn_id: Any, source: str) -> ParseOutput:
        assert self._input is not None
        if not isinstance(turn_id, str) or not turn_id:
            raise NativeProtocolError("Native start acceptance has no turn identity")
        if self._input.turn_id is not None and self._input.turn_id != turn_id:
            raise NativeProtocolError("Conflicting accepted native root identities")
        if self._input.turn_id is None:
            self._accepted_at = time.monotonic()
            self._input = CodexNativeInputEvidence.model_validate({**self._input.model_dump(), "turn_id": turn_id,
                "state": "accepted", "acceptance_source": self._input.acceptance_source or source})

            def completed() -> None:
                assert self._input is not None
                if self._input.kind != "compact":
                    self._rpc.resolve(self._input.rpc_id or "", {"turn": {"id": turn_id}})
                else:
                    self._compact_root_proven.set()

            self._save_proof(self._input, completed)
            assert self._input.thread_id is not None
            self._output = CodexNativeOutput(self._input.input_id, self._input.attempt_id, self._input.thread_id,
                                             turn_id, roles=self._child_roles)
        # Start acceptance and stream integrity are independent. Resolve the
        # accepted start before interpreting its buffered output, so a later
        # malformed item fails through the stream without discarding partials.
        buffered, self._buffer = self._buffer, []
        self._buffer_bytes = 0
        output = ParseOutput(activity=False)
        for frame, request in buffered:
            try:
                if request is not None:
                    parsed = self._question(frame, request)
                elif frame["method"] == "serverRequest/resolved":
                    self._resolve_question(frame.get("params") or {})
                    parsed = ParseOutput()
                elif frame["method"] == "thread/tokenUsage/updated":
                    parsed = self._context_usage(frame.get("params") or {})
                elif frame["method"] == "model/rerouted":
                    parsed = self._context_rerouted(frame.get("params") or {})
                else:
                    parsed = self._event(frame)
            except Exception as error:
                failed = self._protocol_failure(frame, error)
                output.events.extend(failed.events)
                output.end_of_stream = True
                continue  # Preserve later parseable facts in this finite prefix.
            output.events.extend(parsed.events)
            if parsed.activity or (parsed.activity is None and parsed.events):
                output.activity = True
            output.end_of_stream |= parsed.end_of_stream
        self._flush_measurements()
        return output

    def _buffered_items(self, params: dict[str, Any]) -> Iterable[tuple[str, dict[str, Any]]]:
        for frame, _ in self._buffer:
            if frame["method"] not in {"item/started", "item/completed"}:
                continue
            origin = frame["params"]
            if (origin.get("threadId") == params["threadId"] and origin.get("turnId") == params["turnId"]
                    and origin["item"].get("id") == params["item"]["id"]):
                yield frame["method"], origin["item"]

    def receive(self, obj: dict[str, Any]) -> ParseOutput:
        try:
            if "method" not in obj and (not isinstance(obj.get("id"), str) or not valid_response(obj)):
                return self._receive(obj)
            if "method" in obj and not valid_method(obj):
                raise NativeProtocolError("Malformed native request or notification")
            try:
                obj = observation_frame(obj)
            except ValueError:
                # Media projection runs before ordinary item validation so
                # neither the correlation buffer nor logs retain inline bytes.
                if obj.get("method") in {"item/started", "item/completed"} and "id" not in obj:
                    params = obj["params"]
                    if params["item"].get("type") == "agentMessage":
                        raise
                    key = params["threadId"], params["turnId"], params["item"]["id"]
                    previous = self._items.get(key)
                    if previous and previous.can_isolate(params["item"]):
                        self._ignore_item(previous, "invalid projection")
                        return ParseOutput(activity=False)
                    if any(self._buffered_items(params)):
                        # Preserve only the address of the unreadable payload.
                        # Ordered replay decides whether the earlier frame
                        # actually established a usable item at this address.
                        self._buffer_frame({"method": obj["method"], "params": {
                            "threadId": key[0], "turnId": key[1], "item": {"id": key[2]}}})
                        return ParseOutput(activity=False)
                raise
            params = obj.get("params") or {}
            if (self._input is not None and obj.get("method") == "turn/started"
                    and isinstance(params.get("threadId"), str)):
                # Capture declared execution consumption before strict binding
                # rejects it. This read-only source never accepts that turn or
                # grants it a tool/input capability; unknown ancestry stays
                # diagnostic, outside normal response aggregates.
                observer = self._metrics_observer(params["threadId"])
                if observer is not None:
                    observer.start_live()
            return self._receive(obj)
        except Exception as error:
            return self._protocol_failure(diagnostic_frame(obj), error)

    def _diagnostic_copy(self, obj: dict[str, Any]) -> dict[str, Any]:
        # Escaped JSON spellings no longer match the Run's original values.
        assert self._io is not None
        return self._io.format_provider_error(obj)

    def _protocol_failure(self, obj: dict[str, Any], error: Exception) -> ParseOutput:
        assert self._io is not None
        frame = json.dumps(self._diagnostic_copy(obj))
        # An exception can repeat a raw method or turn id. Keep each context
        # on its own line so a header in the exception cannot hide the frame.
        detail = f"{error}\nnative frame: {frame}"
        if self._input is not None and self._input.state == "unknown":
            detail += f"\nunbound observations: {self._unbound_diagnostic()}"
        detail = self._diagnostic_copy({"detail": detail})["detail"]
        self._rpc.reject_all(NativeProtocolError(detail), exclude=self._protected_rpc_proofs())
        self._io.note_protocol_issue("fatal_protocol_error", frame, error=error)
        self._io.fail_stream("native_protocol_failed", detail)
        return ParseOutput(activity=False)

    def _protected_rpc_proofs(self) -> set[str]:
        # An already correlated ACK or refusal owns its waiter until commit.
        protected = {identifier for identifier, proof in self._steers.items() if proof.state in {"accepted", "rejected"}}
        if self._input is not None and self._input.rpc_id and self._input.state in {"accepted", "rejected"}:
            protected.add(self._input.rpc_id)
        return protected

    def _server_request(self, obj: dict[str, Any], identifier: Any) -> ParseOutput:
        assert self._io is not None and self._input is not None
        method = obj["method"]
        connection = self._io.connection
        if connection is None:
            return ParseOutput(activity=False)
        thread = (obj.get("params") or {}).get("threadId")
        request = self._io.register_native_request(connection, identifier,
            origin=thread if isinstance(thread, str) else None, fingerprint=codex_rpc.frame_fingerprint(obj))
        if request is None:
            return ParseOutput(activity=False)

        ordinary_replies_open = not self._terminal and self._io.admission_closed_at is None
        if method == "item/tool/requestUserInput":
            if not ordinary_replies_open:
                return ParseOutput(activity=False)
            if self._input.turn_id:
                return self._question(obj, request)
            self._buffer_frame(obj, request)
            return ParseOutput()
        denied: dict[str, Any] | None = None
        if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            denied = {"decision": "decline"}
        elif method == "item/permissions/requestApproval":
            denied = {"permissions": {}, "scope": "turn"}
        elif method == "mcpServer/elicitation/request":
            denied = {"action": "decline"}
        elif method in {"execCommandApproval", "applyPatchApproval"}:
            denied = {"decision": "denied"}
        elif method == "item/tool/call":
            denied = {"success": False, "contentItems": [{"type": "inputText",
                "text": "No dynamic tool is registered for this request"}]}
        if denied is not None:
            self._io.queue_native_reply(request, (json.dumps({"id": identifier, "result": denied}) + "\n").encode(),
                                        terminal=True)
            return ParseOutput()
        if not ordinary_replies_open:
            return ParseOutput(activity=False)
        self._io.queue_native_reply(request, (json.dumps({"id": identifier, "error": {
            "code": -32601, "message": "This native request is not supported by the selected transport"}}) + "\n").encode(),
            terminal=True)
        raise NativeProtocolError(f"Unsupported native request: {method}")

    def _receive(self, obj: dict[str, Any]) -> ParseOutput:
        assert self._input is not None
        identifier = obj.get("id")
        if "method" not in obj:
            if not isinstance(identifier, str):
                return ParseOutput()  # This connection issues only string RPC ids.
            if not valid_response(obj):
                if identifier not in self._protected_rpc_proofs():
                    self._rpc.receive(obj, format_error=self._diagnostic_copy)
                return ParseOutput(activity=False)
            if identifier == _INTERRUPT_RPC_ID:
                if self._interrupt_target is not None:
                    # A rejected interrupt and an independently interrupted
                    # root are separate native facts. Never bind the latter
                    # to a control request that the backend rejected.
                    if "error" in obj:
                        self._interrupt_target = None
                        self._interrupt_acknowledged = False
                    elif isinstance(obj.get("result"), dict):
                        self._interrupt_acknowledged = True
                return ParseOutput(activity=False)
            waiting = self._rpc.waiting(identifier)
            steer = self._steers.get(identifier)
            if steer is not None:
                assert isinstance(identifier, str)
                if "error" in obj:
                    if obj["error"].get("code") != -32600:
                        # The pinned server uses InvalidRequest for explicit
                        # NotSubmitted reasons. A generic internal failure
                        # does not prove that no input was accepted.
                        self._rpc.reject(identifier, NativeProtocolError(json.dumps(self._diagnostic_copy(obj["error"]))))
                        return ParseOutput()
                    updated = steer.model_copy(update={"state": "rejected"})
                    assert self._io is not None
                    self._steers[identifier] = updated

                    def rejected() -> None:
                        self._rpc.reject(identifier, SteerNotAccepted(json.dumps(self._diagnostic_copy(obj["error"])), submitted=True))

                    self._save_proof(updated, rejected)
                else:
                    turn_id = obj["result"].get("turnId")
                    if turn_id != steer.target_turn_id:
                        raise NativeProtocolError("Native steer response does not name its original root")
                    self._accept_steer(identifier, steer, "steer_response")
                return ParseOutput()
            if not waiting and identifier != self._input.rpc_id:
                return ParseOutput()
            output = ParseOutput()
            if "error" in obj:
                if identifier == self._input.rpc_id and self._input.kind == "compact" and self._input.state == "accepted":
                    raise NativeProtocolError("Native compaction RPC failed after execution was observed: "
                                              + json.dumps(self._diagnostic_copy(obj["error"])))
                if (identifier == self._input.rpc_id and self._input.state != "accepted"
                        and obj["error"].get("code") in (-32600, -32602)):
                    self._input = self._input.model_copy(update={"state": "rejected"})

                    def rejected_start() -> None:
                        self._rpc.reject(identifier, NativeProtocolError(json.dumps(self._diagnostic_copy(obj["error"]))))

                    self._save_proof(self._input, rejected_start)
                else:
                    self._rpc.receive(obj, format_error=self._diagnostic_copy)
            else:
                result = obj["result"]
                if identifier == self._input.rpc_id:
                    if self._input.kind == "compact":
                        if result != {}:
                            raise NativeProtocolError("Malformed native compact acknowledgment")
                        self._input = CodexNativeInputEvidence.model_validate({**self._input.model_dump(),
                            "state": "accepted", "acknowledged": True,
                            "acceptance_source": self._input.acceptance_source or "compact_response"})

                        def compact_ack() -> None:
                            self._rpc.resolve(identifier, {})

                        self._save_proof(self._input, compact_ack)
                    else:
                        output = self._bind(result.get("turn", {}).get("id"), "start_response")
                else:
                    self._rpc.receive(obj, format_error=self._diagnostic_copy)
            return output
        if "id" in obj:
            return self._server_request(obj, identifier)
        params = obj.get("params") or {}
        if obj["method"] == "thread/started":
            thread = params.get("thread")
            if isinstance(thread, dict) and self._input.rpc_id is not None:
                child, parent, role = thread.get("id"), thread.get("parentThreadId"), thread.get("agentRole")
                if (isinstance(child, str) and isinstance(parent, str) and isinstance(role, str)
                        and all(len(v) <= 256 and v.strip() for v in (child, parent, role))
                        and child not in (self._input.thread_id, parent) and (child, parent) not in self._child_roles
                        and len(self._child_roles) < 4096):
                    self._child_roles[child, parent] = role.strip()
                    if self._output is not None:
                        return ParseOutput(events=self._output.refresh_role(child, parent), activity=False)
            return ParseOutput(activity=False)
        if obj["method"] == "model/rerouted":
            if self._input.rpc_id is not None and not self._input.turn_id and params.get("threadId") == self._input.thread_id:
                self._buffer_frame(obj)
                return ParseOutput(activity=False)
            return self._context_rerouted(params)
        if obj["method"] == "thread/tokenUsage/updated":
            self._usage_snapshot(params)
            if (self._input.rpc_id is not None and not self._input.turn_id
                    and params.get("threadId") == self._input.thread_id):
                self._buffer_frame(obj)
                return ParseOutput(activity=False)
            return self._context_usage(params)
        if obj["method"] == "serverRequest/resolved":
            assert self._io is not None
            thread, request_id = params.get("threadId"), params.get("requestId")
            connection = self._io.connection
            if (connection is not None and isinstance(thread, str) and isinstance(request_id, (str, int))
                    and not isinstance(request_id, bool)):
                self._io.resolve_native_request(connection, request_id, origin=thread)
            if not self._input.turn_id:
                self._buffer_frame(obj)
            else:
                self._resolve_question(params)
            return ParseOutput()
        if obj["method"] not in _OUTPUT_NOTIFICATIONS:
            return ParseOutput(activity=False)
        if obj["method"] == "error" and params.get("willRetry") is True:
            # Invalid retry notices must not consume pre-ACK buffer space
            # or become activity once the turn is bound.
            error = params.get("error")
            if not isinstance(error, dict) or not isinstance(error.get("message"), str):
                return ParseOutput(activity=False)
        if obj["method"] == "turn/started" and self._input.rpc_id is None:
            raise NativeProtocolError("Native root began before this input was submitted")
        if not self._input.turn_id:
            if obj["method"] in _DELTA_KINDS and params.get("delta") == "":
                return ParseOutput(activity=False)
            item = params.get("item") or {}
            proof = (params.get("threadId") == self._input.thread_id and obj["method"] == "item/completed"
                     and item.get("type") == "userMessage" and item.get("clientId") == self._input.input_id)
            if proof:
                validate_item(item)
                # Start proof precedes replay. A collision must wait for an
                # independent ACK or a different valid input item.
                for stage, prior in self._buffered_items(params):
                    if (prior.get("type") != "userMessage" or prior.get("clientId") not in (None, item["clientId"])
                            or stage == "item/completed" and item_fingerprint(prior) != item_fingerprint(item)):
                        proof = False
                        break
            self._buffer_frame(obj)
            if (self._input.kind == "compact" and self._input.rpc_id is not None
                    and params.get("threadId") == self._input.thread_id and obj["method"] == "turn/started"):
                return self._bind((params.get("turn") or {}).get("id"), "compact_started")
            if proof:
                return self._bind(params.get("turnId"), "user_message")
            return ParseOutput()
        return self._event(obj)

    def _usage_snapshot(self, params: dict[str, Any]) -> None:
        assert self._input is not None and self._io is not None
        thread, turn, usage = params.get("threadId"), params.get("turnId"), params.get("tokenUsage")
        if not isinstance(thread, str) or not isinstance(turn, str) or not isinstance(usage, dict):
            return
        total = usage.get("total")
        if not isinstance(total, dict):
            return
        detail: dict[str, Any] = {"kind": "codex_native_usage", "native_thread_id": thread,
            "native_turn_id": turn, "source": "provider_cumulative_snapshot",
            "historical": self._input.rpc_id is None or thread == self._input.thread_id
                and turn != self._input.turn_id and (thread, turn) not in self._started_turns}
        for source, target in (("inputTokens", "input_tokens"), ("cachedInputTokens", "cached_input_tokens"),
                ("outputTokens", "output_tokens"), ("reasoningOutputTokens", "reasoning_tokens"), ("totalTokens", "total_tokens")):
            value = total.get(source)
            detail[target] = value if type(value) is int and value >= 0 else None
        self._io.record_measurement(HarnessEvent(type="model_measurement", raw=detail),
            request_id=self._input.input_id, attempt_id=self._input.attempt_id)

    def _context_usage(self, params: dict[str, Any]) -> ParseOutput:
        assert self._input is not None
        if (self._input.rpc_id is None or not self._input.turn_id
                or params.get("threadId") != self._input.thread_id or params.get("turnId") != self._input.turn_id):
            return ParseOutput(activity=False)
        usage = params.get("tokenUsage")
        if not isinstance(usage, dict) or self._context_model_ambiguous:
            return ParseOutput(activity=False)
        last = usage.get("last")
        if not isinstance(last, dict):
            return ParseOutput(activity=False)
        used, capacity = last.get("totalTokens"), usage.get("modelContextWindow")
        if type(used) is not int or used < 0 or used > 9007199254740991:
            return ParseOutput(activity=False)
        if capacity is not None and (type(capacity) is not int or capacity <= 0 or capacity > 9007199254740991):
            return ParseOutput(activity=False)
        assert self._input.thread_id is not None
        # Native full-window handling resets the cumulative aggregate. Source
        # identity and stream order establish freshness, never that aggregate.
        signature = json.dumps(usage, sort_keys=True)
        if signature == self._context_signature:
            return ParseOutput(activity=False)
        self._context_signature = signature
        details = ("inputTokens", "cachedInputTokens", "cacheWriteInputTokens", "outputTokens", "reasoningOutputTokens")
        cumulative = usage.get("total")
        if (capacity is not None and used <= capacity and isinstance(cumulative, dict)
                and type(cumulative.get("totalTokens")) is int and cumulative["totalTokens"] == capacity
                and all(type(record.get(key)) is int and record[key] == 0
                    for record in (cumulative, last) for key in details)):
            # fill_to_context_window reports a synthetic delta, possibly zero.
            # The wire cannot distinguish a later estimate with this shape;
            # neither can prove a new sample, including within compaction.
            for identifier in self._context_items:
                self._context_items[identifier] = None
            return ParseOutput(activity=False)
        recomputed = used > 0 and all(type(last.get(key)) is int and last.get(key) == 0
            for key in details)
        reading = ContextReading(used_tokens=used, capacity_tokens=capacity,
            basis="codex_recomputed_estimate" if recomputed else "codex_last_total",
            capacity_basis="runtime_model_window" if capacity else None)
        event = self._context_event("sample", reading)
        if self._context_items:
            for identifier in self._context_items:
                self._context_items[identifier] = event.context if recomputed and len(self._context_items) == 1 else None
            return ParseOutput(activity=False)
        return ParseOutput(events=[event], activity=False)

    def _context_rerouted(self, params: dict[str, Any]) -> ParseOutput:
        assert self._input is not None
        if (params.get("threadId") != self._input.thread_id or not self._input.turn_id
                or params.get("turnId") != self._input.turn_id or self._context_model_ambiguous):
            return ParseOutput(activity=False)
        self._context_model_ambiguous = True
        for identifier in self._context_items:
            self._context_items[identifier] = None
        return ParseOutput(events=[self._context_event("invalidated", reason="native_context_changed")], activity=False)

    def _context_event(self, kind: ContextObservationKind, reading: ContextReading | None = None, *,
                       reading_source: ContextSource | None = None,
                       reason: ContextInvalidationReason = "operation_unconfirmed") -> HarnessEvent:
        assert self._input is not None and self._input.thread_id is not None
        self._context_seq += 1
        return HarnessEvent(type="context_observation", context=ContextObservation(
            backend="codex", native_session_id=self._input.thread_id,
            actual_model=self._controls[0] if self._controls else None,
            source=ContextSource(request_id=self._input.input_id, attempt_id=self._input.attempt_id,
                connection_generation=self._rpc.generation, native_turn_id=self._input.turn_id,
                observation_seq=self._context_seq), reading=reading, kind=kind,
            reading_source=reading_source, compacting=bool(self._context_items), invalidation_reason=reason))

    def _buffer_frame(self, obj: dict[str, Any], request: NativeRequest | None = None) -> None:
        self._buffer_bytes += len(evidence_bytes(json.dumps(obj, ensure_ascii=False)))
        if self._buffer_bytes > 8 * 1024 * 1024 or len(self._buffer) >= 256:
            raise NativeProtocolError("Unbound native events exceeded the correlation buffer")
        self._buffer.append((obj, request))

    def _unbound_diagnostic(self) -> str:
        return json.dumps([self._diagnostic_copy(frame) for frame, _ in self._buffer], ensure_ascii=False)

    def _resolve_question(self, params: dict[str, Any]) -> None:
        identifier = params.get("requestId")
        question = self._questions.get(identifier) if isinstance(identifier, (str, int)) and not isinstance(identifier, bool) else None
        if question is not None and params.get("threadId") == question.ref.thread_id:
            self.question_sent(question.ref)
            if self._io is not None:
                self._io.questions_changed()

    @staticmethod
    def _ignore_item(previous: ItemObservation, reason: str) -> None:
        if not previous.diagnosed:
            previous.diagnosed = True
            logger.warning("Ignored inconsistent native item (%s, %s)", previous.kind, reason)

    def _observe_item(self, method: str, params: dict[str, Any], turn_id: str) -> tuple[ItemObservation, ParseOutput] | None:
        """Only a newly admitted item may update waiters, work cards or the live stream."""
        assert self._input is not None
        item = params["item"]
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
            raise NativeProtocolError("Native item has no identity")
        key = params["threadId"], turn_id, item["id"]
        previous = self._items.get(key)
        started = method == "item/started"
        if item.get("type") == "collabAgentToolCall" and item.get("senderThreadId") != params["threadId"]:
            if previous and previous.can_isolate(item):
                self._ignore_item(previous, "foreign sender")
                return None
            if params["threadId"] == self._input.thread_id:
                raise NativeProtocolError("Unverified native root collaboration sender")
            # An unsolicited child observation has no root obligation or
            # authority to register receivers. Bound noise per attempt.
            if not self._foreign_child_reported:
                self._foreign_child_reported = True
                logger.warning("Ignored native child collaboration from a foreign sender")
            return None
        try:
            validate_item(item, completed=not started)
            if previous and not previous.matches(item, started=started):
                raise ValueError("Conflicting native item kind or operation")
        except (ValueError, TypeError):
            if previous and previous.can_isolate(item):
                self._ignore_item(previous, "invalid payload or operation")
                return None
            raise
        observed = previous or ItemObservation.bind(item, started=started)
        digest = None
        if started:
            if previous is not None:
                return None
            if self._terminal and params["threadId"] == self._input.thread_id:
                raise NativeProtocolError("New root item started after terminal")
        else:
            digest = item_fingerprint(item)
            if observed.kind == "agentMessage" and item.get("phase") == "final_answer":
                text = item["text"]
                saved = display_text(text)
                if saved != text:
                    observed.projected_final = (
                        hashlib.sha256(evidence_bytes(text)).hexdigest(),
                        hashlib.sha256(saved.encode()).hexdigest(),
                    )
            if previous is not None and previous.complete is not None:
                if previous.complete == digest:
                    return None
                raise NativeProtocolError("Conflicting complete native item")
        if previous is None and len(self._items) >= 16384:
            raise NativeProtocolError("Native item identity capacity exceeded")
        output = validated_item_events(method, params)
        if not started and observed.kind == "userMessage" and params["threadId"] == self._input.thread_id:
            for rpc_id, evidence in self._steers.items():
                if item.get("clientId") == evidence.input_id:
                    if turn_id != evidence.target_turn_id:
                        raise NativeProtocolError("Native steer observation does not name its original root")
                    self._accept_steer(rpc_id, evidence, "user_message")
                    break
        if observed.kind == "collabAgentToolCall" and observed.operation == "spawnAgent":
            # The opening, settlement and any receiver observations
            # share the canonical call assigned to this exact item.
            observed.spawn_call_id = observed.spawn_call_id or uuid.uuid4().hex
        observed.complete = digest
        self._items[key] = observed
        self._items_changed.set()
        return observed, output

    def _event(self, obj: dict[str, Any]) -> ParseOutput:
        assert self._output is not None and self._input is not None
        method, params = obj["method"], obj.get("params") or {}
        turn_id = (params.get("turn") or {}).get("id") if method in {"turn/started", "turn/completed"} else params.get("turnId")
        if not isinstance(turn_id, str) or not turn_id:
            raise NativeProtocolError("Native output has no turn identity")
        if params["threadId"] == self._input.thread_id and turn_id != self._input.turn_id:
            raise NativeProtocolError(f"Unexpected root turn: {turn_id}")
        if not isinstance(params.get("threadId"), str) or not params["threadId"]:
            raise NativeProtocolError("Native output has no thread identity")
        if not self._output.accepts(params.get("threadId"), params.get("turn") or {}):
            raise NativeProtocolError("Native output has no original root/child association")
        observer = self._metrics_observer(params["threadId"])
        if method == "turn/started":
            if params["threadId"] == self._input.thread_id and self._terminal:
                raise NativeProtocolError("Native root restarted after terminal")
            turn_key = params["threadId"], turn_id
            if turn_key in self._started_turns or (
                    params["threadId"] != self._input.thread_id and self._output.contains_turn(*turn_key)):
                return ParseOutput(activity=False)
            self._started_turns.add(turn_key)
            if len(self._started_turns) > 16384:
                raise NativeProtocolError("Native turn identity capacity exceeded")
        tracked: ItemObservation | None = None
        item = params["item"] if method in {"item/started", "item/completed"} else {}
        spawn_call_id = None
        if method in _DELTA_KINDS or method == "item/mcpToolCall/progress":
            if not isinstance(params.get("itemId"), str) or not params["itemId"]:
                raise NativeProtocolError("Native delta has no item identity")
            tracked = self._items.get((params["threadId"], turn_id, params["itemId"]))
            if tracked and (tracked.complete is not None or tracked.kind != _DELTA_KINDS.get(method, "mcpToolCall")):
                return ParseOutput(activity=False)
            active = self._output.active_turn(params["threadId"], turn_id) and not self._terminal
            if method == "item/mcpToolCall/progress":
                message = params.get("message")
                if not active or not tracked or not isinstance(message, str) or not message:
                    return ParseOutput(activity=False)
                progress_digest = hashlib.sha256(evidence_bytes(message)).digest()
                changed = progress_digest != tracked.last_progress
                tracked.last_progress = progress_digest
                return ParseOutput(activity=changed)
            if not isinstance(params.get("delta"), str):
                raise NativeProtocolError("Native message delta has no text")
            if not params["delta"]:
                return ParseOutput(activity=False)
            if method != "item/agentMessage/delta":
                return ParseOutput(activity=active)
            output = ParseOutput(events=[HarnessEvent(type="text_delta", content=params["delta"])], activity=active)
        elif method in {"item/started", "item/completed"}:
            admitted = self._observe_item(method, params, turn_id)
            if admitted is None:
                return ParseOutput(activity=False)
            tracked, output = admitted
            spawn_call_id = tracked.spawn_call_id
        else:
            output = self._turn_event(method, params, turn_id)
        if params["threadId"] == self._input.thread_id:
            if self._first_output_at is None and (method == "item/agentMessage/delta" and params.get("delta")
                    or method == "item/completed" and item["type"] in {"agentMessage", "reasoning"}):
                self._first_output_at = time.monotonic()
            if item.get("type") == "contextCompaction":
                if method == "item/started":
                    self._context_items[item["id"]] = None
                    output.events.append(self._context_event("compaction_started"))
                elif method == "item/completed":
                    if self._input.kind == "compact":
                        self._compacted_items.add(item["id"])
                    candidate = self._context_items.pop(item["id"], None)
                    output.events.append(self._context_event("compacted",
                        candidate.reading if candidate else None,
                        reading_source=candidate.source if candidate else None))
            elif method == "turn/completed" and self._context_items:
                self._context_items.clear()
                output.events.insert(0, self._context_event("invalidated"))
        item_id = item.get("id") or params.get("itemId")
        source = self._output.source(params["threadId"], turn_id, item_id, item.get("phase"))
        root_output = source.thread_id == source.root_thread_id and source.turn_id == source.root_turn_id
        for event in output.events:
            event.runtime_metadata = self._output.metadata(source)
            if root_output and event.type in {"text", "result"}:
                event.answer_source = CodexRecordSource(kind="codex", **source.model_dump())
                if event.type == "result":
                    event.answer_group = 0
            if event.tool_use_id:
                event.host_tool_key = (self._input.input_id, self._input.attempt_id, source.thread_id,
                                       source.turn_id, item_id)
                event.tool_call_id = spawn_call_id
            if event.type == "text":
                if source.thread_id != source.root_thread_id:
                    event.text_purpose = "child"
                elif root_output and source.phase == "final_answer":
                    event.text_purpose = "root_final"
                    event.answer_group = 0
        interrupt_reason = (self._io.native_end_reason if self._io and self._io.admission_closed_at is not None
                            else "native_interrupted")
        observations = self._output.observe(method, params, spawn_call_id=spawn_call_id, interrupt_reason=interrupt_reason)
        if not root_output and tracked is not None:
            if progress := self._output.progress(source, tracked, item, params.get("delta")):
                observations.append(progress)
        output.events.extend(observations)
        if observer is not None and self._output.contains_turn(params["threadId"], turn_id):
            observer.start_live()
        if method in {"turn/started", "turn/completed"}:
            self._flush_measurements()
        if method == "turn/completed" and observations:
            # A newly observed child terminal is progress; repeating its
            # diagnostic after that state is known cannot renew idle.
            output.activity = True
        return output

    def retirement_events(self, reason: str, *, reconcile: bool = False) -> list[HarnessEvent]:
        if self._output is None:
            return []
        events = self._output.retire(reason, reconcile=reconcile)
        if self._context_items:
            self._context_items.clear()
            events.append(self._context_event("invalidated"))
        # Freeze positive constraints before release_output clears the wire
        # cache. The original ordered consumer checks committed rows and refs.
        root = self._output.source(self._output.thread_id, self._output.turn_id)
        accepted = self._input is not None and self._input.state == "accepted"
        # A disconnected accepted turn can still own complete saved items.
        partial = accepted and self._terminal is None
        expected: dict[str, str | None] = {}
        for identifier, digest in self._summary_finals.items():
            observed = self._items.get((root.thread_id, root.turn_id, identifier))
            recorded = display_identifier(identifier)
            if observed is not None and observed.projected_final is not None:
                original, saved = observed.projected_final
                # No saved row can prove two different wire texts agree.
                expected[recorded] = saved if original == digest else None
            else:
                expected[recorded] = digest
        events.append(HarnessEvent(type="native_completion", raw=expected,
            runtime_metadata=self._output.metadata(root),
            answer_source=CodexRecordSource(kind="codex", **root.model_dump()) if partial else None,
            answer_group=0 if partial else None))
        return events

    def stream_events(self, event: HarnessEvent) -> Iterable[HarnessEvent]:
        if self._output is None:
            return (event,)
        return self._output.stream_events(event)

    def release_output(self) -> None:
        self._items.clear()
        self._summary_finals.clear()
        self._started_turns.clear()
        self._buffer.clear()
        self._buffer_bytes = 0
        self._context_items.clear()
        self._child_roles.clear()
        self._output = None

    def _turn_event(self, method: str, params: dict[str, Any], turn_id: str) -> ParseOutput:
        assert self._input is not None
        root = params.get("threadId") == self._input.thread_id
        if method == "error":
            error = params.get("error")
            if not isinstance(params.get("willRetry"), bool) or not isinstance(error, dict):
                raise NativeProtocolError("Malformed native error notification")
            return ParseOutput(events=[HarnessEvent(type="error", content=error.get("message"),
                error_code="native_provider_retry" if params["willRetry"] else "native_provider_error" if root else "native_child_error",
                error_details={**error, "willRetry": params["willRetry"], "connection_generation": self._rpc.generation})],
                activity=bool(params["willRetry"] and not self._terminal and self._output
                    and self._output.active_turn(params["threadId"], turn_id)
                    and self._io and self._io.admission_closed_at is None))
        if method == "turn/completed":
            if not root:
                return ParseOutput(activity=False)  # The child work owns its terminal and diagnostic together.
            turn = params["turn"]
            status = turn.get("status")
            if status not in {"completed", "failed", "interrupted"}:
                raise NativeProtocolError(f"Invalid native root terminal status: {status}")
            error = turn.get("error")
            if error is not None and (not isinstance(error, dict) or not isinstance(error.get("message"), str)):
                raise NativeProtocolError("Malformed native root error")
            if self._terminal:
                if status != self._terminal or error != self._terminal_error:
                    raise NativeProtocolError("Conflicting native root terminals")
                self._constrain_summary(turn)
                return ParseOutput(activity=False)
            self._constrain_summary(turn)
            self._terminal = status
            self._terminal_error = error
            self._terminal_at = time.monotonic()
            assert self._io is not None
            self._io.retire("parent_done" if status == "completed" else "parent_error")
            return ParseOutput(events=[HarnessEvent(type="result", session_id=self._input.thread_id,
                is_error=status != "completed", error_code=None if status == "completed" else
                    _provider_error_code(turn.get("error") or {}) if status == "failed" else "native_turn_interrupted",
                content=(turn.get("error") or {}).get("message"), error_details=turn.get("error"))])
        return ParseOutput(activity=method == "turn/started")

    def _constrain_summary(self, turn: dict[str, Any]) -> None:
        if turn.get("itemsView") == "notLoaded" or "items" not in turn:
            return
        items = turn["items"]
        if not isinstance(items, list) or len(items) > 16384:
            raise NativeProtocolError("Malformed native terminal summary")
        constraints: dict[str, str] = {}
        for item in items:
            if not isinstance(item, dict):
                raise NativeProtocolError("Malformed native summary item")
            if item.get("type") != "agentMessage" or item.get("phase") != "final_answer":
                continue
            completed = item.get("completedAtMs")
            if not isinstance(completed, int) or isinstance(completed, bool) or completed <= 0:
                continue  # The summary does not prove this observation completed.
            if not isinstance(item.get("id"), str) or not item["id"] or not isinstance(item.get("text"), str):
                raise NativeProtocolError("Malformed completed final in native summary")
            digest = hashlib.sha256(evidence_bytes(item["text"])).hexdigest()
            old = constraints.get(item["id"], self._summary_finals.get(item["id"]))
            if old is not None and old != digest:
                raise NativeProtocolError("Conflicting native final summaries")
            constraints[item["id"]] = digest
        self._summary_finals.update(constraints)

    @property
    def native_cancel_observed(self) -> bool:
        return (self._interrupt_acknowledged and self._input is not None and self._terminal == "interrupted"
                and self._interrupt_target == (self._input.thread_id, self._input.turn_id))

    async def interrupt(self, io: DriverHost) -> None:
        connection = io.connection
        if connection is None:
            return
        if self._input is not None and self._input.thread_id and self._input.turn_id and not self._terminal:
            thread_id, turn_id = self._input.thread_id, self._input.turn_id

            def written() -> None:
                if self._terminal is None:
                    self._interrupt_target = (thread_id, turn_id)

            await io.write_retirement_control(connection, _encode_frame(
                _INTERRUPT_RPC_ID, "turn/interrupt", {"threadId": thread_id, "turnId": turn_id},
            ), on_write=written)
        if self._pending_root_commands():
            # EOF removes the native notification subscriber before killing its
            # background terminals. Clean while the original reader is attached;
            # an ACK alone cannot prove the command's complete output arrived.
            assert self._input is not None
            with self._rpc.request("thread/backgroundTerminals/clean", {"threadId": self._input.thread_id}) as request:
                await io.write_retirement_control(connection, request.data)
                await request.response
                while self._pending_root_commands():
                    self._items_changed.clear()
                    await self._items_changed.wait()

    def _pending_root_commands(self) -> bool:
        return self._input is not None and any(
            key[:2] == (self._input.thread_id, self._input.turn_id) and value.kind == "commandExecution" and value.complete is None
            for key, value in self._items.items())

    def connection_closed(self) -> None:
        self._questions.clear()
        if self._input is not None and self._input.state == "accepted" and self._io is not None:
            gaps = [(key, value) for key, value in self._items.items()
                       if value.required and value.complete is None
                       and not (value.kind == "collabAgentToolCall" and value.operation == "wait" and self._terminal == "interrupted")]
            missing = [key[2] for key, _ in gaps if key[:2] == (self._input.thread_id, self._input.turn_id)]
            if missing:
                detail = ("Native result records are unavailable; effects may be unknown" if self._terminal == "interrupted"
                          or self._io.native_end_reason in {"parent_stop", "parent_timeout"} else "Native root items did not complete")
                self._io.fail_stream("native_collection_incomplete", f"{detail}: {missing}", context={
                    "origin": "required_items", "missing_total": len(gaps),
                    "root_thread_id": self._input.thread_id, "root_turn_id": self._input.turn_id,
                    "missing_items": [{"thread_id": key[0], "turn_id": key[1], "item_id": key[2],
                                       "type": value.kind, "server": value.server, "tool": value.operation}
                                      for key, value in gaps[:8]],
                })
        if self._input and self._input.rpc_id and self._input.state == "unknown":
            self._rpc.reject(self._input.rpc_id, NativeProtocolError(
                "Native connection ended without acknowledgment; acceptance unknown; "
                f"unbound observations: {self._unbound_diagnostic()}"))
        self._rpc.close(NativeProtocolError("Native connection ended without acknowledgment"), exclude=self._protected_rpc_proofs())
