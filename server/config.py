import logging
import os
import stat
from contextlib import ExitStack
from dataclasses import dataclass, field
from io import FileIO
from ipaddress import IPv4Network, IPv6Network
from pathlib import Path
from typing import Annotated, Any, Literal
from weakref import finalize

from pydantic import AnyHttpUrl, Field, PrivateAttr, field_validator, model_validator
from pydantic_settings import BaseSettings
from pydantic_settings.sources import ENV_FILE_SENTINEL, DotenvType

from .url_validation import has_control_char, parse_http_url


def startup_env_file() -> str:
    """The dotenv source selected when Settings loads in a new process."""
    return os.environ.get("OCTOPUS_ENV_FILE") or ".env"


def _file_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino


def _pin_dotenv(path: Path, references: ExitStack) -> tuple[FileIO | None, tuple[int, int] | None]:
    try:
        descriptor = os.open(path, os.O_PATH)
    except FileNotFoundError:
        return None, None
    try:
        info = os.fstat(descriptor)
        identity = (info.st_dev, info.st_ino)
        if not stat.S_ISREG(info.st_mode):
            return None, identity
        reference = FileIO(descriptor, "rb")
        descriptor = -1
        return references.enter_context(reference), identity
    finally:
        if descriptor != -1:
            os.close(descriptor)


@dataclass(frozen=True)
class DotenvSource:
    path: Path
    resolved_path: Path
    _reference: FileIO | None = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._reference is not None:
            finalize(self, self._reference.close)

    @property
    def identity(self) -> tuple[int, int] | None:
        if self._reference is None:
            return None
        info = os.fstat(self._reference.fileno())
        return info.st_dev, info.st_ino

    def __deepcopy__(self, memo: dict[int, Any]) -> "DotenvSource":
        # Settings copies keep the same file alive even if its path is replaced.
        return self


RETIRED_ENV_KEYS = frozenset({
    "OCTOPUS_RESEARCH_DIR", "OCTOPUS_RESEARCH_MAX_CONCURRENT_JOBS", "OCTOPUS_RESEARCH_JOB_TIMEOUT_SECONDS",
})


