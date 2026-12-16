"""Admission evidence for the one-time format-19 publisher."""

import json
import os
import sqlite3
import tarfile
from contextlib import closing
from pathlib import Path

import pytest

from scripts import upgrade_main_18_to_19 as upgrade
from server.service_installation import publication_start_path
from tests.installation_settings import finished_release as finished_release


def test_frozen_environment_requires_unambiguous_managed_settings(tmp_path):
    from scripts.publish_main_19 import _retained_environment
    from server.service_installation import _service_environment
    from tests.installation_settings import installation_settings

    config, _ = installation_settings(tmp_path)
    config.antigravity_cli_binary = "/opt/custom/agy"
    target = _service_environment(config)
    original = (target + 'OCTOPUS_RESEARCH_DIR="/old"\nOCTOPUS_RESEARCH_JOB_TIMEOUT_SECONDS="421"\n'
                'OCTOPUS_RESEARCH_MAX_CONCURRENT_JOBS="3"\n')
    assert _retained_environment(config, original) == target
    for changed in (
        original.replace('OCTOPUS_ANTIGRAVITY_CLI_BINARY="/opt/custom/agy"\n', ""),
        original + 'OCTOPUS_PORT="43211"\n',
        original.replace("OCTOPUS_RESEARCH_DIR=", "OCTOPUS_RESEARCH_DRI="),
        original + 'OCTOPUS_OTHER="extra"\n',
    ):
        with pytest.raises(RuntimeError, match="Source environment"):
            _retained_environment(config, changed)


@pytest.mark.parametrize("separator", ["\u2028", "\u0085"])
def test_only_lf_separates_managed_assignments(tmp_path, separator):
    from io import StringIO

    from dotenv import dotenv_values

    from scripts.publish_main_19 import _retained_environment
    from server.service_installation import _service_environment
    from tests.installation_settings import installation_settings

    config, _ = installation_settings(tmp_path)
    config.user_label = f"label{separator}OCTOPUS_RESEARCH_DIR=part of the label"
    target = _service_environment(config)
    original = ('OCTOPUS_RESEARCH_DIR="/old"\n' + target + 'OCTOPUS_RESEARCH_JOB_TIMEOUT_SECONDS="421"\n'
                'OCTOPUS_RESEARCH_MAX_CONCURRENT_JOBS="3"\n')
    assert dotenv_values(stream=StringIO(original))["OCTOPUS_USER_LABEL"] == config.user_label
    assert _retained_environment(config, original).encode() == target.encode()


@pytest.mark.parametrize("fault", ["bytes", "ownership"])
def test_archive_must_match_retained_reports(finished_release, tmp_path, monkeypatch, fault):
    from scripts import publish_main_19 as publisher
    from tests.installation_settings import installation_settings

    config, _ = installation_settings(tmp_path)
    root = tmp_path / "reports"
    root.mkdir()
    report = root / "example.md"
    report.write_bytes(b"A")
    plan = {"root": upgrade.report_root_binding(root), "original": {}}
    addfile = tarfile.TarFile.addfile

    def replace(archive, info, stream=None):
        if info.name != "legacy/example.md":
            return addfile(archive, info, stream)
        try:
            if fault == "bytes":
                report.write_bytes(b"B")
            else:
                info.uid += 1
            return addfile(archive, info, stream)
        finally:
            report.write_bytes(b"A")

    monkeypatch.setattr(tarfile.TarFile, "addfile", replace)
    with pytest.raises(RuntimeError, match="archive"):
        publisher._reports(config, plan, finished_release, tmp_path / "reports.tar")
    assert report.read_bytes() == b"A"


@pytest.mark.parametrize("mode", ["ro", "rw"])
def test_standalone_maintenance_is_not_a_service_writer(finished_release, tmp_path, mode):
    from scripts import publish_main_19 as publisher
    from server.service_installation import InstallationOwner
    from tests.installation_settings import installation_settings

    config, _ = installation_settings(tmp_path)
    owner = InstallationOwner(config)
    owner.acquire_offline()
    try:
        with closing(sqlite3.connect(f"{finished_release.as_uri()}?mode={mode}", uri=True)):
            with pytest.raises(RuntimeError, match="writer"):
                publisher._writer(config, Path.cwd(), os.getpid(), None)
    finally:
        owner.close()


def test_archive_matches_nested_links_and_distinct_file_modes(finished_release, tmp_path):
    from scripts import publish_main_19 as publisher
    from tests.installation_settings import installation_settings

    config, _ = installation_settings(tmp_path)
    root = tmp_path / "legacy"
    nested = root / "job"
    nested.mkdir(parents=True)
    original = nested / "evidence.json"
    original.write_bytes(b"x" * (128 * 1024) + b"last partial chunk")
    original.chmod(0o640)
    (nested / "report.md").hardlink_to(original)
    (root / "pointer").symlink_to("job/report.md")
    plan = {"root": upgrade.report_root_binding(root), "original": {}}
    inventory = publisher._reports(config, plan, finished_release, tmp_path / "reports.tar")
    upgrade.verify_reports(inventory)


