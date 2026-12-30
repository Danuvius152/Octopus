import gc
import os
import warnings

import pytest

from tests.installation_settings import installation_settings
from tests.installation_settings import provider_homes as provider_homes


@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("lowercase", [False, True])
def test_retired_environment_keys_warn_without_values(tmp_path, monkeypatch, caplog, managed, lowercase):
    from pydantic import ValidationError

    from server.config import Settings

    path = tmp_path / "private-retired"
    keys = {"OCTOPUS_RESEARCH_DIR": str(path), "OCTOPUS_RESEARCH_MAX_CONCURRENT_JOBS": "private-value",
            "OCTOPUS_RESEARCH_JOB_TIMEOUT_SECONDS": "private-timeout"}
    dotenv = tmp_path / ".env"
    supplied = {key.lower() if lowercase else key: value for key, value in keys.items()}
    if managed:
        for key, value in supplied.items():
            monkeypatch.setenv(key, value)
    else:
        dotenv.write_text("".join(f'{key}="{value}"\n' for key, value in supplied.items()))
    config = Settings(_env_file=dotenv)
    for key, value in keys.items():
        assert key in caplog.text and value not in caplog.text
        assert key.removeprefix("OCTOPUS_").lower() not in config.model_dump()
    assert not path.exists()
    dotenv.write_text("OCTOPUS_RESEARCH_DRI=typo\n")
    with pytest.raises(ValidationError, match="extra_forbidden"):
        Settings(_env_file=dotenv)


def test_listener_and_per_account_limit_bounds(monkeypatch):
    from pydantic import ValidationError

    from server.config import Settings

    for port, cap in [(1, 0), (65535, 1)]:
        monkeypatch.setenv("OCTOPUS_PORT", str(port))
        monkeypatch.setenv("OCTOPUS_MAX_CONCURRENT_TURNS_PER_USER", str(cap))
        config = Settings(_env_file=None)
        assert (config.port, config.max_concurrent_turns_per_user) == (port, cap)
    for key, value in [("port", 0), ("port", 65536), ("max_concurrent_turns_per_user", -1)]:
        with pytest.raises(ValidationError, match=key):
            with monkeypatch.context() as invalid:
                invalid.setenv(f"OCTOPUS_{key.upper()}", str(value))
                Settings(_env_file=None)


def test_settings_defaults():
    """The declared defaults are what we think they are.

    Instantiated in isolation — `_env_file=None` *and* a cleared environment —
    because `Settings` otherwise reads the developer's own `.env`. A test of
    **defaults** that reads local configuration asserts whatever that machine
    happens to be set to, and quietly means nothing on a machine that sets
    those keys. It passed for years only because no `.env` here set them; a
    worktree that redirects its port and paths to keep away from a deployed
    install makes it fail with nothing actually wrong.
    """
    from server.config import Settings

    cleared = {
        key: os.environ.pop(key)
        for key in list(os.environ)
        if key.startswith("OCTOPUS_")
    }
    try:
        s = Settings(_env_file=None, auth_token="test-token")
        assert s.auth_token == "test-token"
        assert s.host == "0.0.0.0"
        assert s.port == 8000
        assert s.default_working_dir == "."
        assert s.default_backend == "claude-code"
        assert "http://localhost:5173" in s.cors_origins
        # Paths too: these are what the deployed install runs on when its own
        # `.env` says nothing, so a change to them is a change to production.
        assert s.db_path == "octopus.db"
        assert s.agents_dir == "~/.octopus/agents"
        assert s.turn_max_seconds == 0
        assert s.turn_idle_max_retries == 2
    finally:
        os.environ.update(cleared)


def test_settings_from_env(monkeypatch):
    """Config reads from environment variables."""
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "my-secret")
    monkeypatch.setenv("OCTOPUS_PORT", "9000")
    monkeypatch.setenv("OCTOPUS_DEFAULT_BACKEND", "codex")
    monkeypatch.setenv("OCTOPUS_TURN_IDLE_MAX_RETRIES", "0")

    from server.config import Settings

    s = Settings()
    assert s.auth_token == "my-secret"
    assert s.port == 9000
    assert s.default_backend == "codex"
    assert s.turn_idle_max_retries == 0


def test_settings_releases_shared_dotenv_reference_without_warning(tmp_path):
    from server.config import Settings

    dotenv = tmp_path / "installation.env"
    dotenv.write_text("OCTOPUS_PORT=9001\n")
    gc.collect()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        configuration = Settings(_env_file=dotenv)
        copied = configuration.model_copy(deep=True)
        del configuration
        assert copied.dotenv_sources[0].identity is not None
        del copied
        gc.collect()
    assert [str(warning.message) for warning in caught if warning.category is ResourceWarning] == []


def test_settings_rejects_dotenv_replacement_during_load(tmp_path):
    from pydantic import model_validator

    from server.config import Settings

    dotenv = tmp_path / "installation.env"
    dotenv.write_text("OCTOPUS_PORT=9001\n")
    replacement = tmp_path / "replacement.env"
    replacement.write_text("OCTOPUS_PORT=9002\n")

    class SettingsDuringReplacement(Settings):
        @model_validator(mode="after")
        def replace_loaded_file(self):
            replacement.replace(dotenv)
            return self

    with pytest.raises(ValueError, match="Installation dotenv changed while loading settings"):
        SettingsDuringReplacement(_env_file=dotenv)


