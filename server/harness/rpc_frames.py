"""Envelope checks shared by the object-based stdio protocols."""

from typing import Any


def valid_id(value: object) -> bool:
    # True and 1.0 must not alias request 1.
    return type(value) is int or isinstance(value, str)


def valid_method(frame: dict[str, Any]) -> bool:
    return (isinstance(frame.get("method"), str) and bool(frame["method"])
            and ("id" not in frame or valid_id(frame["id"]))
            and isinstance(frame.get("params", {}), dict)
            and "result" not in frame and "error" not in frame)


def valid_response(frame: dict[str, Any]) -> bool:
    return (valid_id(frame.get("id")) and "method" not in frame and "params" not in frame
            and ("result" in frame) != ("error" in frame)
            and isinstance(frame.get("result", frame.get("error")), dict))
