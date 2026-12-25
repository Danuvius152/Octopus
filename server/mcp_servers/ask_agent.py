"""MCP namespace: agent-to-agent delegation (agent-collaboration.md).

The `ask_agent` server exposes collaboration tools to the model. Their full
MCP names are `mcp__ask_agent__<tool>` (the prefix is the config key
under which the harness mounts this server, not the FastMCP server
name); inside this module the underlying Python functions are
``ask_agent`` / ``cancel_agent_task`` / ``answer_agent_question`` /
``list_agent_tasks`` and the ``@mcp.tool(name=…)`` decorators expose
the short forms ``ask`` / ``cancel`` / ``answer`` / ``list``.

  - `ask(request, name=…, delegation_id=…, files=…)` — bimodal
    delegation. Pass `name` to start a fresh delegation under a
    target agent; pass `delegation_id` to continue a prior
    delegation in the SAME child session (so the other agent keeps
    her in-session transcript across rounds — review iterations,
    "now apply that same review to file Y"). Exactly one of the two
    ids must be set. Returns a `delegation_id` and `work_id` immediately.
    Dispatch independent work before yielding the slot to wait for
    required replies. When the other agent finishes, Octopus
    auto-fires a follow-up turn into this session prefixed
    `[agent-reply:<name> delegation=<id>]` carrying the other
    agent's reply. The two modes were originally separate `ask` and
    `follow_up` tools; merged into one to keep the model's tool
    surface small (fewer per-turn-context tokens, one decision
    point instead of two).

  - `cancel` — best-effort stop a running delegation. Idempotent.

  - `answer` — answer a question a delegated agent raised via its
    own `ask` MCP tool. The other agent's pending question is
    drained with the parent's chosen label and the other agent
    resumes (agent-collaboration.md §5.5).

  - `list` — all active rounds and the latest 25 terminal rounds
    from this session, newest first. Use it to disambiguate multiple
    concurrent delegations by id.

Channel: the tool body runs inside Octopus's own FastAPI process, served over
streamable-HTTP at `/mcp/<key>` rather than spawned as a stdio subprocess per
session (polish-2026-09.md §4 B1). It still reaches the rest of the app over
loopback HTTP — the saving was the seven interpreters, not the hop — and the
session it belongs to comes from the call's verified bearer scope rather than
from `OCTOPUS_SESSION_ID` in a spawn environment. `_host.resolve` hides that
difference, so the bodies below read as they always did. The session id is not a
tool parameter: it is what scopes every call, and the model is not asked to get
it right.

Shape mirrors `server/mcp_servers/bg.py` deliberately; the bg pattern
is the right shape for any cross-turn fire-and-forget operation whose
result is delivered as an injected follow-up turn.
"""

from __future__ import annotations

import logging
import re
import sys
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

# Keep the import-path mirror from bg.py — the harness spawns us with
# arbitrary cwd, so import-style "server.foo" needs the repo root on
# sys.path even when PYTHONPATH wasn't set.
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import httpx  # noqa: E402
from mcp.server.fastmcp import Context, FastMCP
from pydantic import ValidationError

from ..delegations import (
    DELEGATION_ADMISSION_HEADER,
    DELEGATION_CALL_ID_HEADER,
    DELEGATION_PRE_ADMISSION_STATUSES,
    DelegationResponse,
)
from ..knowledge import capture
from ..mcp_identity import note_call_effect
from ..sessions.handoff import (
    HandoffPointers,
    adopt_ticket_batch_update,
    begin_ticket_batch,
    finish_ticket_batch,
    limit_ticket_batch,
    ticket_handoff,
)
from . import _host  # noqa: E402

if TYPE_CHECKING:
    from ..mcp_identity import McpScope
    from ..sessions import SessionManager

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s ask_agent-mcp %(levelname)s: %(message)s",
)
logger = logging.getLogger(__name__)


mcp = FastMCP("octopus-ask-agent")


def _ticket_runtime(ctx: Context) -> tuple[SessionManager, McpScope]:
    scope = _host.scope()
    request = ctx.request_context.request
    manager = request.scope.get("octopus.session_manager") if request is not None else None
    if scope is None or manager is None:
        raise ValueError("Ticket batches require the verified chat runtime")
    return manager, scope


