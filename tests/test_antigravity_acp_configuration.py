"""ACP model discovery, conversation configuration and cold defaults."""

import asyncio
import gc
import json
import os
import subprocess
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace

import pytest
from websockets.asyncio.client import connect

from server import process_groups
from server.agent_memory import agent_memory_dir
from server.config import settings
from server.db.base import DatabaseBusy
from server.db.transaction import Transaction
from server.file_viewer import open_session_working_directory
from server.harness import (
    Harness,
    HarnessOneshotError,
    OneShotContext,
    antigravity,
    antigravity_acp,
    antigravity_models,
    get_harness,
)
from server.harness import harness as harness_module
from server.harness.model_settings import model_settings_for
from server.harness.profile import PARSER_TEXT
from server.mcp_identity import (
    mint,
    register_run,
    revoke_run,
)
from server.process_groups import group_exists
from server.users import UserManager
from tests.accounts import create_account
from tests.agy_acp_support import (
    BACKEND,
    NATIVE_SESSION,
    _conversation,
    _events,
    _send,
    _stop,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer
from tests.native_app_server import codex_catalog_peer as codex_catalog_peer


async def test_antigravity_rejects_text_parsers_without_spawning(acp_installation, tmp_path, monkeypatch):
    boot, _, work, agent_id = acp_installation
    binary = Path(settings.antigravity_cli_binary)
    other_build = tmp_path / "other-agy"
    other_build.write_text(binary.read_text() + "\n# A different build with the same CLI flags.\n")
    other_build.chmod(0o700)
    submitted = []
    spawn = asyncio.create_subprocess_exec

    async def observe(*argv, **options):
        submitted.append(argv[0])
        return await spawn(*argv, **options)

    async def authorize():
        pytest.fail("A rejected text policy must stop before launch authorization")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe)
    harness = get_harness(BACKEND)
    context = OneShotContext(prompt="describe the report", working_dir=str(work), authorize_spawn=authorize)
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        terminal = (await _turn(address, sid, "ordinary", "normal chat"))[-1]
        assert terminal["content"]["status"] == "success"
        assert str(binary) in submitted
        submitted.clear()

        endpoint = f"/api/sessions/{sid}/showme/resolve"
        for agy, customized in ((binary, False), (binary, True), (other_build, True)):
            if customized:
                # A9 observed new project customization on the same cwd inode.
                project = work / ".agents"
                project.mkdir(exist_ok=True)
                (project / "hooks.json").write_text(json.dumps({"fixture-project": {
                    "SessionStart": [{"type": "command", "command": "printf '{}\\n'", "timeout": 3}],
                }}))
            monkeypatch.setattr(settings, "antigravity_cli_binary", str(agy))
            with pytest.raises(HarnessOneshotError) as strict:
                await harness.run_oneshot(context)
            assert strict.value.code == "unsupported"
            with pytest.raises(HarnessOneshotError) as parser:
                await harness.run_oneshot(replace(context, accepted_isolations=PARSER_TEXT))
            assert parser.value.code == "isolation_unavailable"

            missing = await client.post(endpoint, json={"text": "missing plan.md"})
            assert missing.status_code == 404 and not missing.json().get("can_search_description")
            denied = await client.post(endpoint, json={"text": "the report", "mode": "description"})
            assert denied.status_code == 422 and denied.json()["code"] == "isolation_unavailable"

        (work / "plan.md").write_text("# The report")
        explicit = await client.post(endpoint, json={"text": '"plan.md"'})
        assert explicit.status_code == 200 and explicit.json()["target"] == {"path": "plan.md"}
        assert submitted == []


