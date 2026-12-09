"""Exercise account teardown through a standalone pytest invocation."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("workers", [0, 2])
@pytest.mark.parametrize("failure", ["", "close", "delete", "open-db", "skip", "skip-group", "body-skip"])
def test_account_root_is_retired_only_after_resources_close(tmp_path, failure, workers):
    observed = tmp_path / "account-root"
    case = tmp_path / "test_account.py"
    case.write_text(f"""
import os
import sqlite3
from pathlib import Path
import pytest
from server.config import settings
from server.wiki.registry import registry

@pytest.mark.xfail(condition={failure == "delete"!r}, reason="known assertion")
def test_account(monkeypatch, request):
    root = Path(settings.db_path).parent
    Path({str(observed)!r}).write_text(str(root))
    if {failure == "close"!r}:
        def close():
            raise OSError("registry close was rejected")
        monkeypatch.setattr(registry, "close", close)
    if {failure == "open-db"!r}:
        global connection
        connection = sqlite3.connect(settings.db_path)
    if {failure in ("skip", "skip-group")!r}:
        request.addfinalizer(lambda: pytest.skip("teardown resource was unavailable"))
    if {failure == "skip-group"!r}:
        request.addfinalizer(lambda: pytest.skip("second teardown resource was unavailable"))
    if {failure == "body-skip"!r}:
        pytest.skip("test requirement was unavailable")
    if {failure == "delete"!r}:
        import shutil
        remove = shutil.rmtree
        def reject_account_removal(path, *args, **kwargs):
            if Path(path) == root:
                raise OSError("account deletion was rejected")
            return remove(path, *args, **kwargs)
        shutil.rmtree = reject_account_removal
        assert False, "original account assertion"
""")
    environment = {key: value for key, value in os.environ.items() if key != "PYTEST_ADDOPTS"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests.conftest", "-c", str(PROJECT / "pyproject.toml"),
         "--basetemp", str(tmp_path / "nested"), "--junitxml", str(tmp_path / "result.xml"),
         "-n", str(workers), "-q", str(case)],
        cwd=PROJECT, env=environment, capture_output=True, text=True, timeout=30,
    )
    diagnostic = result.stdout + result.stderr
    assert observed.is_file(), diagnostic
    account = Path(observed.read_text())
    if failure in ("", "body-skip"):
        assert result.returncode == 0, diagnostic
        assert not account.exists()
        return
    assert account.is_dir()
    assert result.returncode == 1, diagnostic
    assert str(account) in diagnostic
    expected = {"close": "registry close was rejected", "delete": "account deletion was rejected",
                "open-db": "open file", "skip": "teardown resource was unavailable",
                "skip-group": "teardown resource was unavailable"}
    assert expected[failure] in diagnostic
    if failure == "skip-group":
        assert "second teardown resource was unavailable" in diagnostic
    if failure == "delete":
        assert "original account assertion" in diagnostic
        assert "original account assertion" in (tmp_path / "result.xml").read_text()