@mcp.tool(name="begin_ticket_batch")
async def begin_batch(ctx: Context) -> dict[str, str]:
    """Register a user-authorized implement batch before working on its first ticket.

    The verified human request defines the scope. Registering protects automatic
    callbacks from continuing this batch after a new, separate human request.
    Registration is idempotent for the same original human request.
    """
    manager, scope = _ticket_runtime(ctx)
    return await begin_ticket_batch(manager, scope)


@mcp.tool(name="finish_ticket_batch")
async def finish_batch(ctx: Context) -> dict[str, str]:
    """Close an authorized batch from its confirmed final acceptance phase.

    Call after recording final acceptance and authorized delivery. If the user
    limited the batch to the current ticket, record that ticket's acceptance
    and close from there. Process pending human input before closing.
    """
    manager, scope = _ticket_runtime(ctx)
    return await finish_ticket_batch(manager, scope)


@mcp.tool(name="limit_ticket_batch")
async def limit_batch(message: str, ctx: Context, input_id: str | None = None) -> dict[str, Any]:
    """Apply a human instruction to finish acceptance of this ticket and stop.

    Pass the exact current human message before acting on it. This applies an
    instruction to keep this ticket's pending review while closing the batch to
    later tickets. A different task or a question about scope is separate work.
    Use finish_ticket_batch after recording the current ticket's acceptance.
    If the text matches multiple inputs, pass the intended input_id from the returned candidates.
    If registered with pending_confirmation, tell the user 已登记，等待本轮确认 and end this turn.
    """
    manager, scope = _ticket_runtime(ctx)
    return await limit_ticket_batch(manager, scope, message, input_id=input_id)


@mcp.tool(name="adopt_ticket_batch_update")
async def adopt_batch_update(message: str, ctx: Context, progress_only: bool = False, input_id: str | None = None) -> dict[str, Any]:
    """Keep a queued human input within the active ticket batch.

    Pass the exact current human message. Set progress_only only for a pure status
    question without instructions, restrictions, commands or attachments. The
    question keeps its own execution and the original batch can resume afterward.
    Leave progress_only false for a supplement and adopt it before acting on its
    requirements. Treat a separate task as a new request. Use limit_ticket_batch
    when the user directs you to stop after accepting the current ticket.
    An optional input_id binds the verbatim supplement. If registered with pending_confirmation,
    answer a pure progress question now. For a supplement, tell the user 已登记，等待本轮确认 and end the turn.
    """
    manager, scope = _ticket_runtime(ctx)
    return await adopt_ticket_batch_update(manager, scope, message, progress_only=progress_only, input_id=input_id)


@mcp.tool(name="handoff")
async def handoff(handoff_id: str, ctx: Context, pointers: HandoffPointers | None = None) -> dict[str, Any]:
    """Continue an authorized ticket batch in fresh model history in this same chat.

    After the ticket's checks and its own independent review pass, record a stable
    handoff_id, then supply the spec, accepted_ticket, candidate and next_work pointers.
    Set next_phase="final_acceptance" in the pointers when all tickets have passed.
    Human updates default to this ticket. Leave ticket-specific instructions,
    discussion, and requirements whose scope is unclear in this ticket without
    asking the user. In pointers.human_scope include only updates that clearly
    apply beyond this ticket. Supply the exact original message and the exact
    clauses in carry with scope="next" or scope="batch" as applicable. Determine
    which parts apply together from the whole message. Keep dependent conditions,
    negation and exceptions together with the requirement. Carry a standalone leading
    /wiki command only when its source requirement also applies. For repeated text,
    use start to give the zero-based Unicode character offset in message. Correct
    rejected excerpts in this ticket and retry the same unregistered ID.
    When a clearly applicable restriction cannot be separated from other text,
    use hold=true and quote the original wording that names the operation to
    defer. Continue the other authorized work. Wider authority requires explicit
    user authorization. Use the ticket record for dependencies and acceptance evidence.
    If registration returns human_scope_corrections, use the confirmed message and
    request_id from each item, and reselect the complete clauses and scopes for
    the receiving ticket from the confirmed original. Earlier labels describe
    the old selection. Leave unclear or expired clauses in their original ticket.
    Keep the request_id and message even if carry is empty.
    End the current turn after registration. To check progress or reconcile a lost
    receipt, pass only the same ID. Claude waits briefly for the matching native record.
    Antigravity can return started while native_delivery_state is unknown. The new ticket
    can continue its own work. Automatic returns still require native delivery and successful completion.
    If a confirmed inline update withdraws the handoff, revisit acceptance and
    register the updated decision under a new ID. The old ID retains its receipt.
    """
    manager, scope = _ticket_runtime(ctx)
    return await ticket_handoff(manager, scope, handoff_id, pointers)


