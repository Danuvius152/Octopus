"""Symmetric encryption for at-rest secrets, and the key hierarchy above it.

`encrypt`/`decrypt` are unchanged: Fernet with a key derived from a passphrase
by PBKDF2. What changed is *which* passphrase, and why (multi-tenancy.md §4).

The single-user build derived that key from `OCTOPUS_AUTH_TOKEN` — the same
string the client sent as its credential. That cannot survive accounts, and not
for the reason it looks like. The reason is a schedule:

> A schedule fires at 07:00 while its owner is asleep and not signed in. The
> server has to decrypt that user's Claude credential to run the turn. A key
> derived from their password does not exist at that moment.

So the password authenticates and nothing else, and the hierarchy is:

    master key                    server-held: a file on this box, or handed in
      └── wraps each user's DEK      through the environment from a secret manager
            └── encrypts that user's credentials and connector tokens

Two consequences worth stating rather than discovering. Changing a password
re-encrypts nothing, because it never was the key. And deleting a user is a
crypto-shred — drop the DEK and their ciphertext is noise, whatever is still on
disk.

The threat model is unchanged and still modest: this defends the database file
at rest, not a server that is already compromised. Under §2's isolation model
the server can read every user's secrets by design, because it runs their CLIs
while they are offline.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import secrets
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .fs_sync import sync_directory

logger = logging.getLogger(__name__)

# Legacy PBKDF2 parameters kept solely to read existing unprefixed ciphertexts.
_SALT = b"octopus-credentials-v1"
_ITERATIONS = 200_000
_HKDF_PREFIX = "v2:"
_HKDF_SALT = b"octopus-credentials-v2"
_HKDF_INFO = b"octopus-fernet-key"


def is_sha256_hexdigest(candidate: str | None) -> bool:
    """Check the exact lowercase ASCII encoding emitted by our HMAC producer."""
    return candidate is not None and len(candidate) == 64 and all(char in "0123456789abcdef" for char in candidate)


def _hkdf_key_from_secret(secret: str) -> bytes:
    """Derive a 32-byte Fernet key using HKDF-SHA256 without caching the secret."""
    raw = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_HKDF_SALT,
        info=_HKDF_INFO,
    ).derive(secret.encode("utf-8"))
    return base64.urlsafe_b64encode(raw)


def _pbkdf2_key_from_secret(secret: str) -> bytes:
    """Derive a legacy 32-byte Fernet key via PBKDF2-SHA256 without caching the secret."""
    raw = hashlib.pbkdf2_hmac(
        "sha256", secret.encode("utf-8"), _SALT, _ITERATIONS, dklen=32
    )
    return base64.urlsafe_b64encode(raw)


def is_legacy_ciphertext(ciphertext: str) -> bool:
    """Whether `ciphertext` uses the legacy unprefixed PBKDF2 format."""
    return not ciphertext.startswith(_HKDF_PREFIX)


def encrypt(plaintext: str, secret: str) -> str:
    """Encrypt `plaintext` with a key derived from `secret`. Returns ASCII."""
    f = Fernet(_hkdf_key_from_secret(secret))
    return f"{_HKDF_PREFIX}{f.encrypt(plaintext.encode('utf-8')).decode('ascii')}"


def decrypt(ciphertext: str, secret: str) -> str:
    """Inverse of encrypt(), accepting both v2 HKDF and legacy PBKDF2 blobs."""
    if ciphertext.startswith(_HKDF_PREFIX):
        key = _hkdf_key_from_secret(secret)
        token = ciphertext[len(_HKDF_PREFIX):]
    else:
        key = _pbkdf2_key_from_secret(secret)
        token = ciphertext
    f = Fernet(key)
    try:
        return f.decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeEncodeError) as e:
        raise ValueError("could not decrypt — wrong key or corrupted data") from e


async def decrypt_async(ciphertext: str, secret: str) -> str:
    """Decrypt without blocking the event loop on legacy PBKDF2 blobs."""
    if not is_legacy_ciphertext(ciphertext):
        return decrypt(ciphertext, secret)
    return await asyncio.to_thread(decrypt, ciphertext, secret)


# ---------------------------------------------------------------------------
# The key hierarchy
# ---------------------------------------------------------------------------

_MASTER_CACHE: dict[str, str] = {}


def master_key() -> str:
    """The server's key-wrapping key, created on first use.

    `OCTOPUS_MASTER_KEY` wins when set — that is the hook a secret manager
    hangs on, and the cloud version will use nothing else. Otherwise it lives in
    a 0600 file beside the rest of Octopus's state, generated the first time it
    is wanted.

    Generating rather than demanding is deliberate: a key an operator has to
    invent and remember is a key that gets set to something guessable, pasted
    into a shell history, or lost — and losing it means every stored credential
    is gone. A file created once, with the right mode, is the version of this
    that survives contact with a real machine.
    """
    from .config import settings

    if settings.master_key:
        return settings.master_key

    path = Path(settings.master_key_file).expanduser().resolve()
    cached = _MASTER_CACHE.get(str(path))
    if cached:
        return cached

    path.parent.mkdir(parents=True, exist_ok=True)
    created = False
    if not path.exists():
        # Publish complete, durable bytes without replacing a competing key.
        # Readers can never observe the partially written candidate.
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".master-key-", mode="w", encoding="utf-8") as candidate:
            candidate.write(secrets.token_urlsafe(32))
            candidate.flush()
            os.fsync(candidate.fileno())
            try:
                os.link(candidate.name, path)
                created = True
            except FileExistsError:
                pass

    with path.open("rb") as stored:
        key = stored.read().decode("utf-8").strip()
        if not key:
            raise ValueError(
                f"{path} is empty — refusing to invent a new master key, because "
                "doing so would silently orphan every stored secret. Restore the "
                "file or set OCTOPUS_MASTER_KEY."
            )
        if not created:
            os.fsync(stored.fileno())
    # Existence after a failed startup is not evidence of directory durability.
    # Every uncached load confirms the whole chain to the filesystem root.
    for directory in path.parents:
        sync_directory(directory)
    if created:
        logger.info("created a new master key at %s", path)

    _MASTER_CACHE[str(path)] = key
    return key


def new_dek() -> str:
    """A fresh per-user data key."""
    return secrets.token_urlsafe(32)


def wrap_dek(dek: str, *, key: str | None = None) -> str:
    """A user's DEK, encrypted under the master key, for storage in their row."""
    return encrypt(dek, key or master_key())


def unwrap_dek(wrapped: str, *, key: str | None = None) -> str:
    return decrypt(wrapped, key or master_key())


async def unwrap_dek_async(wrapped: str, *, key: str | None = None) -> str:
    """Unwrap a stored DEK without blocking the event loop on legacy PBKDF2."""
    return await decrypt_async(wrapped, key or master_key())
