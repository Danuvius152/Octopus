"""Match an Agent's rules against one canonical MCP operation."""

from collections.abc import Collection
from fnmatch import fnmatchcase


def permits_operation(key: str, verb: str, allow: Collection[str], deny: Collection[str]) -> bool:
    server = f"mcp__{key}"
    name = f"{server}__{verb}"

    def matches(rule: str) -> bool:
        return rule == server or fnmatchcase(name, rule)

    return not any(map(matches, deny)) and (not allow or any(map(matches, allow)))