def _required_env(name: str) -> str | None:
    """Resolved from the request scope and settings rather than the process
    environment: this namespace is served in-process now, so one process
    handles every session (polish-2026-09.md §4 B1)."""
    v = _host.resolve(name)
    if not v:
        logger.error("%s unavailable for this call", name)
    return v


def _api_base() -> str | None:
    return _required_env("OCTOPUS_API_BASE")


def _session_id() -> str | None:
    return _required_env("OCTOPUS_SESSION_ID")


def _headers() -> dict[str, str] | None:
    tok = _required_env("OCTOPUS_AUTH_TOKEN")
    if not tok:
        return None
    return {"Authorization": f"Bearer {tok}"}


def _unconfirmed_delegation(delegation_id: str | None, detail: str) -> str:
    note_call_effect("unknown")
    if delegation_id is None:
        return (
            "New delegation admission is unconfirmed. No round identity was returned. "
            "Check the original parent session and call record for a confirmed association. "
            "A match by name or request text, or absence from the recent list, leaves admission unknown. "
            f"Reconcile the original call before retrying.\nObserved response: {detail}"
        )
    return (
        f"Continuation of `{delegation_id}` is unconfirmed. "
        "Check the original round and whether a new round was registered for this call before retrying. "
        f"The latest list entry alone cannot confirm admission.\nObserved response: {detail}"
    )


def _delegation_receipt(data: DelegationResponse, *, follow_up: bool) -> str:
    did, target, work_id, state = data.delegation_id, data.target_agent_name, data.work_id, data.state
    action = "Continued" if follow_up else "Started"
    # Keep the parsed identities ahead of free-form display text.
    receipt = f"{action} delegation `{did}`. work_id={work_id}. Work state: `{state}`. Agent: {target}."

    if state == "running":
        if follow_up:
            receipt += " The child retains the previous round in its transcript."
        receipt += f" Expect `[agent-reply:{target} delegation={did}]` or `[agent-error:…]`."
    if error := data.error:
        receipt += f" Reason: {error}"
    if disposition := data.terminal_disposition:
        receipt += f" Return delivery: `{disposition}`."
    if delivery_error := data.terminal_delivery_error:
        receipt += f" Delivery issue: {delivery_error}"
    return (
        f"{receipt} Dispatch independent tasks and continue unrelated work. "
        "When waiting, update the user and end the turn to release your slot. "
        "Before delivery, read each required reply. This receipt only confirms the work record."
    )


