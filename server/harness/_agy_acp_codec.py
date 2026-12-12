"""Wire framing, RPC correlation and initialization shared by AGY peers."""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib.metadata import version
from typing import Any

from ..acp_stop_reasons import acp_prompt_stop

FRAME_LIMIT = 4 * 1024 * 1024 - 4096


AUTH_MESSAGES = {
    "authentication timed out",
    "please sign in to view available models",
    "authentication required",
}


class AcpProtocolError(RuntimeError):
    pass


def prompt_stop_reason(value: object) -> str:
    if not isinstance(value, str) or acp_prompt_stop(value) is None:
        raise AcpProtocolError("ACP PromptResponse has an invalid stopReason")
    return value


class AcpRpcError(AcpProtocolError):
    def __init__(self, method: str, error: dict[str, Any]) -> None:
        self.details = {**error, "method": method}
        message = error["message"].casefold().strip().rstrip(".")
        self.error_code = "auth_error" if message in AUTH_MESSAGES else str(error["code"])
        super().__init__(f"ACP {method} ({error['code']}): {error['message']}")


def object_fields(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _has_string_field(value: dict[str, Any], name: str) -> bool:
    field = value.get(name)
    return isinstance(field, str) and bool(field.strip())


def _is_base64(body: str) -> bool:
    try:
        base64.b64decode(body, validate=True)
    except ValueError:
        return False
    return True


def activity_content_block(value: Any) -> tuple[str, str] | None:
    """Extract the body of a supported block, including valid empty bodies."""
    content = object_fields(value)
    kind = content.get("type")
    match kind:
        case "text":
            body = content.get("text")
        case "image" | "audio":
            if not _has_string_field(content, "mimeType"):
                return None
            body = content.get("data")
        case "resource":
            resource = object_fields(content.get("resource"))
            if not _has_string_field(resource, "uri"):
                return None
            match ("text" in resource, "blob" in resource):
                case (True, False):
                    kind, body = "resource:text", resource["text"]
                case (False, True):
                    kind, body = "resource:blob", resource["blob"]
                case _:
                    return None
        case "resource_link":
            if not isinstance(content.get("name"), str) or not _has_string_field(content, "uri"):
                return None
            body = content.get("uri")
        case _:
            return None
    if not isinstance(body, str) or (kind in {"image", "audio", "resource:blob"} and not _is_base64(body)):
        return None
    return kind, body


def encode_frame(**frame: Any) -> bytes:
    data = (json.dumps({"jsonrpc": "2.0", **frame}, ensure_ascii=False, allow_nan=False,
                       separators=(",", ":")) + "\n").encode()
    if len(data) > FRAME_LIMIT:
        raise ValueError(f"ACP {frame.get('method', 'response')} exceeds the {FRAME_LIMIT}-byte frame limit")
    return data


def new_rpc_id() -> str:
    return f"octopus:{uuid.uuid4().hex}"


def _valid_id(value: Any) -> bool:
    return type(value) is int or isinstance(value, str)


def require_envelope(frame: dict[str, Any]) -> None:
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
          or ("error" in frame and (type(object_fields(frame["error"]).get("code")) is not int
                                    or not isinstance(frame["error"].get("message"), str)))):
        raise AcpProtocolError("Malformed ACP response")


class AcpConnection:
    """Control response correlation for one host, independent of process I/O."""

    def __init__(self) -> None:
        self.generation = uuid.uuid4().hex
        self._pending: dict[str, tuple[str, asyncio.Future[dict[str, Any]],
                                       Callable[[dict[str, Any]], None] | None, Callable[[], None] | None]] = {}
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    @asynccontextmanager
    async def request(
        self, method: str, params: dict[str, Any] | Callable[[str], dict[str, Any]], *,
        on_result: Callable[[dict[str, Any]], None] | None = None,
        on_error: Callable[[], None] | None = None,
    ) -> AsyncIterator[tuple[bytes | Callable[[str], bytes], asyncio.Future[dict[str, Any]]]]:
        if self._closed:
            raise AcpProtocolError("The ACP host disconnected")
        identifier = new_rpc_id()
        data: bytes | Callable[[str], bytes]
        if callable(params):
            def encode(cwd: str) -> bytes:
                return encode_frame(id=identifier, method=method, params=params(cwd))
            data = encode
        else:
            data = encode_frame(id=identifier, method=method, params=params)
        response: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[identifier] = (method, response, on_result, on_error)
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
        method, response, on_result, on_error = pending
        if not response.done():
            if "error" in frame:
                if on_error is not None:
                    on_error()
                response.set_exception(AcpRpcError(method, frame["error"]))
            else:
                result = frame["result"]
                try:
                    if on_result is not None:
                        on_result(result)
                except AcpProtocolError as error:
                    if on_error is not None:
                        on_error()
                    response.set_exception(error)
                else:
                    response.set_result(result)
        return True

    def close(self) -> None:
        self._closed = True
        for _, response, _, _ in self._pending.values():
            if not response.done():
                response.set_exception(AcpProtocolError("The ACP host disconnected"))


@dataclass(frozen=True)
class AcpCapabilities:
    close: bool
    load: bool
    resume: bool
    http_mcp: bool
    append_system_prompt: bool

    @classmethod
    def read(cls, result: dict[str, Any]) -> AcpCapabilities:
        if type(result.get("protocolVersion")) is not int or result["protocolVersion"] != 1:
            raise AcpProtocolError("Antigravity did not confirm ACP v1")
        caps = object_fields(result.get("agentCapabilities"))
        sessions = object_fields(caps.get("sessionCapabilities"))
        meta = object_fields(object_fields(caps.get("_meta")).get("antigravity"))
        return cls(
            close=isinstance(sessions.get("close"), dict),
            load=caps.get("loadSession") is True,
            resume=isinstance(sessions.get("resume"), dict),
            http_mcp=object_fields(caps.get("mcpCapabilities")).get("http") is True,
            append_system_prompt=object_fields(meta.get("systemPrompt")).get("append") is True,
        )


def client_info() -> dict[str, str]:
    return {"name": "octopus", "title": "Octopus", "version": version("octopus")}


def initialize_params(client_capabilities: dict[str, Any]) -> dict[str, Any]:
    return {"protocolVersion": 1, "clientCapabilities": client_capabilities, "clientInfo": client_info()}
