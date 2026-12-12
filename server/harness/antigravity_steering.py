"""Match ACP steering against release evidence for the effective process recipe."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

from ..config import settings
from ..runtime_records import AcpSteerContract
from ._agy_acp_codec import AcpCapabilities, object_fields
from .antigravity_execution import AcpReleaseProcess, identify_release_process
from .driver_host import DriverHost
from .profile import McpServerEntry, TurnContext


@dataclass(frozen=True)
class AcpMcpRoute:
    name: str
    path: str
    loading: Literal["builtin-eager", "connector-lazy"]
    tools: tuple[str, ...]
    timeout_seconds: int | None


@dataclass(frozen=True)
class AcpSteerRelease:
    name: str
    executable_sha256: str
    platform: str
    arguments: tuple[str, ...]
    auto_updates_disabled: bool
    config_sha256: tuple[str | None, ...]
    peer_capabilities: AcpCapabilities
    client_capabilities: dict[str, Any]
    session_method: Literal["session/new", "session/resume"]
    model: str
    effort: str | None
    configuration: dict[str, str]
    mcp_routes: tuple[AcpMcpRoute, ...]
    sealed_login_view: bool = False

    @property
    def contract(self) -> AcpSteerContract:
        return AcpSteerContract(protocol="acp-v1", recipe=self.name)


# Pin the observed values independently of the current launch defaults and
# tool inventory. A change on either side requires new release evidence.
RELEASED_ACP_STEERING: tuple[AcpSteerRelease, ...] = (
    AcpSteerRelease(
        name="agy-1.5.29-linux-x86_64-bg-new",
        executable_sha256="1cb441ddb6f4dd38e8c3a1e1bf1e11b9509da7a2deac5d1e9bba9de27111a608",
        platform="linux-x86_64",
        arguments=("acp", "--process-per-session", "--dangerously-skip-permissions"),
        auto_updates_disabled=True,
        config_sha256=(None,) * 9,
        peer_capabilities=AcpCapabilities(
            close=True, load=True, resume=True, http_mcp=True, append_system_prompt=True,
        ),
        client_capabilities={"session": {"compaction": {}}},
        session_method="session/new",
        model="gemini-4-hydrogen",
        effort="low",
        configuration={"model": "gemini-4-hydrogen", "thought_level": "low", "mode": "default"},
        mcp_routes=(AcpMcpRoute("bg", "/mcp/bg/mcp", "builtin-eager", ("cancel", "list", "run"), None),),
        sealed_login_view=True,
    ),
)


async def match_release_launch(
    releases: tuple[AcpSteerRelease, ...], io: DriverHost, context: TurnContext,
    capabilities: AcpCapabilities, client: dict[str, Any],
    method: Literal["session/new", "session/resume"],
) -> tuple[tuple[AcpSteerRelease, ...], AcpReleaseProcess | None]:
    launch, executable = io.direct_acp_launch, io.prepared_executable
    if not releases or launch is None or executable is None or not io.mcp_input_available:
        return (), None
    platform = os.uname()
    matches = tuple(release for release in releases if (
        release.platform == f"{platform.sysname.lower()}-{platform.machine}"
        and release.sealed_login_view == (launch.verify_login_view is not None)
        and release.arguments == launch.arguments
        and release.auto_updates_disabled == launch.auto_updates_disabled
        and release.peer_capabilities == capabilities and release.client_capabilities == client
        and release.session_method == method and release.model == context.model
        and release.effort == context.reasoning_effort
    ))
    if not matches:
        return (), None
    actual = await asyncio.to_thread(identify_release_process, launch, executable, context.working_dir)
    if actual is None:
        return (), None
    return tuple(release for release in matches if (
        release.executable_sha256 == actual.executable_sha256 and release.config_sha256 == actual.config_sha256
    )), actual


def bound_mcp_routes(
    params: dict[str, Any], entries: list[McpServerEntry], identities: dict[str, tuple[str, str]],
) -> tuple[AcpMcpRoute, ...] | None:
    """Describe actual session/new or resume parameters without bearer data."""
    meta = object_fields(object_fields(params.get("_meta")).get("antigravity"))
    eager = meta.get("eagerMcpServers", [])
    wire = params.get("mcpServers")
    if not isinstance(wire, list) or len(wire) != len(entries) or not isinstance(eager, list):
        return None
    if eager != [entry.key for entry in entries if entry.installation_id is None]:
        return None
    routes: list[AcpMcpRoute] = []
    for entry, server in zip(entries, wire, strict=True):
        if not entry.is_http or not entry.credential or server != {
            "type": "http", "name": entry.key, "url": entry.url,
            "headers": [{"name": "Authorization", "value": f"Bearer {entry.credential}"}],
        }:
            return None
        url = urlsplit(entry.url)
        if (url.scheme != "http" or url.netloc != f"127.0.0.1:{settings.port}"
                or url.query or url.fragment or not url.path.startswith("/mcp/") or not url.path.endswith("/mcp")):
            return None
        tools = tuple(sorted(tool for server_key, tool in identities.values() if server_key == entry.key))
        if not tools:
            return None
        key = entry.key
        if entry.installation_id is not None:
            key = key.removesuffix(f"_{entry.installation_id[:6]}")
            if key == entry.key:
                return None
        routes.append(AcpMcpRoute(
            key, url.path, "connector-lazy" if entry.installation_id is not None else "builtin-eager",
            tools, entry.tool_timeout_seconds,
        ))
    # Multiple installations change the tool surface even if their schemas
    # and mount paths match. Keep the multiplicity from the wire.
    return tuple(routes)
