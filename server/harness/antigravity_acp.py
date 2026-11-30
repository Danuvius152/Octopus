"""One Antigravity ACP connection and its owned conversation attempt."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from importlib.metadata import version
from typing import TYPE_CHECKING, Any

from ..aio import complete_cleanup
from ..config import settings
from ..diagnostics import diagnostic_text
from ..mcp_identity import ACP_INPUT_FIELD
from ..submission_models import AcpNativeInputEvidence
from .antigravity_redaction import AcpOutputRedactor, sensitive_field
from .driver import (
    MAX_PENDING_STEERS,
    AcpSessionTarget,
    InputDispatch,
    InputTarget,
    RunDriver,
    SteerNotAccepted,
)
from .events import (
    HarnessDeadlineExceeded,
    HarnessEvent,
    HarnessOneshotError,
    HarnessPreparationError,
    SubagentUpdate,
)
from .model_settings import NativeModelDefaults
from .native_output import ACP_FILE_KINDS, acp_file_path_groups
from .profile import McpServerEntry, ParseOutput, RuntimeProfile, TurnContext

if TYPE_CHECKING:
    from .run import HarnessRun

FRAME_LIMIT = 4 * 1024 * 1024 - 4096
CONTROL_TIMEOUT = 20.0
RPC_ID_RESERVE = "octopus:" + "0" * 32
SESSION_ID_RESERVE = "0" * 256
CHALLENGE_RESERVE = "0" * 48
ACP_CWD = "/proc/self/cwd"
AUTH_MESSAGES = {
    "authentication timed out",
    "please sign in to view available models",
    "authentication required",
}
PROMPT_STOP_REASONS = ("end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled")


class AcpProtocolError(RuntimeError):
    pass


class AcpRpcError(AcpProtocolError):
    def __init__(self, method: str, error: dict[str, Any]) -> None:
        self.details = {**error, "method": method}
        message = error["message"].casefold().strip().rstrip(".")
        self.error_code = "auth_error" if message in AUTH_MESSAGES else str(error["code"])
        super().__init__(f"ACP {method} ({error['code']}): {error['message']}")


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _tool_call_id(update: dict[str, Any]) -> str:
    identifier = update.get("toolCallId")
    if not isinstance(identifier, str) or not identifier:
        raise AcpProtocolError("ACP tool update lacks its original call identity")
    return identifier


def _config_option_list(update: dict[str, Any]) -> list[Any]:
    options = update.get("configOptions", [])
    if not isinstance(options, list):
        raise AcpProtocolError("ACP configOptions is not a list")
    return options


_MESSAGE_CHUNKS = ("user_message_chunk", "agent_message_chunk", "agent_thought_chunk")
_TOOL_UPDATES = ("tool_call", "tool_call_update")


def _require_replay_update(update: dict[str, Any]) -> str:
    kind = update.get("sessionUpdate")
    if not isinstance(kind, str) or not kind:
        raise AcpProtocolError("ACP replay update lacks its type")
    if kind in _TOOL_UPDATES:
        _tool_call_id(update)
    elif kind in _MESSAGE_CHUNKS:
        content = _object(update.get("content"))
        block_type = content.get("type")
        if not isinstance(block_type, str) or not block_type or (
            block_type == "text" and not isinstance(content.get("text"), str)
        ):
            raise AcpProtocolError("ACP replay message lacks a valid content block")
    elif kind == "config_option_update":
        _config_option_list(update)
    return kind


def _text_diagnostic(text: str) -> tuple[str, str] | None:
    text = text.strip()
    if text.startswith("⚠ failed to construct executor: tool name conflict:"):
        return "antigravity_executor_failed", text
    if text.startswith("⚠ Individual quota reached."):
        return "quota_exceeded", text
    return None


def _encode(**frame: Any) -> bytes:
    data = (json.dumps({"jsonrpc": "2.0", **frame}, ensure_ascii=False, allow_nan=False,
                       separators=(",", ":")) + "\n").encode()
    if len(data) > FRAME_LIMIT:
        raise ValueError(f"ACP {frame.get('method', 'response')} exceeds the {FRAME_LIMIT}-byte frame limit")
    return data


def _new_rpc_id() -> str:
    return f"octopus:{uuid.uuid4().hex}"


def _valid_id(value: Any) -> bool:
    return type(value) is int or isinstance(value, str)


def _require_envelope(frame: dict[str, Any]) -> None:
    if frame.get("jsonrpc") != "2.0":
        raise AcpProtocolError("ACP requires JSON-RPC 2.0")
    if "method" in frame:
        if (not isinstance(frame["method"], str) or not frame["method"]
                or not isinstance(frame.get("params", {}), dict)
                or ("id" in frame and not _valid_id(frame["id"]))
                or "result" in frame or "error" in frame):
            raise AcpProtocolError("Malformed ACP request or notification")
    elif (not _valid_id(frame.get("id")) or "params" in frame or ("result" in frame) == ("error" in frame)
          or ("result" in frame and not isinstance(frame["result"], dict))
          or ("error" in frame and (type(_object(frame["error"]).get("code")) is not int
                                    or not isinstance(frame["error"].get("message"), str)))):
        raise AcpProtocolError("Malformed ACP response")


class AcpConnection:
    """Control response correlation for one host, independent of process I/O."""

    def __init__(self) -> None:
        self.generation = uuid.uuid4().hex
        self._pending: dict[str, tuple[str, asyncio.Future[dict[str, Any]], Callable[[dict[str, Any]], None] | None]] = {}
        self._closed = False

    @asynccontextmanager
    async def request(
        self, method: str, params: dict[str, Any], *, on_result: Callable[[dict[str, Any]], None] | None = None,
    ) -> AsyncIterator[tuple[bytes, asyncio.Future[dict[str, Any]]]]:
        if self._closed:
            raise AcpProtocolError("The ACP host disconnected")
        identifier = _new_rpc_id()
        data = _encode(id=identifier, method=method, params=params)
        response: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[identifier] = (method, response, on_result)
        try:
            yield data, response
        finally:
            self._pending.pop(identifier, None)
            if response.done() and not response.cancelled():
                response.exception()

    def resolve(self, frame: dict[str, Any]) -> bool:
        pending = self._pending.get(frame["id"])
        if pending is None:
            # A bounded control request may have expired before its response.
            return False
        method, response, on_result = pending
        if not response.done():
            if "error" in frame:
                response.set_exception(AcpRpcError(method, frame["error"]))
            else:
                result = frame["result"]
                try:
                    if on_result is not None:
                        on_result(result)
                except AcpProtocolError as error:
                    response.set_exception(error)
                else:
                    response.set_result(result)
        return True

    def close(self) -> None:
        self._closed = True
        for _, response, _ in self._pending.values():
            if not response.done():
                response.set_exception(AcpProtocolError("The ACP host disconnected"))


@dataclass
class _OpeningReplay:
    """Match the sent text blocks before the provider's first assistant record."""

    session_id: str
    expected: tuple[str, ...]
    written: bool = False
    matched: int = 0
    boundary: bool = False
    mismatch: bool = False

    def begin(self) -> None:
        self.written = True

    def update(self, params: dict[str, Any]) -> None:
        if not self.written or self.mismatch:
            return
        session_id = params.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            self.mismatch = True
            return
        if session_id != self.session_id:
            return
        update = _object(params.get("update"))
        try:
            kind = _require_replay_update(update)
        except AcpProtocolError:
            self.mismatch = True
            return
        if self.boundary:
            return
        if kind == "user_message_chunk":
            content = _object(update.get("content"))
            if (self.matched >= len(self.expected) or content.get("type") != "text"
                    or content.get("text") != self.expected[self.matched]):
                self.mismatch = True
            else:
                self.matched += 1
        elif kind in ("agent_message_chunk", "agent_thought_chunk"):
            content = _object(update.get("content"))
            text = content.get("text")
            self.boundary = content.get("type") == "text" and isinstance(text, str) and bool(text)
            self.mismatch = not self.boundary
        elif kind == "tool_call":
            self.boundary = True

    def finish(self, result: dict[str, Any]) -> None:
        valid = (self.written and self.boundary and not self.mismatch and self.matched == len(self.expected)
                 and result.get("sessionId") == self.session_id)
        self.written = False
        if not valid:
            raise AcpProtocolError("ACP load did not return the complete first user message in the original session")


