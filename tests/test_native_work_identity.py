"""Captured native waits keep their work through binding and later rounds."""

import pytest

from server.harness.codex_output import CodexNativeOutput

pytestmark = pytest.mark.pure_rules


def spawn():
    return "item/completed", {"threadId": "root", "turnId": "root-turn", "item": {
        "id": "spawn", "type": "subAgentActivity", "kind": "started", "agentThreadId": "child", "agentPath": "/root/helper"}}


def waiting(identifier="wait", *, completed=False, result="completed"):
    return "item/completed" if completed else "item/started", {"threadId": "root", "turnId": "root-turn", "item": {
        "id": identifier, "type": "collabAgentToolCall", "tool": "wait", "receiverThreadIds": ["child"],
        "senderThreadId": "root", "status": "completed" if completed else "inProgress",
        "agentsStates": {"child": {"status": result}} if completed and result else {}}}


def child(turn, *, completed=False):
    return "turn/completed" if completed else "turn/started", {"threadId": "child", "turn": {
        "id": turn, "status": "completed" if completed else "inProgress", "rootTurnId": "root-turn"}}


def test_unbound_wait_receivers_share_the_observation_budget_and_allow_retirement():
    output = CodexNativeOutput("request", "attempt", "root", "root-turn")
    output.observe(*child("first"))
    for index in range(2):
        method, params = waiting(str(index))
        params["item"]["receiverThreadIds"] = [f"unknown-{n}" for n in range(1500)]
        if index == 0:
            output.observe(method, params)
        else:
            with pytest.raises(ValueError, match="identity capacity"):
                output.observe(method, params)
    terminal, = output.retire("parent_done")
    assert (terminal.subagent.native_turn_id, terminal.subagent.status) == ("first", "interrupted")


@pytest.mark.parametrize("direct_terminal", ["before_wait", "after_wait", "absent"])
def test_old_pending_wait_can_complete_only_its_original_round(direct_terminal):
    output = CodexNativeOutput("request", "attempt", "root", "root-turn")
    events = []
    for frame in [spawn(), waiting(), child("first")]:
        events.extend(output.observe(*frame))
    original_card = events[0].subagent.card_id
    if direct_terminal == "before_wait":
        events.extend(output.observe(*child("first", completed=True)))
    events.extend(output.observe(*child("second")))
    waiting_events = output.observe(*waiting(completed=True))
    assert all(event.subagent.card_id == original_card and event.subagent.native_turn_id == "first" for event in waiting_events)
    events.extend(waiting_events)
    if direct_terminal == "after_wait":
        assert output.observe(*child("first", completed=True)) == []
    events.extend(output.retire("parent_done", reconcile=True))
    cards = {event.subagent.card_id: event.subagent for event in events}
    assert len(cards) == 2
    assert (cards[original_card].status, cards[original_card].native_turn_id) == ("completed", "first")
    second = next(card for card in cards.values() if card.native_turn_id == "second")
    assert (second.status, second.stop_reason) == ("interrupted", "parent_done")


def test_wait_that_finishes_before_child_binding_retains_its_completed_card():
    output = CodexNativeOutput("request", "attempt", "root", "root-turn")
    events = []
    for frame in [spawn(), waiting(), waiting(completed=True), child("first")]:
        events.extend(output.observe(*frame))
    events.extend(output.retire("parent_done", reconcile=True))
    assert len({event.subagent.card_id for event in events}) == 1
    assert (events[-1].subagent.status, events[-1].subagent.native_turn_id) == ("completed", "first")
    assert events[-1].runtime_metadata["native"]["thread_id"] == "child"
    assert events[-1].runtime_metadata["native"]["turn_id"] == "first"


def test_empty_early_wait_releases_the_wait_captured_on_the_first_turn():
    output = CodexNativeOutput("request", "attempt", "root", "root-turn")
    for frame in [waiting("early"), child("first"), waiting("later"), child("second")]:
        output.observe(*frame)
    assert not output.observe(*waiting("later", completed=True))
    terminal, = output.observe(*waiting("early", completed=True, result=None))
    assert (terminal.subagent.native_turn_id, terminal.subagent.status) == ("first", "completed")
    remaining, = output.retire("parent_done")
    assert (remaining.subagent.native_turn_id, remaining.subagent.status) == ("second", "interrupted")


def test_retirement_closes_unanswered_wait_without_erasing_the_only_result():
    output = CodexNativeOutput("request", "attempt", "root", "root-turn")
    for frame in [waiting("early"), spawn(), waiting("later"), child("first"), waiting("early", completed=True)]:
        assert all(event.subagent.status == "running" for event in output.observe(*frame))
    terminal, = output.retire("parent_done")
    assert (terminal.subagent.native_turn_id, terminal.subagent.status) == ("first", "completed")


@pytest.mark.parametrize("deferred", ["binding", "creation", "merge", "empty", "repeated", "retirement"])
def test_wait_interruption_keeps_its_observed_reason_through_later_parent_stop(deferred):
    output = CodexNativeOutput("request", "attempt", "root", "root-turn")
    first = waiting("first", completed=True, result="interrupted")
    second = waiting("second", completed=True, result=None if deferred == "empty" else "interrupted")
    if deferred == "binding":
        before, after = [spawn(), waiting("first"), first], [child("one")]
    elif deferred == "creation":
        before, after = [waiting("first"), first, child("one")], [spawn()]
    elif deferred == "merge":
        before = [waiting("first"), first, child("one"), waiting("second")]
        after = [second, spawn()]
    else:
        before = [child("one"), waiting("first"), waiting("second"), first]
        after = [] if deferred == "retirement" else [second]
    for frame in before:
        assert all(event.subagent.status == "running" for event in output.observe(*frame))
    events = [event for frame in after for event in output.observe(*frame, interrupt_reason="user_stop")]
    events.extend(output.retire("user_stop"))
    terminal, = events
    assert (terminal.subagent.status, terminal.subagent.stop_reason) == ("interrupted", "native_interrupted")
    replay, = output.retire("user_stop", reconcile=True)
    assert replay.subagent == terminal.subagent


def test_wait_first_interrupted_after_parent_stop_keeps_parent_reason():
    output = CodexNativeOutput("request", "attempt", "root", "root-turn")
    output.observe(*child("one"))
    output.observe(*waiting())
    terminal, = output.observe(*waiting(completed=True, result="interrupted"), interrupt_reason="user_stop")
    assert (terminal.subagent.status, terminal.subagent.stop_reason) == ("interrupted", "user_stop")


def test_two_waits_and_direct_terminal_converge_on_the_same_bound_work():
    output = CodexNativeOutput("request", "attempt", "root", "root-turn")
    events = []
    for frame in [spawn(), waiting("one"), waiting("two"), child("first"), child("first", completed=True)]:
        events.extend(output.observe(*frame))
    assert output.observe(*waiting("one", completed=True)) == []
    assert output.observe(*waiting("two", completed=True)) == []
    assert output.retire("parent_done") == []
    assert len({event.subagent.card_id for event in events}) == 1
    assert events[-1].subagent.status == "completed"
