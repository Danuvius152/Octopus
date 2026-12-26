"""Codex one-shot text requests; this module has no model tool dispatcher."""

import argparse
import asyncio
import base64
import contextlib
import json
import os
import sys
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
import httpx

if TYPE_CHECKING or __package__:
    from .codex_rpc import FRAME_LIMIT_BYTES, NativeProtocolError, list_models
else:
    import importlib.util

    _rpc_spec = importlib.util.spec_from_file_location(
        "_codex_rpc", Path(__file__).with_name("codex_rpc.py")
    )
    assert _rpc_spec is not None and _rpc_spec.loader is not None
    _rpc_mod = importlib.util.module_from_spec(_rpc_spec)
    sys.modules[_rpc_spec.name] = _rpc_mod
    _rpc_spec.loader.exec_module(_rpc_mod)
    FRAME_LIMIT_BYTES = _rpc_mod.FRAME_LIMIT_BYTES
    NativeProtocolError = _rpc_mod.NativeProtocolError
    list_models = _rpc_mod.list_models

RESPONSES_URL = "https://chatgpt.com/backend-api/codex/responses"
_ALLOWED_CONTROL_METHODS = frozenset({"getAuthStatus", "model/list", "config/read"})
ControlRequest = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


def response_events(response: httpx.Response) -> Iterator[dict[str, Any]]:
    data: list[str] = []
    for line in response.iter_lines():
        if line.startswith("data:"):
            value = line[5:]
            data.append(value[1:] if value.startswith(" ") else value)
        elif not line and data:
            payload = "\n".join(data)
            data.clear()
            if payload == "[DONE]":
                continue
            event = json.loads(payload)
            if not isinstance(event, dict):
                raise ValueError("Invalid one-shot response event")
            yield event


async def control_request(proc: asyncio.subprocess.Process, identifier: int, method: str, params: dict) -> dict:
    """One sequential control reply. The caller owns the process and deadline."""
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write((json.dumps({"id": identifier, "method": method, "params": params}) + "\n").encode())
    await proc.stdin.drain()
    while line := await proc.stdout.readline():
        frame = json.loads(line)
        if not isinstance(frame, dict):
            raise ValueError("Invalid Codex control response")
        if frame.get("id") == identifier:
            if "error" in frame or not isinstance(frame.get("result"), dict):
                raise ValueError("Codex native control request failed")
            return frame["result"]
    raise ValueError("Codex native control ended without a reply")


async def initialize_control(proc: asyncio.subprocess.Process) -> None:
    await control_request(proc, 1, "initialize", {"clientInfo": {"name": "octopus_text", "version": "1"}})
    assert proc.stdin is not None
    proc.stdin.write(b'{"method":"initialized","params":{}}\n')
    await proc.stdin.drain()


async def _reap_control_process(proc: asyncio.subprocess.Process) -> None:
    # An unread full pipe pauses the transport, so an already registered
    # Process.wait() may not wake even after the child has been reaped.
    async def discard_output() -> None:
        if proc.stdout is not None:
            while await proc.stdout.read(65536):
                pass

    drain = asyncio.create_task(discard_output())
    try:
        await _stop_control_process(proc)
    finally:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)


async def _stop_control_process(proc: asyncio.subprocess.Process) -> None:
    if proc.stdin is not None and not proc.stdin.is_closing():
        with contextlib.suppress(OSError):
            proc.stdin.close()
    if proc.returncode is None:
        try:
            await asyncio.wait_for(proc.wait(), 0.5)
        except TimeoutError:
            pass
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 2)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            # A descendant can keep stdout open after the direct child exits.
            while proc.returncode is None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), 0.5)