@dataclass
class _AcpToolCall:
    fields: dict[str, Any]
    observed_paths: set[str]
    ambiguous_paths: bool
    size: int


def _mcp_servers(entries: list[McpServerEntry]) -> list[dict[str, Any]]:
    rendered = []
    for entry in entries:
        if entry.is_http:
            rendered.append({"type": "http", "name": entry.key, "url": entry.url, "headers": [
                {"name": "Authorization", "value": f"Bearer {entry.credential}"},
            ]})
        else:
            rendered.append({"name": entry.key, "command": entry.command, "args": entry.args,
                             "env": [{"name": name, "value": value} for name, value in entry.env.items()]})
    return rendered


def _session_params(context: TurnContext) -> dict[str, Any]:
    params = {
        # The child observes the authorized directory captured at spawn.
        "cwd": ACP_CWD, "mcpServers": _mcp_servers(context.mcp_servers),
        "_meta": {"antigravity": {"systemPrompt": {"append": context.system_prompt}}},
    }
    if context.resume_id:
        params["sessionId"] = context.resume_id
    return params


def _prompt_params(session_id: str, text: str, challenge: str | None = None) -> dict[str, Any]:
    blocks = [{"type": "text", "text": text}]
    if challenge is not None:
        blocks.append({"type": "text", "text": (
            f"For Octopus HTTP MCP calls initiated by this input, pass {ACP_INPUT_FIELD}={challenge}. "
            "Use this token only for the current input. Do not include it in your reply."
        )})
    return {"sessionId": session_id, "prompt": blocks}