@mcp.tool(name="ask")
async def ask_agent(
    request: str,
    ctx: Context,
    name: str | None = None,
    delegation_id: str | None = None,
    files: list[str] | None = None,
    purpose: Literal["consultation", "ticket_review"] | None = None,
) -> str:
    """Delegate work to another agent and wait — across turns — for
    their reply. Returns a delegation id immediately; the other
    agent's reply arrives as a follow-up turn into THIS session,
    prefixed `[agent-reply:<name> delegation=<id>]`.

    Two modes, picked by which id you pass:

    1) **Fresh delegation** — pass `name`. The other agent runs in a
       new child session with no context from this conversation; brief
       them in `request` as if they just walked into the room.

    2) **Continuation of a prior round** — pass `delegation_id` from a
       previous reply you got from the same agent. The other agent's
       earlier turn is still in her transcript, so she resumes with
       full context — ideal for review rounds, "now apply that same
       review to file Y", or any iteration on the same line of work.
       Don't repeat the original brief; just say what's new.

    Use mode (1) for unrelated work or **parallel fan-out** (multiple
    in-flight delegations to one target need separate sessions to run
    concurrently). Use mode (2) to save the other agent re-reading
    everything when you're continuing the same line of work.

    Exactly ONE of (`name`, `delegation_id`) must be set.

    Use this when the other agent is better placed to do the work
    (different skills, different tool access, a fresh context). Do NOT
    use it to offload work you can do yourself in this turn — the
    cross-turn round-trip costs latency and tokens.

    Dispatch independent tasks first and continue work that needs no reply.
    When waiting, update the user and end your turn to release your slot.
    Before delivery read each required reply, even for a completed receipt.
    End the turn immediately after registering a ticket handoff.

    Args:
        request: What you want the other agent to do. For mode 1
            (fresh), write it self-contained: name files, paste
            snippets, spell out goals. For mode 2 (continuation), say
            only what's NEW — the original brief and the previous
            reply are already in the other agent's transcript.
        name: The other agent's display name (e.g. "Vera",
            "Researcher"). Required for mode 1. Case-insensitive;
            ambiguous matches are rejected.
        delegation_id: The id from an earlier reply (`[agent-reply:…
            delegation=<id>]`) to continue. Required for mode 2. The
            delegation must be in a terminal state — wait for the
            reply before continuing.
        files: Optional list of paths the other agent should read.
            Mode 1 only; ignored for continuations (the prior turn's
            file references are already in the transcript).
        purpose: Pass "ticket_review" when opening each ticket's formal Vera
            review. The active, confirmed ticket owns that conversation.
            Same-ticket follow-ups inherit the original purpose. New
            delegations default to consultation.

    Returns:
        A short string with the delegation id. Cite that id back to
        the user if they ask "where's that delegation?".
    """
    api = _api_base()
    sid = _session_id()
    hdrs = _headers()
    if not (api and sid and hdrs):
        return _host.rejected(
            "Error: ask_agent server is misconfigured (env vars "
            "missing); cannot start a delegation."
        )
    if not (request or "").strip():
        return _host.rejected("Error: `request` must be a non-empty description of the ask.")

    name = (name or "").strip() or None
    delegation_id = None if delegation_id is None else (delegation_id.strip(" ") or None)
    if (name is None) == (delegation_id is None):
        return _host.rejected(
            "Error: exactly one of `name` (fresh delegation) or "
            "`delegation_id` (continue prior) must be provided."
        )

    body: dict[str, object] = {"request": request}
    if purpose is not None:
        body["purpose"] = purpose
    if _host.scope() is not None:
        try:
            manager, scope = _ticket_runtime(ctx)
            session = manager.get_session(sid, scope.user_id)
            if session is None:
                raise ValueError("The original requesting session is no longer live")
            # Reused native processes can keep their bearer across turns.
            # Pin the logical request before awaiting the loopback call.
            body["caller_request_id"] = capture(session, scope, prompt=request).reference.request_id
        except ValueError as error:
            return _host.rejected(f"Cannot delegate: {error}")

    url = f"{api}/api/sessions/{sid}/delegations"
    if delegation_id is None:
        body["agent_name"] = name
        if files:
            body["files"] = files
        failure_prefix = "Cannot delegate"
    else:
        try:
            encoded_delegation_id = _host.path_segment(delegation_id, "delegation_id")
        except ValueError as err:
            return _host.rejected(f"Error: {err}")
        url += f"/{encoded_delegation_id}/follow-up"
        failure_prefix = f"Cannot continue `{delegation_id}`"
    # A parent request can issue more than one call with the same brief.
    call_id = uuid.uuid4().hex
    hdrs[DELEGATION_CALL_ID_HEADER] = call_id
    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            response = await http.post(url, json=body, headers=hdrs)
    except httpx.HTTPError as error:
        return _unconfirmed_delegation(delegation_id, f"Loopback HTTP error: {type(error).__name__}.")

    status = response.status_code
    if status == 201 or (delegation_id is not None and status == 200):
        try:
            receipt = DelegationResponse.model_validate_json(response.content, strict=True)
        except ValidationError:
            return _unconfirmed_delegation(delegation_id, f"HTTP {status} returned an invalid delegation receipt.")
        if response.headers.get(DELEGATION_CALL_ID_HEADER) != call_id:
            return _unconfirmed_delegation(delegation_id, f"HTTP {status} did not confirm this delegation call.")
        if (
            receipt.parent_session_id != sid or receipt.delegation_id != receipt.sub_session_id
            or (delegation_id is not None and receipt.delegation_id != delegation_id)
            or receipt.request != request
            or receipt.work_id == "unknown"
            or not all(re.fullmatch(r"[A-Za-z0-9-]{1,128}", value) for value in (receipt.delegation_id, receipt.work_id))
        ):
            return _unconfirmed_delegation(delegation_id, f"HTTP {status} returned an invalid delegation identity.")
        return _delegation_receipt(receipt, follow_up=delegation_id is not None)

    proven_rejection = status in DELEGATION_PRE_ADMISSION_STATUSES or (
        status in (404, 409)
        and (delegation_id is None or response.headers.get(DELEGATION_ADMISSION_HEADER) == "rejected")
    )
    if proven_rejection:
        return _host.rejected(f"{failure_prefix}: HTTP {status}: {response.text[:300]}")
    return _unconfirmed_delegation(delegation_id, f"HTTP {status}.")


