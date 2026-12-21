"""Check the MCP assembly on the opening ACP request."""

from pathlib import Path
from typing import Any

from ..config import settings
from ._agy_acp_codec import object_fields
from ._agy_mcp_config import read_mcp_config
from .profile import McpServerEntry


def check_native_namespaces(sources: list[Path], keys: frozenset[str]) -> None:
    """An unmerged native entry must not shadow a selected Run route."""
    if keys:
        for path in sources:
            if not keys.isdisjoint(read_mcp_config(path).get("mcpServers", {})):
                raise ValueError("Ambiguous Antigravity MCP configuration")


def bound_mcp_routes(
    params: dict[str, Any], entries: list[McpServerEntry], native: McpServerEntry | None, lease: str,
) -> bool:
    """The private ask keeps its Run route but must not appear twice on ACP."""
    from ..mcp_http import builtin_mount, connector_namespace, mount_path
    from ..mcp_identity import verify

    # A task-scoped server can legitimately expose no tools during startup.
    # Check the mount and signed installation, independently of its tool list.
    if native is not None and not any(entry is native for entry in entries):
        return False
    for entry in entries:
        scope = verify(entry.credential, transport_only=True)
        if scope is None or scope.run_lease_id != lease or scope.installation_id != entry.installation_id:
            return False
        namespace = entry.key
        if entry.installation_id is not None:
            namespace = namespace.removesuffix(f"_{entry.installation_id[:6]}")
            if not entry.installation_id or namespace == entry.key:
                return False
            namespace = connector_namespace(namespace)
        elif not builtin_mount(namespace):
            return False
        if entry.url != f"http://127.0.0.1:{settings.port}{mount_path(namespace)}/mcp":
            return False
    entries = [entry for entry in entries if entry is not native]
    meta = object_fields(object_fields(params.get("_meta")).get("antigravity"))
    eager = meta.get("eagerMcpServers", [])
    wire = params.get("mcpServers")
    return (eager == [entry.key for entry in entries if entry.installation_id is None]
            and wire == [
                {"type": "http", "name": entry.key, "url": entry.url,
                 "headers": [{"name": "Authorization", "value": f"Bearer {entry.credential}"}]}
                for entry in entries
            ])
