"""Local login evidence and bounded, model-free native quota protocols."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import stat
import tomllib
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from time import time
from typing import Any, Literal

from pydantic import BaseModel

from ..codex_identity import login_identity
from ..config import settings
from ._agy_mcp_config import file_revision
from .antigravity_execution import HOST_LOGIN_MATERIAL, HOST_SETTINGS, project_settings
from .spawn import which_with_fallback

type Provider = Literal["codex", "antigravity-cli"]
type Revision = tuple[int, int, int, int, int]
LIMIT = 512 * 1024


class Unverified(ValueError):
    """The native response cannot establish whose subscription was read."""


class QuotaWindow(BaseModel):
    pool: str
    window: str
    remaining_pct: float | None
    reset_at: float | None
    limited: bool = False


@dataclass(frozen=True)
class Reading:
    sampled_at: float
    windows: list[QuotaWindow]
    ordinary_allowed: bool | None = None


def digest(*values: str) -> bytes:
    return hashlib.sha256(json.dumps(values).encode()).digest()


def revision(path: Path) -> Revision:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise Unverified
    return file_revision(info)


def optional(path: Path) -> Revision | None:
    try:
        return revision(path)
    except FileNotFoundError:
        return None


@dataclass(frozen=True, repr=False)
class CodexAccount:
    user_plan: bytes
    account_id: bytes


@lru_cache(maxsize=128)
def file_login(path: Path, version: Revision) -> tuple[bytes, CodexAccount] | None:
    # Only digests survive a GET. Verify the object read, not just its pathname.
    with path.open("rb") as source:
        raw = source.read(LIMIT + 1)
        if len(raw) > LIMIT or file_revision(os.fstat(source.fileno())) != version:
            raise Unverified
    record = json.loads(raw)
    if record.get("auth_mode") == "apikey" or record.get("OPENAI_API_KEY"):
        return None
    identity = login_identity(raw)
    if not identity or not all(field.strip() for field in identity) or not record["tokens"].get("access_token"):
        raise Unverified
    _, account, user, plan = identity
    return digest(*identity), CodexAccount(digest(user, plan), digest(account))


@lru_cache(maxsize=128)
def file_storage(path: Path, version: Revision) -> bool:
    if version[2] > LIMIT:
        return False
    config = tomllib.loads(path.read_text())
    profile = config.get("profiles", {}).get(config.get("profile"), {})
    return all(layer.get("cli_auth_credentials_store", "file") == "file" for layer in (config, profile))


@dataclass(frozen=True, repr=False)
class Login:
    backend: Provider
    binary: str
    home: Path
    environment: bytes
    evidence: tuple[object, ...]
    account: CodexAccount | None = None

    @property
    def probe_resource(self) -> str | None:
        return str(self.home) if self.backend == "codex" else None

    def command(self) -> tuple[list[str], dict[str, Any]]:
        env = environment()
        if self.backend == "codex":
            env["CODEX_HOME"] = str(self.home)
            args = ["app-server", "-c", 'cli_auth_credentials_store="file"']
        else:
            args = ["--no-server", "usage", "--json"]
        return [self.binary, *args], {"cwd": "/", "env": env}

    async def read(self, proc: asyncio.subprocess.Process) -> Reading:
        if self.backend == "codex":
            return await codex_read(proc, self.account)
        assert proc.stdout is not None
        try:
            await proc.stdout.readexactly(LIMIT + 1)
        except asyncio.IncompleteReadError as eof:
            raw = eof.partial
        else:
            raise ValueError
        received = time()
        if await proc.wait() != 0:
            raise ValueError
        return agy_read(json.loads(raw), received)


def environment() -> dict[str, str]:
    # No project, session callbacks, service address, cloud or auth overrides.
    env = {k: v for k, v in os.environ.items() if k.lower() in {
        "http_proxy", "https_proxy", "no_proxy", "all_proxy", "ssl_cert_file", "ssl_cert_dir",
    }}
    return {**env, "HOME": str(Path.home()), "PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8"}


def resolve(backend: Provider, explicit: Path | None = None) -> Login | None:
    """None means API-key login. Other missing or ambiguous evidence fails closed."""
    from .antigravity import ordinary_binary as agy_binary
    from .codex_app_server import ordinary_binary as codex_binary

    env = digest(*sorted(f"{k}={v}" for k, v in environment().items()))
    if backend == "codex":
        if explicit is None:
            if os.getenv("CODEX_ACCESS_TOKEN") or os.getenv("OPENAI_ACCESS_TOKEN"):
                raise Unverified
            if os.getenv("CODEX_API_KEY") or os.getenv("OPENAI_API_KEY"):
                return None
        home = explicit or Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
        if not home.is_absolute():
            raise Unverified
        # A service accidentally launched inside a managed credential must
        # never reclassify that owner's directory as a shared host login.
        managed = Path(settings.codex_home_dir).expanduser().resolve()
        # Bind the evidence, exit guard and child environment to one directory.
        # A later authorization must resolve the configured path independently.
        home = home.resolve(strict=True)
        if explicit is None and home.is_relative_to(managed):
            raise Unverified
        if explicit is not None and home != managed / explicit.name:
            raise Unverified
        config = home / "config.toml"
        if (version := optional(config)) and not file_storage(config, version):
            raise Unverified
        auth = home / "auth.json"
        # The same file cannot belong to two independently authorized homes.
        # Check every lookup, including cache hits and the final spawn check.
        info = auth.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Unverified
        identity = file_login(auth, file_revision(info))
        if identity is None:
            return None
        binary = which_with_fallback(codex_binary())
        if not binary:
            raise Unverified
        return Login(backend, binary, home, env, (revision(Path(binary)), version, identity[0]), identity[1])
    home = Path.home()
    binary = which_with_fallback(agy_binary())
    if not binary or any(optional(p) for p in project_settings(Path("/"), Path("/"))):
        raise Unverified
    material = revision(home / HOST_LOGIN_MATERIAL)
    if not material[2]:
        raise Unverified
    return Login(backend, binary, home, env, (
        revision(Path(binary)), material,
        *(optional(home / name) for name in HOST_SETTINGS),
    ))


def label(text: object, fallback: str) -> str:
    if isinstance(text, str) and 0 < len(text.strip()) <= 80 and text.isprintable() and "@" not in text:
        return text.strip()
    return fallback


async def codex_read(proc: asyncio.subprocess.Process, expected: CodexAccount | None) -> Reading:
    remaining = LIMIT

    async def request(index: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal remaining
        assert proc.stdin and proc.stdout
        proc.stdin.write((json.dumps({"id": index, "method": method, "params": params}) + "\n").encode())
        await proc.stdin.drain()
        while line := await proc.stdout.readline():
            remaining -= len(line)
            if remaining < 0:
                raise ValueError
            frame = json.loads(line)
            # Notifications have no comparable sampling sequence, even on this connection.
            if "method" in frame:
                continue
            if type(frame.get("id")) is not int or frame["id"] != index or "error" in frame:
                raise ValueError
            result = frame.get("result")
            if not isinstance(result, dict):
                raise Unverified
            return result
        raise ValueError

    await request(1, "initialize", {"clientInfo": {"name": "octopus_quota", "version": "1"}})
    assert proc.stdin
    proc.stdin.write(b'{"method":"initialized","params":{}}\n')
    owner = await request(2, "account/read", {"refreshToken": False})
    account = owner.get("account")
    if not isinstance(account, dict) or account.get("type") != "chatgpt":
        raise Unverified
    user, plan = owner.get("userId"), account.get("planType")
    if (expected is None or not isinstance(user, str) or not isinstance(plan, str)
            or digest(user, plan) != expected.user_plan):
        raise Unverified

    def check_routing(response: dict[str, Any]) -> None:
        routing = response.get("workspaceRouting")
        if routing is None:
            return
        routed = routing.get("chatgptAccountId") if isinstance(routing, dict) else None
        if not isinstance(routed, str) or digest(routed) != expected.account_id:
            raise Unverified

    # A later RPC failure must not downgrade an observed identity conflict to stale.
    check_routing(owner)
    check_routing(account)
    data = await request(3, "account/rateLimits/read", {})
    received = time()
    key = data.get("accountId")
    if not isinstance(key, str) or digest(key) != expected.account_id:
        raise Unverified
    check_routing(data)
    allowed = data.get("ordinaryUsageAllowed")
    if allowed is not None and type(allowed) is not bool:
        raise ValueError
    pools = data.get("rateLimitsByLimitId")
    if pools is None:
        pools = {"codex": data["rateLimits"]}
    windows: list[QuotaWindow] = []
    for i, pool in enumerate(pools.values(), 1):
        if pool.get("planType") not in (None, plan):
            raise Unverified
        name = label(pool.get("limitName"), "Codex" if len(pools) == 1 else f"Pool {i}")
        if key in name or user in name:
            name = f"Pool {i}"
        limited = pool.get("spendControlReached") is True or bool(pool.get("rateLimitReachedType"))
        before = len(windows)
        for field in ("primary", "secondary"):
            window = pool.get(field)
            if window is None:
                continue
            used, minutes, reset = window["usedPercent"], window.get("windowDurationMins"), window.get("resetsAt")
            if (type(used) is not int or not 0 <= used <= 100
                    or minutes is not None and (type(minutes) is not int or minutes <= 0)
                    or reset is not None and (type(reset) is not int or not 0 <= reset <= 253402300799)):
                raise ValueError
            duration = (f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m") if minutes else field
            item = QuotaWindow(pool=name, window=duration, remaining_pct=100-used, reset_at=reset, limited=limited)
            if len(windows) > before and windows[-1].window == duration and windows[-1].reset_at == reset:
                if windows[-1] != item:
                    raise ValueError
                continue
            windows.append(item)
        personal = pool.get("individualLimit")
        # Unlimited caps report a compatibility 100, not a measured balance.
        if personal is not None and personal["limit"] != "unlimited":
            remaining_pct, resets_at = personal["remainingPercent"], personal["resetsAt"]
            if (not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", personal["limit"])
                    or type(remaining_pct) is not int or not 0 <= remaining_pct <= 100
                    or type(resets_at) is not int or not 0 <= resets_at <= 253402300799):
                raise ValueError
            windows.append(QuotaWindow(pool=name, window="Individual limit", remaining_pct=remaining_pct,
                                       reset_at=resets_at, limited=limited))
        if limited and before == len(windows):
            windows.append(QuotaWindow(pool=name, window="", remaining_pct=None, reset_at=None, limited=True))
    return Reading(received, windows, allowed)


def agy_read(data: dict[str, Any], received: float) -> Reading:
    command = data["command"]
    if command["name"] != "usage":
        raise Unverified
    windows: list[QuotaWindow] = []
    groups = command["data"]["groups"]
    if not isinstance(groups, list):
        raise ValueError
    for group in groups:
        # The CLI only establishes bucket identity within its group.
        seen: dict[tuple[str, str], QuotaWindow] = {}
        if not isinstance(group["buckets"], list):
            raise ValueError
        for bucket in group["buckets"]:
            window = label(bucket["window"], "")
            key = bucket["id"], window
            if not window or not isinstance(key[0], str) or not key[0]:
                raise ValueError
            fraction = bucket["remaining_fraction"]
            if type(fraction) not in (float, int) or not 0 <= fraction <= 1:
                raise ValueError
            reset = bucket.get("reset_time")
            if reset is not None:
                at = datetime.fromisoformat(reset)
                if at.tzinfo is None:
                    raise ValueError
                reset = at.timestamp()
            pool = label(group["name"], "AGY")
            name = label(bucket["name"], "")
            if name and name != pool:
                pool += " · " + name
            item = QuotaWindow(pool=pool, window=window, remaining_pct=fraction*100, reset_at=reset)
            if key in seen:
                old = seen[key]
                if old.remaining_pct != item.remaining_pct or old.reset_at != item.reset_at:
                    raise ValueError
                continue
            seen[key] = item
            windows.append(item)
    return Reading(received, windows)
