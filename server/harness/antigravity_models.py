"""Antigravity CLI candidates and paired ACP model settings."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .antigravity_acp import (
    AcpConnection,
    AcpProtocolError,
    _encode,
    _initialize_params,
    _require_envelope,
    _validate_initialize,
)
from .model_settings import ModelOption, ModelSettings
from .profile import ManagedProbeRunner
from .run import _which_with_fallback, parse_json_line

ACP_ARGS = ("acp", "--process-per-session", "--dangerously-skip-permissions")


@dataclass(frozen=True)
class Select:
    current: str
    labels: dict[str, str]


@dataclass(frozen=True)
class AcpModelOptions:
    model: Select
    thought: Select | None

    @classmethod
    def read(cls, result: dict[str, Any]) -> AcpModelOptions:
        options = result.get("configOptions")
        if not isinstance(options, list) or any(not isinstance(value, dict) for value in options):
            raise AcpProtocolError("Antigravity did not return complete model controls")
        by_id: dict[str, dict[str, Any]] = {}
        for fields in options:
            identifier = fields.get("id")
            if not isinstance(identifier, str) or not identifier or identifier in by_id:
                raise AcpProtocolError("Antigravity did not return complete control identities")
            by_id[identifier] = fields

        def select(identifier: str) -> Select | None:
            field = by_id.get(identifier)
            if field is None:
                return None
            choices = field.get("options")
            if field.get("type") != "select" or not isinstance(choices, list):
                raise AcpProtocolError(f"Antigravity did not return complete {identifier} choices")
            labels: dict[str, str] = {}
            for choice in choices:
                value, name = (choice.get("value"), choice.get("name")) if isinstance(choice, dict) else (None, None)
                if (not isinstance(value, str) or not value or value in labels
                        or not isinstance(name, str) or not name):
                    raise AcpProtocolError(f"Antigravity returned invalid {identifier} choices")
                labels[value] = name
            current = field.get("currentValue")
            if not isinstance(current, str) or current not in labels:
                raise AcpProtocolError(f"Antigravity did not confirm the current {identifier}")
            return Select(current, labels)

        model = select("model")
        if model is None:
            raise AcpProtocolError("Antigravity did not confirm the current model")
        return cls(model, select("thought_level"))

    def catalog(self, initial: AcpModelOptions, target: str) -> ModelSettings:
        selected = self.model.current
        verified = target == selected
        models = []
        for identifier, name in self.model.labels.items():
            evidence = verified and identifier == selected
            labels = self.thought.labels if evidence and self.thought is not None else {}
            models.append(ModelOption(
                identifier, name, reasoning_efforts=list(labels), service_tier_support="unsupported",
                reasoning_effort_support=("supported" if labels else "unsupported") if evidence else "unknown",
                reasoning_effort_labels=labels,
                default_reasoning_effort=initial.thought.current
                if initial.thought is not None and initial.thought.current in labels else None,
            ))
        return ModelSettings(
            models=models, default_model=initial.model.current,
            default_reasoning_effort=initial.thought.current if initial.thought is not None else None,
            reasoning_effort_support="unknown",
            models_verified=True,
            selected_model_verified=verified,
            catalog_error=None if verified else "Antigravity could not verify the selected model.",
        )


def discovery_identity(binary: str, cwd: str | None) -> tuple[object, ...]:
    def revision(path: Path) -> tuple[int, int, int, int, int] | None:
        try:
            info = path.stat()
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        except OSError:
            return None

    executable = Path(_which_with_fallback(binary) or binary)
    home = Path.home()
    config_root = home / ".gemini" / "antigravity-cli"
    project = Path(cwd) if cwd else None
    project_revisions = tuple(revision(project / path) for path in (
        ".agents/settings.json", ".gemini/settings.json", ".gemini/antigravity-cli/settings.json",
    )) if project is not None else ()
    return (
        executable, revision(executable), os.getuid(), config_root, revision(config_root / "settings.json"),
        revision(config_root / "antigravity-oauth-token"), project_revisions,
        _initialize_params()["clientInfo"]["version"],
    )


async def _cli_candidates(binary: str, probe: ManagedProbeRunner) -> ModelSettings:
    async def read(process: asyncio.subprocess.Process) -> list[ModelOption]:
        assert process.stdout is not None and process.stderr is not None
        discard = asyncio.create_task(_discard_output(process.stderr))
        try:
            raw = bytearray()
            while chunk := await process.stdout.read(64 * 1024):
                raw.extend(chunk)
                if len(raw) > 512 * 1024:
                    raise ValueError("Antigravity model directory exceeds its output limit")
            result = json.loads(raw)
            if await process.wait() != 0 or not isinstance(result, dict) or not isinstance(result.get("response"), str):
                raise ValueError("Antigravity model directory is unavailable")
        finally:
            discard.cancel()
            await asyncio.gather(discard, return_exceptions=True)
        choices: dict[str, ModelOption] = {}
        for line in result["response"].splitlines():
            identifier, separator, label = line.partition("\t")
            if not separator or not identifier.strip() or not label.strip():
                continue
            choices.setdefault(identifier, ModelOption(identifier, label, service_tier_support="unsupported"))
        if not choices:
            raise ValueError("Antigravity did not report any models")
        return list(choices.values())

    models = await probe([binary, "--output-format", "json", "models"], {}, read)
    return ModelSettings(models=models, reasoning_effort_support="unknown", models_verified=False)


async def _discard_output(stream: asyncio.StreamReader) -> None:
    while await stream.read(65536):
        pass


async def _acp_catalog(process: asyncio.subprocess.Process, model: str) -> ModelSettings:
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None
    writer, reader = process.stdin, process.stdout
    connection = AcpConnection()
    discard = asyncio.create_task(_discard_output(process.stderr))

    async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        async with connection.request(method, params) as (data, response):
            writer.write(data)
            await writer.drain()
            while not response.done():
                raw = await reader.readline()
                frame = parse_json_line(raw.decode(), strict=True) if raw else None
                if frame is None:
                    raise AcpProtocolError("Antigravity returned incomplete discovery output")
                _require_envelope(frame)
                if "method" not in frame:
                    connection.resolve(frame)
                elif "id" in frame:
                    if frame["method"] == "session/request_permission":
                        reply = _encode(id=frame["id"], result={"outcome": {"outcome": "cancelled"}})
                    else:
                        reply = _encode(id=frame["id"], error={"code": -32601, "message": "Unsupported probe request"})
                    writer.write(reply)
                    await writer.drain()
            return await response

    try:
        _validate_initialize(await request("initialize", _initialize_params()), resume=False)
        # The child inherited its cwd through the authorized directory FD.
        # Bind the wire request to that same directory, even if its path moves.
        opened = await request("session/new", {"cwd": "/proc/self/cwd", "mcpServers": []})
        session = opened.get("sessionId")
        if not isinstance(session, str) or not session:
            raise AcpProtocolError("Antigravity did not return a discovery session")
        try:
            initial = AcpModelOptions.read(opened)
            target = model or initial.model.current
            selected = initial
            if target != initial.model.current and target in initial.model.labels:
                selected = AcpModelOptions.read(await request("session/set_config_option", {
                    "sessionId": session, "configId": "model", "value": target,
                }))
            return selected.catalog(initial, target)
        finally:
            # Retirement still owns the subprocess if the peer will not close.
            with suppress(AcpProtocolError, OSError, TimeoutError, ValueError):
                async with asyncio.timeout(1.0):
                    await request("session/close", {"sessionId": session})
    finally:
        connection.close()
        discard.cancel()
        await asyncio.gather(discard, return_exceptions=True)


async def discover(binary: str, model: str | None, probe: ManagedProbeRunner) -> ModelSettings:
    # Reserve time in the interactive discovery budget for readable CLI candidates.
    precise_budget = asyncio.timeout(8.0)
    try:
        if model is not None:
            async with precise_budget:
                return await probe([binary, *ACP_ARGS], {}, lambda process: _acp_catalog(process, model), interactive=True)
        return await _cli_candidates(binary, probe)
    except (AcpProtocolError, OSError, ValueError, TimeoutError) as error:
        if isinstance(error, TimeoutError) and not precise_budget.expired():
            raise
        # Never use peer error bodies as catalog labels or validation messages.
        message = "Antigravity model settings are unavailable. Check the host login and try again."
        if model is not None:
            try:
                candidates = await _cli_candidates(binary, probe)
                candidates.catalog_error = message
                return candidates
            except (OSError, ValueError):
                pass
        return ModelSettings(catalog_error=message, reasoning_effort_support="unknown", models_verified=False)
