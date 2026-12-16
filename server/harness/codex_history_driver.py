"""Codex App Server control connection for one non-executing history operation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from . import codex_rpc
from .codex_app_server import initialize_connection
from .codex_items import NATIVE_LINE_BYTES, diagnostic_frame
from .codex_rpc import NativeProtocolError, RpcConnection
from .driver import RunDriver
from .driver_host import BusinessInputScope, DriverHost
from .events import HarnessEvent
from .profile import ParseOutput, RuntimeProfile, TurnContext


@dataclass
class _ForkResponse:
    request_id: str
    record: Callable[[dict[str, Any]], Awaitable[None]]
    fingerprint: str | None = None
    proof: asyncio.Task[None] | None = None


class HistoryDriver(RunDriver):
    input_in_argv = False
    multiplexed = True
    stdout_line_limit_bytes = NATIVE_LINE_BYTES

    def __init__(self, selected: RuntimeProfile, config_cwd: str,
                 operation: Callable[[HistoryDriver], Awaitable[dict[str, Any]]]) -> None:
        super().__init__(selected)
        self.config_cwd = config_cwd
        self.operation = operation
        self.result: dict[str, Any] = {}
        self._io: DriverHost | None = None
        self._scope: BusinessInputScope | None = None
        self._rpc = RpcConnection()
        self._creation: _ForkResponse | None = None

    @property
    def connection_generation(self) -> str:
        return self._rpc.generation

    async def start_input(self, io: DriverHost, context: TurnContext) -> None:
        self._io = io
        self._scope = io.capture_business_input()
        await initialize_connection(io, self._scope, self.config_cwd, self.request)
        self.result = await self.operation(self)

    async def request(self, method: str, params: dict[str, Any], *,
                      prepare: Callable[[str], Awaitable[None]] | None = None,
                      verify: Callable[[], None] | None = None,
                      record_created: Callable[[dict[str, Any]], Awaitable[None]] | None = None) -> dict[str, Any]:
        assert self._io is not None and self._scope is not None
        if method not in {"initialize", "config/read", "thread/fork", "thread/read", "thread/delete"}:
            raise NativeProtocolError(f"Unsupported native history control: {method}")
        with self._rpc.request(method, params) as request:
            async def checkpoint() -> None:
                assert prepare is not None
                await prepare(request.identifier)

            def claim() -> None:
                if verify is not None:
                    verify()
                if record_created is not None:
                    self._creation = _ForkResponse(request.identifier, record_created)

            await self._io.write_active_control(self._scope, request.data,
                prepare=checkpoint if prepare is not None else None, verify=claim)
            async with asyncio.timeout(codex_rpc.RPC_TIMEOUT):
                return await request.response

    def receive(self, obj: dict[str, Any]) -> ParseOutput:
        try:
            if "method" in obj:
                if obj["method"].startswith(("turn/", "item/")) or "id" in obj:
                    raise NativeProtocolError("Native history operation attempted implicit execution")
            elif self._creation is not None and obj.get("id") == self._creation.request_id:
                self._receive_creation(self._creation, obj)
            else:
                assert self._io is not None
                self._rpc.receive(obj, format_error=self._io.format_provider_error)
            return ParseOutput(activity=False)
        except Exception as error:
            self._rpc.reject_all(error, exclude=self._protected_creation())
            if self._io is not None:
                frame = self._io.format_provider_error(diagnostic_frame(obj))
                self._io.note_protocol_issue("fatal_protocol_error", json.dumps(frame), error=error)
                self._io.retire()
            return ParseOutput(events=[HarnessEvent(type="result", is_error=True,
                error_code="native_protocol_failed", content=str(error))], end_of_stream=True)

    def _receive_creation(self, creation: _ForkResponse, frame: dict[str, Any]) -> None:
        fingerprint = codex_rpc.frame_fingerprint(frame)
        if creation.fingerprint is not None:
            if fingerprint != creation.fingerprint:
                raise NativeProtocolError("Conflicting native fork responses for the original request")
            return
        creation.fingerprint = fingerprint
        if "error" in frame:
            if "result" in frame or not isinstance(frame["error"], dict):
                raise NativeProtocolError("Malformed native fork response")
            assert self._io is not None
            self._rpc.receive(frame, format_error=self._io.format_provider_error)
            return
        result = frame.get("result")
        if not isinstance(result, dict):
            raise NativeProtocolError("Malformed native fork response")
        creation.proof = asyncio.create_task(self._record_creation(creation, result), name="native-fork-proof")

    async def _record_creation(self, creation: _ForkResponse, result: dict[str, Any]) -> None:
        assert self._io is not None
        try:
            await creation.record(result)
        except Exception as error:
            self._rpc.reject(creation.request_id, error)
            self._io.fail_stream("native_fork_recording_failed", self._io.format_exception(error))
        else:
            self._rpc.resolve(creation.request_id, result)

    def _protected_creation(self) -> set[str]:
        return {self._creation.request_id} if self._creation is not None and self._creation.proof is not None else set()

    def connection_closed(self) -> None:
        self._rpc.close(NativeProtocolError("Native history connection ended without acknowledgment"),
                        exclude=self._protected_creation())

    async def finish_observations(self) -> None:
        if self._creation is not None and self._creation.proof is not None:
            await asyncio.shield(self._creation.proof)
