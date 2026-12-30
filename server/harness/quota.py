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
from .path_observation import PathObservation
from .rpc_frames import valid_method, valid_response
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


def _login_revision(path: Path) -> Revision:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or (path.name == "auth.json" and info.st_nlink != 1):
        raise Unverified
    return file_revision(info)


def _config_revision(path: Path) -> Revision | None:
    try:
        return _login_revision(path)
    except FileNotFoundError:
        return None


def _read_file(path: Path, version: Revision) -> bytes:
    if version[2] > LIMIT:
        raise Unverified
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or file_revision(info) != version:
            raise Unverified
        raw = source.read(LIMIT + 1)
        if len(raw) != version[2] or file_revision(os.fstat(source.fileno())) != version:
            raise Unverified
    if _login_revision(path) != version:
        raise Unverified
    return raw


@lru_cache(maxsize=128)
def file_login(path: Path, version: Revision) -> tuple[bytes, CodexAccount] | None:
    # Only digests survive a GET. Verify the object read, not just its pathname.
    raw = _read_file(path, version)
    record = json.loads(raw)
    if not isinstance(record, dict):
        raise Unverified
    key = record.get("OPENAI_API_KEY")
    if key is not None and not isinstance(key, str):
        raise Unverified
    if record.get("auth_mode") == "apikey" or key:
        return None
    identity = login_identity(raw)
    tokens = record.get("tokens")
    token = tokens.get("access_token") if isinstance(tokens, dict) else None
    if not identity or not all(field.strip() for field in identity) or not isinstance(token, str) or not token.strip():
        raise Unverified
    _, account, user, plan = identity
    return digest(*identity), CodexAccount(digest(user, plan), digest(account))


@lru_cache(maxsize=128)
def file_storage(path: Path, version: Revision) -> bool:
    if version[2] > LIMIT:
        return False
    config = tomllib.loads(_read_file(path, version).decode("utf-8"))
    profiles = config.get("profiles", {})
    profile_name = config.get("profile")
    if not isinstance(profiles, dict) or any(not isinstance(p, dict) for p in profiles.values()):
        raise Unverified
    if profile_name is not None and (
        not isinstance(profile_name, str) or not profile_name.strip() or profile_name not in profiles
    ):
        raise Unverified
    profile = profiles[profile_name] if profile_name is not None else {}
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


def _codex_home(explicit: Path | None, paths: PathObservation) -> Path:
    home = explicit or Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
    if not home.is_absolute():
        raise Unverified
    # Never reclassify an owner's directory as a shared host login.
    managed = Path(settings.codex_home_dir).expanduser()
    paths.watch(managed.absolute())
    paths.watch(home / "config.toml")
    paths.watch(home / "auth.json")
    managed = managed.resolve()
    home = home.resolve(strict=True)
    if explicit is None and home.is_relative_to(managed):
        raise Unverified
    if explicit is not None and home != managed / explicit.name:
        raise Unverified
    return home


def _agy_evidence(home: Path, binary: str) -> tuple[object, ...]:
    if any(optional(p) for p in project_settings(Path("/"), Path("/"))):
        raise Unverified
    material = revision(home / HOST_LOGIN_MATERIAL)
    if not material[2]:
        raise Unverified
    return (revision(Path(binary)), material, *(optional(home / name) for name in HOST_SETTINGS))


def resolve(backend: Provider, explicit: Path | None, paths: PathObservation) -> Login | None:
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
        home = _codex_home(explicit, paths)
        config = home / "config.toml"
        version = _config_revision(config)
        if version and not file_storage(config, version):
            raise Unverified
        auth = home / "auth.json"
        # The same file cannot belong to two independently authorized homes.
        # Check every lookup, including cache hits and the final spawn check.
        identity = file_login(auth, _login_revision(auth))
        if identity is None:
            return None
        binary = which_with_fallback(codex_binary())
        if not binary:
            raise Unverified
        paths.watch(Path(binary))
        return Login(backend, binary, home, env, (revision(Path(binary)), version, identity[0]), identity[1])
    home = Path.home()
    binary = which_with_fallback(agy_binary())
    if not binary:
        raise Unverified
    paths.watch(Path(binary))
    for path in project_settings(Path("/"), Path("/")):
        paths.watch(path)
    for name in (*HOST_SETTINGS, HOST_LOGIN_MATERIAL):
        paths.watch(home / name)
    return Login(backend, binary, home, env, _agy_evidence(home, binary))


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
            if not isinstance(frame, dict):
                raise ValueError
            # Notifications have no comparable sampling sequence, even on this connection.
            if "method" in frame:
                if "id" in frame or not valid_method(frame):
                    raise ValueError
                continue
            if type(frame.get("id")) is not int or frame["id"] != index or "error" in frame:
                raise ValueError
            if not valid_response(frame):
                raise Unverified
            return frame["result"]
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
    pools = data.get("rateLimitsByLimitId")
    # An identity conflict in any pool precludes displaying stale numbers,
    # even when an earlier window or another usage field is malformed.
    for pool in (data.get("rateLimits"), *(pools.values() if isinstance(pools, dict) else ())):
        if isinstance(pool, dict) and pool.get("planType") not in (None, plan):
            raise Unverified
    allowed = data.get("ordinaryUsageAllowed")
    if allowed is not None and type(allowed) is not bool:
        raise ValueError
    if pools is None:
        pools = {"codex": data.get("rateLimits")}
    elif "rateLimits" in data:
        # The compatibility pool is not an additional displayed balance.
        _codex_windows({"codex": data["rateLimits"]}, key, user)
    if not isinstance(pools, dict) or any(not isinstance(k, str) or not k.strip() for k in pools):
        raise ValueError
    return Reading(received, _codex_windows(pools, key, user), allowed)


