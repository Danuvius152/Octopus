"""The master key that wraps every user's data key (multi-tenancy.md §4).

It is created rather than demanded, which puts three failure modes inside this
file's remit: the file must be created privately, an operator-supplied key must
win, and an *empty* key file must stop the server rather than be replaced —
because replacing it silently orphans every stored credential on the box.
"""

from __future__ import annotations

import os
import stat

import pytest

from server import crypto
from server.config import settings


@pytest.fixture(autouse=True)
def _isolated_master_key(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "master_key", "")
    monkeypatch.setattr(settings, "master_key_file", str(tmp_path / "master.key"))
    crypto._MASTER_CACHE.clear()
    yield
    crypto._MASTER_CACHE.clear()


def test_it_is_created_on_first_use_and_is_stable(tmp_path):
    path = tmp_path / "master.key"
    assert not path.exists()

    first = crypto.master_key()
    assert path.exists()
    assert len(first) > 20

    crypto._MASTER_CACHE.clear()
    assert crypto.master_key() == first, "a second boot invented a new key"


def test_it_is_created_private(tmp_path):
    """0600 from the open(), not a chmod afterwards — between the two there is
    a window where the key is world-readable."""
    crypto.master_key()
    mode = stat.S_IMODE(os.stat(tmp_path / "master.key").st_mode)
    assert mode == 0o600, f"master key is mode {mode:o}"


def test_an_operator_supplied_key_wins(tmp_path):
    """The hook a secret manager hangs on; the cloud version uses nothing else."""
    settings.master_key = "handed-in-from-somewhere-else"
    assert crypto.master_key() == "handed-in-from-somewhere-else"
    assert not (tmp_path / "master.key").exists(), "wrote a file it should not need"


def test_an_empty_key_file_refuses_rather_than_regenerating(tmp_path):
    """The dangerous case. A truncated file must not be read as "no key yet":
    generating a replacement turns every stored secret into noise, quietly."""
    (tmp_path / "master.key").write_text("   \n")
    with pytest.raises(ValueError) as e:
        crypto.master_key()
    assert "OCTOPUS_MASTER_KEY" in str(e.value)


def test_wrapping_round_trips_and_is_bound_to_the_master_key():
    dek = crypto.new_dek()
    wrapped = crypto.wrap_dek(dek)
    assert wrapped != dek
    assert crypto.unwrap_dek(wrapped) == dek

    with pytest.raises(ValueError):
        crypto.unwrap_dek(wrapped, key="a-different-master-key")


@pytest.mark.parametrize("failed_sync", ["file", "directory"])
def test_key_wrapping_cannot_succeed_or_cache_a_key_before_durable_storage(monkeypatch, failed_sync):
    fsync = os.fsync

    def interrupted_sync(fd):
        directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        if directory == (failed_sync == "directory"):
            raise OSError("key durability unconfirmed")
        return fsync(fd)

    monkeypatch.setattr(os, "fsync", interrupted_sync)
    for _ in range(2):
        with pytest.raises(OSError, match="durability unconfirmed"):
            crypto.wrap_dek("account data key")
    monkeypatch.setattr(os, "fsync", fsync)
    wrapped = crypto.wrap_dek("account data key")
    crypto._MASTER_CACHE.clear()
    assert crypto.unwrap_dek(wrapped) == "account data key"


def test_encrypt_uses_v2_hkdf_prefix_without_plaintext_dek_cache():
    assert not hasattr(crypto._hkdf_key_from_secret, "cache_info")
    secret = crypto.new_dek()
    ciphertext = crypto.encrypt("owned-secret", secret)
    assert ciphertext.startswith("v2:")
    assert crypto.is_legacy_ciphertext(ciphertext) is False
    assert crypto.decrypt(ciphertext, secret) == "owned-secret"
    with pytest.raises(ValueError):
        crypto.decrypt(ciphertext, crypto.new_dek())


@pytest.mark.asyncio
async def test_legacy_pbkdf2_ciphertext_decrypts_in_worker_thread_and_v2_runs_inline(monkeypatch):
    import threading

    from cryptography.fernet import Fernet

    loop_thread = threading.get_ident()
    secret = crypto.new_dek()
    legacy_wrapped = Fernet(crypto._pbkdf2_key_from_secret(crypto.master_key())).encrypt(secret.encode("utf-8")).decode("ascii")
    legacy_ciphertext = Fernet(crypto._pbkdf2_key_from_secret(secret)).encrypt(b"legacy-secret").decode("ascii")
    v2_ciphertext = crypto.encrypt("modern-secret", secret)

    observed_threads: list[int] = []
    orig_pbkdf2 = crypto._pbkdf2_key_from_secret
    orig_hkdf = crypto._hkdf_key_from_secret

    def track_pbkdf2(value: str) -> bytes:
        observed_threads.append(threading.get_ident())
        return orig_pbkdf2(value)

    def track_hkdf(value: str) -> bytes:
        observed_threads.append(threading.get_ident())
        return orig_hkdf(value)

    monkeypatch.setattr(crypto, "_pbkdf2_key_from_secret", track_pbkdf2)
    monkeypatch.setattr(crypto, "_hkdf_key_from_secret", track_hkdf)

    assert crypto.is_legacy_ciphertext(legacy_ciphertext) is True
    assert crypto.decrypt(legacy_ciphertext, secret) == "legacy-secret"
    observed_threads.clear()

    assert await crypto.unwrap_dek_async(legacy_wrapped) == secret
    assert observed_threads and all(tid != loop_thread for tid in observed_threads)
    observed_threads.clear()

    assert await crypto.decrypt_async(legacy_ciphertext, secret) == "legacy-secret"
    assert observed_threads and all(tid != loop_thread for tid in observed_threads)
    observed_threads.clear()

    assert await crypto.decrypt_async(v2_ciphertext, secret) == "modern-secret"
    assert observed_threads == [loop_thread]