async def _tool_identities(entries: list[McpServerEntry]) -> dict[str, tuple[str, str]]:
    from ..mcp_http import mounted_tool_names

    names: set[str] = set()
    identities: dict[str, tuple[str, str]] = {}
    for entry in entries:
        if entry.key in names:
            raise AcpProtocolError(f"Duplicate Antigravity MCP namespace: {entry.key}")
        names.add(entry.key)
        if not entry.is_http:
            continue
        for tool in await mounted_tool_names(entry.url):
            flattened = f"mcp_{entry.key}_{tool}"
            if flattened in identities and identities[flattened] != (entry.key, tool):
                raise AcpProtocolError(f"Ambiguous Antigravity MCP tool name: {flattened}")
            identities[flattened] = (entry.key, tool)
    return identities


def _validate_initialize(result: dict[str, Any], *, resume: bool) -> None:
    caps = _object(result.get("agentCapabilities"))
    meta = _object(_object(caps.get("_meta")).get("antigravity"))
    if (type(result.get("protocolVersion")) is not int or result["protocolVersion"] != 1
            or _object(caps.get("mcpCapabilities")).get("http") is not True
            or _object(meta.get("systemPrompt")).get("append") is not True
            or (resume and not isinstance(_object(caps.get("sessionCapabilities")).get("resume"), dict))):
        raise AcpProtocolError("Antigravity lacks the required ACP v1 conversation capabilities")


def _initialize_params() -> dict[str, Any]:
    return {"protocolVersion": 1, "clientCapabilities": {},
            "clientInfo": {"name": "octopus", "title": "Octopus", "version": version("octopus")}}


def _native_task(io: HarnessRun, fields: dict[str, Any], identifier: str) -> HarnessEvent | None:
    name = fields.get("name")
    output = _object(fields.get("rawOutput"))
    is_subagent = name in ("run_subagent", "invoke_subagent")
    is_background = name in ("run_command", "command_status") and isinstance(output.get("command_id"), str)
    if not is_subagent and not is_background:
        return None
    # ACP tool completion proves the invocation returned. For launches it
    # does not establish when the background execution itself finished.
    reported = fields.get("status")
    status = "failed" if reported == "failed" else "unknown" if reported == "completed" else "running"
    request, attempt = io.input_identity
    title = fields.get("title")
    return HarnessEvent(type="subagent", runtime_metadata={"request_id": request, "attempt_id": attempt, "native": None},
        subagent=SubagentUpdate(task_id=identifier, card_id=identifier, tool_use_id=identifier,
                               status=status, description=title if isinstance(title, str) else "",
                               name="Antigravity sub-agent" if is_subagent else "Antigravity background task"))


@dataclass
class _SteerPrompt:
    evidence: AcpNativeInputEvidence
    write_started: bool = False


