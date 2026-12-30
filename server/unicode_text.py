"""Keep distinct native strings for evidence, expose valid Unicode to consumers."""

import json
import re
from collections.abc import Container
from typing import Any, overload

_SURROGATE = re.compile(r"[\ud800-\udfff]")
_ID_ESCAPE = "\ufffdid:"


def evidence_bytes(text: str) -> bytes:
    return text.encode("utf-8", "surrogatepass")


def display_text(text: str) -> str:
    return text if text.isascii() else _SURROGATE.sub("\ufffd", text)


def record_path(fields: dict[str, Any], key: str) -> dict[str, Any]:
    """Keep a damaged path visible without attributing a different file to the agent."""
    path = fields.get(key)
    if isinstance(path, str) and (shown := display_text(path)) != path:
        return {**fields, key: shown, "_octopus_lossy_path": True}
    return fields


@overload
def display_identifier(identifier: str) -> str: ...


@overload
def display_identifier(identifier: None) -> None: ...


def display_identifier(identifier: str | None) -> str | None:
    """Encode once at the record boundary. Escape literal uses of the prefix too."""
    if identifier is None or not (identifier.startswith(_ID_ESCAPE) or _SURROGATE.search(identifier)):
        return identifier
    return _ID_ESCAPE + json.dumps(identifier, ensure_ascii=True)


def unique_display_label(text: str, index: int, used: Container[str], *, projected: str | None = None) -> str:
    name = display_text(text) if projected is None else projected
    if name != text and name in used:
        name = f"{name} [{index}]"
        while name in used:
            name += "\ufffd"
    return name


def display_json(value: Any) -> Any:
    """Copy only changed branches of a native display payload."""
    if isinstance(value, str):
        return display_text(value)
    if isinstance(value, list):
        items = value
        for index, item in enumerate(value):
            clean = display_json(item)
            if clean is not item:
                if items is value:
                    items = value.copy()
                items[index] = clean
        return items
    if isinstance(value, dict):
        fields = value
        for index, (key, item) in enumerate(value.items()):
            name = unique_display_label(key, index, fields) if isinstance(key, str) else key
            clean = display_json(item)
            if name != key or clean is not item:
                if fields is value:
                    fields = value.copy()
                if name != key:
                    del fields[key]
                fields[name] = clean
        return fields
    return value