@contextlib.asynccontextmanager
async def control_session(binary: str, home: Path) -> AsyncIterator[ControlRequest]:
    """Own one `codex app-server` control connection across sequential reads.

    The common one-shot process group owns this child as well. No separate
    OAuth writer or model/tool execution is installed in this control client.
    """
    with tempfile.TemporaryDirectory(prefix="octopus-text-control-") as cwd:
        proc = await asyncio.create_subprocess_exec(
            binary, "app-server", cwd=cwd, env={**os.environ, "CODEX_HOME": str(home)},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            limit=FRAME_LIMIT_BYTES,
        )
        try:
            async with asyncio.timeout(30):
                await initialize_control(proc)
            identifier = 1

            async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
                nonlocal identifier
                if method not in _ALLOWED_CONTROL_METHODS:
                    raise ValueError("Unsupported one-shot native control operation")
                identifier += 1
                async with asyncio.timeout(30):
                    return await control_request(proc, identifier, method, params)

            yield request
        finally:
            # Mirror server.aio.complete_cleanup; keep inline so -I standalone
            # execution avoids loading parent package modules.
            reap = asyncio.create_task(_reap_control_process(proc))
            cancelled: asyncio.CancelledError | None = None
            with anyio.CancelScope(shield=True):
                while not reap.done():
                    try:
                        await asyncio.shield(reap)
                    except asyncio.CancelledError as error:
                        if cancelled is None:
                            cancelled = error
            reap.result()
            if cancelled is not None:
                raise cancelled


async def _native_default(binary: str, home: Path, method: str, params: dict[str, Any]) -> dict[str, Any]:
    """Read native settings or refresh native auth; never start a model thread."""
    if method not in _ALLOWED_CONTROL_METHODS:
        raise ValueError("Unsupported one-shot native control operation")
    async with control_session(binary, home) as request:
        return await request(method, params)


native: Callable[[str, Path, str, dict[str, Any]], Awaitable[dict[str, Any]]] = _native_default


@contextlib.asynccontextmanager
async def _control_requester(binary: str, home: Path) -> AsyncIterator[ControlRequest]:
    if native is _native_default:
        async with control_session(binary, home) as session_request:
            yield session_request
        return

    async def invoke(method: str, params: dict[str, Any]) -> dict[str, Any]:
        return await native(binary, home, method, params)

    yield invoke


async def _credentials_with(request: ControlRequest, *, refresh: bool = False) -> tuple[str, str | None]:
    # This installed native control operation resolves the selected keystore
    # itself. Never infer native storage selection from a leftover auth.json.
    data = await request("getAuthStatus", {"includeToken": True, "refreshToken": refresh})
    if not isinstance(data, dict) or data.get("authMethod") != "chatgpt":
        raise ValueError("A managed ChatGPT subscription login is required")
    token = data.get("authToken")
    if not isinstance(token, str) or not token:
        raise ValueError("The selected ChatGPT login is incomplete")
    account = None
    if token.count(".") == 2:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if not isinstance(claims, dict) or not isinstance(claims.get("https://api.openai.com/auth", {}), dict):
            raise ValueError("The selected ChatGPT token has invalid account claims")
        account = claims.get("https://api.openai.com/auth", {}).get("chatgpt_account_id")
        if account is not None and not isinstance(account, str):
            raise ValueError("The selected ChatGPT token has invalid account identity")
    return token, account


def credentials(binary: str, home: Path, *, refresh: bool = False) -> tuple[str, str | None]:
    async def run() -> tuple[str, str | None]:
        async with _control_requester(binary, home) as request:
            return await _credentials_with(request, refresh=refresh)

    return asyncio.run(run())


async def _resolve_and_complete_with(
    client: httpx.Client, *, request: ControlRequest, prompt: str,
    model: str, effort: str | None = None, tier: str = "default",
) -> str:
    captured = await _credentials_with(request)
    try:
        return complete(
            client, token=captured[0], account=captured[1], prompt=prompt,
            model=model, effort=effort, tier=tier,
        )
    except httpx.HTTPStatusError as error:
        if error.response.status_code != 401:
            raise
    # A concurrent native refresh or reauthorization takes precedence. Only a
    # rejected, still-current login asks Codex to refresh its own auth store.
    current = await _credentials_with(request)
    token, account = await _credentials_with(request, refresh=True) if current == captured else current
    return complete(
        client, token=token, account=account, prompt=prompt,
        model=model, effort=effort, tier=tier,
    )


