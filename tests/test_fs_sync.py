"""Unit tests for the shared directory fsync helper."""

import os

import pytest

from server.fs_sync import sync_directory


def test_sync_directory_fsyncs_real_directory_and_closes_fd(tmp_path, monkeypatch):
    synced: list[int] = []
    closed: list[int] = []
    real_fsync = os.fsync
    real_close = os.close

    def track_fsync(fd: int) -> None:
        synced.append(fd)
        real_fsync(fd)

    def track_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(os, "fsync", track_fsync)
    monkeypatch.setattr(os, "close", track_close)

    sync_directory(tmp_path)
    assert len(synced) == 1
    assert closed == synced


def test_sync_directory_rejects_regular_file(tmp_path):
    file_path = tmp_path / "note.txt"
    file_path.write_text("hello")
    with pytest.raises(OSError):
        sync_directory(file_path)
