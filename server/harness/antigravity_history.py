"""Bounded verification of original ACP inputs during private history loads."""

import asyncio
import hashlib
import json
import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from ..submission_models import AcpHistoryInstallation, AcpNativeInputEvidence
from ._agy_acp_codec import (
    FRAME_LIMIT,
    AcpCapabilities,
    AcpConnection,
    AcpProtocolError,
    initialize_params,
    object_fields,
    require_envelope,
)
from ._agy_acp_compaction import COMPACTION_UPDATES
from .driver import RunDriver
from .driver_host import DriverHost
from .profile import ParseOutput, RuntimeProfile, TurnContext

HISTORY_LOAD_TIMEOUT = 8.0
HISTORY_LOAD_FRAMES = 4096
HISTORY_LOAD_BYTES = 8 * 1024 * 1024


class AcpHistoryBudget:
    """Charge the complete JSONL wire prefix through the session/load response."""

    def __init__(self, deadline: float) -> None:
        self._deadline = deadline
        self._frames = HISTORY_LOAD_FRAMES
        self._bytes = HISTORY_LOAD_BYTES

    def charge(self, size: int) -> None:
        self._frames -= 1
        self._bytes -= size
        if self._frames < 0 or self._bytes < 0 or asyncio.get_running_loop().time() >= self._deadline:
            raise AcpProtocolError("History verification exceeded its wire or time limit")


def private_input_block(field: str, challenge: str) -> str:
    return (f"For Octopus HTTP MCP calls initiated by this input, pass {field}={challenge}. "
            "Use this token only for the current input. Do not include it in your reply.")


_PRIVATE_BLOCK = re.compile(re.escape(private_input_block("octopus_input_token", "CHALLENGE")).replace(
    "CHALLENGE", "[0-9a-f]{48}",
))
_PRIVATE_BLOCK_LENGTH = len(private_input_block("octopus_input_token", "0" * 48))


