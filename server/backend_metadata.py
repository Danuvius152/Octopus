"""Persisted backend names and credential formats, independent of CLI availability."""

from types import MappingProxyType
from typing import Literal

CredentialStyle = Literal["env_secret", "home_dir", "host_native"]
BACKEND_CREDENTIAL_STYLES: MappingProxyType[str, CredentialStyle] = MappingProxyType({
    "claude-code": "env_secret",
    "codex": "home_dir",
    "antigravity-cli": "host_native",
})
