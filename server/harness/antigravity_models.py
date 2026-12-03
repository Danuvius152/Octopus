"""Antigravity CLI candidates and paired ACP model settings."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ..file_viewer import WorkingDirectoryUnavailable
from ._agy_acp_codec import (
    AcpCapabilities,
    AcpConnection,
    AcpProtocolError,
    AcpRpcError,
    client_info,
    encode_frame,
    initialize_params,
    require_envelope,
)
from ._agy_mcp_config import file_revision
from .model_settings import ModelOption, ModelSettings, NativeModelDefaults
from .profile import ManagedProbeRunner, SpawnAuthorizer
from .run import (
    _which_with_fallback,
    parse_json_line,
    require_process_working_directory,
)

ACP_ARGS = ("acp", "--process-per-session", "--dangerously-skip-permissions")


@dataclass(frozen=True)
class Select:
    current: str
    labels: dict[str, str]


class InvalidAcpControl(AcpProtocolError):
    def __init__(self, field: Literal["model", "reasoning_effort"], message: str) -> None:
        self.field = field
        super().__init__(message)


_CONTROL_FIELDS: dict[str, Literal["model", "reasoning_effort"]] = {
    "model": "model",
    "thought_level": "reasoning_effort",
}


@dataclass(frozen=True)
class AcpModelOptions:
    model: Select
    thought: Select | None
    thought_verified: bool = True

    @classmethod
    def read(cls, result: dict[str, Any], *, allow_unknown_effort: bool = False) -> AcpModelOptions:
        options = result.get("configOptions")
        if not isinstance(options, list) or any(not isinstance(value, dict) for value in options):
            raise AcpProtocolError("Antigravity did not return complete model controls")
        by_id: dict[str, dict[str, Any]] = {}
        duplicated: set[str] = set()
        for fields in options:
            identifier = fields.get("id")
            if not isinstance(identifier, str) or not identifier:
                raise AcpProtocolError("Antigravity did not return complete control identities")
            if identifier in by_id:
                if identifier not in _CONTROL_FIELDS:
                    raise AcpProtocolError("Antigravity did not return complete control identities")
                duplicated.add(identifier)
            by_id[identifier] = fields

        def select(identifier: str) -> Select | None:
            field = by_id.get(identifier)
            if field is None:
                return None
            setting = _CONTROL_FIELDS[identifier]
            if identifier in duplicated:
                raise InvalidAcpControl(setting, f"Antigravity returned duplicate {identifier} controls")
            choices = field.get("options")
            if field.get("type") != "select" or not isinstance(choices, list):
                raise InvalidAcpControl(setting, f"Antigravity did not return complete {identifier} choices")
            labels: dict[str, str] = {}
            for choice in choices:
                value, name = (choice.get("value"), choice.get("name")) if isinstance(choice, dict) else (None, None)
                if (not isinstance(value, str) or not value or value in labels
                        or not isinstance(name, str) or not name):
                    raise InvalidAcpControl(setting, f"Antigravity returned invalid {identifier} choices")
                labels[value] = name
            current = field.get("currentValue")
            if not isinstance(current, str) or current not in labels:
                raise InvalidAcpControl(setting, f"Antigravity did not confirm the current {identifier}")
            return Select(current, labels)

        model = select("model")
        if model is None:
            raise InvalidAcpControl("model", "Antigravity did not confirm the current model")
        try:
            thought = select("thought_level")
        except InvalidAcpControl:
            if not allow_unknown_effort:
                raise
            return cls(model, None, thought_verified=False)
        return cls(model, thought)

    def native_defaults(self) -> NativeModelDefaults:
        return NativeModelDefaults(self.model.current, self.thought.current if self.thought is not None else None)

    def selected_option(self, defaults: NativeModelDefaults | None) -> ModelOption:
        model = self.model.current
        if not self.thought_verified:
            return ModelOption(model, self.model.labels[model], service_tier_support="unsupported")
        labels = self.thought.labels if self.thought is not None else {}
        return ModelOption(
            model, self.model.labels[model], reasoning_efforts=list(labels), service_tier_support="unsupported",
            reasoning_effort_support="supported" if labels else "unsupported", reasoning_effort_labels=labels,
            default_reasoning_effort=defaults.reasoning_effort if defaults is not None and model == defaults.model else None,
        )

    def catalog(self, initial: AcpModelOptions, target: str) -> ModelSettings:
        verified = target == self.model.current
        defaults = initial.native_defaults()
        models = [
            self.selected_option(defaults) if verified and identifier == target
            else ModelOption(identifier, name, service_tier_support="unsupported")
            for identifier, name in self.model.labels.items()
        ]
        return ModelSettings(
            models=models, default_model=defaults.model, default_reasoning_effort=defaults.reasoning_effort,
            reasoning_effort_support="unknown",
            models_verified=True,
            selected_model_verified=verified,
            catalog_error=None if verified else "Antigravity could not verify the selected model.",
        )


def discovery_identity(binary: str, cwd: str | None) -> tuple[object, ...]:
    def revision(path: Path) -> tuple[int, int, int, int, int] | None:
        try:
            return file_revision(path.stat())
        except OSError:
            return None

    executable = Path(_which_with_fallback(binary) or os.path.join(os.getcwd(), binary))
    home = Path.home()
    config_root = home / ".gemini" / "antigravity-cli"
    project = Path(cwd) if cwd else None
    project_revisions = tuple(revision(project / path) for path in (
        ".agents/settings.json", ".gemini/settings.json", ".gemini/antigravity-cli/settings.json",
    )) if project is not None else ()
    return (
        executable, revision(executable), os.getuid(), config_root, revision(config_root / "settings.json"),
        revision(config_root / "antigravity-oauth-token"), project_revisions,
        client_info()["version"],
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


async def _acp_catalog(
    process: asyncio.subprocess.Process, model: str, working_dir: str, authorize: SpawnAuthorizer,
) -> ModelSettings:
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None
    writer, reader = process.stdin, process.stdout
    connection = AcpConnection()
    discard = asyncio.create_task(_discard_output(process.stderr))

    async def require_directory() -> None:
        directory = await authorize()
        if directory is None:
            raise WorkingDirectoryUnavailable()
        try:
            with directory as fd:
                require_process_working_directory(process.pid, working_dir, os.fstat(fd))
        except OSError as error:
            raise WorkingDirectoryUnavailable() from error

    async def request(method: str, params: dict[str, Any], *, bind_cwd: bool = False) -> dict[str, Any]:
        async with connection.request(method, params) as (data, response):
            assert isinstance(data, bytes)
            if bind_cwd:
                await require_directory()
            writer.write(data)
            await writer.drain()
            while not response.done():
                raw = await reader.readline()
                frame = parse_json_line(raw.decode(), strict=True) if raw else None
                if frame is None:
                    raise AcpProtocolError("Antigravity returned incomplete discovery output")
                require_envelope(frame)
                if "method" not in frame:
                    connection.resolve(frame)
                elif "id" in frame:
                    if frame["method"] == "session/request_permission":
                        reply = encode_frame(id=frame["id"], result={"outcome": {"outcome": "cancelled"}})
                    else:
                        reply = encode_frame(id=frame["id"], error={"code": -32601, "message": "Unsupported probe request"})
                    writer.write(reply)
                    await writer.drain()
            return await response

    try:
        initialized = await request("initialize", initialize_params({}))
        capabilities = AcpCapabilities.read(initialized)
        opened = await request("session/new", {"cwd": working_dir, "mcpServers": []}, bind_cwd=True)
        session = opened.get("sessionId")
        if not isinstance(session, str) or not session:
            raise AcpProtocolError("Antigravity did not return a discovery session")
        try:
            initial = AcpModelOptions.read(opened)
            target = model or initial.model.current
            selected = initial
            if target != initial.model.current and target in initial.model.labels:
                try:
                    changed = await request("session/set_config_option", {
                        "sessionId": session, "configId": "model", "value": target,
                    })
                except AcpRpcError as error:
                    # Invalid parameters confirms a target refusal. Auth and
                    # other errors cannot verify the target.
                    if error.error_code != "-32602":
                        raise
                else:
                    selected = AcpModelOptions.read(changed, allow_unknown_effort=True)
            await require_directory()
            return selected.catalog(initial, target)
        finally:
            # Retirement still owns the subprocess if the peer will not close.
            if capabilities.close:
                with suppress(AcpProtocolError, OSError, TimeoutError, ValueError):
                    async with asyncio.timeout(1.0):
                        await request("session/close", {"sessionId": session})
    finally:
        connection.close()
        discard.cancel()
        await asyncio.gather(discard, return_exceptions=True)


async def discover(
    binary: str, model: str | None, working_dir: str | None, probe: ManagedProbeRunner, authorize: SpawnAuthorizer | None,
    *, defaults_only: bool = False,
) -> ModelSettings:
    # Reserve time in the interactive discovery budget for readable CLI candidates.
    precise_budget = asyncio.timeout(8.0)
    try:
        if model is not None:
            if authorize is None or working_dir is None:
                raise WorkingDirectoryUnavailable()
            bound_authority = authorize
            bound_dir = working_dir
            async with precise_budget:
                return await probe([binary, *ACP_ARGS], {},
                                   lambda process: _acp_catalog(process, model, bound_dir, bound_authority), interactive=True)
        return await _cli_candidates(binary, probe)
    except (AcpProtocolError, OSError, ValueError, TimeoutError) as error:
        if isinstance(error, TimeoutError) and not precise_budget.expired():
            raise
        # Never use peer error bodies as catalog labels or validation messages.
        message = "Antigravity model settings are unavailable. Check the host login and try again."
        catalog = ModelSettings(reasoning_effort_support="unknown", models_verified=False)
        if model is not None and not defaults_only:
            try:
                catalog = await _cli_candidates(binary, probe)
            except (OSError, ValueError):
                pass
        catalog.catalog_error = message
        if isinstance(error, InvalidAcpControl):
            catalog.unverified_control = error.field
        return catalog