def resolve_and_complete(client: httpx.Client, *, home: Path, binary: str, prompt: str,
                         model: str, effort: str | None = None, tier: str = "default") -> str:
    async def run() -> str:
        async with _control_requester(binary, home) as request:
            return await _resolve_and_complete_with(
                client, request=request, prompt=prompt, model=model, effort=effort, tier=tier,
            )

    return asyncio.run(run())


def complete(client: httpx.Client, *, token: str, account: str | None, prompt: str,
             model: str, effort: str | None = None, tier: str = "default") -> str:
    payload: dict[str, Any] = {
        "model": model, "stream": True, "store": False,
        "instructions": "Complete the supplied text task.",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}],
        "tools": [], "tool_choice": "none", "parallel_tool_calls": False,
        "service_tier": tier,
    }
    if effort:
        payload["reasoning"] = {"effort": effort}
    headers = {"Authorization": "Bearer " + token, "originator": "codex_cli_rs"}
    if account:
        headers["ChatGPT-Account-Id"] = account
    with client.stream("POST", RESPONSES_URL, json=payload, headers=headers) as response:
        response.raise_for_status()
        for event in response_events(response):
            if event.get("type") in {"response.output_item.added", "response.output_item.done"}:
                if event.get("item", {}).get("type") not in {"message", "reasoning"}:
                    raise ValueError("One-shot response attempted a non-text operation")
            if event.get("type") in {"response.failed", "response.incomplete", "error"}:
                raise ValueError("One-shot response did not complete")
            if event.get("type") == "response.completed":
                result = event["response"]
                if result.get("status") != "completed":
                    raise ValueError("One-shot response has no successful terminal status")
                output = result.get("output", [])
                if any(item.get("type") not in {"message", "reasoning"} for item in output):
                    raise ValueError("One-shot response contained a non-text operation")
                return "\n".join(part["text"] for item in output if item.get("role") == "assistant"
                                 for part in item.get("content", []) if part.get("type") == "output_text")
    raise ValueError("One-shot stream ended before completion")


async def _effective_options_with(
    request: ControlRequest, cwd: str, model: str | None, effort: str | None,
) -> tuple[str, str | None]:
    if model is not None and effort is not None:
        return model, effort
    config = (await request("config/read", {"includeLayers": False, "cwd": cwd}))["config"]
    model = model or config.get("model")
    effort = effort or config.get("model_reasoning_effort")
    if model and effort:
        return model, effort
    async for option in list_models(request):
        if option.get("model") == model or model is None and option.get("isDefault"):
            return option["model"], effort or option.get("defaultReasoningEffort")
    if model is not None:
        return model, effort
    raise ValueError("Codex did not advertise a default model")


def effective_options(binary: str, home: Path, cwd: str, model: str | None,
                      effort: str | None) -> tuple[str, str | None]:
    if model is not None and effort is not None:
        return model, effort

    async def run() -> tuple[str, str | None]:
        async with _control_requester(binary, home) as request:
            return await _effective_options_with(request, cwd, model, effort)

    return asyncio.run(run())


async def _run_main(args: argparse.Namespace) -> str:
    async with _control_requester(args.codex, args.home) as request:
        model, effort = await _effective_options_with(request, os.getcwd(), args.model, args.effort)
        with httpx.Client(timeout=60) as client:
            return await _resolve_and_complete_with(
                client, request=request, prompt=args.prompt, model=model, effort=effort,
                tier="priority" if args.tier == "fast" else args.tier,
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="One model text request without executable tools")
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--codex", required=True)
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--tier", choices=("default", "fast", "priority"), default="default")
    parser.add_argument("prompt")
    args = parser.parse_args()
    try:
        text = asyncio.run(_run_main(args))
        print(json.dumps({"text": text}))
        return 0
    except (OSError, ValueError, TimeoutError, NativeProtocolError, httpx.HTTPError) as error:
        # Provider/CLI diagnostics may contain bearer tokens. Report only the
        # failure class and HTTP status; the parent owns final outcome mapping.
        status = f" status={error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else ""
        print(f"Codex text request failed: {type(error).__name__}{status}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