@pytest.mark.parametrize("fault", [
    "format", "startup", "finish", "cleanup", "wrong-installation", "wrong-handoff", "wrong-proof", "verification",
])
def test_unfinished_release_cannot_start_new_conversion(finished_release, fault):
    db = finished_release
    if fault == "format":
        with closing(sqlite3.connect(db)) as source:
            source.execute("PRAGMA user_version=17")
    elif fault == "startup":
        publication_start_path(db).write_text("{}")
    else:
        name, keys, value = {
            "finish": ("old-source-retirement", ["retired"], False),
            "cleanup": ("release-result", ["credential_cleanup", "raw_credential_removed"], False),
            "wrong-installation": ("storage-before-start", ["database", "inode"], 0),
            "wrong-handoff": ("handoff-receipt", ["request_id"], "different"),
            "wrong-proof": ("release-result", ["converted_baseline_sha256"], "0" * 64),
            "verification": ("storage-after-start", ["passed"], False),
        }[fault]
        path = db.parent / f"{name}.json"
        data = node = json.loads(path.read_text())
        for key in keys[:-1]:
            node = node[key]
        node[keys[-1]] = value
        path.write_text(json.dumps(data))
    with pytest.raises(RuntimeError, match="prior"):
        upgrade.verify_prior_release(db, db.parent)


@pytest.mark.parametrize("fault", ["legacy-stop", "missing-id", "wrong-id", "incomplete", "killed",
                                   "missing-log", "different-log", "wrong-offset"])
def test_standalone_requires_both_source_seal_and_completed_exit(fault):
    from scripts.publish_main_19 import verify_stop

    writer = {"pid": 81, "start": "t1", "boot": "earlier"}
    plan = {"request_id": "handoff", "original": {}, "writer": writer}
    accepted = {"plan": "digest", "writer": writer, "response": {"status": "stopping", "offline_request": "handoff"},
                "shutdown_log": [1, 2, 100]}
    retired = {"plan": "digest", "writer": writer, "request_id": "handoff", "writers_retired": True,
               "shutdown_complete": True, "returncode": -15, "shutdown_log": [1, 2, 100]}
    verify_stop(plan, "digest", accepted, retired)
    if fault == "legacy-stop":
        accepted["response"] = {"status": "owner_stopped", "request_id": "handoff"}
    elif fault == "missing-id":
        del accepted["response"]["offline_request"]
    elif fault == "wrong-id":
        accepted["response"]["offline_request"] = "other"
    elif fault == "incomplete":
        retired["shutdown_complete"] = False
    elif fault == "missing-log":
        del retired["shutdown_log"]
        del accepted["shutdown_log"]
    elif fault == "different-log":
        retired["shutdown_log"] = [1, 3, 100]
    elif fault == "wrong-offset":
        retired["shutdown_log"] = [1, 2, 0]
    else:
        retired["returncode"] = -9
    with pytest.raises(RuntimeError, match="writer"):
        verify_stop(plan, "digest", accepted, retired)


def test_writer_retirement_tracks_identity_across_pid_reuse():
    from scripts.publish_main_19 import process_identity, writer_retired

    live = process_identity(os.getpid())
    assert not writer_retired(live)
    assert writer_retired(live | {"start": str(int(live["start"]) - 1)})
    assert writer_retired(live | {"boot": "previous-boot"})


def test_finished_release_is_bound_to_the_retained_database(finished_release):
    evidence = upgrade.verify_prior_release(finished_release, finished_release.parent)
    assert len(evidence) == 5 and all(len(digest) == 64 for digest in evidence.values())


@pytest.mark.parametrize("fault", ["wrong-process", "pending", "wrong-plan", "no-exit", "wrong-request", "current"])
def test_quiesce_and_original_writer_exit_are_independent(fault):
    from scripts.publish_main_19 import verify_stop

    plan = {"request_id": "handoff", "original": {"managed": True}, "writer": {"pid": 81, "start": "t1", "boot": "earlier"}}
    accepted = {"plan": "digest", "writer": plan["writer"], "response": {"status": "stopping", "request_id": "handoff"}}
    retired = {"plan": "digest", "writer": plan["writer"], "request_id": "handoff", "writers_retired": True}
    verify_stop(plan, "digest", accepted, retired)
    if fault == "wrong-process":
        retired["writer"] = {**plan["writer"], "start": "t2"}
    elif fault == "pending":
        accepted["response"]["status"] = "pending"
    elif fault == "wrong-plan":
        accepted["plan"] = "another"
    elif fault == "no-exit":
        retired["writers_retired"] = False
    elif fault == "wrong-request":
        retired["request_id"] = "another"
    else:
        from scripts.publish_main_19 import process_identity
        plan["writer"] = accepted["writer"] = retired["writer"] = process_identity(os.getpid())
    with pytest.raises(RuntimeError, match="writer"):
        verify_stop(plan, "digest", accepted, retired)


@pytest.mark.parametrize(("version", "env_new", "registry_new", "prefix"), [
    (18, False, False, 0), (18, True, False, None), (18, False, True, None), (18, True, True, None),
    (19, False, False, 0), (19, True, False, 1), (19, False, True, None), (19, True, True, 2),
])
def test_only_forward_publication_prefixes_are_recoverable(tmp_path, version, env_new, registry_new, prefix):
    from scripts.publish_main_19 import _prefix
    from server.service_installation import environment_path, profile_path
    from tests.installation_settings import installation_settings

    config, _ = installation_settings(tmp_path)
    env, registry = environment_path(config), profile_path(config)
    plan = {state: {path.name: state for path in (env, registry)} for state in ("original", "target")}
    for path, updated in ((env, env_new), (registry, registry_new)):
        path.write_text("target" if updated else "original")
        path.chmod(0o600)
    if prefix is None:
        with pytest.raises(RuntimeError, match="order"):
            _prefix(config, plan, version)
    else:
        assert _prefix(config, plan, version) == prefix
