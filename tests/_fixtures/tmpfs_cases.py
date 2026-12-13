"""Explicit subprocess targets for the check runner's tmpfs tests."""

import os
from pathlib import Path

import pytest


@pytest.mark.tmpfs_safe
def test_opted_in(tmp_path: Path) -> None:
    assert tmp_path.is_relative_to(Path(os.environ["OCTOPUS_TEST_TMPFS"]))


def test_disk_only() -> None:
    pytest.fail("An unmarked case must be rejected before execution on tmpfs")