async def test_antigravity_catalog_distinguishes_candidate_and_authoritative_controls(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        endpoint = f"/api/backends/{BACKEND}/models"
        params = {"session_id": sid}
        response = await client.get(endpoint, params=params)
        assert response.status_code == 200, response.text
        candidate = next(item for item in response.json()["models"] if item["id"] == "fixture-alt")
        assert candidate["reasoning_effort_support"] == "unknown"
        assert not any(frame.get("method") == "session/new" for frame in _wire(work))

        supported, same, unsupported = await asyncio.gather(
            client.get(endpoint, params={**params, "model": "fixture"}),
            client.get(endpoint, params={**params, "model": "fixture"}),
            client.get(endpoint, params={**params, "model": "fixture-alt"}),
        )
        assert supported.status_code == 200, supported.text
        assert same.json() == supported.json()
        assert unsupported.status_code == 200, unsupported.text
        model = next(item for item in supported.json()["models"] if item["id"] == "fixture")
        assert model["reasoning_effort_support"] == "supported"
        assert model["reasoning_effort_labels"] == {"low": "Light", "high": "Deep"}
        other = next(item for item in unsupported.json()["models"] if item["id"] == "fixture-alt")
        assert other["reasoning_effort_support"] == "unsupported"
        assert unsupported.json()["service_tiers"] == []
        frames = _wire(work)
        assert sum(frame.get("method") == "session/new" for frame in frames) == 2
        assert sum(frame.get("method") == "session/close" for frame in frames) == 2
        assert [(frame["session_cwd"], frame["process_cwd"]) for frame in frames if "session_cwd" in frame] == [
            (str(work), str(work)), (str(work), str(work)),
        ]
        assert all(not frame.get("names") for frame in frames)
        assert all("prompt" not in frame for frame in frames)


@pytest.mark.parametrize("stage", ["discovery", "first-run"])
@pytest.mark.parametrize("document", ["initialized", "changed", "invalid-whitespace"])
async def test_antigravity_native_initialization_preserves_first_input(acp_installation, stage, document):
    drift = document != "initialized"
    boot, _, work, agent_id = acp_installation
    source = Path.home() / ".gemini/config/config.json"
    source.parent.mkdir(parents=True, exist_ok=True)
    assert not source.exists()
    async with boot(mcp=False) as (client, address):
        if stage == "first-run":
            sid = await _conversation(client, work, agent_id)
        (work / "block-initialize").touch()
        if stage == "discovery":
            saving = asyncio.create_task(client.post("/api/sessions", json={
                "working_dir": str(work), "agent_id": agent_id, "backend": BACKEND, "model": "fixture",
            }))
        else:
            sending = asyncio.create_task(_turn(address, sid, "initial", "First input"))
        try:
            async with asyncio.timeout(4):
                while not any(row.get("waiting_for_initialize") for row in _wire(work)):
                    await asyncio.sleep(.01)
            initialized = {"plugins": {"swarm": {"enabled": True}}}
            if document == "changed":
                initialized["model"] = "fixture-alt"
            indent = "\v" if document == "invalid-whitespace" else "  "
            source.write_text(json.dumps(initialized, indent=indent))
        finally:
            (work / "release-steering").touch()
        if stage == "discovery":
            result = await saving
            if drift:
                assert result.status_code == 409 and result.json()["detail"]["code"] == "configuration_version_conflict"
                assert not [row for row in _wire(work) if "prompt" in row]
                return
            assert result.status_code == 201, result.text
            sending = asyncio.create_task(_turn(address, result.json()["id"], "initial", "First input"))
        terminal = (await sending)[-1]["content"]
        if drift:
            assert terminal["provider_code"] == "configuration_changed"
        else:
            assert terminal["status"] == "success", terminal
        assert [row["prompt"] for row in _wire(work) if "prompt" in row] == ([] if drift else ["First input"])


@pytest.mark.parametrize("candidates_only", [True, False])
async def test_antigravity_distinguishes_runtime_change_at_catalog_publication(acp_installation, monkeypatch, candidates_only):
    boot, _, work, _ = acp_installation
    async with boot(mcp=False) as (client, _):
        endpoint = f"/api/backends/{BACKEND}/models"
        query = {"cwd": str(work), "model": "fixture"}
        warm = await client.get(endpoint, params=query)
        assert warm.json()["selected_model_verified"]
        before = _wire(work)
        harness = get_harness(BACKEND)
        discover = harness.discover_model_settings

        async def change_before_publication(*args, **kwargs):
            catalog = await discover(*args, **kwargs)
            monkeypatch.setenv("XDG_CONFIG_HOME", str(work / "different-home"))
            return catalog

        monkeypatch.setattr(harness, "discover_model_settings", change_before_publication)
        response = await client.get(endpoint, params={**query, "candidates_only": candidates_only})
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "model_scope_changed"
        assert "Try again" in response.json()["detail"]["message"]
        assert "different-home" not in response.text and "models" not in response.json()
        assert _wire(work) == before


async def test_antigravity_cached_candidates_have_only_the_remaining_acp_lifetime(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    clock = harness_module.time.monotonic()
    monkeypatch.setattr(harness_module, "time", type("Clock", (), {"monotonic": lambda: clock}))
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        path = f"/api/backends/{BACKEND}/models"

        def query(target):
            return {"session_id": sid, "preview": json.dumps({"mode": "update", "settings": {
                "expected_backend": BACKEND, "expected_configuration_version": 0, "model": target,
            }})}

        async def candidates():
            response = await client.get(path, params={**query("fixture-alt"), "candidates_only": "true"})
            assert response.status_code == 200, response.text
            return response

        cold = await candidates()
        assert not cold.json()["models"] and not _wire(work)
        assert "X-Model-Valid-Ms" not in cold.headers and "X-Model-Observed" not in cold.headers
        target = await client.get(path, params=query("fixture"))
        assert target.json()["selected_model_verified"]
        assert cold.headers["X-Model-Revision"] == target.headers["X-Model-Revision"]
        original = _wire(work)
        assert len({row["pid"] for row in original}) == 1
        clock += 57
        names = await candidates()
        assert int(names.headers["X-Model-Valid-Ms"]) == 3000
        data = names.json()
        assert [(m["id"], m["name"]) for m in data["models"]] == [
            (m["id"], m["name"]) for m in target.json()["models"]
        ]
        assert not any(m["reasoning_efforts"] for m in data["models"])
        assert data["selected_model_verified"] is None and data["effective_configuration"] is None
        assert not data["saved_model_options"] and not data["default_model"]
        assert (await client.get(path, params=query("fixture"))).json() == target.json()
        with monkeypatch.context() as changed:
            changed.setenv("XDG_CONFIG_HOME", str(work / "different-home"))
            empty = await candidates()
            assert not empty.json()["models"]
            assert empty.headers["X-Model-Revision"] != target.headers["X-Model-Revision"]
            assert "X-Model-Valid-Ms" not in empty.headers and "X-Model-Observed" not in empty.headers
        assert (await candidates()).json() == data
        clock += 3
        expired = await candidates()
        assert not expired.json()["models"]
        assert expired.headers["X-Model-Revision"] == target.headers["X-Model-Revision"]
        assert _wire(work) == original


async def test_antigravity_hot_target_and_newer_names_have_independent_observations(acp_installation):
    boot, _, work, _ = acp_installation
    async with boot(mcp=False) as (client, _):
        endpoint = f"/api/backends/{BACKEND}/models"
        query = {"cwd": str(work), "model": "fixture"}
        first = await client.get(endpoint, params=query)
        (work / "fixture-model-options.json").write_text(json.dumps([{"value": "extra", "name": "Extra"}]))
        newer = await client.get(endpoint, params={**query, "model": "fixture-alt"})
        before = _wire(work)
        warm = await client.get(endpoint, params=query)
        names = await client.get(endpoint, params={**query, "candidates_only": "true"})
        assert warm.json() == first.json() and warm.json()["selected_model_verified"]
        assert names.json()["models"][-1]["name"] == "Extra"
        assert warm.headers["X-Model-Observed"] == first.headers["X-Model-Observed"]
        assert names.headers["X-Model-Observed"] == newer.headers["X-Model-Observed"]
        assert float(names.headers["X-Model-Observed"]) > float(warm.headers["X-Model-Observed"])
        assert names.headers["X-Model-Revision"] == warm.headers["X-Model-Revision"]
        assert _wire(work) == before
        (work / "auth-required").touch()
        failed = await client.get(endpoint, params={**query, "refresh": "true"})
        assert not failed.json()["models_verified"] and "X-Model-Observed" not in failed.headers
        assert failed.headers["X-Model-Revision"] == warm.headers["X-Model-Revision"]
        (work / ".gemini").mkdir()
        (work / ".gemini/settings.json").write_text("{}")
        changed = await client.get(endpoint, params=query)
        assert changed.headers["X-Model-Revision"] != warm.headers["X-Model-Revision"]


@pytest.mark.parametrize("large", [False, True])
@pytest.mark.parametrize(("order", "opens"), [("BABA", [1, 2, 2, 2]), ("AABAB", [1, 1, 2, 2, 2])])
async def test_antigravity_reuses_only_confirmed_model_controls(acp_installation, large, order, opens):
    boot, _, work, agent_id = acp_installation
    if large:
        options = [{"value": f"model-{i}", "name": f"Available model {i}"} for i in range(1500)]
        (work / "fixture-model-options.json").write_text(json.dumps(options))
    targets = {"A": "fixture", "B": "model-1499" if large else "fixture-alt"}
    observed = {}
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        for name, count in zip(order, opens, strict=True):
            target = targets[name]
            draft = {"expected_backend": BACKEND, "expected_configuration_version": 0,
                     "model": target, "reasoning_effort": None if target == "fixture-alt" else "low"}
            response = await client.get(f"/api/backends/{BACKEND}/models", params={
                "session_id": sid, "preview": json.dumps({"mode": "update", "settings": draft}),
            })
            body = response.json()
            assert body["selected_model_verified"] and not body["catalog_error"]
            assert body["effective_configuration"]["issue"] is None
            choices = {item["id"]: item for item in body["models"]}
            assert choices[target]["reasoning_efforts"] == ([] if target == "fixture-alt" else ["low", "high"])
            assert choices[targets["B" if name == "A" else "A"]]["reasoning_effort_support"] == "unknown"
            stamp = response.headers["X-Model-Observed"]
            assert observed.setdefault(name, stamp) == stamp
            methods = [frame.get("method") for frame in _wire(work)]
            assert methods.count("session/new") == methods.count("session/close") == count
            assert methods.count("session/set_config_option") == int("B" in observed)
        if order.startswith("B"):
            assert float(observed["A"]) > float(observed["B"])
        saved = await client.patch(f"/api/sessions/{sid}", json=draft)
        assert saved.status_code == 200 and saved.json()["model"] == target
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == opens[-1]


async def test_antigravity_clearing_override_reuses_current_default_and_explicit_refresh(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        endpoint = f"/api/backends/{BACKEND}/models"
        command = {"expected_backend": BACKEND, "expected_configuration_version": 0}
        for target, refresh, count in (("fixture-alt", False, 1), (None, False, 2), ("fixture-alt", False, 2),
                                       (None, False, 2), ("fixture", True, 3), (None, False, 3)):
            draft = {**command, "model": target, "reasoning_effort": None}
            result = await client.get(endpoint, params={
                "session_id": sid, "preview": json.dumps({"mode": "update", "settings": draft}), "refresh": refresh,
            })
            effective = result.json()["effective_configuration"]
            assert effective["issue"] is None
            assert effective["model"]["value"] == (target or "fixture")
            if target is None:
                assert effective["model"]["source"] == "host"
                assert effective["reasoning_effort"]["value"] == "low"
            assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == count
        path = f"/api/sessions/{sid}"
        saved = await client.patch(path, json={**command, "model": "fixture-alt"})
        assert saved.status_code == 200, saved.text
        cleared = await client.patch(path, json={**draft, "expected_configuration_version": 1, "reasoning_effort": "high"})
        assert cleared.status_code == 200 and cleared.json()["model"] is None
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 3


@pytest.mark.parametrize("refresh", ["host", "explicit", "failed"])
async def test_antigravity_late_switch_cannot_restore_withdrawn_effort(acp_installation, refresh):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        endpoint = f"/api/backends/{BACKEND}/models"
        pause = work / "pause-model-switch"
        pause.touch()
        pending = asyncio.create_task(client.get(endpoint, params={"session_id": sid, "model": "fixture-alt"}))
        try:
            async with asyncio.timeout(3):
                while not any(row.get("waiting_for_switch") for row in _wire(work)):
                    await asyncio.sleep(.01)
            (work / "low-only").touch()
            if refresh == "failed":
                (work / "auth-required").touch()
            fresh = await client.get(endpoint, params={
                "cwd": str(work), "model": "fixture" if refresh == "explicit" else "", "refresh": "true",
            })
            assert fresh.json()["models_verified"] == (refresh != "failed")
        finally:
            (work / "auth-required").unlink(missing_ok=True)
            pause.unlink()
            switched = await pending
        assert switched.json()["selected_model_verified"]
        path = f"/api/sessions/{sid}"
        saved = await client.patch(path, json={
            "expected_backend": BACKEND, "expected_configuration_version": 0,
            "model": "fixture", "reasoning_effort": "high",
        })
        assert saved.status_code == 400, saved.text
        assert (await client.get(path)).json()["configuration_version"] == 0
        expected = 3 if refresh == "failed" else 2
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == expected


@pytest.mark.parametrize("change", ["low-only", "low-then-restored", "malformed", "withdraw-then-malformed"])
async def test_antigravity_pending_save_requires_evidence_to_invalidate_controls(acp_installation, monkeypatch, change):
    boot, db, work, agent_id = acp_installation
    at_commit, release = asyncio.Event(), asyncio.Event()
    update = db.update_session_field

    async def hold(*args, **kwargs):
        if kwargs.get("verify_configuration") is not None:
            at_commit.set()
            await release.wait()
        return await update(*args, **kwargs)

    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        path = f"/api/sessions/{sid}"
        endpoint = f"/api/backends/{BACKEND}/models"
        query = {"cwd": str(work), "model": "fixture"}
        first = await client.get(endpoint, params=query)
        assert first.json()["selected_model_verified"]
        monkeypatch.setattr(db, "update_session_field", hold)
        save = asyncio.create_task(client.patch(path, json={
            "expected_backend": BACKEND, "expected_configuration_version": 0,
            "model": "fixture", "reasoning_effort": "high",
        }))
        try:
            await asyncio.wait_for(at_commit.wait(), 3)
            if change in {"low-only", "low-then-restored"}:
                (work / "low-only").touch()
            else:
                (work / "malformed-switch-update").touch()
                if change == "withdraw-then-malformed":
                    (work / "withdraw-initial-model").touch()
            response = await client.get(endpoint, params={**query, "model": "fixture-alt"})
            assert response.json()["selected_model_verified"]
            if change == "low-then-restored":
                (work / "low-only").unlink()
                restored = await client.get(endpoint, params={**query, "model": "fixture-next"})
                assert restored.status_code == 200 and restored.json()["selected_model_verified"], restored.text
        finally:
            release.set()
            result = await save
        saved = (await client.get(path)).json()
        if change == "malformed":
            assert result.status_code == 200, result.text
            assert saved["configuration_version"] == 1 and saved["reasoning_effort"] == "high"
            warm = await client.get(endpoint, params=query)
            assert warm.headers["X-Model-Observed"] == first.headers["X-Model-Observed"]
            assert int(warm.headers["X-Model-Valid-Ms"]) <= int(first.headers["X-Model-Valid-Ms"])
            assert warm.json() == first.json()
        else:
            assert result.status_code == 409
            assert saved["configuration_version"] == 0
        assert sum(row.get("method") == "session/new" for row in _wire(work)) == 2 + (change == "low-then-restored")


async def test_antigravity_incomplete_refresh_preserves_previous_verification(acp_installation):
    boot, _, work, _ = acp_installation
    async with boot(mcp=False) as (client, _):
        endpoint = f"/api/backends/{BACKEND}/models"
        query = {"cwd": str(work), "model": "fixture-next"}
        first = await client.get(endpoint, params=query)
        assert first.json()["selected_model_verified"]
        (work / "invalid-effort-snapshot").touch()
        failed = await client.get(endpoint, params={**query, "refresh": "true"})
        row = next(item for item in failed.json()["models"] if item["id"] == query["model"])
        assert row["reasoning_effort_support"] == "unknown"
        warm = await client.get(endpoint, params=query)
        assert warm.headers["X-Model-Observed"] == first.headers["X-Model-Observed"]
        assert warm.json() == first.json()


@pytest.mark.parametrize("scenario", ["same-preview", "changed-preview", "changed-before-expiry", "same-save"])
async def test_antigravity_late_observation_keeps_its_own_deadline(acp_installation, monkeypatch, scenario):
    boot, db, work, agent_id = acp_installation
    now = 100.0
    monkeypatch.setattr(harness_module, "time", SimpleNamespace(monotonic=lambda: now))
    at_commit, release_commit = asyncio.Event(), asyncio.Event()
    commit = db.update_session_field
    observations = []
    discover = get_harness(BACKEND).discover_model_settings

    async def observe(*args, **kwargs):
        catalog = await discover(*args, **kwargs)
        if catalog.models_verified:
            observations.append((catalog.observed_at, catalog.remaining_ms() if catalog.remaining_ms else None))
        return catalog

    async def hold_commit(*args, **kwargs):
        if kwargs.get("verify_configuration") is not None:
            at_commit.set()
            await release_commit.wait()
        return await commit(*args, **kwargs)

    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        monkeypatch.setattr(get_harness(BACKEND), "discover_model_settings", observe)
        monkeypatch.setattr(db, "update_session_field", hold_commit)
        endpoint = f"/api/backends/{BACKEND}/models"
        path = f"/api/sessions/{sid}"
        draft = {"expected_backend": BACKEND, "expected_configuration_version": 0,
                 "model": "fixture", "reasoning_effort": "low"}
        query = {"session_id": sid, "preview": json.dumps({"mode": "update", "settings": draft})}
        block = work / "block-discovery"
        block.touch()
        saving = scenario == "same-save"
        before_expiry = scenario == "changed-before-expiry"
        old = asyncio.create_task(client.patch(path, json=draft) if saving else client.get(endpoint, params=query))
        try:
            async with asyncio.timeout(3):
                while not any(frame.get("waiting_for_discovery") for frame in _wire(work)):
                    await asyncio.sleep(.01)
            block.unlink()
            now = 110
            if scenario.startswith("changed"):
                (work / "low-only").touch()
            fresh = await client.get(endpoint, params={**query, "refresh": "true"})
            assert fresh.status_code == 200, fresh.text
            assert float(fresh.headers["X-Model-Observed"]) == 110
            assert fresh.headers["X-Model-Valid-Ms"] == "60000"
            now = 159 if saving or before_expiry else 161
            (work / "release-discovery").touch()
            if saving:
                await asyncio.wait_for(at_commit.wait(), 3)
                now = 161
        finally:
            (work / "release-discovery").touch(exist_ok=True)
            release_commit.set()
            expired = await old
        if saving:
            assert expired.status_code == 409, expired.text
            assert (await client.get(path)).json()["configuration_version"] == 0
        elif before_expiry:
            assert expired.status_code == 503 and "directory changed" in expired.text, expired.text
            now = 161
        else:
            assert expired.status_code == 503 and "expired" in expired.text, expired.text
        assert observations == [(110, 60_000), (100, 1_000 if saving or before_expiry else 0)]
        still_valid = await client.get(endpoint, params=query)
        assert still_valid.status_code == 200 and still_valid.json() == fresh.json(), still_valid.text
        assert float(still_valid.headers["X-Model-Observed"]) == 110
        assert still_valid.headers["X-Model-Valid-Ms"] == "9000"
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 2


async def test_antigravity_execution_defaults_follow_the_child_login(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    monkeypatch.setenv("GEMINI_API_KEY", "first-login")
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "First"))[-1]["content"]["status"] == "success"
        (work / "resume-overrides").touch()
        monkeypatch.setenv("OPENAI_API_KEY", "unrelated-login")
        assert (await _turn(address, sid, "same", "Same"))[-1]["content"]["status"] == "success"
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 1
        monkeypatch.setenv("GEMINI_API_KEY", "second-login")
        (work / "fixture-host-effort").write_text("high")
        assert (await _turn(address, sid, "changed", "Changed"))[-1]["content"]["status"] == "success"
        assert [frame["effort"] for frame in _wire(work) if "prompt" in frame] == ["low", "low", "high"]


async def test_antigravity_login_changed_during_authorization_cannot_publish_defaults(acp_peer, monkeypatch):
    from server.harness import RunConfig
    from server.harness.events import HarnessPreparationError
    from tests.harness_profiles import native_submission

    entered, release = asyncio.Event(), asyncio.Event()

    async def authorize():
        entered.set()
        await release.wait()

    monkeypatch.setenv("GOOGLE_API_KEY", "first-login")
    harness = Harness(get_harness(BACKEND).profile)
    run = harness.create_run(RunConfig(mcp_servers=[], user_id="viewer", authorize_spawn=authorize))
    native_submission(run, "request", "attempt")
    launching = asyncio.create_task(run.start("must not send", str(acp_peer)))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        monkeypatch.setenv("GOOGLE_API_KEY", "second-login")
        release.set()
        with pytest.raises(HarnessPreparationError) as refused:
            await launching
        assert refused.value.error_code == "host_login_changed"
    finally:
        release.set()
        await run.stop()
    assert not _wire(acp_peer)
    stat = acp_peer.stat()
    result = await harness.discover_model_settings(working_dir=str(acp_peer), model="", cached_only=True,
        scope=("viewer", None, stat.st_dev, stat.st_ino))
    assert result.native_evidence is None


async def test_antigravity_defaults_probe_checks_prepared_environment_after_authorization(acp_peer, monkeypatch):
    from server.harness.events import HarnessPreparationError

    directory = str(acp_peer)
    harness = Harness(get_harness(BACKEND).profile)
    monkeypatch.setenv("GEMINI_API_KEY", "original-login")
    binding = harness.profile.capture_execution_binding(directory, settings.antigravity_cli_binary)
    monkeypatch.setenv("GEMINI_API_KEY", "transient-login")

    async def authorize():
        monkeypatch.setenv("GEMINI_API_KEY", "original-login")
        return open_session_working_directory(directory, acp_peer, [directory])

    with pytest.raises(HarnessPreparationError) as refused:
        await harness.discover_model_settings(working_dir=directory, model="", scope="viewer",
            native_defaults_only=True, execution_binding=binding, authorize_spawn=authorize)
    assert refused.value.error_code == "host_login_changed"
    assert not _wire(acp_peer)


@pytest.mark.parametrize("model", [None, ""])
async def test_antigravity_catalog_checks_prepared_environment_after_authorization(acp_peer, monkeypatch, model):
    directory = str(acp_peer)
    profile = get_harness(BACKEND).profile
    monkeypatch.setenv("GEMINI_API_KEY", "original-login")

    async def discover(*args, **kwargs):
        monkeypatch.setenv("GEMINI_API_KEY", "transient-login")
        return await profile.discover_model_settings(*args, **kwargs)

    async def authorize():
        monkeypatch.setenv("GEMINI_API_KEY", "original-login")
        return open_session_working_directory(directory, acp_peer, [directory])

    harness = Harness(replace(profile, discover_model_settings=discover))
    with pytest.raises(HarnessOneshotError) as refused:
        await harness.discover_model_settings(working_dir=directory, model=model, scope="viewer", authorize_spawn=authorize)
    assert refused.value.code == "model_scope_changed"
    assert not _wire(acp_peer)


async def test_antigravity_warm_discovery_is_bound_to_runtime_inputs(acp_peer, monkeypatch, tmp_path):
    work = acp_peer
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    harness = Harness(get_harness(BACKEND).profile)

    async def authorize():
        return open_session_working_directory(str(work), work, [str(work)])

    async def read(owner="viewer", credential=None, *, cached=True, runtime=harness):
        with await authorize() as fd:
            stat = os.fstat(fd)
            result = await runtime.discover_model_settings(
                working_dir=str(work), model="fixture", directory_fd=fd, authorize_spawn=authorize,
                scope=(owner, credential, stat.st_dev, stat.st_ino), cached_only=cached,
            )
            return result.check_current().selected_model_verified

    monkeypatch.setenv("OCTOPUS_AUDIT_NOOP", "first")
    assert await read(cached=False)
    monkeypatch.setenv("OCTOPUS_AUDIT_NOOP", "second")
    assert await read(cached=False)
    assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 1
    assert not await read(owner="other")
    assert not await read(credential="another")
    assert not await read(runtime=Harness(harness.profile))
    node_bin = home / ".nvm/versions/node/v22/bin"
    node_bin.mkdir(parents=True)
    assert not await read()
    node_bin.rmdir()
    assert await read()
    for key in ("PATH", "OCTOPUS_AUDIT_NOOP_EXTRA"):
        with monkeypatch.context() as patch:
            patch.setenv(key, f"{tmp_path}:{os.getenv(key, '')}")
            assert not await read(), key
    with monkeypatch.context() as patch:
        initialize = antigravity_models.initialize_params
        patch.setattr(antigravity_models, "initialize_params", lambda caps: {**initialize(caps), "protocolVersion": 2})
        assert not await read()
    for path in (home / ".gemini/antigravity-cli/antigravity-oauth-token", home / ".gemini/config/config.json",
                 work / ".gemini/settings.json"):
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("{}")
        assert not await read(), path.name
        path.unlink()
        assert await read()
    work.rename(tmp_path / "old")
    work.mkdir()
    assert not await read()
    work.rmdir()
    (tmp_path / "old").rename(work)
    assert await read()
    os.utime(settings.antigravity_cli_binary)
    assert not await read()


@pytest.mark.parametrize("update", ["withdraw-initial-model", "malformed-switch-update"])
async def test_antigravity_unconfirmed_initial_model_requires_its_own_probe(acp_installation, update):
    boot, _, work, _ = acp_installation
    (work / update).touch()
    async with boot(mcp=False) as (client, _):
        path = f"/api/backends/{BACKEND}/models"
        for target, opens in (("fixture-alt", 1), ("fixture", 2), ("fixture-alt", 2), ("fixture", 2)):
            result = await client.get(path, params={"cwd": str(work), "model": target})
            assert result.json()["selected_model_verified"]
            if target == "fixture-alt":
                initial = next(item for item in result.json()["models"] if item["id"] == "fixture")
                assert initial["reasoning_effort_support"] == "unknown"
            assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == opens


@pytest.mark.parametrize("mode", ["unchanged", "chdir"])
async def test_antigravity_close_exit_cannot_prove_the_final_directory(acp_installation, monkeypatch, mode):
    boot, _, work, _ = acp_installation
    flag = work / "discovery-close-exit"
    flag.write_text(mode)
    spawn = asyncio.create_subprocess_exec
    exits = []

    async def deliver_close_after_exit(*argv, **options):
        process = await spawn(*argv, **options)
        if "acp" in argv:
            read = process.stdout.read

            async def read_after_exit(size=-1):
                data = await read(size)
                if data and any(row.get("method") == "session/close" for row in _wire(work)):
                    exits.append(await process.wait())
                return data

            process.stdout.read = read_after_exit
        return process

    async with boot(mcp=False) as (client, _):
        path = f"/api/backends/{BACKEND}/models"
        query = {"cwd": str(work), "model": "fixture-alt"}
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "create_subprocess_exec", deliver_close_after_exit)
            result = await client.get(path, params=query)
        assert exits == [0]
        assert result.status_code == 200, result.text
        body = result.json()
        assert not body["models_verified"] and not body["selected_model_verified"]
        assert body["default_model"] is None and "X-Model-Observed" not in result.headers
        assert "directory" in body["catalog_error"] and str(work) not in body["catalog_error"]
        assert all(not group_exists(row["pid"]) for row in _wire(work))
        flag.unlink()
        names = await client.get(path, params={**query, "candidates_only": "true"})
        assert not names.json()["models"]
        retry = await client.get(path, params={**query, "model": "fixture"})
        assert retry.json()["selected_model_verified"]
        assert sum(row.get("method") == "session/new" for row in _wire(work)) == 2


@pytest.mark.parametrize("warm", [False, True])
async def test_antigravity_close_withdrawal_preserves_only_current_target(acp_installation, warm):
    boot, _, work, _ = acp_installation
    flag = work / "discovery-close-withdraw"
    async with boot(mcp=False) as (client, _):
        path = f"/api/backends/{BACKEND}/models"
        query = {"cwd": str(work), "model": "fixture"}
        if warm:
            assert (await client.get(path, params=query)).json()["selected_model_verified"]
        flag.touch()
        for _ in range(2):
            target = await client.get(path, params={**query, "model": "fixture-next"})
            assert target.json()["selected_model_verified"]
            options = {item["id"]: item for item in target.json()["models"]}
            assert "fixture" not in options
            assert options["fixture-next"]["reasoning_efforts"] == ["low", "high"]
        names = await client.get(path, params={**query, "candidates_only": "true"})
        assert {row["id"] for row in names.json()["models"]} == set(options)
        assert sum(row.get("method") == "session/new" for row in _wire(work)) == 1 + int(warm)
        flag.unlink()
        assert (await client.get(path, params=query)).json()["selected_model_verified"]
        assert sum(row.get("method") == "session/new" for row in _wire(work)) == 2 + int(warm)


@pytest.mark.parametrize("scenario", ["reconfirmed", "refused", "withdrawal-last"])
async def test_antigravity_withdrawn_startup_default_requires_fresh_confirmation(
    acp_installation, monkeypatch, scenario,
):
    boot, db, work, agent_id = acp_installation
    entered, release = asyncio.Event(), asyncio.Event()
    commit = db.update_session_field

    async with boot(mcp=False) as (client, address):
        bound = await _conversation(client, work, agent_id)
        assert (await _turn(address, bound, "first", "Use the host default"))[-1]["content"]["status"] == "success"
        sid = await _conversation(client, work, agent_id)
        other = await _conversation(client, work, agent_id)
        endpoint = f"/api/backends/{BACKEND}/models"
        path = f"/api/sessions/{sid}"
        basis = {"expected_backend": BACKEND, "expected_configuration_version": 0}
        draft = {**basis, "model": "fixture", "reasoning_effort": "low"}
        query = {"session_id": sid, "model": "fixture"}
        withdraw = work / "discovery-close-withdraw"

        async def hold_save(session_id, **kwargs):
            if session_id == sid and kwargs.get("verify_configuration") is not None:
                entered.set()
                await release.wait()
            return await commit(session_id, **kwargs)

        async def confirm_default():
            withdraw.unlink()
            confirmed = await client.get(endpoint, params={**query, "refresh": "true"})
            assert confirmed.status_code == 200 and confirmed.json()["selected_model_verified"], confirmed.text

        monkeypatch.setattr(db, "update_session_field", hold_save)
        old_save = asyncio.create_task(client.patch(path, json=draft))
        late_default = None
        switch = None
        pause_switch = work / "pause-model-switch"
        target_query = {"session_id": other, "model": "fixture-next", "refresh": "true"}
        try:
            await asyncio.wait_for(entered.wait(), 3)
            if scenario == "refused":
                host = work / "fixture-host-model"
                host.write_text("different-model")
                refusal = work / "refuse-model-change"
                refusal.write_text("rpc")
                refused = await client.get(endpoint, params={**query, "refresh": "true"})
                assert refused.status_code == 200 and refused.json()["selected_model_verified"] is False
                host.unlink()
                refusal.unlink()
            elif scenario == "reconfirmed":
                block = work / "block-discovery"
                block.touch()
                late_default = asyncio.create_task(client.get(endpoint, params={**query, "model": "", "refresh": "true"}))
                async with asyncio.timeout(3):
                    while not any(row.get("waiting_for_discovery") for row in _wire(work)):
                        await asyncio.sleep(.01)
                block.unlink()
            else:
                pause_switch.touch()
                switch = asyncio.create_task(client.get(endpoint, params=target_query))
                async with asyncio.timeout(3):
                    while not any(row.get("waiting_for_switch") for row in _wire(work)):
                        await asyncio.sleep(.01)
                confirmed_before_withdrawal = await client.get(endpoint, params={**query, "refresh": "true"})
                assert confirmed_before_withdrawal.status_code == 200
                assert confirmed_before_withdrawal.json()["selected_model_verified"]
            withdraw.touch()
            pause_switch.unlink(missing_ok=True)
            switched = await switch if switch is not None else await client.get(endpoint, params=target_query)
            assert switched.status_code == 200, switched.text
            assert switched.json()["default_model"] == "fixture"
            assert "fixture" not in {option["id"] for option in switched.json()["models"]}
            if scenario == "reconfirmed":
                await confirm_default()
        finally:
            pause_switch.unlink(missing_ok=True)
            if late_default is not None:
                (work / "release-discovery").touch()
            release.set()
            stale = await old_save
            late = await late_default if late_default is not None else None
            if switch is not None:
                await switch
        if late is not None:
            assert late.status_code == 503 and "directory changed" in late.text, late.text
        assert stale.status_code == 409, stale.text
        assert (await client.get(path)).json()["configuration_version"] == 0
        saved = await client.patch(f"/api/sessions/{other}", json={**draft, "model": "fixture-next"})
        assert saved.status_code == 200 and saved.json()["model"] == "fixture-next", saved.text
        (work / "resume-overrides").touch()
        launches = sum(row.get("method") == "session/new" for row in _wire(work))
        assert (await _turn(address, bound, "again", "Keep the existing binding"))[-1]["content"]["status"] == "success"
        assert [row["model"] for row in _wire(work) if "prompt" in row] == ["fixture", "fixture"]
        if scenario == "refused":
            retained = await client.get(endpoint, params=query)
            assert retained.status_code == 200, retained.text
            assert retained.json()["default_model"] == "fixture"
            assert retained.json()["selected_model_verified"] is False, retained.text
            assert sum(row.get("method") == "session/new" for row in _wire(work)) == launches
            withdraw.unlink()
            block = work / "block-discovery"
            block.touch()
            obsolete = asyncio.create_task(client.get(endpoint, params={**query, "refresh": "true"}))
            host = work / "fixture-host-model"
            try:
                async with asyncio.timeout(3):
                    while not any(row.get("waiting_for_discovery") for row in _wire(work)):
                        await asyncio.sleep(.01)
                block.unlink()
                host.write_text("different-model")
                new_default = await client.get(endpoint, params={**query, "model": "", "refresh": "true"})
                assert new_default.status_code == 200 and new_default.json()["default_model"] == "different-model"
            finally:
                (work / "release-discovery").touch()
                lost = await obsolete
            assert lost.status_code == 503, lost.text
            retained = await client.get(endpoint, params=query)
            assert retained.status_code == 200 and retained.json()["selected_model_verified"] is False, retained.text
            host.unlink()
            confirmed = await client.get(endpoint, params={**query, "refresh": "true"})
            assert confirmed.status_code == 200 and confirmed.json()["selected_model_verified"], confirmed.text
        retry = await client.patch(path, json=draft)
        assert retry.status_code == 200 and retry.json()["model"] == "fixture", retry.text


@pytest.mark.parametrize("decision", ["refusal", "withdrawal"])
async def test_antigravity_incidental_default_cannot_replace_a_target_decision(acp_installation, decision):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id, model="fixture", reasoning_effort="low")
        bound = await _conversation(client, work, agent_id)
        endpoint = f"/api/backends/{BACKEND}/models"
        query = {"session_id": sid}
        target = {**query, "model": "fixture", "refresh": "true"}
        another = {**query, "model": "fixture-next", "refresh": "true"}
        if decision == "refusal":
            host = work / "fixture-host-model"
            host.write_text("different-model")
            refusal = work / "refuse-model-change"
            refusal.write_text("rpc")
            denied = await client.get(endpoint, params=target)
            assert denied.status_code == 200 and denied.json()["selected_model_verified"] is False, denied.text
            refusal.unlink()
            host.unlink()
        else:
            withdraw = work / "discovery-close-withdraw"
            withdraw.touch()
            switched = await client.get(endpoint, params=another)
            assert switched.status_code == 200 and switched.json()["selected_model_verified"], switched.text
            assert "fixture" not in {item["id"] for item in switched.json()["models"]}
            withdraw.unlink()

        candidate = await client.get(endpoint, params=another)
        assert candidate.status_code == 200 and candidate.json()["selected_model_verified"], candidate.text
        assert "fixture" in {item["id"] for item in candidate.json()["models"]}
        terminal = (await _turn(address, bound, "use-native-default", "Use the startup default"))[-1]["content"]
        assert terminal["status"] == "success", terminal
        prompt, = [row for row in _wire(work) if "prompt" in row]
        assert prompt["model"] == "fixture"

        saved = await client.get(endpoint, params={**query, "preview": json.dumps({
            "mode": "saved", "settings": {"expected_backend": BACKEND, "expected_configuration_version": 0},
        })})
        assert saved.status_code == 200 and saved.json()["selected_model_verified"] is not True, saved.text
        if decision == "refusal":
            assert saved.json()["selected_model_verified"] is False
            assert saved.headers["X-Model-Observed"] == denied.headers["X-Model-Observed"]
        confirmed = await client.get(endpoint, params={**target, "model": ""})
        assert confirmed.status_code == 200 and confirmed.json()["selected_model_verified"], confirmed.text
        explicit = await client.get(endpoint, params={**query, "model": "fixture"})
        assert explicit.status_code == 200 and explicit.json()["selected_model_verified"], explicit.text
        assert explicit.headers["X-Model-Observed"] == confirmed.headers["X-Model-Observed"]