class AntigravityDriver(RunDriver):
    input_in_argv = False
    multiplexed = True
    retire_on_result = True
    strict_json = True
    strict_event_budget = True

    def __init__(self, profile: RuntimeProfile) -> None:
        super().__init__(profile)
        self._connection = AcpConnection()
        self._input: AcpNativeInputEvidence | None = None
        self._proof: asyncio.Task[None] | None = None
        self._opening: tuple[str, ...] = ()
        self._replay: _OpeningReplay | None = None
        self._replay_validation: asyncio.Task[None] | None = None
        self._verified_history: str | None = None
        self._session_id: str | None = None
        self._prompt_id: str | None = None
        self._prompt_response: dict[str, Any] | None = None
        self._steers: dict[tuple[str, str], _SteerPrompt] = {}
        self._overlapping_input = False
        self._opening_observed_before_overlap = False
        self._status: str | None = None
        self._config_options: list[Any] = []
        self._text: list[str] = []
        self._text_bytes = 0
        self._output: AcpOutputRedactor | None = None
        self._calls: dict[str, _AcpToolCall] = {}
        self._call_bytes = 0
        self._tool_names: dict[str, tuple[str, str]] = {}
        self._secrets: tuple[str, ...] = ()
        self._visible_diagnostic: tuple[str, str] | None = None

    @property
    def native_terminal_status(self) -> str | None:
        return self._status

    @property
    def active_input_target(self) -> InputTarget | None:
        if not self.profile.can_steer or self._prompt_id is None or self._session_id is None or self._input is None:
            return None
        return InputTarget(self._input.input_id, self._input.attempt_id, self._connection.generation,
                           AcpSessionTarget(self._session_id))

    @property
    def steering_open(self) -> bool:
        return self.active_input_target is not None

    @property
    def pending_steer_inputs(self) -> frozenset[str]:
        return frozenset(prompt.evidence.input_id for prompt in self._steers.values())

    def diagnostic_secrets(self, context: TurnContext) -> tuple[str, ...]:
        self._secrets = tuple(filter(None, (settings.auth_token, *(
            entry.credential for entry in context.mcp_servers
        ), *(value for entry in context.mcp_servers for name, value in entry.env.items()
             if any(word in name.upper() for word in ("TOKEN", "SECRET", "PASSWORD", "API_KEY"))))))
        return self._secrets

    def validate_replay(self, context: TurnContext) -> None:
        _encode(id=RPC_ID_RESERVE, method="session/new", params=_session_params(context))
        _encode(id=RPC_ID_RESERVE, method="session/prompt", params=_prompt_params(
            SESSION_ID_RESERVE, context.prompt, CHALLENGE_RESERVE))

    def installed_input_history(self) -> str | None:
        return self._verified_history

    async def begin_input(self, io: HarnessRun, resume_id: str | None) -> None:
        request_id, attempt_id = io.input_identity
        self._input = AcpNativeInputEvidence(
            input_id=request_id, attempt_id=attempt_id, connection_generation=self._connection.generation,
        )
        await io.record_input(self._input)

    async def _request(
        self, io: HarnessRun, method: str, params: dict[str, Any], *,
        cleanup: bool = False, on_result: Callable[[dict[str, Any]], None] | None = None,
        on_write: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        async with asyncio.timeout(CONTROL_TIMEOUT), self._connection.request(method, params, on_result=on_result) as (data, response):
            if cleanup:
                await io.write_control(data)
            else:
                await io.write_authorized_control(data, on_write=on_write)
            return await response

    def _replace_config(self, result: dict[str, Any]) -> None:
        self._config_options = _config_option_list(result)

    def _config_value(self, identifier: str) -> Any:
        return next((option.get("currentValue") for option in self._config_options
                     if isinstance(option, dict) and option.get("id") == identifier), None)

    async def start_input(self, io: HarnessRun, context: TurnContext) -> None:
        from .antigravity_models import AcpModelOptions

        assert self._input is not None
        try:
            directory = io.model_directory()
            if context.service_tier is not None:
                raise AcpProtocolError("Antigravity does not expose a reasoning service tier")
            publish_defaults = io.capture_model_defaults(context.working_dir) if context.resume_id is None else None
            self._tool_names = await _tool_identities(context.mcp_servers)
            challenge = io.acp_mcp_challenge
            if challenge is not None:
                self._secrets += (challenge,)
            response = await self._request(io, "initialize", _initialize_params())
            _validate_initialize(response, resume=context.resume_id is not None)
            method = "session/resume" if context.resume_id else "session/new"
            # Bind the wire identity and initial options in the reader. Later
            # notifications must stay newer even while SQLite commits the ID.
            def opened(session: dict[str, Any]) -> None:
                identifier = session.get("sessionId", context.resume_id)
                if not isinstance(identifier, str) or not identifier or (context.resume_id and identifier != context.resume_id):
                    raise AcpProtocolError(f"ACP {method} returned a different or invalid session identity")
                self._session_id = identifier
                self._replace_config(session)

            initial = AcpModelOptions.read(await self._request(io, method, _session_params(context), on_result=opened))
            defaults = None
            if context.resume_id is None:
                defaults = NativeModelDefaults(initial.model.current, initial.thought.current if initial.thought else None)
                if publish_defaults is not None:
                    publish_defaults(defaults)

            async def native_defaults() -> NativeModelDefaults:
                nonlocal defaults
                if defaults is None:
                    defaults = await io.discover_native_defaults(directory)
                    if defaults is None:
                        raise AcpProtocolError("Antigravity's native model defaults cannot be verified right now")
                return defaults

            async def configure(control: str, value: str) -> AcpModelOptions:
                return AcpModelOptions.read(await self._request(io, "session/set_config_option", {
                    "sessionId": self._session_id, "configId": control, "value": value,
                }, on_result=self._replace_config))

            identifier = self._session_id
            assert identifier is not None
            self._input = self._input.model_copy(update={"thread_id": identifier})
            await io.record_input(self._input)
            model = context.model or (await native_defaults()).model
            if model not in initial.model.labels:
                raise AcpProtocolError(f"Antigravity does not offer the selected model {model!r}")
            selected = initial
            if initial.model.current != model or self._config_value("model") != model:
                selected = await configure("model", model)
            if selected.model.current != model:
                raise AcpProtocolError("Antigravity did not confirm the selected model")
            effort = context.reasoning_effort
            if selected.thought is None:
                if effort is not None:
                    raise AcpProtocolError("Antigravity does not offer reasoning effort for the selected model")
            else:
                if effort is None:
                    effort = (await native_defaults()).reasoning_effort
                    if effort not in selected.thought.labels:
                        raise AcpProtocolError("Antigravity's default reasoning effort cannot be verified for the selected model")
                if effort not in selected.thought.labels:
                    raise AcpProtocolError(f"Antigravity does not offer reasoning effort {effort!r} for the selected model")
                if selected.thought.current != effort or self._config_value("thought_level") != effort:
                    selected = await configure("thought_level", effort)
                if selected.model.current != model or selected.thought is None or selected.thought.current != effort:
                    raise AcpProtocolError("Antigravity did not confirm the selected reasoning effort")
            self._output = AcpOutputRedactor(self._secrets)
            rpc_id = _new_rpc_id()
            prompt = _prompt_params(identifier, context.prompt, challenge)
            data = _encode(id=rpc_id, method="session/prompt", params=prompt)
            self._input = self._input.model_copy(update={"rpc_id": rpc_id, "state": "unknown"})
            await io.authorize_input()
        except HarnessDeadlineExceeded:
            raise
        except (AcpProtocolError, HarnessOneshotError, TimeoutError, ValueError) as error:
            details = self._redact(error.details) if isinstance(error, AcpRpcError) else None
            raise HarnessPreparationError(self._mask(str(error)), error_code=getattr(error, "error_code", None),
                                          error_details=details) from error

        def verify_config() -> None:
            try:
                current = AcpModelOptions.read({"configOptions": self._config_options})
            except AcpProtocolError as error:
                raise HarnessPreparationError("Antigravity changed the selected model controls before sending the prompt") from error
            if current.model.current != model:
                raise HarnessPreparationError("Antigravity changed the selected model before sending the prompt")
            if (current.thought.current if current.thought else None) != effort:
                raise HarnessPreparationError("Antigravity changed the selected thought_level before sending the prompt")

        def mark_write() -> None:
            self._prompt_id = rpc_id
            if io.needs_input_history_proof:
                self._opening = tuple(block["text"] for block in prompt["prompt"])

        try:
            await io.record_input(self._input)
            await io.write_input(data, verify=verify_config, on_write=mark_write)
        except (Exception, asyncio.CancelledError):
            if not io.input_may_have_run:
                # A cancelled wait may have committed the reservation.
                # The original writer still knows that stdin was untouched.
                await io.record_input(self._input.model_copy(update={"state": "rejected"}), only_if_reserved=True)
            raise

    async def steer(self, io: HarnessRun, text: str, *, input_id: str | None,
                    target: InputTarget | None) -> InputDispatch:
        if (target is None or not isinstance(target.provider, AcpSessionTarget)
                or target != io.active_input_target or input_id is None):
            raise SteerNotAccepted("The original ACP target is closed")
        if len(self._steers) >= MAX_PENDING_STEERS or input_id in self.pending_steer_inputs:
            raise SteerNotAccepted("The ACP target cannot reserve another input")
        rpc_id = _new_rpc_id()
        session_id = target.provider.session_id
        try:
            data = _encode(id=rpc_id, method="session/prompt", params=_prompt_params(session_id, text))
        except ValueError as error:
            raise SteerNotAccepted(str(error)) from error
        reserved = AcpNativeInputEvidence(
            input_id=input_id, attempt_id=target.attempt_id, owner_request_id=target.owner_request_id,
            kind="steer", connection_generation=target.connection_generation, thread_id=session_id,
        )
        prompt = _SteerPrompt(reserved.model_copy(update={"rpc_id": rpc_id, "state": "unknown"}))
        correlation = (target.connection_generation, rpc_id)
        self._steers[correlation] = prompt
        marking_send = False

        def mark_write() -> None:
            prompt.write_started = True
            if not self._overlapping_input:
                self._opening_observed_before_overlap = io.acp_opening_input_observed
            self._overlapping_input = True

        try:
            await io.record_input(reserved)
            marking_send = True
            await io.record_input(prompt.evidence)
            await io.write_input(data, target=target, on_write=mark_write)
        except (Exception, asyncio.CancelledError) as error:
            if prompt.write_started:
                if not isinstance(error, asyncio.CancelledError):
                    io.fail_stream("native_input_write_failed", io.format_exception(error))
            else:
                try:
                    if marking_send:
                        rejected = prompt.evidence.model_copy(update={"state": "rejected"})
                        # The protected commit may finish under repeated Stop.
                        # Owner verifies the durable marker again before requeue.
                        with suppress(asyncio.CancelledError):
                            await io.record_input(rejected, only_if_reserved=True)
                finally:
                    self._steers.pop(correlation, None)
                    if self._prompt_response is not None:
                        with suppress(asyncio.CancelledError):
                            await complete_cleanup(io.deliver_driver_output(lambda: self._maybe_finalize(io)))
                raise SteerNotAccepted("ACP steer ended before writing") from error
        return InputDispatch(input_id, rpc_id, "pending")

    def _mask(self, text: str) -> str:
        return diagnostic_text(text, secrets=self._secrets)

    def _redact(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._mask(value)
        if isinstance(value, list):
            return [self._redact(item) for item in value]
        if isinstance(value, dict):
            header_name = value.get("name")
            sensitive_header = isinstance(header_name, str) and sensitive_field(header_name)
            return {
                self._mask(key): "[redacted]" if sensitive_field(key) or (sensitive_header and key == "value")
                else self._redact(item)
                for key, item in value.items() if key != ACP_INPUT_FIELD
            }
        return value

    def _flush_text(self) -> list[HarnessEvent]:
        if not self._text:
            return []
        text = "".join(self._text)
        self._text.clear()
        self._text_bytes = 0
        if diagnostic := _text_diagnostic(text):
            self._visible_diagnostic = diagnostic
        return [HarnessEvent(type="text", content=text)]

    def _project_output(self, events: list[HarnessEvent]) -> list[HarnessEvent]:
        projected: list[HarnessEvent] = []
        for event in events:
            if event.type == "text_delta":
                assert event.content
                self._text.append(event.content)
                self._text_bytes += len(event.content.encode())
                projected.append(event)
                if self._text_bytes >= 256 * 1024:
                    projected.extend(self._flush_text())
            else:
                projected.extend(self._flush_text())
                projected.append(event)
        return projected

    def _ordered_output(self, io: HarnessRun, events: list[HarnessEvent]) -> ParseOutput:
        assert self._output is not None
        visible: list[HarnessEvent] = []
        for event in events:
            safe = self._output.feed(event)
            if safe is None:
                visible.extend(self._output.finish(complete=False))
                self._output = None
                io.fail_stream("native_output_overflow", "Antigravity output exceeded the bounded handoff capacity")
                break
            visible.extend(safe)
        return ParseOutput(self._project_output(visible), activity=True)

    def _finish_output(self, *, complete: bool) -> list[HarnessEvent]:
        events = self._project_output(self._output.finish(complete=complete)) if self._output is not None else []
        self._output = None
        return [*events, *self._flush_text()]

    def _update(self, io: HarnessRun, params: dict[str, Any]) -> ParseOutput:
        if params.get("sessionId") != self._session_id or self._session_id is None:
            return ParseOutput()
        update = _object(params.get("update"))
        kind = update.get("sessionUpdate")
        if kind == "config_option_update":
            self._replace_config(update)
            event = HarnessEvent(type="config_options", raw=self._redact({
                "configOptions": self._config_options,
            }))
            if not io.input_may_have_run:
                return ParseOutput([event])
            if self._output is not None:
                return self._ordered_output(io, [event])
            return ParseOutput()
        if self._output is None or not io.input_may_have_run:
            return ParseOutput()
        if kind in ("agent_message_chunk", "agent_thought_chunk"):
            content = _object(update.get("content"))
            text = content.get("text")
            if content.get("type") != "text" or not isinstance(text, str) or not text:
                return ParseOutput(activity=True)
            event = (
                HarnessEvent(type="thinking", content=text, tool_input={"provider": "antigravity-cli"})
                if kind == "agent_thought_chunk" else HarnessEvent(type="text_delta", content=text)
            )
            return self._ordered_output(io, [event])
        if kind in _TOOL_UPDATES:
            return self._ordered_output(io, self._tool_events(io, update))
        return ParseOutput(activity=kind in ("usage_update", "session_info_update", "plan"))

    def _tool_events(self, io: HarnessRun, update: dict[str, Any]) -> list[HarnessEvent]:
        identifier = _tool_call_id(update)
        raw_paths = acp_file_path_groups(update)
        update = self._redact(update)
        identifier = f"{self._connection.generation}:{self._mask(identifier)}"
        prior = self._calls.pop(identifier, None)
        if prior is not None:
            self._call_bytes -= prior.size
        start = update.get("sessionUpdate") == "tool_call"
        previous = prior if not start else None
        if not start and previous is None:
            return []
        fields = {**(previous.fields if previous is not None else {}), **update}
        path_groups = acp_file_path_groups(update)
        observed_paths = {path for group in path_groups for path in group if path is not None}
        ambiguous_paths = raw_paths != path_groups or any(set(group) != observed_paths for group in path_groups if group)
        if previous is not None:
            old_kind = previous.fields.get("kind")
            ambiguous_paths |= (
                previous.ambiguous_paths
                or bool(previous.observed_paths and observed_paths and previous.observed_paths != observed_paths)
                or (old_kind is not None and old_kind != fields.get("kind"))
            )
            observed_paths.update(previous.observed_paths)
        raw_input = _object(fields.get("rawInput", fields.get("args")))
        name = fields.get("name")
        tool_name = name if isinstance(name, str) else "ACP tool"
        identity = self._tool_names.get(tool_name)
        if name == "call_mcp_tool":
            server, tool = raw_input.get("ServerName"), raw_input.get("ToolName")
            if isinstance(server, str) and isinstance(tool, str) and self._tool_names.get(f"mcp_{server}_{tool}") == (server, tool):
                identity = (server, tool)
                raw_input = _object(raw_input.get("Arguments"))
        if identity is not None:
            tool_name = f"mcp__{identity[0]}__{identity[1]}"
        events = []
        metadata: dict[str, Any] = {
            **{key: fields[key] for key in ("kind", "locations", "content", "status") if key in fields},
            "version": 1, "ambiguous_paths": ambiguous_paths, "observed_paths": sorted(observed_paths),
        }
        if start:
            # Every wire start counts, including reuse before completion.
            events.append(HarnessEvent(type="tool_use", tool_use_id=identifier, tool_name=tool_name,
                                       tool_input={**raw_input, "_acp": metadata}, raw=fields))
        status = fields.get("status")
        if status in ("completed", "failed", "cancelled"):
            output = fields.get("rawOutput", fields.get("content", ""))
            content = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
            events.append(HarnessEvent(type="tool_result", tool_use_id=identifier, tool_name=tool_name,
                                       content=content, is_error=status != "completed", raw=fields,
                                       tool_input={"_acp": metadata}))
        else:
            size = len(json.dumps(fields)) + len(json.dumps(metadata["observed_paths"]))
            self._call_bytes += size
            if len(self._calls) >= 256 or self._call_bytes > 1024 * 1024:
                io.fail_stream("native_output_overflow", "Antigravity tool observations exceeded the bounded handoff capacity")
            else:
                self._calls[identifier] = _AcpToolCall(fields, observed_paths, ambiguous_paths, size)
                if previous is not None and fields.get("kind") in ACP_FILE_KINDS:
                    new_paths = (observed_paths - previous.observed_paths
                                 if previous.fields.get("kind") in ACP_FILE_KINDS else observed_paths)
                    if new_paths:
                        events.append(HarnessEvent(type="tool_progress", tool_use_id=identifier, tool_name=tool_name,
                            tool_input={"_acp": {"kind": fields["kind"], "observed_paths": sorted(new_paths)}}))
        task = _native_task(io, fields, identifier)
        if task is not None:
            events.append(task)
        return events

    def _save_opening_proof(self, io: HarnessRun, reason: str) -> None:
        if self._proof is not None:
            return
        assert self._input is not None
        proof = self._input.model_copy(update={
            "state": "accepted", "acceptance_source": "prompt_response", "stop_reason": reason,
        })

        async def save() -> None:
            try:
                await io.record_input(proof)
            except Exception as error:
                io.fail_stream("native_input_recording_failed", io.format_exception(error))

        self._proof = asyncio.create_task(save(), name="antigravity-input-proof")

    def _save_nonoverlapping_opening_proof(self, io: HarnessRun, reason: object) -> None:
        if (not self._overlapping_input and isinstance(reason, str) and reason != "cancelled"
                and self._visible_diagnostic is None):
            self._save_opening_proof(io, reason)

    async def _validate_installed_opening(
        self, io: HarnessRun, replay: _OpeningReplay, reason: str, terminal: HarnessEvent,
    ) -> None:
        params = {"sessionId": replay.session_id}
        events = [terminal]
        try:
            await self._request(io, "session/close", params, cleanup=True)
            await self._request(io, "session/load", {**params, "cwd": ACP_CWD, "mcpServers": []},
                                on_write=replay.begin, on_result=replay.finish)
            # Installation and RPC acceptance are distinct facts. The exact
            # replay can corroborate which opening was accepted during overlap.
            self._save_opening_proof(io, reason)
            assert self._proof is not None
            await asyncio.shield(self._proof)
            io.require_live_input_history_commit()
            self._verified_history = replay.session_id
            await io.record_installed_input()
        except asyncio.CancelledError:
            self._verified_history = None
            raise
        except Exception as error:
            self._verified_history = None
            if io.admission_closed_at is not None:
                return
            details = self._redact(error.details) if isinstance(error, AcpRpcError) else None
            diagnostic = HarnessEvent(type="error", content=self._mask(str(error)), is_error=True,
                                      error_code=getattr(error, "error_code", None), error_details=details)
            terminal = HarnessEvent(
                type="result", is_error=True, session_id=replay.session_id,
                error_code="replay_installation_unknown", content="Antigravity could not verify the installed opening.",
            )
            events = [diagnostic, terminal]
        finally:
            self._opening = ()
            replay.expected = ()
            replay.written = False
        self._status = "failed" if terminal.is_error else "completed"
        try:
            await io.deliver_driver_output(lambda: ParseOutput(events, end_of_stream=True))
        except Exception as error:
            io.fail_stream("native_collection_incomplete", io.format_exception(error))

    def _maybe_finalize(self, io: HarnessRun, *, connected: bool = True) -> ParseOutput:
        frame = self._prompt_response
        if frame is None or self._steers:
            return ParseOutput()
        self._prompt_response = None
        assert self._input is not None
        reason = _object(frame.get("result")).get("stopReason")
        already_closed = io.admission_closed_at is not None
        complete = (
            reason == "end_turn" and not already_closed
            and self._visible_diagnostic is None and _text_diagnostic("".join(self._text)) is None
        )
        events = self._finish_output(complete=complete)
        if "error" in frame:
            error = AcpRpcError("session/prompt", frame["error"])
            self._status = "failed"
            events.append(HarnessEvent(type="result", is_error=True, error_code=error.error_code,
                                       content=self._mask(str(error)), error_details=self._redact(error.details)))
        else:
            assert isinstance(reason, str)
            diagnostic = self._visible_diagnostic
            code: str | None
            self._save_nonoverlapping_opening_proof(io, reason)
            if reason == "cancelled":
                self._status = "interrupted"
                code, content = "native_turn_interrupted", "Antigravity cancelled the prompt."
            else:
                self._status = "completed" if reason == "end_turn" and diagnostic is None else "failed"
                code, content = diagnostic or (None, f"Antigravity prompt ended: {reason}")
            terminal = HarnessEvent(type="result", session_id=self._session_id, is_error=self._status != "completed",
                                    error_code=code, content=None if self._status == "completed" else content)
            if io.needs_input_history_proof and not already_closed and reason != "cancelled" and diagnostic is None:
                if connected:
                    assert self._session_id is not None and self._opening
                    # Steering has already closed at the matching main reply.
                    # Keep the run lease only for the original control work.
                    io.close_acp_mcp_input()
                    self._status = None
                    replay = self._replay = _OpeningReplay(self._session_id, self._opening)
                    self._replay_validation = asyncio.create_task(
                        self._validate_installed_opening(io, replay, reason, terminal),
                        name="antigravity-opening-replay",
                    )
                    return ParseOutput(events)
                self._status = "failed"
                terminal = HarnessEvent(type="result", is_error=True, session_id=self._session_id,
                                        error_code="replay_installation_unknown",
                                        content="Antigravity disconnected before verifying the installed opening.")
            events.append(terminal)
        io.close_admission()
        return ParseOutput(events, end_of_stream=True)

    def receive_frame(self, io: HarnessRun, obj: dict[str, Any]) -> ParseOutput:
        _require_envelope(obj)
        method = obj.get("method")
        if method is None:
            correlation = (self._connection.generation, obj["id"])
            steer = self._steers.get(correlation)
            main = obj["id"] == self._prompt_id
            if main or (steer is not None and steer.write_started):
                if "result" in obj and obj["result"].get("stopReason") not in PROMPT_STOP_REASONS:
                    raise AcpProtocolError("ACP PromptResponse has an invalid stopReason")
                if main:
                    # Freeze only new steering here. Late output, authority
                    # and deadlines belong to the still-active conversation.
                    self._prompt_id = None
                    self._prompt_response = obj
                    # A nonce verified before overlap proves this opening
                    # input once its own response is observed. Commit it
                    # independently of any remaining RPCs or Stop.
                    if self._opening_observed_before_overlap and "result" in obj:
                        self._save_opening_proof(io, obj["result"]["stopReason"])
                else:
                    del self._steers[correlation]
                output = self._maybe_finalize(io)
                output.activity = True
                return output
            if not self._connection.resolve(obj):
                return ParseOutput(diagnostics=[(logging.DEBUG, "Ignored an unmatched ACP response")])
        elif "id" in obj:
            if method == "session/request_permission":
                io.reply_control(_encode(id=obj["id"], result={"outcome": {"outcome": "cancelled"}}))
            else:
                io.reply_control(_encode(id=obj["id"], error={"code": -32601, "message": "Method not found"}))
                io.fail_stream("native_protocol_failed", "Antigravity sent an unsupported ACP request")
        elif method == "session/update":
            params = _object(obj.get("params"))
            if self._replay is not None:
                self._replay.update(params)
                return ParseOutput()
            return self._update(io, params)
        return ParseOutput()

    async def interrupt(self, io: HarnessRun) -> None:
        if self._session_id is None:
            return
        params = {"sessionId": self._session_id}
        if self._replay_validation is not None:
            if self._verified_history is None:
                self._replay_validation.cancel()
        elif io.input_may_have_run and self._status is None:
            with suppress(OSError, RuntimeError):
                await io.write_control(_encode(method="session/cancel", params=params))
        await self._request(io, "session/close", params, cleanup=True)

    def connection_closed(self) -> list[HarnessEvent]:
        self._connection.close()
        self._prompt_id = None
        self._prompt_response = None
        self._steers.clear()
        return self._finish_output(complete=False)

    def connection_eof(self, io: HarnessRun, *, clean: bool) -> ParseOutput:
        frame = self._prompt_response
        if clean and frame is not None:
            # EOF closes in-flight correlations without adding any proof of
            # their input. Preserve the main response and collected prefix.
            self._connection.close()
            self._steers.clear()
            return self._maybe_finalize(io, connected=False)
        output = super().connection_eof(io, clean=clean)
        if frame is not None:
            # Flush the original diagnostic suffix before classifying the
            # matched response. This proof does not select a turn outcome.
            self._save_nonoverlapping_opening_proof(io, _object(frame.get("result")).get("stopReason"))
        return output

    async def finish_observations(self) -> None:
        validation = self._replay_validation
        if validation is not None:
            try:
                await asyncio.shield(validation)
            except asyncio.CancelledError:
                if not validation.cancelled():
                    raise
        if self._proof is not None:
            await asyncio.shield(self._proof)