def _codex_windows(pools: dict[str, Any], key: str, user: str) -> list[QuotaWindow]:
    windows: list[QuotaWindow] = []
    for i, pool in enumerate(pools.values(), 1):
        if not isinstance(pool, dict):
            raise ValueError
        spend, reached = pool.get("spendControlReached"), pool.get("rateLimitReachedType")
        if (spend is not None and type(spend) is not bool
                or reached is not None and (not isinstance(reached, str) or not reached.strip())
                or any(pool.get(k) is not None and not isinstance(pool[k], str) for k in ("limitName", "limitId"))):
            raise ValueError
        name = label(pool.get("limitName"), "Codex" if len(pools) == 1 else f"Pool {i}")
        if key in name or user in name:
            name = f"Pool {i}"
        limited = spend is True or reached is not None
        before = len(windows)
        for slot in ("primary", "secondary"):
            window = pool.get(slot)
            if window is None:
                continue
            if not isinstance(window, dict):
                raise ValueError
            used, minutes, reset = window.get("usedPercent"), window.get("windowDurationMins"), window.get("resetsAt")
            if (type(used) is not int or not 0 <= used <= 100
                    or minutes is not None and (type(minutes) is not int or minutes <= 0)
                    or reset is not None and (type(reset) is not int or not 0 <= reset <= 253402300799)):
                raise ValueError
            duration = (f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m") if minutes else slot
            item = QuotaWindow(pool=name, window=duration, remaining_pct=100-used, reset_at=reset, limited=limited)
            if len(windows) > before and windows[-1].window == duration and windows[-1].reset_at == reset:
                if windows[-1] != item:
                    raise ValueError
                continue
            windows.append(item)
        personal = pool.get("individualLimit")
        # Unlimited caps report a compatibility 100, not a measured balance.
        if personal is not None:
            if not isinstance(personal, dict) or not isinstance(limit := personal.get("limit"), str):
                raise ValueError
            remaining_pct, resets_at = personal.get("remainingPercent"), personal.get("resetsAt")
            if (remaining_pct is not None and (type(remaining_pct) is not int or not 0 <= remaining_pct <= 100)
                    or resets_at is not None and (type(resets_at) is not int or not 0 <= resets_at <= 253402300799)):
                raise ValueError
            if limit != "unlimited":
                if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", limit) or remaining_pct is None or resets_at is None:
                    raise ValueError
                windows.append(QuotaWindow(pool=name, window="Individual limit", remaining_pct=remaining_pct,
                                           reset_at=resets_at, limited=limited))
        if limited and before == len(windows):
            windows.append(QuotaWindow(pool=name, window="", remaining_pct=None, reset_at=None, limited=True))
    return windows


def agy_read(data: object, received: float) -> Reading:
    command = data.get("command") if isinstance(data, dict) else None
    if not isinstance(command, dict) or command.get("name") != "usage":
        raise Unverified
    windows: list[QuotaWindow] = []
    payload = command.get("data")
    groups = payload.get("groups") if isinstance(payload, dict) else None
    if not isinstance(groups, list):
        raise ValueError
    for group in groups:
        # The CLI only establishes bucket identity within its group.
        seen: dict[tuple[str, str], QuotaWindow] = {}
        if (not isinstance(group, dict) or not isinstance(group.get("buckets"), list)
                or not isinstance(group.get("name"), str) or not group["name"].strip()):
            raise ValueError
        for bucket in group["buckets"]:
            if not isinstance(bucket, dict) or not isinstance(bucket.get("name"), str):
                raise ValueError
            window = label(bucket.get("window"), "")
            bucket_id = bucket.get("id")
            if not window or not isinstance(bucket_id, str) or not bucket_id.strip():
                raise ValueError
            key = bucket_id, window
            fraction = bucket.get("remaining_fraction")
            if (type(fraction) is not float and type(fraction) is not int) or not 0 <= fraction <= 1:
                raise ValueError
            reset = bucket.get("reset_time")
            if reset is not None:
                if not isinstance(reset, str):
                    raise ValueError
                at = datetime.fromisoformat(reset)
                if at.tzinfo is None:
                    raise ValueError
                reset = at.timestamp()
                if not 0 <= reset < 253402300800:
                    raise ValueError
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
