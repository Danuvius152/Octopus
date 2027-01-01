"""Runtime registration, launch recipes and capability declarations.

The shared assembly provides a neutral TurnContext. The selected Driver owns
the protocol for that recipe and creates any stream parser it needs.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Hashable, Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

from ..backend_metadata import CredentialStyle
from ..submission_models import NativeInputTransport, ResumeInputProof
from ..usage.measurement import UsageBinding
from .events import HarnessCredential, HarnessEvent
from .fork import ForkCleanup, ForkCopy
from .login import LoginDriver
from .model_settings import ModelSettings, SettingSource

if TYPE_CHECKING:
    from .driver import RunDriver
    from .driver_host import HostConnection, ObservationBinding

OneshotIsolation = Literal["strict_tool_free", "permission_denied_headless"]
STRICT_TEXT: frozenset[OneshotIsolation] = frozenset({"strict_tool_free"})
PARSER_TEXT: frozenset[OneshotIsolation] = frozenset({"strict_tool_free", "permission_denied_headless"})
SpawnAuthorizer = Callable[[], Awaitable[AbstractContextManager[int] | None]]
MCP_ANSWER_GRACE_SECONDS = 60


@dataclass
class McpServerEntry:
    """Backend-neutral MCP server spec.

    Built once by `assembly.select_mcp_servers`; each profile renders the
    list into its own config form (`--mcp-config` JSON for Claude,
    `-c mcp_servers.*` TOML for Codex).

    Two transports, distinguished by whether `url` is set:

    - **stdio** (`command` + `args` + `env`): the CLI spawns the server as a
      subprocess. This is the connector `mcp_entry` shape.
    - **streamable-HTTP** (`url` + `credential`): the CLI connects to a server
      the main app already hosts, so nothing is spawned. `credential` is the
      per-session bearer the server resolves an identity from — with stdio it
      travelled in `env`, which an HTTP server has no equivalent of.

    `key` determines the tool namespace for either transport. Octopus uses
    `mcp__<key>__<tool>` as its canonical tool name.
    """

    key: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""
    credential: str = ""
    # Client call budget with the host's grace included. Zero keeps the host's
    # answer wait open. None delegates timeout policy to the native default.
    tool_timeout_seconds: int | None = None
    # Stable account binding carried by an HTTP bearer. The namespace only
    # contains a short ID; rotating lease/signature bytes do not change this ID.
    installation_id: str | None = None

    @property
    def is_http(self) -> bool:
        """Whether this entry is served over streamable-HTTP rather than
        spawned. Derived from the data, so no caller has to track a mode flag
        (the same reasoning as the profile's derived capabilities)."""
        return bool(self.url)


@dataclass
class TurnContext:
    """Fully-assembled, neutral inputs for one turn — what `build_turn_argv`
    renders. The shared work (MCP selection, system-prompt composition,
    working-dir absolutization) already happened in `assembly.py`."""

    prompt: str
    working_dir: str                  # absolute
    resume_id: str | None
    system_prompt: str                # persona and assembled runtime instructions
    model: str | None
    tool_allow: list[str] | None
    tool_deny: list[str] | None
    mcp_servers: list[McpServerEntry]  # selected built-ins + connectors
    credential: HarnessCredential | None
    # Canonical per-Agent Markdown directory, when the session has an Agent.
    memory_dir: str | None = None
    # Sub-agent definitions to register for this turn (native-subagents.md §6).
    # A profile without a surface for them simply doesn't render them.
    subagents: list[dict[str, Any]] = field(default_factory=list)
    reasoning_effort: str | None = None
    service_tier: str | None = None
    setting_sources: dict[str, SettingSource] = field(default_factory=dict)
    # Request-specific trusted instructions; excluded from stable controller
    # comparison and delivered separately on a resumed Codex thread.
    turn_instructions: str = ""
    operation: Literal["message", "compact"] = "message"
    turn_deadline: float | None = None  # original Owner's absolute monotonic cap

    def mcp_diagnostic_secrets(self) -> tuple[str, ...]:
        return tuple(filter(None, (
            *(entry.credential for entry in self.mcp_servers),
            *(value for entry in self.mcp_servers for name, value in entry.env.items()
              if any(word in name.upper() for word in ("TOKEN", "SECRET", "PASSWORD", "API_KEY"))),
        )))


@dataclass(frozen=True)
class OneShotContext:
    """Inputs and accepted isolation policies for a single text call."""

    prompt: str
    model: str | None = None
    credential: HarnessCredential | None = None
    working_dir: str | None = None
    reasoning_effort: str | None = None
    service_tier: str | None = None
    # An admission that binds cwd supplies the open directory for the child's chdir.
    authorize_spawn: SpawnAuthorizer | None = None
    accepted_isolations: frozenset[OneshotIsolation] = STRICT_TEXT
    # Parsers that resolve identities must validate them before replacing damaged text.
    output_mode: Literal["display", "verbatim"] = "display"


class ManagedProbeRunner(Protocol):
    async def __call__[T](
        self, argv: list[str], options: dict[str, Any], collect: Callable[[asyncio.subprocess.Process], Awaitable[T]],
        /, *, interactive: bool = False, stream_limit: int = ..., discard_stderr: bool = False,
    ) -> T: ...


@dataclass(frozen=True)
class OneshotLaunch:
    argv: tuple[str, ...]
    environment: Mapping[str, str]
    cwd: str
    private_settings_path: str | None


@dataclass(frozen=True)
class PreparedOneshot:
    """The selected recipe's prerequisites, checked against the authorized launch."""

    verify_launch: Callable[[OneshotLaunch], bool]


@dataclass(frozen=True)
class OneshotAdapter:
    isolation: OneshotIsolation
    build_argv: Callable[[OneShotContext, PreparedOneshot | None], tuple[list[str], dict[str, Any]]]
    parse_stdout: Callable[[str], str]
    prepare: Callable[[OneShotContext, ManagedProbeRunner], Awaitable[PreparedOneshot]] | None = None
    classify_failure: Callable[[int, str, str], Literal["auth_required", "auth_probe_unavailable"] | None] | None = None

    @classmethod
    def strict(cls, build: Callable[[OneShotContext], tuple[list[str], dict[str, Any]]],
               parse: Callable[[str], str]) -> OneshotAdapter:
        return cls("strict_tool_free", lambda ctx, prepared: build(ctx), parse)


class ModelDiscovery(Protocol):
    async def __call__(self, credential: HarnessCredential | None, cwd: str | None,
                       model: str | None, probe: ManagedProbeRunner, authorize: SpawnAuthorizer | None,
                       /, *, defaults_only: bool = False) -> ModelSettings: ...


class ModelDiscoveryIdentity(Protocol):
    def __call__(self, cwd: str | None, /, *, executable: str | None = None,
                 env: Mapping[str, str] | None = None) -> Hashable: ...


@dataclass(frozen=True)
class PreparedExecutable:
    path: str
    revision: tuple[int, int, int, int, int]
    interpreter: tuple[str, tuple[int, int, int, int, int]] | None = None


@dataclass(frozen=True)
class ExecutionBinding:
    identity: Hashable
    verify: Callable[[str, str], None]
    executable: PreparedExecutable
    verify_environment: Callable[[Mapping[str, str]], None]
    usage: UsageBinding | None = field(default=None, compare=False, repr=False)


@dataclass
class ParseOutput:
    """Result of feeding one stdout JSON object to an `EventParser`."""

    events: list[HarnessEvent] = field(default_factory=list)
    end_of_stream: bool = False
    # A recognized runtime event can carry no displayable text.
    activity: bool | None = None
    # The run logs parser notes with its captured credential context.
    diagnostics: list[tuple[int, str]] = field(default_factory=list)
    # Presence excludes an event from the active stream. A missing writer
    # under that index means even a connection-level observation is unproven.
    observations: dict[int, ObservationBinding | HostConnection | None] = field(default_factory=dict)
    # A malformed part may coexist with useful events on the same wire line.
    protocol_issue: str | None = None


class EventParser(ABC):
    """Per-turn stdout normalizer. A fresh instance is created for each run
    by the stream Driver, so it may hold the small per-turn state
    the protocols need — e.g. the captured session/thread id surfaced on
    `session_started` before `result` arrives."""

    def begin_turn(self) -> None:
        """Start local measurements when the harness accepts this attempt."""
        return None

    @abstractmethod
    def parse(self, obj: dict[str, Any]) -> ParseOutput:
        """Map one parsed stdout JSON object to zero+ events, flagging
        end-of-stream when the turn's terminal event (result) lands."""


class TranscriptCodec(Protocol):
    """Read/write a harness's on-disk transcript format (export/import).

    Present only for harnesses that support handoff/pull (Claude's JSONL);
    `None` on a profile means export/import is unsupported (Codex)."""

    def parse_file(self, path: str) -> Any: ...
    def write_file(
        self,
        path: str,
        messages: Iterable[Any],
        session_id: str | None,
        working_dir: str | None,
    ) -> None: ...


@dataclass(frozen=True)
class ToolPolicySupport:
    """Restrictions this adapter can enforce, independent of auto-approval."""

    allow: bool = False
    deny: bool = False

    def validate(self, backend: str, allow: str | list[str] | None, deny: str | list[str] | None) -> None:
        for field_name, supported, value in (("tool_allow", self.allow, allow), ("tool_deny", self.deny, deny)):
            entries = value.splitlines() if isinstance(value, str) else value or []
            if not supported and any(entry.strip() for entry in entries):
                raise ValueError(
                    f"{backend} cannot enforce {field_name}. Clear this Agent policy in Agent settings "
                    "or select a backend that supports it."
                )


@dataclass(frozen=True)
class RuntimeProfile:
    """Everything that differs between harness kinds, as one record."""

    backend: str                 # persisted backend kind
    binary: str                  # default CLI executable name
    tools_prompt: str            # runtime notes independent of MCP selection
    credential_style: CredentialStyle
    # Internal Claude-CLI bug workaround flag (not a product capability):
    # the session_manager run loop respawns with "continue" after a
    # premature mid-turn exit only when this is set.
    premature_exit_recovery: bool
    # Per-run protocol state and operations; no process or product ownership.
    new_driver: Callable[[RuntimeProfile], RunDriver]
    build_turn_argv: Callable[[TurnContext], tuple[list[str], dict[str, Any]]]
    oneshot: OneshotAdapter | None = None
    idle_timeout_seconds: int | None = None
    idle_warning_seconds: int | None = None
    # Profiles opt into per-attempt activity and retirement metrics.
    attempt_metric_kind: str | None = None
    # An isolation the backend could offer after its launch recipe is verified.
    unavailable_oneshot_isolation: OneshotIsolation | None = None
    display_name: str | None = None
    select_transport: Callable[[RuntimeProfile, str], RuntimeProfile] | None = None
    # Ordinary invocation selection can differ from the isolated text
    # CLI. Discovery calls the same selector without starting a process.
    turn_binary: Callable[[], str] | None = None
    # The Owner saves an original native-input preparation record before the
    # driver's fallible startup. Synthetic and non-native profiles omit it.
    native_input_transport: NativeInputTransport | None = None
    # Interpret the saved proof before telling the user a refused input can be retried.
    proves_unsent_input: Callable[[dict[str, Any], str], bool] | None = None
    requires_native_answer_source: bool = False
    # A backend may restrict which native identities can be saved for later execution.
    validate_resume_id: Callable[[str], None] | None = None
    resume_input_proof: ResumeInputProof | None = None
    # A submitted opening and a verified installed history have different receipt timing.
    handoff_opening: Literal["installed_history", "submitted_input"] | None = None
    # Hold a physical directory grant from request preparation through input.
    binds_working_directory: bool = False
    # Treat current connection options as authoritative for the first input.
    validates_model_on_connection: bool = False
    retry_unwritten_transient_only: bool = False
    report_preparation_detail: bool = False
    # JSON-RPC accepts the original large input directly. Existing transports
    # retain their file-spill convention and its attachment lifecycle.
    inline_large_inputs: bool = False
    # Independent adapter guarantees. An open stdin pipe proves neither.
    can_steer: bool = False
    # A session target must be captured and qualified by the live Run.
    session_scoped_steering: bool = False
    reusable: bool = False
    # Resume a captured conversation with a new continuation input. This
    # neither replays the original input nor guarantees exactly-once effects.
    can_continue: bool = False
    # Native root usage, with identity and a runtime window; independent of
    # steering, invocation or the cumulative performance measurements.
    can_observe_context: bool = False
    # Native history maintenance through this profile's normal owned Run.
    can_compact: bool = False
    tool_policy: ToolPolicySupport = field(default_factory=ToolPolicySupport)
    background_instructions: Callable[[str, list[str]], str] | None = None
    ask_instructions: str = ""
    mcp_tool_separator: str = "__"
    # Native argument syntax is internal, unlike the public tool_policy capabilities.
    native_deny_separator: str | None = None
    # Request instructions have a native per-turn channel on some adapters;
    # otherwise they are fixed in the process's composed system prompt.
    separate_turn_instructions: bool = False
    # Lowercased substrings that identify an auth-credential rejection in
    # this backend's owned failure fields (harness-credential-reauth.md §3).
    # Match each original string separately after checking structured evidence.
    # Empty tuple disables text matching; typed auth codes still apply.
    auth_error_patterns: tuple[str, ...] = ()
    transient_error_codes: tuple[str, ...] = ()
    # Lowercased substrings that identify a TRANSIENT provider-reliability
    # failure (5xx / overloaded / dropped connection / timeout) in this
    # backend's CLI error output (harness-transient-retry.md §3). A failed
    # turn matching these is retried with backoff. Must stay free of auth
    # phrases (handled separately) and quota/credit phrases (never retried).
    transient_error_patterns: tuple[str, ...] = ()

    # Phrases meaning "the resume id this session is pinned to no longer
    # exists on this engine" — its local transcript was rotated, cleaned or
    # written by another machine. Distinct from auth (the credential is fine)
    # and from transient (the same missing id cannot be resumed). Only
    # pre-submission evidence permits fresh history preparation; losing
    # native history after possible execution never permits prompt replay.
    stale_session_patterns: tuple[str, ...] = ()
    # Assembly includes the Agent memory path and instructions for ordinary
    # Codex and Antigravity CLI. Claude Code uses its native directory override.
    injects_memory_prompt: bool = False
    # Whether this backend supports a fork (see session-fork.md for the
    # backend's copy or replay behavior).
    # Surfaced via `SessionInfo.can_fork` for the "Fork from here" affordance.
    can_fork: bool = False
    # Model names this harness's CLI is known to accept, offered by `/model`.
    # A *shortlist*, not a whitelist: the route stores whatever string it is
    # given, because the runtime can accept names this list cannot know about and a
    # model released next week must not need an Octopus release. Empty is
    # fine — `/model <name>` still works, and the picker also offers whatever
    # models the user's own agents and sessions already use.
    models: tuple[str, ...] = ()
    # Read-only discovery from the selected runtime's local metadata. No model
    # call or auth refresh, and no credentials/config contents in the result.
    model_settings: Callable[[HarnessCredential | None], ModelSettings] | None = None
    discover_model_settings: ModelDiscovery | None = None
    model_discovery_identity: ModelDiscoveryIdentity | None = None
    capture_execution_binding: Callable[[str, str], ExecutionBinding] | None = None
    # Collaborators (optional features):
    login: LoginDriver | None = None
    transcript_codec: TranscriptCodec | None = None
    # Clean native artifacts from incomplete full copies and retained recovery
    # rows. Rewind itself creates no native history before the first input.
    fork_cleanup: ForkCleanup | None = None
    # Full-copy fork (session-fork.md): prepare independent native history by
    # file copy or the backend's API, without running a model turn. The actual
    # returned id, not the caller's hint, is authoritative. The duplicate continues
    # with real context
    # instead of replaying the whole history into the first prompt. Returns a
    # `ForkArtifact`; falls back to `needs_replay=True` when the parent has no
    # native transcript yet. None on a backend with no native-copy strategy
    # (callers then fall back to replay).
    fork_copy: ForkCopy | None = None
    # A missing native ID forces replay through a size-limited input frame.
    preflight_fork_without_native_id: bool = False

    def guidance_denials(self, deny: list[str] | None) -> list[str]:
        """Keep host rules intact and also exclude operations denied by native argument parsing."""
        rules = deny or []
        separator = self.native_deny_separator
        if not separator:
            return rules
        extra = [rule.strip() for line in rules if separator in line for rule in line.split(separator)]
        return rules + extra