class Settings(BaseSettings):
    _dotenv_sources: tuple[DotenvSource, ...] = PrivateAttr(default=())

    def __init__(self, *, _env_file: DotenvType | None = ENV_FILE_SENTINEL, **values: Any) -> None:
        selected = self.model_config.get("env_file") if _env_file == ENV_FILE_SENTINEL else _env_file
        files = (selected,) if isinstance(selected, (str, os.PathLike)) else selected or ()
        with ExitStack() as references:
            sources = []
            observed = []
            for file in files:
                path = Path(file).expanduser().absolute()
                resolved = path.resolve()
                reference, identity = _pin_dotenv(resolved, references)
                sources.append(DotenvSource(path, resolved, reference))
                observed.append((resolved, identity))
            super().__init__(_env_file=tuple(source.resolved_path for source in sources), **values)
            for resolved, identity in observed:
                if _file_identity(resolved) != identity:
                    raise ValueError(f"Installation dotenv changed while loading settings: {resolved}")
            self._dotenv_sources = tuple(sources)
            # The immutable sources now own the open references.
            references.pop_all()

    @property
    def dotenv_sources(self) -> tuple[DotenvSource, ...]:
        """Installation dotenv paths and file identities observed during settings loading."""
        return self._dotenv_sources

    @model_validator(mode="before")
    @classmethod
    def ignore_retired_settings(cls, values):
        # Dotenv passes unknown keys through with their prefix. Process
        # environment entries outside the model are filtered by BaseSettings.
        environment = {name.lower() for name in os.environ}
        for key in RETIRED_ENV_KEYS:
            if key.lower() in values or key.lower() in environment:
                logging.getLogger(__name__).warning("Ignoring retired setting %s", key)
                values.pop(key.lower(), None)
        return values

    # Setup proof only. An unconfigured installation keeps setup closed.
    auth_token: str = ""
    trusted_proxies: tuple[IPv4Network | IPv6Network, ...] = ()
    # Retain the saved display setting when strictly parsing existing dotenv
    # files. Business identity never reads it or treats it as an account.
    user_label: str = "octopus"
    # New agents use the install's preferred harness; saved agents and explicit
    # per-session choices retain their own backend.
    default_backend: Literal["claude-code", "codex", "antigravity-cli"] = "claude-code"
    # The key that wraps every user's data key (multi-tenancy.md §4). Set
    # `OCTOPUS_MASTER_KEY` to hand it in from a secret manager; leave it empty
    # and the server creates one at `master_key_file` on first boot, which is
    # what a single box wants — a key nobody has to remember cannot be lost by
    # being forgotten.
    master_key: str = ""
    master_key_file: str = "~/.octopus/master.key"
    # One directory per account, holding that account's workspace, agent
    # memory, applications and uploads (multi-tenancy.md §6). The legacy
    # single-user directories above stay exactly as they are and keep serving
    # an install that has no accounts yet.
    users_root: str = "~/.octopus/users"
    # How many turns one account may have running at once (multi-tenancy.md
    # §8). A held `claude` is ~250 MB, and inline-steering.md §7 records the
    # OOM that a *single* user managed; with several, an unbounded box is a
    # question of when. 0 disables the cap, which is what a single-user
    # install has always effectively had.
    max_concurrent_turns_per_user: int = Field(default=4, ge=0)
    host: str = "0.0.0.0"
    port: int = Field(default=8000, ge=1, le=65535)
    default_working_dir: str = "."
    cors_origins: list[str] = ["http://localhost:5173", "http://localhost:8000"]
    db_path: str = "octopus.db"
    # Metrics live in their OWN file (polish-2026-09.md §9 G2). octopus.db is
    # already ~83 MB of product data with no retention policy; keeping metrics
    # apart means they prune on their own schedule, can be deleted outright
    # without touching session history, and a collection bug cannot corrupt
    # anything a user would miss.
    metrics_db_path: str = "octopus-metrics.db"
    # How long an event or gauge reading is kept.
    metrics_retention_days: int = Field(default=30, gt=0)

    # User-uploaded attachments live here, one subdir per session_id.
    # `~` is expanded at use time (not config load time) so tests that
    # override $HOME via monkeypatch see the override.
    attachments_dir: str = "~/.octopus/attachments"
    # Per-session spill directory for prompts too large to deliver as
    # positional argv (the kernel's MAX_ARG_STRLEN ceiling is ~128 KB).
    # When a prompt exceeds the threshold, Octopus writes it to a file
    # under this root and sends the backend a small pointer message
    # instructing the model to Read the file. See server/large_prompts.py.
    large_prompts_dir: str = "~/.octopus/large-prompts"
    # Per-credential CODEX_HOME root (codex-backend.md §7, option B). Each
    # in-app Codex login gets `<codex_home_dir>/<credential_id>/`, which holds
    # the `auth.json` Codex writes + manages. `~` expanded at use time.
    codex_home_dir: str = "~/.octopus/codex"
    # Ordinary requests use the verified App Server.
    codex_app_server_binary: str = "codex"
    # Shared executable for Antigravity conversation, discovery and text commands.
    antigravity_cli_binary: str = "agy"
    # Opts the installation into Run-scoped native MCP settings using an overlay-capable bubblewrap.
    antigravity_mcp_bwrap_binary: str | None = None
    # Rebuildable Wiki indexes, revisions and configuration. Vault originals
    # stay in the registered existing location, separate from this state.
    wiki_dir: str = "~/.octopus/wiki"
    wiki_reconcile_seconds: float = Field(default=30, ge=1)
    wiki_selection_page_size: int = Field(default=50, ge=1, le=200)
    wiki_selection_max_page_size: int = Field(default=200, ge=1, le=200)
    wiki_selection_max_candidates: int = Field(default=10000, ge=1)
    wiki_selection_ttl_seconds: int = Field(default=86400, ge=1)

    @model_validator(mode="after")
    def validate_wiki_selection_limits(self):
        if self.wiki_selection_page_size > self.wiki_selection_max_page_size:
            raise ValueError("Wiki selection default page size exceeds its maximum")
        return self
    # Per-agent durable state root (docs/implemented/memory.md §2). Each agent gets
    # `<agents_dir>/<agent_id>/memory/` — the canonical native, agent-written
    # markdown memory both harnesses point at (Claude via
    # CLAUDE_COWORK_MEMORY_PATH_OVERRIDE, Codex via its instructions blurb).
    # `~` expanded at use time.
    agents_dir: str = "~/.octopus/agents"
    # Agent-built web applications (docs/implemented/applications.md §2). Each app
    # gets `<applications_dir>/<slug>/` — a plain directory of static files
    # that the server streams back under /apps/{id}/. `~` expanded at use
    # time so tests (and the e2e suite) can point it at a temp root.
    applications_dir: str = "~/.octopus/applications"

    # Dev mode (enables uvicorn reload)
    debug: bool = False

    # Cloudflare Tunnel (opt-in)
    enable_tunnel: bool = False

    # Webhook outbound destinations default to public HTTP(S) endpoints only.
    allow_private_webhooks: bool = False


    # If an AskUserQuestion goes unanswered for this long, the server
    # synthesizes an "act autonomously" reply so the session doesn't
    # wedge forever (matters most for scheduled-task sessions
    # where no human will ever see the prompt). 0 disables auto-answer.
    ask_user_question_timeout_seconds: int = 1800

    # Each attempt captures backend override, explicit global, profile, then
    # code default. None inherits and 0 disables the idle check.
    turn_idle_timeout_seconds: int | None = Field(default=None, ge=0)
    turn_idle_timeout_by_backend: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    # A request's optional overall cap includes all attempts.
    turn_max_seconds: int = 0
    turn_idle_max_retries: int = 2  # 0 disables automatic idle recovery

    # Connector OAuth uses this explicit base when configured; otherwise the
    # router derives it from the browser request, including existing forwarding
    # headers. Never substitute an installation-local host for a remote caller.
    # Per-kind client credentials gate availability in the catalog: a kind is
    # only installable once both its id and secret are present.
    public_base_url: str | None = None
    gmail_oauth_client_id: str | None = None
    gmail_oauth_client_secret: str | None = None
    github_oauth_client_id: str | None = None
    github_oauth_client_secret: str | None = None

    @property
    def effective_turn_max_seconds(self) -> int:
        return max(0, self.turn_max_seconds)

    @field_validator("gmail_oauth_client_id", "gmail_oauth_client_secret",
                     "github_oauth_client_id", "github_oauth_client_secret",
                     "turn_idle_timeout_seconds", "antigravity_mcp_bwrap_binary", mode="before")
    @classmethod
    def empty_optional_configuration(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("public_base_url")
    @classmethod
    def normalize_public_base_url(cls, value: str | None) -> str | None:
        if value is None or not (trimmed := value.strip()):
            return None
        # Keep the setting's whitespace normalization without swallowing controls.
        if has_control_char(value):
            raise ValueError("public_base_url must not contain control characters")
        parsed = parse_http_url(trimmed, label="public_base_url", allow_query=False, allow_fragment=False)
        base = AnyHttpUrl(parsed.url)
        return str(base).rstrip("/")

    model_config = {"env_prefix": "OCTOPUS_", "env_file": startup_env_file()}


settings = Settings()