@mcp.tool(name="cancel")
def cancel_agent_task(
    delegation_id: str, reason: str | None = None, work_id: str | None = None,
) -> str:
    """Cancel one delegation round and its background work. A completed
    answer is retained while any residual work is stopped. Use the work_id
    from its receipt/list to select that round across later follow-ups. An
    `[agent-error:…reason=cancelled…]` follow-up turn is injected
    into this session so you (and the user) see the terminal state.

    Args:
        delegation_id: The id returned by an earlier `ask_agent` call.
        work_id: Optional round identity from its receipt/list.
        reason: Optional short reason for the cancel (shown in the
            error injection so the user / next turn understands why).

    Returns:
        A short text summary of the cancel outcome.
    """
    api = _api_base()
    sid = _session_id()
    hdrs = _headers()
    if not (api and sid and hdrs):
        return "Error: ask_agent server is misconfigured (env vars missing)."
    try:
        encoded_delegation_id = _host.path_segment(delegation_id.strip(" "), "delegation_id")
    except ValueError as err:
        return _host.rejected(f"Error: {err}")
    url = (
        f"{api}/api/sessions/{sid}/delegations/{encoded_delegation_id}/cancel"
    )
    body = {"reason": reason} if reason else {}
    if work_id is not None:
        body["work_id"] = work_id
    try:
        with _host.observe_write() as observe:
            r = observe(httpx.post(url, json=body, headers=hdrs, timeout=10.0))
    except httpx.HTTPError as e:
        return f"Error: failed to reach Octopus to cancel {delegation_id}: {e}"
    if r.status_code == 404:
        return f"No delegation `{delegation_id}` for this session."
    if r.status_code != 200:
        return (
            f"Error cancelling delegation `{delegation_id}` "
            f"({r.status_code}): {r.text[:300]}"
        )
    data = r.json()
    state = data.get("state", "?")
    return (
        f"Delegation `{delegation_id}` is in state {state}. A "
        f"terminal follow-up turn will arrive shortly if it wasn't "
        f"already finished."
    )


