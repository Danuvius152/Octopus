"""Service configuration protects storage and host provider paths."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from server.service_installation import InstallationError, configure_service
from tests.storage_publication_support import installation as installation


@pytest.mark.parametrize("variable", ["CODEX_HOME", "CLAUDE_CONFIG_DIR"])
def test_service_setup_rejects_a_provider_alias_to_antigravity_home(installation, tmp_path, monkeypatch, variable):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    native_home = tmp_path / ".gemini"
    native_home.mkdir()
    login = native_home / "history.json"
    login.write_text("target history")
    alias = tmp_path / "provider-alias"
    alias.symlink_to(native_home, target_is_directory=True)
    monkeypatch.setenv(variable, str(alias))
    with pytest.raises(InstallationError, match="overlaps the host Antigravity home"):
        configure_service(installation, unit="octopus-test.service", manager="user")
    assert list(native_home.iterdir()) == [login]
    assert not (tmp_path / ".gemini.installation").exists()


@pytest.mark.parametrize("destination", ["provider-marker", "directory-marker", "owner", "profile", "environment"])
@pytest.mark.parametrize("through_parent", [False, True], ids=["direct", "through-parent"])
def test_service_setup_does_not_create_a_derived_file_at_the_future_antigravity_home(
    installation, tmp_path, monkeypatch, destination, through_parent,
):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    db_path = Path(installation.db_path)
    owner_lock = db_path.with_suffix(db_path.suffix + ".owner")
    conflict = {
        "provider-marker": tmp_path / "codex.installation",
        "directory-marker": Path(installation.users_root) / ".octopus-installation",
        "owner": owner_lock,
        "profile": db_path.with_suffix(db_path.suffix + ".service.json"),
        "environment": db_path.with_suffix(db_path.suffix + ".service.env"),
    }[destination]
    expected_home = conflict / ".." / "host-login" if through_parent else conflict
    host_alias = tmp_path / ".gemini"
    host_alias.symlink_to(expected_home, target_is_directory=True)
    assert not expected_home.exists()

    with pytest.raises(InstallationError, match="overlaps the host Antigravity home"):
        configure_service(installation, unit="octopus-test.service", manager="user")

    assert host_alias.readlink() == expected_home
    assert not expected_home.exists()
    assert not conflict.exists()
    assert not owner_lock.exists()


@pytest.mark.parametrize("name", ["db_path", "metrics_db_path", "attachments_dir"])
def test_service_setup_rejects_storage_inside_antigravity_home(installation, tmp_path, monkeypatch, name):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    native_home = tmp_path / ".gemini"
    native_home.mkdir()
    login = native_home / "history.json"
    login.write_text("target history")
    alias = tmp_path / "antigravity-alias"
    alias.symlink_to(native_home, target_is_directory=True)
    setattr(installation, name, str(alias / name))
    with pytest.raises(InstallationError, match="overlaps the host Antigravity home"):
        configure_service(installation, unit="octopus-test.service", manager="user")
    assert list(native_home.iterdir()) == [login]


def test_service_setup_does_not_claim_a_vault_inside_antigravity_home(installation, tmp_path, monkeypatch):
    from server.wiki.registry import registry

    native_home = tmp_path / ".gemini"
    vault = native_home / "vault"
    vault.mkdir(parents=True)
    registry.configure(None, vault, "curator")
    before = sorted(vault.iterdir())
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    with pytest.raises(InstallationError, match="Wiki vault overlaps the host Antigravity home"):
        configure_service(installation, unit="octopus-test.service", manager="user")
    assert sorted(vault.iterdir()) == before
    assert not (Path(installation.users_root) / ".octopus-installation").exists()


def test_repeated_service_setup_preserves_the_owners_of_a_nested_vault(installation):
    from server.service_installation import read_service_profile
    from server.wiki.registry import registry

    with closing(sqlite3.connect(installation.db_path)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    users_root = Path(installation.users_root)
    vault = users_root / owner / "workspace" / "vault"
    vault.mkdir(parents=True)
    registry.configure(owner, vault, "curator")
    expected_state = registry.state(owner).resolve()
    database = Path(installation.db_path)
    expected_profile = database.with_name(database.name + ".service.json")

    for _ in range(2):
        profile = configure_service(installation, unit="octopus-test.service", manager="user")
        assert read_service_profile(installation) == profile
        assert (users_root / ".octopus-installation").read_text().strip() == str(expected_profile)
        assert (vault / ".octopus-installation").read_text().strip() == str(expected_profile)
        assert (vault / ".octopus-vault").read_text().strip() == str(expected_state)


def test_service_setup_rejects_registered_wiki_state_at_antigravity_home(installation, tmp_path, monkeypatch):
    from server.wiki.registry import registry

    vault = tmp_path / "notes"
    vault.mkdir()
    registry.configure("owner", vault, "curator")
    state = registry.state("owner")
    host = tmp_path / "host"
    host.mkdir()
    (host / ".gemini").symlink_to(state, target_is_directory=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: host))
    before = sorted(state.iterdir())
    with pytest.raises(InstallationError, match="Wiki state overlaps the host Antigravity home"):
        configure_service(installation, unit="octopus-test.service", manager="user")
    assert sorted(state.iterdir()) == before
    assert not (vault / ".octopus-installation").exists()