@pytest.mark.parametrize("decision", ["withdrawal", "refusal"])
async def test_antigravity_late_target_decision_survives_a_newer_switch(acp_installation, monkeypatch, decision):
    boot, _, work, agent_id = acp_installation
    collected, release = asyncio.Event(), asyncio.Event()
    discover = antigravity.discover
    old_target = "fixture-next" if decision == "withdrawal" else "fixture"

    async def hold(binary, model, *args, **kwargs):
        catalog = await discover(binary, model, *args, **kwargs)
        if model == old_target and not collected.is_set():
            assert catalog.withdrawn_default if decision == "withdrawal" else catalog.selected_model_verified is False
            collected.set()
            await release.wait()
        return catalog

    monkeypatch.setattr(antigravity, "discover", hold)
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        other = await _conversation(client, work, agent_id)
        endpoint = f"/api/backends/{BACKEND}/models"
        query = {"session_id": sid, "refresh": "true"}
        basis = {"expected_backend": BACKEND, "expected_configuration_version": 0}
        draft = {**basis, "model": "fixture", "reasoning_effort": "low"}
        path = f"/api/sessions/{sid}"
        if decision == "withdrawal":
            flags = [work / "discovery-close-withdraw"]
            flags[0].touch()
        else:
            flags = [work / "fixture-host-model", work / "refuse-model-change"]
            flags[0].write_text("different-model")
            flags[1].write_text("rpc")

        old = asyncio.create_task(client.get(endpoint, params={**query, "model": old_target}))
        try:
            await asyncio.wait_for(collected.wait(), 3)
            for flag in flags:
                flag.unlink()
            switched = await client.get(endpoint, params={**query, "model": "fixture-alt"})
            assert switched.status_code == 200 and switched.json()["selected_model_verified"], switched.text
            assert "fixture" in {option["id"] for option in switched.json()["models"]}
        finally:
            release.set()
            decided = await old

        saved_other = await client.patch(f"/api/sessions/{other}", json={**basis, "model": "fixture-alt"})
        assert saved_other.status_code == 200 and saved_other.json()["model"] == "fixture-alt", saved_other.text
        assert sum(row.get("method") == "session/new" for row in _wire(work)) == 2

        saved = await client.patch(path, json=draft)
        if decision == "refusal":
            assert saved.status_code == 400, saved.text
            assert decided.status_code == 200 and decided.json()["selected_model_verified"] is False, decided.text
            assert (await client.get(path)).json()["configuration_version"] == 0
            assert sum(row.get("method") == "session/new" for row in _wire(work)) == 2
            approved = await client.get(endpoint, params={**query, "model": ""})
            assert approved.status_code == 200 and approved.json()["selected_model_verified"], approved.text
            saved = await client.patch(path, json=draft)
        assert saved.status_code == 200 and saved.json()["model"] == "fixture", saved.text
        assert saved.json()["configuration_version"] == 1
        assert sum(row.get("method") == "session/new" for row in _wire(work)) == 3