@pytest.mark.parametrize("configured", [None, "~/local tools/bwrap"], ids=["unconfigured", "explicit-path"])
def test_antigravity_wrapper_round_trips_through_service_environment(tmp_path, monkeypatch, configured):
    from server.config import Settings
    from server.service_installation import configure_service, environment_path

    for name in tuple(os.environ):
        if name.upper().startswith("OCTOPUS_"):
            monkeypatch.delenv(name)
    config, _ = installation_settings(tmp_path)
    config.antigravity_mcp_bwrap_binary = configured

    configure_service(config, unit="octopus-managed-test.service", manager="user")
    environment = environment_path(config)
    original = environment.read_bytes()
    reloaded = Settings(_env_file=environment)

    assert reloaded.antigravity_mcp_bwrap_binary == configured
    configure_service(reloaded, unit="octopus-managed-test.service", manager="user")
    assert environment.read_bytes() == original


@pytest.mark.parametrize(("global_limit", "backend_limit", "backend", "expected"), [
    (None, None, "antigravity-cli", (1800, 300, "profile")),
    (None, None, "codex", (300, None, "default")),
    (300, None, "antigravity-cli", (300, None, "global")),
    (301, None, "antigravity-cli", (301, 300, "global")),
    (300, 1800, "antigravity-cli", (1800, 300, "backend")),
    (0, 1800, "antigravity-cli", (1800, 300, "backend")),
    (0, None, "antigravity-cli", (0, None, "global")),
    (0, 301, "antigravity-cli", (301, 300, "backend")),
    (900, 299, "antigravity-cli", (299, None, "backend")),
    (900, 0, "antigravity-cli", (0, None, "backend")),
    (900, 12, "codex", (900, None, "global")),
])
def test_attempt_idle_policy_precedence(monkeypatch, global_limit, backend_limit, backend, expected):
    from server.config import Settings
    from server.harness import get_harness
    from server.sessions import runtime_types

    # Settings merges mapping values from the environment even for an explicit {}.
    monkeypatch.delenv("OCTOPUS_TURN_IDLE_TIMEOUT_BY_BACKEND", raising=False)
    config = Settings(_env_file=None, turn_idle_timeout_seconds=global_limit,
                      turn_idle_timeout_by_backend={} if backend_limit is None else {"antigravity-cli": backend_limit})
    monkeypatch.setattr(runtime_types, "settings", config)
    policy = runtime_types.IdlePolicy.capture(get_harness(backend).profile)
    assert (policy.hard, policy.soft, policy.source) == expected


def test_default_backend_rejects_an_unknown_harness():
    from pydantic import ValidationError

    from server.config import Settings

    with pytest.raises(ValidationError, match="default_backend"):
        Settings(_env_file=None, default_backend="unavailable")


@pytest.mark.parametrize(("configured", "expected"), [
    (None, None),
    ("", None),
    (" \t\n ", None),
    ("https://public.test/", "https://public.test"),
    ("  HTTPS://PUBLIC.test:443///  ", "https://public.test"),
    ("\u00a0HTTPS://PUBLIC.test:443/octopus/\u00a0", "https://public.test/octopus"),
    ("http://public.test:80", "http://public.test"),
    ("https://public.test:8443/octopus///", "https://public.test:8443/octopus"),
    ("http://[::1]:9000/octopus/", "http://[::1]:9000/octopus"),
])
def test_public_base_configuration_is_normalized_independently_of_client_credentials(configured, expected):
    from server.config import Settings

    settings = Settings(_env_file=None, public_base_url=configured,
                        github_oauth_client_id=" cid ", github_oauth_client_secret=" secret ")
    assert settings.public_base_url == expected
    assert settings.github_oauth_client_id == " cid "
    assert settings.github_oauth_client_secret == " secret "


@pytest.mark.parametrize("configured", [
    "/", "///", "not-a-url", "//public.test", "ftp://public.test", "https://",
    "https://user:password@public.test", "https://user@public.test",
    "https://public.test?next=elsewhere", "https://public.test?",
    "https://public.test/#part", "https://public.test/#", "https://public.test:99999",
    "https://a..b", "https://a.test:0", "https://a.test:", "https://a.test\t/b",
    "\thttps://public.test", "https://public.test/path\n",
    "\u00a0\thttps://public.test\u00a0",
])
def test_public_base_refuses_nonempty_configuration_that_cannot_form_a_callback(configured):
    from pydantic import ValidationError

    from server.config import Settings

    with pytest.raises(ValidationError, match="public_base_url"):
        Settings(_env_file=None, public_base_url=configured)


def test_public_base_environment_uses_the_same_url_normalization(monkeypatch):
    from server.config import Settings

    monkeypatch.setenv("OCTOPUS_PUBLIC_BASE_URL", " HTTPS://PUBLIC.test:443/octopus/// ")
    assert Settings(_env_file=None).public_base_url == "https://public.test/octopus"
