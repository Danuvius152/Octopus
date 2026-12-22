"""Run-local tool selection, observed from capture until the writer retires."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from threading import Event
from typing import TYPE_CHECKING, Any

from ..agent_configuration import decode_agent_configuration
from ..connectors.base import ConnectorBase, ConnectorInstallation
from ..connectors.custom import CustomConnector
from ..connectors.github import business_scopes
from ..connectors.registry import get_connector
from ..session_operations import SteeringReason
from .transaction import Transaction

if TYPE_CHECKING:
    from ..database import Database


@dataclass(frozen=True)
class InstallationAuthority:
    kind: str
    auth_type: str
    external_account_id: str | None
    scopes: frozenset[str]
    needs_reconnect: bool
    api_base: str | None


@dataclass(frozen=True)
class ToolSelection:
    builtins: frozenset[str]
    allow: frozenset[str]
    deny: frozenset[str]
    installations: dict[str, InstallationAuthority]
    # Labels are in the process prompt, but do not authorize tool calls.
    labels: dict[str, str]


def _policy(raw: str) -> frozenset[str]:
    return frozenset(line.strip() for line in raw.splitlines() if line.strip())


class ToolGrant:
    """A changed selection permanently closes steering, independently of tool use."""

    def __init__(self, db: Database, agent_id: str | None, user_id: str | None,
                 builtins: frozenset[str], wake: Callable[[], None], owns_writer: Callable[[], bool]) -> None:
        self.db = db
        self.connection = db.conn
        self.owns_writer = owns_writer
        self.agent_id = agent_id
        self.user_id = user_id
        self.builtins = builtins
        self.wake = wake
        self.connectors: list[tuple[ConnectorBase, ConnectorInstallation]] = []
        self.original: ToolSelection | None = None
        self.current: ToolSelection | None = None
        self.steering_loss: SteeringReason | None = None
        self.entry_changed = Event()

    def invalidate_pending_entries(self) -> None:
        """Fence worker effects before a changed selection can commit."""
        self.entry_changed.set()

    def finish_publication(self) -> None:
        # Old workers retain the signalled Event. New checks can observe the
        # published selection or the restored selection after a rollback.
        self.entry_changed = Event()

    @property
    def writer_current(self) -> bool:
        return self.owns_writer() and self.db.owns_connection(self.connection)

    @property
    def revoked(self) -> bool:
        return self.steering_loss is not None

    @property
    def can_steer(self) -> bool:
        return not self.revoked and self.writer_current

    async def read(self, tx: Transaction, *, captured_agent: dict[str, Any] | None = None) -> ToolSelection | None:
        if self.user_id is not None and not await tx.fetch_one(
            "SELECT 1 FROM users WHERE id=? AND disabled_at IS NULL", (self.user_id,),
        ):
            return None
        if self.agent_id is None:
            return ToolSelection(self.builtins, frozenset(), frozenset(), {}, {})
        agent = captured_agent
        if agent is None:
            fields = ("mcp_servers", "tool_allow", "tool_deny")
            values = await tx.fetch_one(
                f"SELECT {', '.join(fields)} FROM agents "
                "WHERE id=? AND user_id IS ? AND deletion_pending=0 AND archived=0", (self.agent_id, self.user_id),
            )
            if values is None:
                return None
            agent = decode_agent_configuration(self.agent_id, dict(zip(fields, values, strict=True)))
        rows = await tx.fetch_all(
            f"SELECT {self.db._CONNECTOR_COLS.sql('i')}, {self.db._CUSTOM_COLS.sql('c')} "
            "FROM agent_connectors a JOIN connector_installations i ON i.id=a.installation_id "
            "LEFT JOIN custom_connectors c ON c.kind=i.kind "
            "WHERE a.agent_id=? AND i.user_id IS ? ORDER BY i.created_at", (self.agent_id, self.user_id),
        )
        installations = {}
        labels = {}
        for row in rows:
            count = len(self.db._CONNECTOR_COLS.fields)
            record = self.db._row_to_connector(row[:count])
            installation = ConnectorInstallation.from_row(record)
            connector = get_connector(installation.kind)
            api_base = None
            if connector is None:
                if row[count] is None:
                    continue
                connector = CustomConnector(self.db._row_to_custom(row[count:]))
                api_base = connector.api_base
            if captured_agent is not None:
                self.connectors.append((connector, installation))
            labels[installation.id] = installation.label
            scopes = business_scopes(installation.scopes) if installation.kind == "github" else installation.scopes
            installations[installation.id] = InstallationAuthority(
                installation.kind, record["auth_type"], installation.external_account_id,
                frozenset(scopes), installation.needs_reconnect, api_base,
            )
        return ToolSelection(self.builtins.intersection(agent["mcp_servers"]), _policy(agent["tool_allow"]),
                             _policy(agent["tool_deny"]), installations, labels)

    async def capture(self, tx: Transaction, agent: dict[str, Any] | None) -> None:
        if not self.writer_current:
            raise ValueError("The original Run writer is unavailable")
        self.original = self.current = await self.read(tx, captured_agent=agent)
        if self.original is None:
            raise ValueError("The original Agent is unavailable")
        self.db.tool_grants.add(self)

    def affected(self, tx: Transaction) -> bool:
        if self.agent_id in tx.tool_agents or self.user_id in tx.tool_users:
            return True
        return self.original is not None and any(
            iid in tx.tool_installations or facts.kind in tx.tool_kinds
            for iid, facts in self.original.installations.items()
        )

    def committed(self, selection: ToolSelection | None) -> None:
        self.current = selection
        if selection is None or selection != self.original:
            self.close_steering("authority_revoked" if selection is None else "tools_changed")

    def close_steering(self, reason: SteeringReason = "configuration_changed") -> None:
        if not self.revoked:
            self.steering_loss = reason
            self.wake()

    def permits(self, namespace: str, installation_id: str | None, tool: str, *, rejection_receipt: bool = False) -> bool:
        """Only the original route, still authorized at actual tool entry."""
        return self.writer_current and self._permits(
            self.current, namespace, installation_id, tool, rejection_receipt=rejection_receipt,
        )

    def permits_published(self, namespace: str, tool: str) -> bool:
        """An effect outside the account writer requires a settled selection."""
        change = self.entry_changed
        return self.permits(namespace, None, tool) and not change.is_set()

    def denied_at_capture(self, namespace: str, installation_id: str | None, tool: str) -> bool:
        """Distinguish a standing restriction from losing the original authority."""
        return (self.writer_current and self.original is not None and self.current is not None
                and not self._permits(self.original, namespace, installation_id, tool))

    def _permits(self, current: ToolSelection | None, namespace: str, installation_id: str | None, tool: str,
                 *, rejection_receipt: bool = False) -> bool:
        original = self.original
        if original is None or current is None:
            return False
        if installation_id is None:
            # Wiki is bound to the request, independently of Agent defaults.
            if namespace != "wiki" and namespace not in original.builtins & current.builtins:
                return False
            key = namespace
        else:
            installation = original.installations.get(installation_id)
            selected = current.installations.get(installation_id)
            if (installation is None or selected is None or installation.needs_reconnect
                    or (replace(selected, needs_reconnect=False) if rejection_receipt else selected) != installation):
                return False
            key = next(connector.mcp_key(item) for connector, item in self.connectors if item.id == installation_id)
        server = f"mcp__{key}"
        name = f"{server}__{tool}"
        for selection in (original, current):
            if any(rule == server or fnmatchcase(name, rule) for rule in selection.deny):
                return False
            if selection.allow and not any(rule == server or fnmatchcase(name, rule) for rule in selection.allow):
                return False
        return True