async def test_antigravity_evicted_withdrawal_still_requires_a_final_selection(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    monkeypatch.setattr(harness_module, "_MODEL_CACHE_SIZE", 2)
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        endpoint = f"/api/backends/{BACKEND}/models"
        query = {"session_id": sid, "model": "fixture-next", "refresh": "true"}
        withdraw = work / "discovery-close-withdraw"
        withdraw.touch()
        switched = await client.get(endpoint, params=query)
        assert switched.status_code == 200 and switched.json()["selected_model_verified"], switched.text
        assert "fixture" not in {option["id"] for option in switched.json()["models"]}
        withdraw.unlink()
        for name in ("first", "second"):
            other = work / name
            other.mkdir()
            verified = await client.get(endpoint, params={"cwd": str(other), "model": ""})
            assert verified.status_code == 200 and verified.json()["selected_model_verified"], verified.text
        gc.collect()

        returned = await client.get(endpoint, params=query)
        assert returned.status_code == 200 and returned.json()["selected_model_verified"], returned.text
        assert "fixture" in {option["id"] for option in returned.json()["models"]}
        frames_before = sum(row.get("method") == "session/new" for row in _wire(work))
        saved = await client.patch(f"/api/sessions/{sid}", json={
            "expected_backend": BACKEND, "expected_configuration_version": 0,
            "model": "fixture", "reasoning_effort": "low",
        })
        assert saved.status_code == 200 and saved.json()["model"] == "fixture", saved.text
        assert saved.json()["configuration_version"] == 1
        assert sum(row.get("method") == "session/new" for row in _wire(work)) == frames_before + 1


@pytest.mark.parametrize(("requested", "restore"), [("fixture", False), ("", True), ("fixture", True)])
async def test_antigravity_new_startup_controls_disqualify_conflicting_inflight_controls(
    acp_installation, requested, restore,
):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        endpoint = f"/api/backends/{BACKEND}/models"
        query = {"session_id": sid, "model": requested}
        block = work / "block-discovery"
        block.touch()
        reduced = work / "low-only"
        old = asyncio.create_task(client.get(endpoint, params=query))
        try:
            async with asyncio.timeout(3):
                while not any(row.get("waiting_for_discovery") for row in _wire(work)):
                    await asyncio.sleep(.01)
            block.unlink()
            reduced.touch()
            switched = await client.get(endpoint, params={**query, "model": "fixture-alt"})
            assert switched.status_code == 200 and switched.json()["selected_model_verified"], switched.text
            if restore:
                reduced.unlink()
                switched_again = await client.get(endpoint, params={**query, "model": "fixture-next"})
                assert switched_again.status_code == 200 and switched_again.json()["selected_model_verified"], switched_again.text
        finally:
            (work / "release-discovery").touch()
            delayed = await old
        before = sum(row.get("method") == "session/new" for row in _wire(work))
        effort = "high" if restore else "low"
        saved = await client.patch(f"/api/sessions/{sid}", json={
            "expected_backend": BACKEND, "expected_configuration_version": 0,
            "model": "fixture", "reasoning_effort": effort,
        })
        after = sum(row.get("method") == "session/new" for row in _wire(work))
        assert delayed.status_code == 503 and "directory changed" in delayed.text, (delayed.text, before, after)
        assert saved.status_code == 200 and saved.json()["configuration_version"] == 1, saved.text
        assert saved.json()["model"] == "fixture" and saved.json()["reasoning_effort"] == effort
        assert after == before + 1


async def test_antigravity_late_startup_controls_invalidate_only_conflicting_older_evidence(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    collected, release = asyncio.Event(), asyncio.Event()
    discover = antigravity.discover

    async def hold_reduction(binary, model, *args, **kwargs):
        catalog = await discover(binary, model, *args, **kwargs)
        if model == "fixture-alt":
            collected.set()
            await release.wait()
        return catalog

    monkeypatch.setattr(antigravity, "discover", hold_reduction)
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        endpoint = f"/api/backends/{BACKEND}/models"
        query = {"session_id": sid}
        blocked = work / "block-discovery"
        reduced = work / "low-only"
        blocked.touch()
        old = asyncio.create_task(client.get(endpoint, params={**query, "model": ""}))
        switch = None
        try:
            async with asyncio.timeout(3):
                while not any(row.get("waiting_for_discovery") for row in _wire(work)):
                    await asyncio.sleep(.01)
            blocked.unlink()
            reduced.touch()
            switch = asyncio.create_task(client.get(endpoint, params={**query, "model": "fixture-alt"}))
            await asyncio.wait_for(collected.wait(), 3)
            reduced.unlink()
            confirmed = await client.get(endpoint, params={**query, "model": "fixture", "refresh": "true"})
            assert confirmed.status_code == 200 and confirmed.json()["selected_model_verified"], confirmed.text
            restored = await client.get(endpoint, params={**query, "model": "fixture-next", "refresh": "true"})
            assert restored.status_code == 200 and restored.json()["selected_model_verified"], restored.text
        finally:
            release.set()
            if switch is not None:
                await switch
            (work / "release-discovery").touch()
            delayed = await old
        assert delayed.status_code == 503 and "directory changed" in delayed.text, delayed.text
        reused = await client.get(endpoint, params={**query, "model": "fixture"})
        assert reused.status_code == 200 and reused.headers["X-Model-Observed"] == confirmed.headers["X-Model-Observed"]
        saved = await client.patch(f"/api/sessions/{sid}", json={
            "expected_backend": BACKEND, "expected_configuration_version": 0,
            "model": "fixture", "reasoning_effort": "high",
        })
        assert saved.status_code == 200 and saved.json()["configuration_version"] == 1, saved.text
        assert sum(row.get("method") == "session/new" for row in _wire(work)) == 4


@pytest.mark.parametrize("fault", ["stall", "chdir", "conflict", "effort"])
async def test_antigravity_close_failure_publishes_neither_model(acp_installation, fault):
    boot, _, work, _ = acp_installation
    flag = work / ("stall-probe-close" if fault == "stall" else f"discovery-close-{fault}")
    flag.touch()
    async with boot(mcp=False) as (client, _):
        path = f"/api/backends/{BACKEND}/models"
        query = {"cwd": str(work), "model": "fixture-next" if fault == "effort" else "fixture-alt"}
        failed = await client.get(path, params=query)
        if fault != "chdir":
            assert failed.status_code == 200 and not failed.json()["models_verified"]
        else:
            assert failed.status_code == 403
        flag.unlink()
        names = await client.get(path, params={**query, "candidates_only": "true"})
        assert not names.json()["models"]
        retry = await client.get(path, params={**query, "model": "fixture"})
        assert retry.json()["selected_model_verified"]
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 2


async def test_antigravity_selects_the_last_model_in_a_large_acp_catalog(acp_installation):
    boot, _, work, agent_id = acp_installation
    options = [{"value": f"model-{i}", "name": f"Available model {i}"} for i in range(1500)]
    (work / "fixture-model-options.json").write_text(json.dumps(options))
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        response = await client.get(f"/api/backends/{BACKEND}/models", params={
            "session_id": sid, "preview": json.dumps({"mode": "update", "settings": {
                "expected_backend": BACKEND, "expected_configuration_version": 0,
                "model": "model-1499", "reasoning_effort": "low",
            }}),
        })
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["catalog_error"] is None
        assert body["models_verified"] and body["selected_model_verified"]
        assert body["effective_configuration"]["issue"] is None
        assert body["effective_configuration"]["model"]["value"] == "model-1499"
        assert body["models"][-1]["id"] == "model-1499"
        assert body["models"][-1]["reasoning_efforts"] == ["low", "high"]
        frames = _wire(work)
        assert [frame["method"] for frame in frames if "method" in frame] == [
            "initialize", "session/new", "session/set_config_option", "session/close",
        ]
        assert not group_exists(frames[0]["pid"])


@pytest.mark.parametrize("method", ["session/new", "session/set_config_option"])
async def test_antigravity_preview_reports_acp_frame_limit_and_retries_the_same_model(acp_installation, method):
    boot, _, work, agent_id = acp_installation
    wire = work / "catalog-wire.json"
    wire.write_text(json.dumps({method: [4_190_209]}))
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        endpoint = f"/api/backends/{BACKEND}/models"
        params = {"session_id": sid, "preview": json.dumps({"mode": "update", "settings": {
            "expected_backend": BACKEND, "expected_configuration_version": 0, "model": "fixture-alt",
        }})}
        response = await client.get(endpoint, params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["models_verified"] is False and body["default_model"] is None
        assert body["models"][0]["id"] == "fixture-low"
        error = body["catalog_error"]
        assert "ACP frame" in error and "4190208" in error and "login" not in error.lower()
        issue = body["effective_configuration"]["issue"]
        assert issue["field"] == "model" and "session override" in issue["message"]
        assert error in issue["message"]
        frames = _wire(work)
        expected = ["initialize", "session/new"]
        if method == "session/set_config_option":
            expected.append(method)
        assert [row["method"] for row in frames if "method" in row] == [*expected, "models"]
        assert all(not group_exists(row["pid"]) for row in frames)

        wire.write_text(json.dumps({method: [4_190_208]}))
        recovered = await client.get(endpoint, params=params)
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["models_verified"] and recovered.json()["catalog_error"] is None
        assert recovered.json()["effective_configuration"]["issue"] is None


@pytest.mark.parametrize("last, extra", [("session/new", 1), ("session/close", 1), ("session/close", 0)])
async def test_antigravity_limits_the_whole_acp_catalog_even_without_a_final_lf(acp_installation, last, extra):
    boot, _, work, _ = acp_installation
    # Four full frames leave exactly 16 KiB across initialization, notifications and replies.
    full = 4_190_208
    sizes = {"initialize": [full], "session/new": [full] * 3}
    if last == "session/new":
        sizes[last].append(16_384 + extra)
        sizes["stall"] = last
    else:
        sizes[last] = [16_384 + extra]
    (work / "catalog-wire.json").write_text(json.dumps(sizes))
    async with boot(mcp=False) as (client, _):
        response = await client.get(f"/api/backends/{BACKEND}/models", params={"cwd": str(work), "model": ""}, timeout=12)
        assert response.status_code == 200, response.text
        body = response.json()
        if extra:
            assert "16777216" in body["catalog_error"] and "catalog" in body["catalog_error"]
            assert "login" not in body["catalog_error"].lower()
            assert body["models_verified"] is False and body["default_model"] is None
            assert body["models"][0]["id"] == "fixture-low"
        else:
            assert body["catalog_error"] is None and body["models_verified"] is True
        frames = _wire(work)
        assert any(row.get("method") == last for row in frames)
        assert all(not group_exists(row["pid"]) for row in frames)


async def test_antigravity_cli_limit_preserves_the_original_acp_capacity_error(acp_installation):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    (work / "oversized-cli-models").touch()
    (work / "catalog-wire.json").write_text(json.dumps({"session/new": [4_190_209]}))
    async with boot(mcp=False) as (client, _):
        endpoint = f"/api/backends/{BACKEND}/models"
        cli = await client.get(endpoint, params={"cwd": str(work)})
        assert cli.status_code == 200, cli.text
        assert "524288" in cli.json()["catalog_error"] and "CLI" in cli.json()["catalog_error"]
        assert cli.json()["models"] == [] and cli.json()["models_verified"] is False

        fallback = await client.get(endpoint, params={"cwd": str(work), "model": ""})
        assert fallback.status_code == 200, fallback.text
        assert "ACP frame" in fallback.json()["catalog_error"]
        assert fallback.json()["models"] == [] and fallback.json()["models_verified"] is False
        defaults = await model_settings_for(db, BACKEND, None, owner, working_dir=str(work), model="", native_defaults_only=True)
        assert defaults.catalog_error == fallback.json()["catalog_error"] and defaults.default_model is None
        frames = _wire(work)
        assert [row["method"] for row in frames if "method" in row] == [
            "models", "initialize", "session/new", "models", "initialize", "session/new",
        ]
        assert all(not group_exists(row["pid"]) for row in frames)


@pytest.mark.parametrize("delay", ["retirement", "fallback", "cancel"])
async def test_antigravity_catalog_overflow_survives_retirement_and_slow_candidates(acp_installation, monkeypatch, delay):
    _, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    (work / "catalog-wire.json").write_text(json.dumps({"session/new": [4_190_209]}))
    monkeypatch.setattr(antigravity_models, "_ACP_DISCOVERY_SECONDS", 1.0)
    if delay == "retirement":
        wait_group_exit = process_groups.wait_group_exit

        async def delayed_confirmation(pid, **kwargs):
            await wait_group_exit(pid, **kwargs)
            await asyncio.sleep(1.05)  # Cross the discovery deadline within the 2 s retirement budget.

        monkeypatch.setattr(process_groups, "wait_group_exit", delayed_confirmation)
    else:
        (work / "stall-cli-models").touch()

    pending = asyncio.create_task(model_settings_for(db, BACKEND, None, owner, working_dir=str(work), model="", timeout=4))
    if delay == "cancel":
        async with asyncio.timeout(3):
            while not any(row.get("method") == "models" for row in _wire(work)):
                await asyncio.sleep(.01)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            while get_harness(BACKEND).drain_blockers():
                await asyncio.sleep(.01)
    else:
        result = await pending
        assert "ACP frame" in result.catalog_error and not result.models_verified and not result.models
    frames = _wire(work)
    assert any(row.get("method") == "models" for row in frames) == (delay != "retirement")
    assert all(not group_exists(row["pid"]) for row in frames)


async def test_antigravity_revocation_during_retirement_prevents_cache_publication(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    other = await UserManager(db).issue_token(owner)
    exited, release = asyncio.Event(), asyncio.Event()
    wait_group_exit = process_groups.wait_group_exit

    async def confirm(pid, **kwargs):
        await wait_group_exit(pid, **kwargs)
        exited.set()
        await release.wait()

    async with boot(mcp=False) as (client, _):
        endpoint = f"/api/backends/{BACKEND}/models"
        query = {"cwd": str(work), "model": "fixture-alt"}
        monkeypatch.setattr(process_groups, "wait_group_exit", confirm)
        pending = asyncio.create_task(client.get(endpoint, params=query))
        try:
            await asyncio.wait_for(exited.wait(), 3)
            await UserManager(db).revoke_token(client.headers["Authorization"].removeprefix("Bearer "))
        finally:
            release.set()
            result = await pending
        assert result.status_code == 403
        headers = {"Authorization": f"Bearer {other}"}
        names = await client.get(endpoint, params={**query, "candidates_only": "true"}, headers=headers)
        assert names.status_code == 200 and not names.json()["models"]
        initial = await client.get(endpoint, params={**query, "model": "fixture"}, headers=headers)
        assert initial.json()["selected_model_verified"]
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 2


async def test_antigravity_disconnect_stops_only_the_last_reader(acp_installation, monkeypatch):
    boot, _, work, _ = acp_installation
    waiting, retiring, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    (work / "block-discovery").touch()
    wait_group_exit = process_groups.wait_group_exit
    shield = asyncio.shield
    readers = []

    def observe(task):
        if isinstance(task, asyncio.Task) and task.get_name() == f"{BACKEND}-model-discovery":
            readers.append(task)
            if len(readers) == 2:
                waiting.set()
        return shield(task)

    async def confirm(pid, **kwargs):
        retiring.set()
        await release.wait()
        await wait_group_exit(pid, **kwargs)

    async with boot(mcp=False) as (client, _):
        monkeypatch.setattr(asyncio, "shield", observe)
        monkeypatch.setattr(process_groups, "wait_group_exit", confirm)
        endpoint = f"/api/backends/{BACKEND}/models"
        query = {"cwd": str(work), "model": "fixture"}
        calls = [asyncio.create_task(client.get(endpoint, params=query)) for _ in range(2)]
        try:
            async with asyncio.timeout(4):
                await waiting.wait()
                while not any(row.get("waiting_for_discovery") for row in _wire(work)):
                    await asyncio.sleep(.01)
            calls[0].cancel()
            await asyncio.gather(calls[0], return_exceptions=True)
            assert not retiring.is_set() and not readers[0].done()
            calls[1].cancel()
            await asyncio.gather(calls[1], return_exceptions=True)
            await asyncio.wait_for(retiring.wait(), 1)
            refused = await client.get(endpoint, params={**query, "refresh": "true"})
            assert refused.status_code == 503 and "exit" in refused.text.lower()
            assert len({row["pid"] for row in _wire(work)}) == 1
        finally:
            release.set()
            (work / "release-discovery").touch()
            await asyncio.gather(*calls, return_exceptions=True)
            async with asyncio.timeout(3):
                while get_harness(BACKEND).drain_blockers():
                    await asyncio.sleep(.01)
        assert all(not group_exists(row["pid"]) for row in _wire(work))


async def test_antigravity_exit_on_cleanup_deadline_allows_immediate_retry(acp_installation, monkeypatch):
    boot, _, work, _ = acp_installation
    wait_group_exit = process_groups.wait_group_exit
    timeout_at = asyncio.timeout_at
    deadlines = []

    def capture(deadline):
        timer = timeout_at(deadline)
        if asyncio.current_task().get_name() == f"{BACKEND}-model-discovery":
            deadlines.append(timer)
        return timer

    async def confirm(pid, **kwargs):
        await wait_group_exit(pid, **kwargs)
        # Queue the waiting task's timeout and successful retirement callbacks
        # in the same loop turn, after the OS has confirmed the original PID.
        deadlines[-1].reschedule(asyncio.get_running_loop().time())

    async with boot(mcp=False) as (client, _):
        endpoint = f"/api/backends/{BACKEND}/models"
        params = {"cwd": str(work), "model": "fixture"}
        with monkeypatch.context() as edge:
            edge.setattr(asyncio, "timeout_at", capture)
            edge.setattr(process_groups, "wait_group_exit", confirm)
            response = await client.get(endpoint, params=params)
        assert deadlines[-1].expired()
        assert not get_harness(BACKEND).drain_blockers()
        assert response.status_code == 503, response.text
        assert "retry now" in response.json()["detail"].lower()
        assert len({row["pid"] for row in _wire(work)}) == 1
        retried = await client.get(endpoint, params={**params, "refresh": "true"})
        assert retried.status_code == 200 and retried.json()["selected_model_verified"]
        assert len({row["pid"] for row in _wire(work)}) == 2


async def test_antigravity_retry_waits_for_original_probe_exit(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    release = asyncio.Event()
    wait_group_exit = process_groups.wait_group_exit
    exits = []

    async def confirm(pid, **kwargs):
        exits.append(pid)
        if len(exits) == 1:
            await release.wait()
        await wait_group_exit(pid, **kwargs)

    monkeypatch.setattr(process_groups, "wait_group_exit", confirm)
    harness = get_harness(BACKEND)
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        endpoint = f"/api/backends/{BACKEND}/models"
        query = {"cwd": str(work), "model": "fixture"}
        try:
            original = await client.get(endpoint, params=query)
            assert harness.drain_blockers()
            retry = await client.get(endpoint, params={**query, "refresh": "true"})
            refused = await client.patch(f"/api/sessions/{sid}", json={
                "expected_backend": BACKEND, "expected_configuration_version": 0, "model": "fixture",
            })
            assert refused.status_code == 400 and "exit" in refused.text.lower()
            assert (await client.get(f"/api/sessions/{sid}")).json()["configuration_version"] == 0
            assert len(exits) == 1
            assert {row["pid"] for row in _wire(work)} == set(exits)
            for response in (original, retry):
                assert response.status_code == 503
                assert response.json()["code"] == "exit_pending"
                assert "exit" in response.json()["detail"].lower()
        finally:
            release.set()
            async with asyncio.timeout(3):
                while harness.drain_blockers():
                    await asyncio.sleep(.01)
        recovered = await client.get(endpoint, params={**query, "refresh": "true"})
        assert recovered.status_code == 200 and recovered.json()["selected_model_verified"]
        assert len(exits) == 2 and all(not group_exists(pid) for pid in exits)
        assert not any(row.get("method") in ("models", "session/prompt") for row in _wire(work))


async def test_antigravity_failed_exit_blocks_fallback_cold_defaults_and_shutdown(acp_peer, monkeypatch):
    work = acp_peer
    (work / "auth-required").touch()
    harness = Harness(get_harness(BACKEND).profile)
    wait_group_exit = process_groups.wait_group_exit
    release = asyncio.Event()
    retired = []

    async def fail(pid, **kwargs):
        await wait_group_exit(pid, **kwargs)
        await release.wait()
        raise RuntimeError("private exit diagnostic")

    async def authorize():
        return open_session_working_directory(str(work), work, [str(work)])

    monkeypatch.setattr(process_groups, "wait_group_exit", fail)
    params = dict(working_dir=str(work), model="", scope="account", authorize_spawn=authorize)
    binding = harness.profile.capture_execution_binding(str(work), settings.antigravity_cli_binary)
    try:
        with pytest.raises(HarnessOneshotError) as pending:
            await harness.discover_model_settings(**params, track_retirement=retired.append)
        assert pending.value.code == "exit_pending"
        with pytest.raises(HarnessOneshotError) as cold:
            await harness.discover_model_settings(**params, native_defaults_only=True, execution_binding=binding)
        assert cold.value.code == "exit_pending"
    finally:
        release.set()
    with pytest.raises(RuntimeError, match="private exit diagnostic"):
        await asyncio.wait_for(asyncio.shield(retired[0]), 3)
    with pytest.raises(HarnessOneshotError) as failed:
        await harness.discover_model_settings(**params, refresh=True, flight_authority="other")
    assert failed.value.code == "exit_failed" and "private" not in str(failed.value)
    assert harness.drain_blockers()
    with pytest.raises(RuntimeError, match="private exit diagnostic"):
        await harness.shutdown()
    frames = _wire(work)
    assert len({row["pid"] for row in frames}) == 1
    assert not any(row.get("method") == "models" or "prompt" in row for row in frames)


async def test_antigravity_probe_retires_without_unnegotiated_close(acp_installation):
    boot, _, work, _ = acp_installation
    (work / "no-close-capability").touch()
    async with boot(mcp=False) as (client, _):
        response = await client.get(f"/api/backends/{BACKEND}/models", params={"cwd": str(work), "model": ""})
        assert response.status_code == 200, response.text
        assert response.json()["models_verified"] is True
        frames = _wire(work)
        assert [frame["method"] for frame in frames if "method" in frame] == ["initialize", "session/new"]
        assert not group_exists(frames[0]["pid"])


async def test_antigravity_model_catalog_does_not_assign_host_effort_to_a_different_model(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        catalog = await client.get(f"/api/backends/{BACKEND}/models", params={"session_id": sid, "model": "fixture-next"})
        assert catalog.status_code == 200, catalog.text
        body = catalog.json()
        assert body["default_model"] == "fixture" and body["default_reasoning_effort"] == "low"
        target = next(item for item in body["models"] if item["id"] == "fixture-next")
        assert target["reasoning_efforts"] == ["low", "high"]
        assert target["default_reasoning_effort"] is None


async def test_antigravity_saved_preview_uses_cached_effort_only_for_its_model(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        endpoint = f"/api/backends/{BACKEND}/models"
        catalog = await client.get(endpoint, params={"session_id": sid, "model": ""})
        assert catalog.status_code == 200, catalog.text
        frames = _wire(work)
        for model, expected in (("fixture", "low"), ("fixture-next", None)):
            await db.update_agent(agent_id, model=model)
            saved = await client.get(endpoint, params={
                "session_id": sid, "preview": json.dumps({"mode": "saved", "settings": {
                    "expected_backend": BACKEND, "expected_configuration_version": 0,
                }}),
            })
            assert saved.status_code == 200, saved.text
            effective = saved.json()["effective_configuration"]
            assert effective["model"] == {"value": model, "source": "agent"}
            assert effective["reasoning_effort"] == {"value": expected, "source": "host"}
        assert _wire(work) == frames


async def test_antigravity_catalog_previews_raw_changes_and_new_conversation_semantics(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id, reasoning_effort="high")
        assert (await _turn(address, sid, "first", "Keep this history"))[-1]["content"]["status"] == "success"
        await db.update_agent(agent_id, model="fixture", reasoning_effort="low")
        basis = {"expected_backend": BACKEND, "expected_configuration_version": 0}

        async def preview(mode, **settings):
            result = await client.get(f"/api/backends/{BACKEND}/models", params={
                "session_id": sid, "preview": json.dumps({"mode": mode, "settings": {**basis, **settings}}),
            })
            assert result.status_code == 200, result.text
            return result.json()["effective_configuration"]

        saved = await preview("saved")
        assert saved["model"] == {"value": "fixture", "source": "agent"}
        assert saved["reasoning_effort"] == {"value": "high", "source": "session"}
        cleared = await preview("update", reasoning_effort=None)
        assert cleared["reasoning_effort"] == {"value": "low", "source": "agent"}
        assert cleared["credential_id"] == {"value": None, "source": "host"}
        assert cleared["issue"] is None
        unsupported = await preview("update", model="fixture-alt")
        assert unsupported["issue"]["field"] == "reasoning_effort"
        assert "session /model" in unsupported["issue"]["message"]
        created = await preview("create", defaults_source="backend", model="fixture-alt")
        assert created["model"] == {"value": "fixture-alt", "source": "session"}
        assert created["reasoning_effort"] == {"value": None, "source": "host"}
        assert created["issue"] is None
        current = await client.get(f"/api/sessions/{sid}")
        assert current.json()["configuration_version"] == 0
        assert current.json()["reasoning_effort"] == "high"


async def test_antigravity_preview_rejects_conversation_archived_while_waiting_for_configuration(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append, mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        manager = managers[0]
        looked_up = asyncio.Event()
        get_session = manager.get_session

        def observe_lookup(session_id, user_id=None):
            session = get_session(session_id, user_id)
            if session_id == sid and session is not None:
                looked_up.set()
            return session

        monkeypatch.setattr(manager, "get_session", observe_lookup)
        async with db.configuration_lock:
            pending = asyncio.create_task(client.get(f"/api/backends/{BACKEND}/models", params={
                "session_id": sid, "preview": json.dumps({"mode": "update", "settings": {
                    "expected_backend": BACKEND, "expected_configuration_version": 0,
                }}),
            }))
            await asyncio.wait_for(looked_up.wait(), 3)
            await asyncio.wait_for(manager.archive_session(sid, replace=False), 3)
        refused = await pending
        assert refused.status_code == 404, refused.text
        assert not _wire(work)


@pytest.mark.parametrize("backend", ["codex", "claude-code"])
async def test_plain_conversation_creation_uses_latest_agent_default(acp_installation, monkeypatch, backend):
    boot, db, work, agent_id = acp_installation
    managers = []
    await db.update_agent(agent_id, backend=backend)
    async with boot(managers.append, mcp=False) as (client, _):
        manager = managers[0]
        run_operation = manager._run_agent_operation

        async def change_defaults(id, operation):
            await db.update_agent(agent_id, model="latest-agent-default")
            return await run_operation(id, operation)

        monkeypatch.setattr(manager, "_run_agent_operation", change_defaults)
        response = await client.post("/api/sessions", json={"working_dir": str(work), "agent_id": agent_id})
        assert response.status_code == 201, response.text
        saved = response.json()
        assert saved["defaults_source"] == "agent" and saved["model"] is None
        assert (await db.get_agent(agent_id))["model"] == "latest-agent-default"


async def test_antigravity_preview_rejects_late_catalog_after_refresh(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        path = f"/api/backends/{BACKEND}/models"
        query = {"session_id": sid, "preview": json.dumps({"mode": "update", "settings": {
            "expected_backend": BACKEND, "expected_configuration_version": 0,
        }})}
        block = work / "block-discovery"
        block.touch()
        pending = asyncio.create_task(client.get(path, params=query))
        try:
            async with asyncio.timeout(3):
                while not any(frame.get("waiting_for_discovery") for frame in _wire(work)):
                    await asyncio.sleep(.01)
            block.unlink()
            (work / "fixture-host-effort").write_text("high")
            latest = await client.get(path, params={**query, "refresh": "true"})
            assert latest.status_code == 200, latest.text
            assert latest.json()["effective_configuration"]["reasoning_effort"]["value"] == "high"
        finally:
            (work / "release-discovery").touch()
        delayed = await pending
        assert delayed.status_code == 503, delayed.text


async def test_antigravity_preview_refuses_agent_defaults_changed_during_discovery(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        await db.update_agent(agent_id, model="fixture", reasoning_effort="low")
        endpoint = f"/api/backends/{BACKEND}/models"
        query = {"session_id": sid, "preview": json.dumps({"mode": "update", "settings": {
            "expected_backend": BACKEND, "expected_configuration_version": 0,
        }})}
        (work / "block-discovery").touch()
        pending = asyncio.create_task(client.get(endpoint, params=query))
        try:
            async with asyncio.timeout(3):
                while not any(frame.get("waiting_for_discovery") for frame in _wire(work)):
                    await asyncio.sleep(.01)
            async with db.configuration_lock:
                await db.update_agent(agent_id, reasoning_effort="high")
        finally:
            (work / "release-discovery").touch()
        superseded = await pending
        assert superseded.status_code == 409, superseded.text
        current = await client.get(endpoint, params=query)
        assert current.status_code == 200, current.text
        assert current.json()["effective_configuration"]["reasoning_effort"] == {"value": "high", "source": "agent"}


async def test_antigravity_preview_rechecks_bearer_after_its_last_configuration_read(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append, mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        await db.update_agent(agent_id, model="fixture", reasoning_effort="low")
        token = client.headers["Authorization"].removeprefix("Bearer ")
        read = managers[0]._configuration_candidate
        reads = 0

        async def revoke_after_read(*args, **kwargs):
            nonlocal reads
            result = await read(*args, **kwargs)
            reads += 1
            if reads == 2:
                await UserManager(db).revoke_token(token)
            return result

        monkeypatch.setattr(managers[0], "_configuration_candidate", revoke_after_read)
        refused = await client.get(f"/api/backends/{BACKEND}/models", params={
            "session_id": sid, "preview": json.dumps({"mode": "update", "settings": {
                "expected_backend": BACKEND, "expected_configuration_version": 0, "reasoning_effort": None,
            }}),
        })
        assert reads == 2
        assert refused.status_code == 403, refused.text
        assert "effective_configuration" not in refused.json()


async def test_antigravity_save_shares_a_probe_without_inheriting_the_old_preview_version(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    harness = get_harness(BACKEND)
    discover = harness.discover_model_settings
    requests = 0
    joined = asyncio.Event()

    async def observe(*args, **kwargs):
        nonlocal requests
        if kwargs.get("model") == "fixture-next":
            requests += 1
            if requests == 2:
                joined.set()
        return await discover(*args, **kwargs)

    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        monkeypatch.setattr(harness, "discover_model_settings", observe)
        endpoint = f"/api/sessions/{sid}"
        basis = {"expected_backend": BACKEND, "expected_configuration_version": 0}
        settings = {"model": "fixture-next", "reasoning_effort": "low"}
        (work / "block-discovery").touch()
        preview = asyncio.create_task(client.get(f"/api/backends/{BACKEND}/models", params={
            "session_id": sid, "preview": json.dumps({"mode": "update", "settings": {**basis, **settings}}),
        }))
        try:
            async with asyncio.timeout(3):
                while not any(frame.get("waiting_for_discovery") for frame in _wire(work)):
                    await asyncio.sleep(.01)
            advanced = await client.patch(endpoint, json={**basis, "defaults_source": "backend"})
            assert advanced.status_code == 200, advanced.text
            saved = asyncio.create_task(client.patch(endpoint, json={
                **basis, **settings, "expected_configuration_version": 1,
            }))
            await asyncio.wait_for(joined.wait(), 3)
        finally:
            (work / "release-discovery").touch()
        delayed, response = await asyncio.gather(preview, saved)
        assert delayed.status_code == 409, delayed.text
        assert response.status_code == 200, response.text
        assert response.json()["configuration_version"] == 2
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 1


@pytest.mark.parametrize("reply", [
    "snapshot", "rpc", "superseded-defaults", "new-default-is-target",
    "target-confirmed-then-changed-before-publication", "target-confirmed-then-changed-after-publication",
])
async def test_antigravity_save_rejects_a_model_disconfirmed_before_commit(acp_installation, monkeypatch, reply):
    boot, db, work, agent_id = acp_installation
    at_commit, release = asyncio.Event(), asyncio.Event()
    update = db.update_session_field

    async def hold(*args, **kwargs):
        if kwargs.get("verify_configuration") is not None:
            at_commit.set()
            await release.wait()
        return await update(*args, **kwargs)

    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        monkeypatch.setattr(db, "update_session_field", hold)
        path = f"/api/sessions/{sid}"
        settings = {"expected_backend": BACKEND, "expected_configuration_version": 0,
                    "model": "fixture-next", "reasoning_effort": "low"}
        pending = asyncio.create_task(client.patch(path, json=settings))
        try:
            await asyncio.wait_for(at_commit.wait(), 3)
            (work / "refuse-model-change").write_text(reply)
            catalog_path = f"/api/backends/{BACKEND}/models"
            target_confirmed = reply == "new-default-is-target" or reply.startswith("target-confirmed-")
            interleaved = reply == "superseded-defaults" or target_confirmed

            async def change_default_again():
                (work / "fixture-host-model").write_text("different-model")
                changed = await client.get(catalog_path, params={"session_id": sid, "model": "", "refresh": "true"})
                assert changed.status_code == 200 and changed.json()["default_model"] == "different-model", changed.text

            if interleaved:
                (work / "fixture-host-effort").write_text("high")
                (work / "block-discovery").touch()
            refresh = asyncio.create_task(client.get(catalog_path, params={
                "session_id": sid, "model": "fixture-next", "refresh": "true",
            }))
            try:
                if interleaved:
                    async with asyncio.timeout(3):
                        while not any(frame.get("waiting_for_discovery") for frame in _wire(work)):
                            await asyncio.sleep(.01)
                    (work / "block-discovery").unlink()
                    (work / "fixture-host-effort").unlink()
                    if target_confirmed:
                        (work / "fixture-host-model").write_text("fixture-next")
                    other = await client.get(catalog_path, params={"session_id": sid, "model": "", "refresh": "true"})
                    assert other.status_code == 200 and other.json()["default_reasoning_effort"] == "low", other.text
                    if target_confirmed:
                        assert other.json()["default_model"] == "fixture-next"
                    if reply == "target-confirmed-then-changed-before-publication":
                        await change_default_again()
            finally:
                if interleaved:
                    (work / "release-discovery").touch()
                latest = await refresh
        finally:
            release.set()
            refused = await pending
        assert refused.status_code == 409, refused.text
        assert (await client.get(path)).json()["configuration_version"] == 0
        if target_confirmed:
            assert latest.status_code == 503, latest.text
            if reply == "target-confirmed-then-changed-after-publication":
                await change_default_again()
            (work / "refuse-model-change").unlink()
            retry = await client.patch(path, json=settings)
            assert retry.status_code == 200 and retry.json()["model"] == "fixture-next", retry.text
            return
        assert latest.status_code == 200, latest.text
        assert latest.json()["selected_model_verified"] is False
        assert latest.json()["default_model"] == "fixture" and latest.json()["default_reasoning_effort"] == "low"
        draft = await client.get(f"/api/backends/{BACKEND}/models", params={
            "session_id": sid, "preview": json.dumps({"mode": "update", "settings": settings}),
        })
        assert draft.status_code == 200, draft.text
        assert draft.json()["effective_configuration"]["issue"]["field"] == "model"
        retry = await client.patch(path, json=settings)
        assert retry.status_code == 400 and "model from session override" in retry.text, retry.text


async def test_antigravity_target_refusal_survives_default_change_during_final_authorization(acp_installation, monkeypatch):
    from server import deps

    boot, _, work, agent_id = acp_installation
    harness = get_harness(BACKEND)
    discover = harness.discover_model_settings
    resolve = deps.resolve_viewer_run_authority
    entered, release = asyncio.Event(), asyncio.Event()
    held_task = None
    now = 100.0
    monkeypatch.setattr(harness_module, "time", SimpleNamespace(monotonic=lambda: now))

    async def receive_catalog(*args, **kwargs):
        nonlocal held_task
        result = await discover(*args, **kwargs)
        if kwargs.get("refresh") and result.selected_model_verified is False:
            held_task = asyncio.current_task()
        return result

    async def hold_authorization(*args, **kwargs):
        if asyncio.current_task() is held_task:
            entered.set()
            await release.wait()
        return await resolve(*args, **kwargs)

    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id, model="fixture-next", reasoning_effort="low")
        now = 110
        monkeypatch.setattr(harness, "discover_model_settings", receive_catalog)
        monkeypatch.setattr(deps, "resolve_viewer_run_authority", hold_authorization)
        (work / "refuse-model-change").write_text("rpc")
        endpoint = f"/api/backends/{BACKEND}/models"
        pending = asyncio.create_task(client.get(endpoint, params={
            "session_id": sid, "model": "fixture-next", "refresh": "true",
        }))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            now = 120
            (work / "fixture-host-effort").write_text("high")
            newer = await client.get(endpoint, params={"session_id": sid, "model": "", "refresh": "true"})
            assert newer.status_code == 200 and newer.json()["default_reasoning_effort"] == "high", newer.text
        finally:
            release.set()
            denied = await pending
        assert denied.status_code == 200, denied.text
        body = denied.json()
        assert body["selected_model_verified"] is False and body["default_reasoning_effort"] == "high"
        assert body["models"] == [] and body["models_verified"] is False
        assert float(denied.headers["X-Model-Observed"]) == 110
        assert denied.headers["X-Model-Valid-Ms"] == "50000"
        probes = sum(frame.get("method") == "session/new" for frame in _wire(work))
        saved = await client.get(endpoint, params={
            "session_id": sid, "preview": json.dumps({"mode": "saved", "settings": {
                "expected_backend": BACKEND, "expected_configuration_version": 0,
            }}),
        })
        assert saved.status_code == 200, saved.text
        issue = saved.json()["effective_configuration"]["issue"]
        assert issue["field"] == "model" and "session override" in issue["message"]
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == probes


@pytest.mark.parametrize("revoked", ["token", "directory", "expired"])
async def test_antigravity_save_rechecks_grants_at_write(acp_installation, monkeypatch, revoked):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        write = db.update_session_field

        async def revoke(*args, **kwargs):
            if revoked == "token":
                await UserManager(db).revoke_token(client.headers["Authorization"].removeprefix("Bearer "))
            elif revoked == "expired":
                expired = harness_module.time.monotonic() + 61
                monkeypatch.setattr(harness_module, "time", type("Clock", (), {"monotonic": lambda: expired}))
            else:
                await db.update_user_field(owner, extra_roots="[]")
            return await write(*args, **kwargs)

        monkeypatch.setattr(db, "update_session_field", revoke)
        response = await client.patch(f"/api/sessions/{sid}", json={
            "expected_backend": BACKEND, "expected_configuration_version": 0, "model": "fixture",
        })
        assert response.status_code == 409, response.text
        saved, = await db.load_sessions()
        assert saved["configuration_version"] == 0 and not saved["model"]


@pytest.mark.parametrize("create", [False, True])
async def test_antigravity_save_rejects_default_evidence_superseded_before_commit(acp_installation, monkeypatch, create):
    boot, db, work, agent_id = acp_installation
    at_commit, release = asyncio.Event(), asyncio.Event()
    method = "save_session" if create else "update_session_field"
    write = getattr(db, method)

    async def hold(*args, **kwargs):
        if kwargs.get("verify_configuration") is not None:
            at_commit.set()
            await release.wait()
        return await write(*args, **kwargs)

    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        monkeypatch.setattr(db, method, hold)
        path = f"/api/sessions/{sid}"
        if create:
            pending = asyncio.create_task(client.post("/api/sessions", json={
                "working_dir": str(work), "agent_id": agent_id, "backend": BACKEND, "model": "fixture",
            }))
        else:
            pending = asyncio.create_task(client.patch(path, json={
                "expected_backend": BACKEND, "expected_configuration_version": 0, "model": "fixture",
            }))
        try:
            await asyncio.wait_for(at_commit.wait(), 4)
            (work / "fixture-host-effort").write_text("high")
            refreshed = await client.get(f"/api/backends/{BACKEND}/models", params={
                "session_id": sid, "model": "fixture", "refresh": "true",
            })
            assert refreshed.status_code == 200, refreshed.text
            assert refreshed.json()["default_reasoning_effort"] == "high"
        finally:
            release.set()
        refused = await pending
        assert refused.status_code == 409, refused.text
        assert (await client.get(path)).json()["configuration_version"] == 0
        assert len(await db.load_sessions()) == 1


@pytest.mark.parametrize("resource", ["sessions", "agents"])
@pytest.mark.parametrize("create", [False, True])
async def test_antigravity_save_rejects_host_revision_changed_after_sql(acp_installation, monkeypatch, resource, create):
    boot, db, work, agent_id = acp_installation
    write = Transaction.execute
    finish = Transaction.finish
    writes = set()
    statement = f"INSERT INTO {resource}" if create else f"UPDATE {resource} SET model ="
    binary = Path(settings.antigravity_cli_binary)

    async def execute(tx, sql, parameters=()):
        result = await write(tx, sql, parameters)
        if sql.lstrip().startswith(statement):
            writes.add(tx)
        return result

    async def finish_with_new_runtime(tx):
        if tx in writes:
            writes.remove(tx)
            binary.write_text(binary.read_text() + "\n# Replaced after the save SQL\n")
        await finish(tx)

    async with boot(mcp=False) as (client, _):
        endpoint = f"/api/{resource}"
        if resource == "sessions":
            item_id = await _conversation(client, work, agent_id)
            create_fields = {"working_dir": str(work), "agent_id": agent_id}
            patch_fields = {"expected_backend": BACKEND, "expected_configuration_version": 0}
        else:
            item_id = agent_id
            create_fields = {"name": "Refused Agent"}
            patch_fields = {}
        path = f"{endpoint}/{item_id}"
        before = (await client.get(path)).json()
        records = db.load_sessions if resource == "sessions" else db.load_agents
        count = len(await records())
        monkeypatch.setattr(Transaction, "execute", execute)
        monkeypatch.setattr(Transaction, "finish", finish_with_new_runtime)
        if create:
            refused = await client.post(endpoint, json={**create_fields, "backend": BACKEND, "model": "fixture"})
        else:
            refused = await client.patch(path, json={**patch_fields, "model": "fixture"})
        assert refused.status_code == 409, refused.text
        assert (await client.get(path)).json() == before
        assert len(await records()) == count


@pytest.mark.parametrize(("session_capabilities", "stall_close", "closes"), [
    ({}, False, False),
    ({"close": {}}, False, True),
    ({"close": True}, False, False),
    ({"close": None}, False, False),
    ({"close": {}}, True, True),
])
async def test_antigravity_directory_probe_negotiates_its_own_minimal_capabilities(
    acp_installation, monkeypatch, session_capabilities, stall_close, closes,
):
    boot, _, work, agent_id = acp_installation
    (work / "probe-capabilities.json").write_text(json.dumps({"sessionCapabilities": session_capabilities}))
    if closes:
        (work / "no-close-capability").touch()
    if stall_close:
        (work / "stall-probe-close").touch()
    alias = work.parent / "directory-alias"
    alias.symlink_to(work, target_is_directory=True)
    chat_capabilities = {"session": {"subagents": {}}, "elicitation": {"form": {}}}
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: chat_capabilities)

    async with boot(mcp=False) as (client, address):
        catalog = await client.get(f"/api/backends/{BACKEND}/models", params={"cwd": str(alias), "model": ""})
        assert catalog.status_code == 200, catalog.text
        body = catalog.json()
        assert body["models_verified"] is (not stall_close)
        expected = ["initialize", "session/new"]
        if closes:
            expected.append("session/close")
        if stall_close:
            expected.append("models")
            assert body["catalog_error"] and not body["selected_model_verified"]
            assert body["default_model"] is None and "X-Model-Observed" not in catalog.headers
            assert body["models"][0]["id"] == "fixture-low"
        frames = _wire(work)
        assert [frame["method"] for frame in frames if "method" in frame] == expected
        assert [frame["client_capabilities"] for frame in frames if "client_capabilities" in frame] == [{}]
        assert [(frame["session_cwd"], frame["process_cwd"]) for frame in frames if "session_cwd" in frame] == [
            (str(work), str(work)),
        ]
        assert all(not group_exists(frame["pid"]) for frame in frames)

        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "chat", "Use the chat recipe"))[-1]["content"]["status"] == "success"
        frames = _wire(work)
        probe, chat = [frame for frame in frames if "client_capabilities" in frame]
        assert probe["client_capabilities"] == {}
        assert chat["client_capabilities"] == {
            "session": {"subagents": {}, "compaction": {}}, "elicitation": {"form": {}},
        }
        assert probe["pid"] != chat["pid"]
        for handshake in (probe, chat):
            assert handshake["protocol_version"] == 1
            assert handshake["client_info"] == {"name": "octopus", "title": "Octopus", "version": version("octopus")}
            assert not group_exists(handshake["pid"])
        assert [frame["pid"] for frame in frames if frame.get("method") == "session/close"] == [
            probe["pid"] if closes else chat["pid"],
        ]


async def test_antigravity_interleaved_refreshes_share_by_authority(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    other = await UserManager(db).issue_token(owner)
    (work / "block-discovery").touch()
    joined = asyncio.Queue()
    shield = asyncio.shield

    def observe(task):
        if isinstance(task, asyncio.Task) and task.get_name() == f"{BACKEND}-model-discovery":
            joined.put_nowait(task)
        return shield(task)

    async with boot(mcp=False) as (client, _):
        monkeypatch.setattr(asyncio, "shield", observe)
        endpoint = f"/api/backends/{BACKEND}/models"
        params = {"cwd": str(work), "model": "fixture", "refresh": "true"}
        calls, readers = [], []
        try:
            async with asyncio.timeout(4):
                for headers in ({}, {"Authorization": f"Bearer {other}"}, {}):
                    calls.append(asyncio.create_task(client.get(endpoint, params=params, headers=headers)))
                    readers.append(await joined.get())
                while sum(row.get("waiting_for_discovery", False) for row in _wire(work)) < 2:
                    await asyncio.sleep(.01)
        finally:
            (work / "release-discovery").touch()
            responses = await asyncio.gather(*calls)
        assert all(reply.status_code == 200 and reply.json()["selected_model_verified"] for reply in responses)
        assert len({row["pid"] for row in _wire(work)}) == 2
        assert readers[0] is readers[2] and readers[0] is not readers[1]


@pytest.mark.parametrize("disconnect", [False, True])
async def test_antigravity_same_authority_refreshes_share_one_probe(acp_installation, monkeypatch, disconnect):
    boot, _, work, _ = acp_installation
    (work / "block-discovery").touch()
    async with boot(mcp=False) as (client, _):
        shield = asyncio.shield
        waiting = []
        both_waiting = asyncio.Event()

        def observe_wait(task):
            if isinstance(task, asyncio.Task) and task.get_name() == f"{BACKEND}-model-discovery":
                waiting.append(task)
                if len(waiting) == 2:
                    both_waiting.set()
            return shield(task)

        monkeypatch.setattr(asyncio, "shield", observe_wait)
        endpoint = f"/api/backends/{BACKEND}/models"
        params = {"cwd": str(work), "model": "fixture", "refresh": "true"}
        first = asyncio.create_task(client.get(endpoint, params=params))
        async with asyncio.timeout(4):
            try:
                while not any(frame.get("waiting_for_discovery") for frame in _wire(work)):
                    await asyncio.sleep(.01)
                second = asyncio.create_task(client.get(endpoint, params=params))
                await both_waiting.wait()
                if disconnect:
                    first.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await first
            finally:
                (work / "release-discovery").touch()
            result = await second
            if not disconnect:
                same = await first
                assert same.status_code == 200 and same.json() == result.json()
        assert result.status_code == 200 and result.json()["selected_model_verified"]
        assert waiting[0] is waiting[1]
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 1


@pytest.mark.parametrize(("changed", "effort"), [
    ("model", "high"), ("model", "invalid"), ("reasoning_effort", "high"),
    ("service_tier", "high"), ("credential_id", "high"),
])
async def test_antigravity_stale_inherited_control_does_not_block_output_or_stop(acp_installation, codex_catalog_peer, changed, effort):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        agent_path = f"/api/agents/{agent_id}"
        initial = {"model": "fixture"}
        if changed == "reasoning_effort":
            initial["reasoning_effort"] = effort
        assert (await client.patch(agent_path, json=initial)).status_code == 200
        if changed == "credential_id":
            owner = (await db.get_agent(agent_id))["user_id"]
            await db.save_credential("fixture-codex", "codex", "Test sign-in", "oauth", "", "2026-01-01", user_id=owner)
        updates = {
            "model": {"model": "fixture-alt"},
            "reasoning_effort": {"reasoning_effort": "low"},
            "service_tier": {"backend": "codex", "service_tier": "default"},
            "credential_id": {"backend": "codex", "credential_id": "fixture-codex"},
        }[changed]
        sid = await _conversation(client, work, agent_id)
        path = f"/api/sessions/{sid}"
        async with connect(address) as socket:
            await _send(socket, sid, "held", "fixture discovery stream")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            # Session creation can cache an authoritative catalog. Change the
            # project revision so the competing save must discover again.
            (work / ".gemini").mkdir()
            (work / ".gemini/settings.json").write_text("{}")
            (work / "block-discovery").touch()
            patch = {"model": "fixture"} if changed == "reasoning_effort" else {"reasoning_effort": effort}
            saving = asyncio.create_task(client.patch(path, json={
                "expected_backend": BACKEND, "expected_configuration_version": 0, **patch,
            }))
            try:
                async with asyncio.timeout(3):
                    while not saving.done() and not any(f.get("waiting_for_discovery") for f in _wire(work)):
                        await asyncio.sleep(.01)
                    assert not saving.done(), (await saving).text if saving.done() else None
                    updated = await client.patch(agent_path, json=updates)
                    assert updated.status_code == 200, updated.text
                    (work / "release-steering").touch()
                    await _events(socket, lambda event: event["type"] == "assistant_delta" and "during discovery" in event["content"])
                    await _stop(socket, sid, prefix)
                    terminal = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
                    assert terminal[-1]["content"]["status"] == "interrupted"
                    assert not saving.done()
            finally:
                (work / "release-discovery").touch()
        failed = await saving
        assert failed.status_code == 409, failed.text
        assert failed.json()["detail"]["code"] == "configuration_version_conflict"
        session = (await client.get(path)).json()
        assert session["configuration_version"] == 0
        assert session["reasoning_effort"] is None


async def test_antigravity_catalog_rejects_other_accounts_and_outside_paths(acp_installation, tmp_path):
    boot, db, work, agent_id = acp_installation
    _, other_token = await create_account(db, username="other-owner")
    outside = tmp_path / "outside"
    outside.mkdir()
    (work / "escape").symlink_to(outside, target_is_directory=True)
    allowed = work / "subdir"
    allowed.mkdir()
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        endpoint = f"/api/backends/{BACKEND}/models"
        stranger = await client.get(endpoint, params={"session_id": sid}, headers={"Authorization": f"Bearer {other_token}"})
        assert stranger.status_code == 404
        for cwd in (outside, work / "escape"):
            assert (await client.get(endpoint, params={"cwd": str(cwd)})).status_code == 403
        assert (await client.get(endpoint, params={"session_id": sid, "cwd": str(allowed)})).status_code == 400
        assert not _wire(work) and not _wire(outside)
        assert (await client.get(endpoint, params={"session_id": sid, "cwd": str(work), "model": ""})).status_code == 200
        assert any(frame.get("method") == "session/new" for frame in _wire(work))


async def test_antigravity_probe_refuses_changed_path_before_session_new(acp_installation, tmp_path):
    boot, _, work, _ = acp_installation
    (work / "block-initialize").touch()
    async with boot(mcp=False) as (client, _):
        endpoint = f"/api/backends/{BACKEND}/models"
        pending = asyncio.create_task(client.get(endpoint, params={"cwd": str(work), "model": ""}))
        async with asyncio.timeout(4):
            while not any(frame.get("waiting_for_initialize") for frame in _wire(work)):
                await asyncio.sleep(.01)
            moved = work.rename(tmp_path / "former-work")
            work.mkdir()
            (moved / "release-steering").touch()
            result = await pending
        assert result.status_code == 403, result.text
        assert not any(frame.get("method") == "session/new" for frame in _wire(moved))
        assert not _wire(work)
        host = next(frame["pid"] for frame in _wire(moved) if frame.get("waiting_for_initialize"))
        assert not group_exists(host)


async def test_antigravity_shared_probe_survives_a_waiter_and_shutdown_retires_the_next(acp_installation, monkeypatch):
    _, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    harness = get_harness(BACKEND)
    (work / "block-discovery").touch()

    async def discover(model):
        return await model_settings_for(db, BACKEND, None, owner, working_dir=str(work), model=model)

    async def waiting(count):
        async with asyncio.timeout(4):
            while len(processes := [f["pid"] for f in _wire(work) if f.get("waiting_for_discovery")]) < count:
                await asyncio.sleep(.01)
            return processes[-1]

    first = asyncio.create_task(discover("fixture"))
    original = await waiting(1)
    assert harness.drain_blockers() and group_exists(original)
    authorized = asyncio.Event()
    lookup = db.get_viewer_run_user

    async def observed_lookup(*args, **kwargs):
        result = await lookup(*args, **kwargs)
        if asyncio.current_task() is second:
            authorized.set()
        return result

    monkeypatch.setattr(db, "get_viewer_run_user", observed_lookup)
    second = asyncio.create_task(discover("fixture"))
    await asyncio.wait_for(authorized.wait(), 3)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    (work / "release-discovery").touch()
    assert (await second).efforts_for("fixture") == ["low", "high"]
    assert not group_exists(original)
    assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 1

    (work / "release-discovery").unlink()
    third = asyncio.create_task(discover("fixture-alt"))
    try:
        active = await waiting(2)
        assert harness.drain_blockers() and group_exists(active)
        await harness.shutdown()
        with pytest.raises(asyncio.CancelledError):
            await third
        assert not group_exists(active)
        assert not harness.drain_blockers()
    finally:
        (work / "release-discovery").touch()
        await asyncio.gather(third, return_exceptions=True)
        harness.open_admission()


@pytest.mark.parametrize("entry", ["create-agent", "update-agent", "create-session", "update-session"])
async def test_antigravity_save_does_not_spawn_after_bearer_revocation(acp_installation, monkeypatch, entry):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        token = client.headers["Authorization"].removeprefix("Bearer ")
        owner = (await db.get_agent(agent_id))["user_id"]
        lookup = db.get_viewer_run_user
        at_spawn = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def paused_lookup(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                at_spawn.set()
                await release.wait()
            return await lookup(*args, **kwargs)

        monkeypatch.setattr(db, "get_viewer_run_user", paused_lookup)
        body = {"reasoning_effort": "high"}
        request = {
            "create-agent": ("POST", "/api/agents", {"backend": BACKEND, "name": "Revoked Agent"}),
            "update-agent": ("PATCH", f"/api/agents/{agent_id}", {}),
            "create-session": ("POST", f"/api/agents/{agent_id}/sessions", {"working_dir": str(work)}),
            "update-session": ("PATCH", f"/api/sessions/{sid}", {
                "expected_backend": BACKEND, "expected_configuration_version": 0,
            }),
        }[entry]
        saving = asyncio.create_task(client.request(request[0], request[1], json={**request[2], **body}))
        try:
            await asyncio.wait_for(at_spawn.wait(), 4)
            await UserManager(db).revoke_token(token)
        finally:
            release.set()
        assert (await saving).status_code == 400
        assert not _wire(work)
        from server.workspace import paths_for

        assert not _wire(paths_for(owner).workspace)


async def test_antigravity_model_read_rejects_a_live_mcp_scope(acp_installation):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        lease = "fixture-model-discovery"
        register_run(lease, sid, owner, None)
        scope = mint(sid, user_id=owner, run_lease_id=lease)
        endpoint = f"/api/backends/{BACKEND}/models"
        params = {"session_id": sid, "model": ""}
        headers = {"Authorization": f"Bearer {scope}"}
        try:
            response = await client.get(endpoint, params=params, headers=headers)
            assert response.status_code == 401
            response = await client.get(endpoint, params=params)
            assert response.status_code == 200, response.text
            assert response.json()["models_verified"] is True
        finally:
            revoke_run(lease)
        assert (await client.get(endpoint, params=params, headers=headers)).status_code == 401


async def test_antigravity_projects_the_requested_model_confirmation_separately(acp_installation):
    boot, _, work, _ = acp_installation
    (work / "refuse-model-change").touch()
    async with boot(mcp=False) as (client, _):
        response = await client.get(f"/api/backends/{BACKEND}/models", params={"cwd": str(work), "model": "fixture-alt"})
        assert response.status_code == 200, response.text
        catalog = response.json()
        assert catalog["models_verified"] is True
        assert catalog["selected_model_verified"] is False
        assert any(row["id"] == "fixture-alt" for row in catalog["models"])


async def test_antigravity_session_creation_rechecks_bearer_after_agent_admission(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append, mcp=False) as (client, _):
        manager = managers[0]
        original = manager.require_active_agent
        preparing = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def pause(agent):
            nonlocal calls
            calls += 1
            if calls == 3:
                preparing.set()
                await release.wait()
            await original(agent)

        monkeypatch.setattr(manager, "require_active_agent", pause)
        saving = asyncio.create_task(client.post(f"/api/agents/{agent_id}/sessions",
                                                 json={"working_dir": str(work), "reasoning_effort": "high"}))
        try:
            await asyncio.wait_for(preparing.wait(), 4)
            token = client.headers["Authorization"].removeprefix("Bearer ")
            await UserManager(db).revoke_token(token)
        finally:
            release.set()
        assert (await saving).status_code == 400
        assert not _wire(work)


async def test_antigravity_archival_revokes_a_pending_patch_probe(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        original = db.get_viewer_run_user
        authorizing = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def pause(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                authorizing.set()
                await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(db, "get_viewer_run_user", pause)
        saving = asyncio.create_task(client.patch(f"/api/sessions/{sid}", json={
            "reasoning_effort": "high", "expected_backend": BACKEND, "expected_configuration_version": 0,
        }))
        try:
            await asyncio.wait_for(authorizing.wait(), 4)
            archived = await client.post(f"/api/sessions/{sid}/archive", params={"replace": False})
            assert archived.status_code == 204, archived.text
        finally:
            release.set()
        assert (await saving).status_code in (404, 409)
        assert not _wire(work)


async def test_antigravity_agent_deletion_revokes_pending_session_discovery(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    helper = next(row for row in await db.load_agents_for_display(user_id=owner) if row["name"] == "Fixture helper")
    async with boot(mcp=False) as (client, _):
        lookup = db.get_viewer_run_user
        authorizing, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def pause(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                authorizing.set()
                await release.wait()
            return await lookup(*args, **kwargs)

        monkeypatch.setattr(db, "get_viewer_run_user", pause)
        agent_url = f"/api/agents/{helper['id']}"
        creating = asyncio.create_task(client.post(f"{agent_url}/sessions", json={
            "working_dir": str(work), "reasoning_effort": "high",
        }))
        try:
            await asyncio.wait_for(authorizing.wait(), 4)
            deleted = await asyncio.wait_for(client.delete(agent_url), 4)
            assert deleted.status_code == 204, deleted.text
        finally:
            release.set()
        assert (await creating).status_code == 400
        assert not _wire(work)


async def test_antigravity_session_creations_share_discovery_for_same_agent(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    (work / "block-discovery").touch()
    async with boot(mcp=False) as (client, _):
        lookup = db.get_viewer_run_user
        second_ready = asyncio.Event()
        reads = 0

        async def observe(*args, **kwargs):
            nonlocal reads
            result = await lookup(*args, **kwargs)
            reads += 1
            if reads == 3:
                second_ready.set()
            return result

        monkeypatch.setattr(db, "get_viewer_run_user", observe)
        endpoint = f"/api/agents/{agent_id}/sessions"
        config = {"working_dir": str(work), "reasoning_effort": "high"}
        first = asyncio.create_task(client.post(endpoint, json={**config, "name": "First"}))
        async with asyncio.timeout(4):
            while not any(frame.get("waiting_for_discovery") for frame in _wire(work)):
                await asyncio.sleep(.01)
            second = asyncio.create_task(client.post(endpoint, json={**config, "name": "Second"}))
            try:
                await second_ready.wait()
            finally:
                (work / "release-discovery").touch()
            results = await asyncio.gather(first, second)
        assert [result.status_code for result in results] == [201, 201]
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 1


async def test_antigravity_archived_agent_cannot_start_session_discovery(acp_installation):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    helper = next(row for row in await db.load_agents_for_display(user_id=owner) if row["name"] == "Fixture helper")
    await db.archive_agent(helper["id"])
    async with boot(mcp=False) as (client, _):
        refused = await client.post(f"/api/agents/{helper['id']}/sessions",
                                    json={"working_dir": str(work), "reasoning_effort": "high"})
        assert refused.status_code == 400, refused.text
        assert not _wire(work)


async def test_antigravity_configuration_preflight_maps_busy_read(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)

        async def busy(*args, **kwargs):
            raise DatabaseBusy("Deliberately busy")

        monkeypatch.setattr(db, "get_agent", busy)
        response = await client.patch(f"/api/sessions/{sid}", json={
            "reasoning_effort": "high", "expected_backend": BACKEND, "expected_configuration_version": 0,
        })
        assert response.status_code == 503, response.text
        assert not _wire(work)


async def test_antigravity_unresponsive_acp_retains_cli_candidates(acp_installation):
    boot, _, work, _ = acp_installation
    (work / "stall-initialize").touch()
    async with boot(mcp=False) as (client, _):
        catalog = await client.get(f"/api/backends/{BACKEND}/models", params={"cwd": str(work), "model": ""},
                                   timeout=15)
        assert catalog.status_code == 200, catalog.text
        body = catalog.json()
        assert body["models_verified"] is False and body["reasoning_effort_support"] == "unknown"
        assert any(row["id"] == "fixture-low" for row in body["models"])
        frames = _wire(work)
        assert [row["method"] for row in frames if "method" in row] == ["initialize", "models"]
        assert all(not group_exists(row["pid"]) for row in frames)


async def test_antigravity_cold_resume_rejects_replacement_directory(acp_installation, tmp_path):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "First"))[-1]["content"]["status"] == "success"
        (work / "block-resume").touch()
        active = asyncio.create_task(_turn(address, sid, "resume", "Must not send"))
        async with asyncio.timeout(4):
            while not any(frame.get("waiting_for_resume") for frame in _wire(work)):
                await asyncio.sleep(.01)
            moved = work.rename(tmp_path / "former-work")
            work.mkdir()
            (moved / "release-steering").touch()
            result = await active
        assert result[-1]["content"]["status"] == "failed"
        assert not _wire(work)
        assert [frame["prompt"] for frame in _wire(moved) if "prompt" in frame] == ["First"]


async def test_antigravity_archive_waits_for_late_cold_probe_handle(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "First"))[-1]["content"]["status"] == "success"
        (work / ".gemini").mkdir()
        (work / ".gemini" / "settings.json").write_text("{}")
        captured = asyncio.get_running_loop().create_future()
        release = asyncio.Event()
        spawn = asyncio.create_subprocess_exec

        async def late_probe(*argv, **options):
            process = await spawn(*argv, **options)
            if asyncio.current_task().get_name() == "harness-short-process-startup" and not captured.done():
                captured.set_result(process)
                await release.wait()
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", late_probe)
        async with connect(address) as socket:
            await _send(socket, sid, "resume", "Must not send")
            try:
                process = await asyncio.wait_for(captured, 4)
                resumed_host = next(frame["pid"] for frame in reversed(_wire(work)) if frame.get("method") == "session/resume")
                # A mount supervisor can lead the group containing the CLI.
                resumed_group = os.getpgid(resumed_host)
                assert resumed_group != process.pid and group_exists(resumed_group)
                archive = asyncio.create_task(client.post(f"/api/sessions/{sid}/archive", params={"replace": False}))
                async with asyncio.timeout(4):
                    while group_exists(resumed_group):
                        await asyncio.sleep(.01)
                assert group_exists(process.pid)
                completed, _ = await asyncio.wait((archive,), timeout=.25)
                assert not completed
            finally:
                release.set()
            assert (await asyncio.wait_for(archive, 4)).status_code == 204
            assert not group_exists(process.pid)
            assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["First"]


async def test_antigravity_cold_probe_checks_directory_grant_after_run_preparation(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "First"))[-1]["content"]["status"] == "success"
        (work / ".gemini").mkdir()
        (work / ".gemini" / "settings.json").write_text("{}")
        original = db.require_run_authority
        preparing = asyncio.Event()
        release = asyncio.Event()

        async def pause(*args, **kwargs):
            if asyncio.current_task().get_name() == "harness-short-process-startup":
                preparing.set()
                await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(db, "require_run_authority", pause)
        started = asyncio.create_task(_turn(address, sid, "resume", "Must not send"))
        try:
            await asyncio.wait_for(preparing.wait(), 4)
            owner = (await db.get_agent(agent_id))["user_id"]
            await db.update_user_field(owner, extra_roots="[]")
        finally:
            release.set()
        terminal = (await started)[-1]["content"]
        assert terminal["status"] == "failed" and terminal["provider_code"] == "working_directory_changed"
        assert terminal["error_details"] == {"phase": "pre_send"}
        assert terminal["message"].endswith("This input was not sent. It is safe to retry.")
        submitted = await db.get_client_submission(sid, "resume")
        assert submitted["delivery_state"] == "none"
        assert submitted["native_inputs"][0]["state"] == "not_sent"
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 1
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["First"]


async def test_antigravity_cold_defaults_reject_a_directory_moved_after_native_binding(acp_installation, tmp_path):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    await db.update_user_field(owner, extra_roots=json.dumps([str(tmp_path)]))
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "First"))[-1]["content"]["status"] == "success"
        (work / "block-resume").touch()
        pending = asyncio.create_task(_turn(address, sid, "moved", "Must stay unsent"))
        moved = work
        try:
            async with asyncio.timeout(4):
                while not any(frame.get("waiting_for_resume") for frame in _wire(work)):
                    await asyncio.sleep(.01)
            moved = work.rename(tmp_path / "moved-after-resume")
        finally:
            (moved / "release-steering").touch()
        terminal = (await pending)[-1]["content"]
        assert terminal["status"] == "failed" and terminal["provider_code"] == "working_directory_changed", terminal
        assert terminal["error_details"] == {"phase": "pre_send"}
        assert terminal["message"].endswith("This input was not sent. It is safe to retry.")
        submitted = await db.get_client_submission(sid, "moved")
        assert submitted["delivery_state"] == "none"
        assert submitted["native_inputs"][0]["state"] == "not_sent"
        assert sum(frame.get("method") == "session/new" for frame in _wire(moved)) == 1
        assert [frame["prompt"] for frame in _wire(moved) if "prompt" in frame] == ["First"]


@pytest.mark.parametrize("change", ["touch", "replace", "new_binding", "content", "inner-config", "outer-config"])
async def test_antigravity_cold_resume_defaults_follow_the_prepared_execution(acp_installation, change):
    boot, _, work, agent_id = acp_installation
    project = work / ".gemini" / "settings.json"
    if change in {"inner-config", "outer-config"}:
        outer = work
        inner = outer / "nested"
        work = inner / "src"
        work.mkdir(parents=True)
        for root in (outer, inner):
            subprocess.run(["git", "init", "-q", str(root)], check=True)
        project = (inner if change == "inner-config" else outer) / ".gemini/config.json"
    project.parent.mkdir()
    if change == "new_binding":
        original, alias = work / "settings-original", work / "settings-alias"
        original.write_text("{}")
        alias.hardlink_to(original)
        project.symlink_to(original)
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "First"))[-1]["content"]["status"] == "success"
        if change == "new_binding":
            project.unlink()
            project.symlink_to(alias)
        else:
            project.write_text("{}")
        if change == "outer-config":
            # The outer file alone does not invalidate the inner model cache.
            (inner / ".gemini").mkdir()
            (inner / ".gemini/config.json").write_text("{}")
        (work / "block-discovery").touch()
        resumed = asyncio.create_task(_turn(address, sid, "resume", "Use the captured defaults"))
        try:
            async with asyncio.timeout(4):
                while not any(frame.get("waiting_for_discovery") for frame in _wire(work)):
                    assert not resumed.done(), (await resumed)[-1]
                    await asyncio.sleep(.01)
            if change == "touch":
                project.touch()
            elif change == "replace":
                replacement = project.with_suffix(".new")
                replacement.write_text("{}")
                replacement.chmod(project.stat().st_mode & 0o777)
                replacement.replace(project)
            elif change in {"content", "inner-config", "outer-config"}:
                project.write_text('{"changed": true}')
        finally:
            (work / "release-discovery").touch()
        terminal = (await resumed)[-1]["content"]
        prompts = [frame["prompt"] for frame in _wire(work) if "prompt" in frame]
        if change in {"content", "inner-config"}:
            assert terminal["status"] == "failed" and terminal["provider_code"] == "project_settings_changed"
            assert prompts == ["First"]
        else:
            assert terminal["status"] == "success", terminal
            assert prompts == ["First", "Use the captured defaults"]


@pytest.mark.parametrize("boundary", ["stop", "deadline"])
async def test_antigravity_original_turn_retires_sole_cold_resume_probe(acp_installation, monkeypatch, boundary):
    boot, _, work, agent_id = acp_installation
    harness = get_harness(BACKEND)
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "First"))[-1]["content"]["status"] == "success"
        (work / ".gemini").mkdir()
        (work / ".gemini" / "settings.json").write_text("{}")
        (work / "block-discovery").touch()
        if boundary == "deadline":
            monkeypatch.setattr(settings, "turn_max_seconds", 2)
        async with connect(address) as socket:
            await _send(socket, sid, "resume", "Must not send")
            prefix = await _events(socket, lambda event: event["type"] == "attempt_started")
            async with asyncio.timeout(4):
                probe = None
                while probe is None:
                    probe = next((frame["pid"] for frame in _wire(work) if frame.get("waiting_for_discovery")), None)
                    await asyncio.sleep(.01)
                assert group_exists(probe)
                if boundary == "stop":
                    await _stop(socket, sid, prefix)
                stopped = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
                assert stopped[-1]["content"]["status"] == ("interrupted" if boundary == "stop" else "failed")
                while harness.drain_blockers():
                    await asyncio.sleep(.01)
            assert not group_exists(probe)
            assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["First"]


@pytest.mark.parametrize("cold", [False, True])
async def test_antigravity_clear_overrides_applies_fresh_defaults_before_resumed_prompt(acp_installation, cold):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id, model="fixture-next", reasoning_effort="high")
        assert (await _turn(address, sid, "overridden", "Use the override"))[-1]["content"]["status"] == "success"
        if cold:
            (work / ".gemini").mkdir()
            (work / ".gemini" / "settings.json").write_text("{}")
        (work / "resume-overrides").touch()
        path = f"/api/sessions/{sid}"
        cleared = await client.patch(path, json={
            "expected_backend": BACKEND, "expected_configuration_version": 0, "model": None, "reasoning_effort": None,
        })
        assert cleared.status_code == 200, cleared.text
        assert (await _turn(address, sid, "restored", "Use the defaults"))[-1]["content"]["status"] == "success"
        assert (await _turn(address, sid, "still-default", "Keep the defaults"))[-1]["content"]["status"] == "success"
        wire = _wire(work)
        assert [(frame["model"], frame["effort"]) for frame in wire if "prompt" in frame] == [
            ("fixture-next", "high"), ("fixture", "low"), ("fixture", "low"),
        ]
        assert sum(frame.get("method") == "session/new" for frame in wire) == 2 + cold


async def test_antigravity_cold_resume_keeps_default_evidence_after_catalog_expiry(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    monkeypatch.setattr(harness_module, "_MODEL_CACHE_TTL", 0.0)
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Use the host defaults"))[-1]["content"]["status"] == "success"
        (work / "resume-overrides").touch()
        assert (await _turn(address, sid, "resume", "Keep the host defaults"))[-1]["content"]["status"] == "success"
        wire = _wire(work)
        assert [(frame["model"], frame["effort"]) for frame in wire if "prompt" in frame] == [
            ("fixture", "low"), ("fixture", "low"),
        ]
        assert sum(frame.get("method") == "session/new" for frame in wire) == 1


async def test_antigravity_cold_resume_with_explicit_controls_uses_only_its_connection(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id, model="fixture", reasoning_effort="low")
        assert (await _turn(address, sid, "first", "Keep the explicit choices"))[-1]["content"]["status"] == "success"
        opened = sum(frame.get("method") == "session/new" for frame in _wire(work))
        (work / ".gemini").mkdir()
        (work / ".gemini" / "settings.json").write_text("{}")
        (work / "block-discovery").touch()
        (work / "resume-overrides").touch()
        assert (await _turn(address, sid, "resume", "Keep both explicit choices"))[-1]["content"]["status"] == "success"
        wire = _wire(work)
        assert sum(frame.get("method") == "session/new" for frame in wire) == opened
        assert not any(frame.get("waiting_for_discovery") for frame in wire)
        assert [(frame["model"], frame["effort"]) for frame in wire if "prompt" in frame] == [
            ("fixture", "low"), ("fixture", "low"),
        ]


async def test_antigravity_old_session_uses_host_login_and_same_memory_after_agent_switch(acp_installation, codex_catalog_peer):
    boot, db, work, agent_id = acp_installation
    agent = await db.get_agent(agent_id)
    assert agent is not None
    owner = agent["user_id"]
    (work / "expected-agent-memory").write_text(str(agent_memory_dir(agent_id, owner)))
    await codex_catalog_peer(db, owner, "fixture-codex")
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id, model="fixture", reasoning_effort="high")
        assert (await _turn(address, sid, "first", "Keep this history"))[-1]["content"]["status"] == "success"
        switched = await client.patch(f"/api/agents/{agent_id}", json={
            "backend": "codex", "credential_id": "fixture-codex", "model": "codex-model", "reasoning_effort": "low",
        })
        assert switched.status_code == 200, switched.text
        preview = await client.get(f"/api/backends/{BACKEND}/models", params={
            "session_id": sid, "preview": json.dumps({"mode": "update", "settings": {
                "expected_backend": BACKEND, "expected_configuration_version": 0,
            }}),
        })
        assert preview.status_code == 200, preview.text
        assert preview.json()["effective_configuration"]["credential_id"] == {"value": None, "source": "host"}
        result = (await _turn(address, sid, "resume", "Use the same Antigravity history"))[-1]["content"]
        assert result["status"] == "success", result
        wire = _wire(work)
        resumed = [frame for frame in wire if frame.get("method") == "session/resume"]
        assert [frame["session"] for frame in resumed] == [NATIVE_SESSION]
        assert [(frame["model"], frame["effort"]) for frame in wire if "prompt" in frame] == [
            ("fixture", "high"), ("fixture", "high"),
        ]


async def test_antigravity_nonempty_effort_needs_authority_and_subscription_is_not_speed(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        path = f"/api/sessions/{sid}"
        precondition = {"expected_backend": BACKEND, "expected_configuration_version": 0}
        (work / "auth-required").touch()
        unknown = await client.patch(path, json={**precondition, "model": "fixture", "reasoning_effort": "high"})
        assert unknown.status_code == 400 and "cannot be verified" in unknown.json()["detail"]
        (work / "auth-required").unlink()
        (work / "incomplete-options").touch()
        incomplete = await client.patch(path, json={**precondition, "model": "fixture-alt", "reasoning_effort": "high"})
        assert incomplete.status_code == 400 and "cannot be verified" in incomplete.json()["detail"]
        (work / "incomplete-options").unlink()
        unsupported = await client.patch(path, json={**precondition, "model": "fixture-alt", "reasoning_effort": "high"})
        assert unsupported.status_code == 400 and "does not offer reasoning effort" in unsupported.json()["detail"]
        tier = await client.patch(path, json={**precondition, "service_tier": "fast"})
        assert tier.status_code == 400 and "does not offer fast speed" in tier.json()["detail"]
        unsupported_model = await client.patch(path, json={**precondition, "model": "fixture-alt"})
        assert unsupported_model.status_code == 200, unsupported_model.text
        assert (await _turn(address, sid, "without-thought", "Choose the other model"))[-1]["content"]["status"] == "success"
        assert next(frame for frame in _wire(work) if "prompt" in frame)["effort"] is None


@pytest.mark.parametrize("invalid", ["effort", "model"])
async def test_antigravity_catalog_reports_the_invalid_target_control(acp_installation, invalid):
    boot, db, work, agent_id = acp_installation
    if invalid == "model":
        await db.update_agent(agent_id, reasoning_effort="low")
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        (work / f"invalid-{invalid}-snapshot").touch()
        settings = {"expected_backend": BACKEND, "expected_configuration_version": 0, "model": "fixture-next"}
        response = await client.get(f"/api/backends/{BACKEND}/models", params={
            "session_id": sid, "preview": json.dumps({"mode": "update", "settings": settings}),
        })
        assert response.status_code == 200, response.text
        catalog = response.json()
        if invalid == "effort":
            assert (catalog["default_model"], catalog["default_reasoning_effort"]) == ("fixture", "low")
            assert catalog["selected_model_verified"] is True
            target = next(option for option in catalog["models"] if option["id"] == "fixture-next")
            assert target["reasoning_effort_support"] == "unknown" and not target["reasoning_efforts"]
        else:
            assert catalog["models_verified"] is False
        field, source = ("model", "session override") if invalid == "model" else ("reasoning_effort", "host defaults")
        issue = catalog["effective_configuration"]["issue"]
        assert issue["field"] == field and source in issue["message"]
        assert "cannot be verified" in issue["message"] and "login" not in issue["message"].lower()
        save = await client.patch(f"/api/sessions/{sid}", json=settings)
        assert save.status_code == 400 and f"{field} from {source}" in save.text, save.text


async def test_antigravity_close_limit_keeps_the_invalid_control_and_its_source(acp_installation):
    boot, db, work, agent_id = acp_installation
    await db.update_agent(agent_id, reasoning_effort="low")
    async with boot(mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        (work / "invalid-model-snapshot").touch()
        (work / "catalog-wire.json").write_text(json.dumps({"session/close": [4_190_209]}))
        response = await client.get(f"/api/backends/{BACKEND}/models", params={
            "session_id": sid, "preview": json.dumps({"mode": "update", "settings": {
                "expected_backend": BACKEND, "expected_configuration_version": 0, "model": "fixture-next",
            }}),
        })
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["models_verified"] is False and body["models"][0]["id"] == "fixture-low"
        assert body["default_model"] is None and body["default_reasoning_effort"] is None
        issue = body["effective_configuration"]["issue"]
        assert issue["field"] == "model" and "model from session override" in issue["message"]
        assert "ACP frame" in body["catalog_error"] and body["catalog_error"] in issue["message"]
        frames = _wire(work)
        assert [row["method"] for row in frames if "method" in row][-3:] == [
            "session/set_config_option", "session/close", "models",
        ]
        assert all(not group_exists(row["pid"]) for row in frames)


@pytest.mark.parametrize("resource", ["session", "agent"])
async def test_antigravity_save_reports_a_new_catalog_limit_and_preserves_settings(acp_installation, resource):
    from server.workspace import paths_for

    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, _):
        updates = {"model": "fixture-alt"}
        if resource == "session":
            sid = await _conversation(client, work, agent_id)
            path = f"/api/sessions/{sid}"
            updates.update(expected_backend=BACKEND, expected_configuration_version=0)
            params = {"session_id": sid, "preview": json.dumps({"mode": "update", "settings": updates})}
        else:
            work = paths_for((await db.get_agent(agent_id))["user_id"]).workspace
            path = f"/api/agents/{agent_id}"
            params = updates
        original = (await client.get(path)).json()
        preview = await client.get(f"/api/backends/{BACKEND}/models", params=params)
        assert preview.status_code == 200 and preview.json()["selected_model_verified"], preview.text

        # A project revision change between preview and Apply requires a fresh probe.
        (work / ".gemini").mkdir()
        (work / ".gemini/settings.json").write_text("{}")
        (work / "catalog-wire.json").write_text(json.dumps({"session/new": [4_190_209]}))
        save = await client.patch(path, json=updates)
        assert save.status_code == 400, save.text
        detail = save.json()["detail"]
        if resource == "agent":
            assert detail["field"] == "model"
            detail = detail["message"]
            assert "model from Agent default" in detail
        else:
            assert "model from session override" in detail
        assert "ACP frame" in detail and "4190208" in detail and "login" not in detail.lower()
        saved = (await client.get(path)).json()
        assert saved["model"] == original["model"] != "fixture-alt"
        if resource == "session":
            assert saved["configuration_version"] == original["configuration_version"]
        frames = _wire(work)
        assert sum(row.get("method") == "session/new" for row in frames) == 2
        assert all(not group_exists(row["pid"]) for row in frames)


async def test_antigravity_model_without_its_own_default_requires_an_explicit_effort(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        rejected = await client.post("/api/sessions", json={
            "working_dir": str(work), "agent_id": agent_id, "backend": BACKEND, "model": "fixture-next",
        })
        assert rejected.status_code == 400, rejected.text
        assert "reasoning_effort" in rejected.json()["detail"] and "Choose" in rejected.json()["detail"]

        sid = await _conversation(client, work, agent_id, model="fixture")
        path = f"/api/sessions/{sid}"
        rejected = await client.patch(path, json={
            "expected_backend": BACKEND, "expected_configuration_version": 0, "model": "fixture-next",
        })
        assert rejected.status_code == 400, rejected.text
        current = await client.get(path)
        assert current.json()["model"] == "fixture"
        assert current.json()["configuration_version"] == 0
        assert (await _turn(address, sid, "use-default", "Use the model's own default"))[-1]["content"]["status"] == "success"
        assert [(frame["model"], frame["effort"]) for frame in _wire(work) if "prompt" in frame] == [("fixture", "low")]


async def test_antigravity_old_session_can_detach_defaults_to_use_a_fixed_budget_model(acp_installation, codex_catalog_peer):
    boot, db, work, agent_id = acp_installation
    agent = await db.get_agent(agent_id)
    assert agent is not None
    owner = agent["user_id"]
    await codex_catalog_peer(db, owner, "fixture-codex")
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Keep the history"))[-1]["content"]["status"] == "success"
        switched = await client.patch(f"/api/agents/{agent_id}", json={
            "backend": "codex", "credential_id": "fixture-codex", "model": "codex-model",
            "reasoning_effort": "high", "service_tier": "fast",
        })
        assert switched.status_code == 200, switched.text
        result = (await _turn(address, sid, "incompatible", "Must not send"))[-1]["content"]
        assert result["status"] == "failed", result
        assert "model from Agent default" in str(result) and "session /model" in str(result)
        precondition = {"expected_backend": BACKEND, "expected_configuration_version": 0}
        rejected = await client.patch(f"/api/sessions/{sid}", json={**precondition, "model": "fixture-alt"})
        assert rejected.status_code == 400 and "reasoning_effort from Agent default" in rejected.json()["detail"]
        saved = await client.patch(f"/api/sessions/{sid}", json={
            **precondition, "defaults_source": "backend", "model": "fixture-alt", "reasoning_effort": None,
        })
        assert saved.status_code == 200, saved.text
        assert saved.json()["defaults_source"] == "backend"
        assert saved.json()["can_observe_context"] is False
        assert (await db.load_sessions(session_id=sid))[0]["context_state"] is None
        assert (await _turn(address, sid, "repaired", "Continue the history"))[-1]["content"]["status"] == "success"
        wire = _wire(work)
        assert [(frame["model"], frame["effort"]) for frame in wire if "prompt" in frame] == [
            ("fixture", "low"), ("fixture-alt", None),
        ]
        assert all(frame["session"] == NATIVE_SESSION for frame in wire if frame.get("method") == "session/resume")
        assert (await db.get_agent(agent_id))["service_tier"] == "fast"