@mcp.tool(name="answer")
def answer_agent_question(
    delegation_id: str, choice: str | None = None,
    answers: list[dict[str, Any]] | dict[str, dict[str, Any]] | None = None,
    question_id: str | None = None,
) -> str:
    """Answer a question a delegated agent raised. Use this when a
    follow-up turn arrives with the prefix
    `[agent-question:<name> delegation=<id> …]` AND you can answer it
    yourself from this session's context.

    If you DON'T know the answer, do NOT guess. Instead, use the
    `mcp__ask__user` tool to ask the user in THIS session for the
    information you need, then forward their answer here. This is
    the principal-chain rule from the agent-collaboration design:
    questions travel one hop up the chain, the parent decides
    whether to answer or escalate.

    Args:
        delegation_id: The id from the `[agent-question:…]` prefix.
            Same id `ask_agent` returned originally.
        choice: A single label, supported only for a one-question batch.
        answers: Complete answers in question order, or keyed by each question's
            id or zero-based index. Each value has selected (a list of labels,
            including all choices for multi-select) or text (a free-text answer).
            Never leave other questions unanswered.
        question_id: The batch identity from the follow-up; prevents answering a
            later batch after this one has already closed.

    Returns:
        A short text confirmation. The other agent's turn resumes
        and will eventually drop a `[agent-reply:…]` turn back here.
    """
    api = _api_base()
    sid = _session_id()
    hdrs = _headers()
    if not (api and sid and hdrs):
        return "Error: ask_agent server is misconfigured (env vars missing)."
    if not (delegation_id or "").strip():
        return "Error: `delegation_id` must be a non-empty string."
    if answers is None and not (choice or "").strip():
        return "Error: provide complete `answers` or a non-empty single-question `choice`."
    try:
        encoded_delegation_id = _host.path_segment(delegation_id.strip(" "), "delegation_id")
    except ValueError as err:
        return _host.rejected(f"Error: {err}")

    url = (
        f"{api}/api/sessions/{sid}/delegations/"
        f"{encoded_delegation_id}/answer"
    )
    body: dict[str, Any] = {"choice": choice} if choice is not None else {}
    if answers is not None:
        body["answers"] = answers
    if question_id is not None:
        body["question_id"] = question_id
    try:
        with _host.observe_write() as observe:
            r = observe(httpx.post(url, json=body, headers=hdrs, timeout=10.0))
    except httpx.HTTPError as e:
        return f"Error: failed to reach Octopus to answer {delegation_id}: {e}"
    if r.status_code == 404:
        return (
            f"No delegation `{delegation_id}` for this session "
            f"(maybe it already finished, or the id was wrong)."
        )
    if r.status_code == 409:
        return f"Cannot answer: {r.text[:300]}"
    if r.status_code != 200:
        return (
            f"Error answering delegation `{delegation_id}` "
            f"({r.status_code}): {r.text[:300]}"
        )
    description = f"`{choice}`" if answers is None else "a complete answer batch"
    return (
        f"Answered delegation `{delegation_id}` with {description}. The "
        f"other agent will resume; their reply will arrive as a "
        f"follow-up turn."
    )


@mcp.tool(name="list")
def list_agent_tasks() -> str:
    """List recent delegation work rounds from this session, most-recent first.

    Use this when a follow-up turn references a delegation id the
    chat history is too long to scroll for, or when the user asks
    "what agents are working for you right now?". Includes every running
    round and the latest 25 terminal rounds.

    Returns:
        A short text summary. For programmatic detail, the user can
        check the UI delegation card popover.
    """
    api = _api_base()
    sid = _session_id()
    hdrs = _headers()
    if not (api and sid and hdrs):
        return "Error: ask_agent server is misconfigured (env vars missing)."
    url = f"{api}/api/sessions/{sid}/delegations"
    try:
        r = httpx.get(url, headers=hdrs, timeout=10.0)
    except httpx.HTTPError as e:
        return f"Error: failed to reach Octopus to list delegations: {e}"
    if r.status_code != 200:
        return f"Error listing delegations ({r.status_code}): {r.text[:300]}"
    items = r.json()
    if not items:
        return "No delegations from this session yet."
    lines = [f"{len(items)} delegation work round(s) — most recent first:"]
    for item in items:
        line = (
            f"  • {item['delegation_id']}  work_id={item['work_id']}  → "
            f"{item.get('target_agent_name', '?')}  "
            f"[{item.get('state', '?')}]"
        )
        if item.get("phase"):
            line += f"  phase={item['phase']}"
        if item.get("error"):
            line += f"  (error={item['error'][:60]})"
        if item.get("terminal_disposition"):
            line += f"  return={item['terminal_disposition']}"
        if item.get("terminal_delivery_error"):
            line += f"  ({item['terminal_delivery_error']})"
        lines.append(line)
    return "\n".join(lines)


if __name__ == "__main__":
    mcp.run()
