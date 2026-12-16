"""Verify requested Codex live targets after pytest's native deselection."""

import json
import os
from pathlib import Path

import pytest

from .codex_live_evidence import QUESTION_STAGES, matches


def pytest_addoption(parser):
    group = parser.getgroup("Codex live acceptance")
    group.addoption("--codex-selection-output", type=Path)
    group.addoption("--codex-expect-target", action="append", default=[])
    group.addoption("--codex-unverified-cli", action="append", default=[])


@pytest.hookimpl(wrapper=True)
def pytest_collection(session):
    # Some live modules extend PATH during import. Selection must not change
    # which CLI the runner fingerprinted, even when collecting the full tree.
    path = os.environ["PATH"]
    try:
        result = yield
    finally:
        os.environ["PATH"] = path
    output = session.config.getoption("codex_selection_output")
    if output is None or session.testsfailed:
        return result
    selected = [item.nodeid for item in session.items]
    unmatched = [
        target for target in session.config.getoption("codex_expect_target")
        if not any(matches(node, target) for node in selected)
    ]
    questions = {item.nodeid: dict.fromkeys(QUESTION_STAGES, "unknown")
                 for item in session.items if "native_question_evidence" in item.fixturenames}
    required = set()
    for item in session.items:
        if item.get_closest_marker("real_codex"):
            required.add("native" if item.get_closest_marker("native_codex") else "codex")
        if item.get_closest_marker("codex_bin"):
            required.add("codex")
    observation = {"selected": selected, "unmatched_targets": unmatched, "questions": questions,
                   "required_clis": sorted(required)}
    output.write_text(json.dumps(observation, indent=2) + "\n")
    if unmatched:
        raise pytest.UsageError(f"Codex live targets matched no eligible cases: {', '.join(unmatched)}")
    if len(set(selected)) != len(selected):
        raise pytest.UsageError("Duplicate Codex live node IDs")
    missing = required.intersection(session.config.getoption("codex_unverified_cli"))
    if missing:
        raise pytest.UsageError(f"Unverified Codex executable identity: {sorted(missing)}")
    session.config.pluginmanager.register(SerialExecution(output, observation))
    return result


class SerialExecution:
    def __init__(self, output, observation):
        self.output = output
        self.observation = observation
        self.completed = []

    def pytest_runtest_logfinish(self, nodeid):
        self.completed.append(nodeid)

    def pytest_runtest_logreport(self, report):
        if report.when == "teardown" and report.nodeid in self.observation["questions"]:
            for key, stages in report.user_properties:
                if key == "octopus.codex.question":
                    self.observation["questions"][report.nodeid] = json.loads(stages)

    def pytest_sessionfinish(self, session):
        self.observation.update(completed=self.completed, fail_fast=bool(
            session.config.option.maxfail == 1 and session.shouldfail and not session.shouldstop
        ))
        self.output.write_text(json.dumps(self.observation, indent=2) + "\n")