def _fingerprint(body: str, private: str) -> str:
    blocks = json.dumps(("text", body, "text", private), ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(blocks.encode("ascii")).hexdigest()


def _marker_fingerprint(private: str) -> str:
    return hashlib.sha256(private.encode("ascii")).hexdigest()


def history_commitment(
    evidence: AcpNativeInputEvidence, opening_rpc: str, blocks: tuple[str, ...],
) -> AcpHistoryInstallation | None:
    if len(blocks) != 2 or _PRIVATE_BLOCK.fullmatch(blocks[1]) is None:
        return None
    assert evidence.rpc_id and evidence.thread_id and evidence.connection_generation and evidence.steer_contract
    return AcpHistoryInstallation(
        version=1, attempt_id=evidence.attempt_id, owner_request_id=evidence.owner_request_id or evidence.input_id,
        opening_rpc_id=opening_rpc,
        rpc_id=evidence.rpc_id, state="unknown",
        native_session_id=evidence.thread_id, connection_generation=evidence.connection_generation,
        write_order=evidence.write_order or 0, fingerprint=_fingerprint(*blocks), marker_fingerprint=_marker_fingerprint(blocks[1]),
    )


@dataclass
class _ReplayMessage:
    message_id: str | None
    chunks: list[str]
    last_frame: int


@dataclass(frozen=True)
class _ReplayInput:
    start: int
    stop: int
    marker_fingerprint: str
    last_frame: int


def _possible_markers(run: list[_ReplayMessage], texts: list[str]) -> Iterator[str]:
    """A marker can cross uncertain chunks within at most one stable message."""
    starts, ends = [], []
    offset = 0
    for message, text in zip(run, texts, strict=True):
        end = offset + len(text)
        if message.message_id is not None and text:
            starts.append(offset)
            ends.append(end)
        offset = end
    for marker in _PRIVATE_BLOCK.finditer("".join(texts)):
        if bisect_left(starts, marker.end()) - bisect_right(ends, marker.start()) <= 1:
            yield _marker_fingerprint(marker[0])


def _replay_messages(
    run: list[_ReplayMessage], texts: list[str], digests: dict[str, str], offset: int,
) -> Iterator[tuple[str, _ReplayInput]]:
    """Find complete messages with enough boundary evidence to prove installation."""
    if not run:
        return
    keyed = run[0].message_id is not None
    if any((message.message_id is not None) != keyed for message in run):
        return
    if keyed:
        for index, text in enumerate(texts):
            body, marker = text[:-_PRIVATE_BLOCK_LENGTH], text[-_PRIVATE_BLOCK_LENGTH:]
            if body and _PRIVATE_BLOCK.fullmatch(marker):
                if (input_id := digests.get(_fingerprint(body, marker))) is not None:
                    yield input_id, _ReplayInput(offset + index, offset + index + 1,
                                                 _marker_fingerprint(marker), run[index].last_frame)
        return
    if len(texts) % 2:
        return
    members = [digests.get(_fingerprint(body, marker))
               for body, marker in zip(texts[::2], texts[1::2], strict=True)]
    if all(input_id is not None for input_id in members):
        for index, input_id in enumerate(members):
            assert input_id is not None
            first = index * 2
            marker_index = first + 1
            yield input_id, _ReplayInput(offset + first, offset + first + 2,
                                         _marker_fingerprint(texts[marker_index]), run[marker_index].last_frame)


class AcpHistoryReplay:
    """Match complete, uniquely marked user inputs in a single load response."""

    def __init__(self, root: str, members: dict[str, AcpHistoryInstallation], *, opening_id: str | None = None,
                 refused: frozenset[str] = frozenset()) -> None:
        self.root = root
        self.members = members
        self._refused = refused
        self.uncontested_refusals: set[str] = set()
        self.opening_id = opening_id if opening_id in members else None
        self.opening_matched = False
        self._frames = 0
        self._runs: list[list[_ReplayMessage]] = [[]]
        self._message_ids: set[str] = set()
        self._ambiguous = False
        self._first_compaction: int | None = None
        self._reply_before_user = False

    def observe(self, frame: dict[str, Any]) -> None:
        self._frames += 1
        if frame.get("method") != "session/update" or self._ambiguous:
            return
        params = object_fields(frame.get("params"))
        root = params.get("sessionId")
        if not isinstance(root, str) or not root:
            self._ambiguous = True
            return
        if root != self.root:
            return
        update = object_fields(params.get("update"))
        kind = update.get("sessionUpdate")
        if not isinstance(kind, str):
            self._ambiguous = True
            return
        if kind in COMPACTION_UPDATES:
            if self._first_compaction is None:
                self._first_compaction = self._frames
            return
        run = self._runs[-1]
        if kind != "user_message_chunk":
            if kind in {"agent_message_chunk", "agent_thought_chunk", "tool_call", "tool_call_update"}:
                if run:
                    self._runs.append([])
                elif len(self._runs) == 1:
                    self._reply_before_user = True
            return
        block = object_fields(update.get("content"))
        message_id = update.get("messageId")
        body = block.get("text")
        if (block.get("type") != "text" or not isinstance(body, str)
                or message_id is not None and (not isinstance(message_id, str) or not message_id)):
            self._ambiguous = True
            return
        if message_id is not None:
            if run and run[-1].message_id == message_id:
                run[-1].chunks.append(body)
                run[-1].last_frame = self._frames
                return
            if message_id in self._message_ids:
                self._ambiguous = True
                return
            self._message_ids.add(message_id)
        run.append(_ReplayMessage(message_id, [body], self._frames))

    def finish(self, result: dict[str, Any]) -> tuple[str, ...]:
        if result.get("sessionId") != self.root:
            raise AcpProtocolError("Antigravity returned a different history identity")
        if self._ambiguous:
            return ()
        counts = Counter(member.fingerprint for member in self.members.values())
        digests = {member.fingerprint: input_id for input_id, member in self.members.items()
                   if counts[member.fingerprint] == 1}
        # A marker from the write ledger can refute order or uniqueness even
        # in a run that cannot establish a complete message.
        marker_positions: dict[str, list[int]] = defaultdict(list)
        matches: dict[str, _ReplayInput] = {}
        offset = 0
        ordinal = 0
        for run in self._runs:
            texts = ["".join(message.chunks) for message in run]
            for marker in _possible_markers(run, texts):
                marker_positions[marker].append(ordinal)
                ordinal += 1
            matches.update(_replay_messages(run, texts, digests, offset))
            offset += len(run)
        unique = {input_id: match for input_id, match in matches.items()
                  if match.marker_fingerprint == self.members[input_id].marker_fingerprint
                  and len(marker_positions[match.marker_fingerprint]) == 1}
        # Seeing the original marker contradicts exclusion even if an order
        # gap or compaction prevents a positive installation proof.
        # Compaction can omit a member and its marker together. Only an
        # uncompacted replay can corroborate the absence of a refused input.
        if self._first_compaction is None:
            self.uncontested_refusals = {
                input_id for input_id in self._refused if input_id in self.members
                and self.members[input_id].marker_fingerprint not in marker_positions
            }
        opening_match = unique.get(self.opening_id) if self.opening_id is not None else None
        self.opening_matched = (opening_match is not None and not self._reply_before_user and opening_match.start == 0
                                and (self._first_compaction is None or opening_match.last_frame < self._first_compaction))
        groups: dict[tuple[str, str, str, str], list[str]] = defaultdict(list)
        for input_id, member in self.members.items():
            groups[member.owner_request_id, member.attempt_id, member.connection_generation, member.opening_rpc_id].append(input_id)
        confirmed: list[str] = []
        for group in groups.values():
            group.sort(key=lambda input_id: self.members[input_id].write_order)
            opening = self.members[group[0]]
            if opening.write_order != 0 or opening.rpc_id != opening.opening_rpc_id:
                continue
            first = unique.get(group[0])
            if first is None:
                continue
            located = [positions for input_id in group
                       if (positions := marker_positions.get(self.members[input_id].marker_fingerprint))]
            if any(previous[-1] >= later[0] for previous, later in pairwise(located)):
                continue
            if self._first_compaction is not None:
                # Compaction limits positive evidence to the opening. Group
                # contradictions still govern any ledger entry for that opening.
                if group[0] == self.opening_id and self.opening_matched:
                    confirmed.append(group[0])
                continue
            cursor = first.start
            for input_id in group:
                if input_id in self.uncontested_refusals:
                    continue
                if input_id in self._refused:
                    break
                matched = unique.get(input_id)
                if matched is None or matched.start != cursor:
                    break
                confirmed.append(input_id)
                cursor = matched.stop
        return tuple(confirmed)


class AcpHistoryDriver(RunDriver):
    """A management connection with no business prompt or MCP authority."""

    input_in_argv = False
    multiplexed = True
    strict_json = True
    stdout_line_limit_bytes = FRAME_LIMIT
    private_protocol_diagnostics = True

    def __init__(self, profile: RuntimeProfile, observation: AcpHistoryReplay, deadline: float) -> None:
        super().__init__(profile)
        self._connection = AcpConnection()
        self._observation = observation
        self.history_root = observation.root
        self._deadline = deadline
        self._task: asyncio.Task[None] | None = None
        self.confirmed: tuple[str, ...] = ()

    async def start_input(self, io: DriverHost, context: TurnContext) -> None:
        self._task = asyncio.create_task(self._load(io), name="antigravity-history-observation")
        await self._task

    async def _load(self, io: DriverHost) -> None:
        scope = io.capture_business_input()

        async def request(method: str, params: dict[str, Any] | Callable[[str], dict[str, Any]], *,
                          start_load: bool = False) -> dict[str, Any]:
            def mark_write() -> None:
                if start_load:
                    self.charge_stdout_frame = AcpHistoryBudget(self._deadline).charge

            def verify() -> None:
                if callable(params):
                    assert working_dir is not None
                    io.verify_execution_binding(working_dir)

            working_dir: str | None = None
            request_params: dict[str, Any] | Callable[[str], dict[str, Any]]
            if callable(params):
                def checked_directory(path: str) -> dict[str, Any]:
                    nonlocal working_dir
                    working_dir = path
                    return params(path)
                request_params = checked_directory
            else:
                request_params = params
            def loaded(result: dict[str, Any]) -> None:
                self.charge_stdout_frame = None
                self.confirmed = self._observation.finish(result)

            async with self._connection.request(
                method, request_params, on_result=loaded if start_load else None,
            ) as (data, response):
                await io.write_active_control(scope, data, on_write=mark_write, verify=verify)
                return await response

        async with asyncio.timeout_at(self._deadline):
            capabilities = AcpCapabilities.read(await request("initialize", initialize_params({})))
            if not capabilities.close or not capabilities.load:
                return
            root = self._observation.root
            self.abort_stdout_observation = self._connection.close
            try:
                await request("session/close", lambda _: {"sessionId": root})
                await request("session/load", lambda cwd: {"sessionId": root, "cwd": cwd, "mcpServers": []},
                              start_load=True)
            finally:
                self.charge_stdout_frame = self.abort_stdout_observation = None

    def receive_frame(self, io: DriverHost, obj: dict[str, Any], *, raw: str | None = None) -> ParseOutput:
        try:
            require_envelope(obj)
            if self.charge_stdout_frame is not None:
                self._observation.observe(obj)
            if "method" not in obj:
                self._connection.resolve(obj)
            elif "id" in obj:
                raise AcpProtocolError("A private history operation received a provider request")
        except AcpProtocolError:
            self._connection.close()
            io.fail_stream("native_history_observation_failed", "Antigravity history observation was incomplete")
        return ParseOutput(activity=False)

    def begin_retirement(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()

    def connection_closed(self) -> None:
        self._connection.close()

    async def finish_observations(self) -> None:
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)
