"""Codex directory selection and comparison across native token rotation."""

import base64
import json

from .process_groups import CODEX_TOKENS


def select_home(env: dict[str, str], home: str) -> None:
    """An explicit login must not be shadowed by the service's ambient login."""
    env["CODEX_HOME"] = home
    for key in tuple(env):
        if key.upper() in CODEX_TOKENS:
            del env[key]


def login_identity(raw: bytes) -> tuple[str, ...] | None:
    """Compare native login revisions only. These fields never grant access."""
    try:
        login = json.loads(raw)
        tokens = login["tokens"]
        if login.get("auth_mode", "chatgpt") != "chatgpt":
            return None
        owner, account = tokens["login_owner_id"], tokens["account_id"]
        if not isinstance(owner, str) or not owner or not isinstance(account, str) or not account:
            return None
        auth: dict[str, object] = {}
        if "id_token" in tokens:
            _, payload, _ = tokens["id_token"].split(".")
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            auth = claims.get("https://api.openai.com/auth") or {}
        user = auth.get("chatgpt_user_id") or auth.get("user_id") or ""
        plan = auth.get("chatgpt_plan_type") or ""
        if isinstance(user, str) and isinstance(plan, str):
            return owner, account, user, plan
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    return None
