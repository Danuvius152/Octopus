"""CLI entry point for Octopus: serve (default) and handoff subcommands."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import signal
import stat
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Iterator
from pathlib import Path
from time import monotonic

from .fs_sync import sync_directory

_PULL_SECONDS = 120


def get_project_dir(cwd: str | None = None) -> Path:
    """Return the Claude Code project directory for the given (or current) cwd."""
    from .harness.claude_code import _claude_project_dir

    return _claude_project_dir(cwd if cwd is not None else str(Path.cwd()))


def discover_sessions(project_dir: Path) -> list[dict]:
    """Find JSONL session files and return basic info about each."""
    if not project_dir.is_dir():
        return []

    sessions = []
    for jsonl_path in sorted(project_dir.glob("*.jsonl")):
        session_id = jsonl_path.stem
        preview = _get_session_preview(jsonl_path)
        sessions.append({
            "session_id": session_id,
            "path": jsonl_path,
            "preview": preview,
        })
    return sessions


def _preview_message_text(message: object) -> str | None:
    """Check the whole message. Valid non-text blocks have no preview text."""
    if not isinstance(message, dict):
        raise ValueError("Invalid transcript message")
    content = message.get("content")
    if isinstance(content, str) and content:
        # JSON escapes can produce unpaired surrogates even in valid UTF-8 files.
        content.encode("utf-8")
        return content
    if not isinstance(content, list) or not content:
        raise ValueError("Invalid message content")
    first = None
    for block in content:
        if not isinstance(block, dict) or not isinstance(block.get("type"), str):
            raise ValueError("Invalid content block")
        if block["type"] != "text":
            continue
        text = block.get("text")
        if not isinstance(text, str) or not text:
            raise ValueError("Invalid text block")
        text.encode("utf-8")
        if first is None:
            first = text
    return first


def _get_session_preview(path: Path) -> str:
    """Preview the first user text unless a malformed record precedes it."""
    try:
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                data = json.loads(line)
                if not isinstance(data, dict):
                    break
                role = data.get("type")
                if role not in ("user", "assistant"):
                    continue
                text = _preview_message_text(data.get("message"))
                if role == "user" and text is not None:
                    return text[:100]
    except (OSError, ValueError, RecursionError):
        pass
    return "(no preview)"


def build_import_payload(
    jsonl_path: Path, name: str | None = None
) -> dict:
    """Parse a Claude Code JSONL file (via the claude harness's transcript
    codec) and build the import API payload. Handoff reads Claude's on-disk
    JSONL, so the codec is always the claude-code harness's."""
    from .harness import get_harness

    parsed = get_harness("claude-code").transcript_codec.parse_file(str(jsonl_path))
    meta = parsed.metadata

    return {
        "name": name or f"Handoff: {(meta.first_user_message or 'session')[:60]}",
        "working_dir": meta.cwd,
        "claude_session_id": meta.session_id,
        "messages": [msg.model_dump(exclude_none=True) for msg in parsed.messages],
    }


def _session_token(args: argparse.Namespace) -> str:
    try:
        token = args.token
        if args.token_file is not None:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with open(args.token_file, "rb", opener=lambda path, _: os.open(path, flags)) as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise ValueError
                raw = source.read(8193)
                if len(raw) > 8192:
                    raise ValueError
                token = raw.decode("ascii").removesuffix("\n").removesuffix("\r")
        if not token or not token.isascii() or not token.isprintable() or " " in token:
            raise ValueError
        return token
    except (OSError, ValueError):
        print("Error: Provide --token or a private, owner-only --token-file containing one token.", file=sys.stderr)
        raise SystemExit(1) from None


def _remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError("Session transfer timed out")
    return seconds


def _read_response(request: urllib.request.Request, deadline: float) -> bytes:
    # A socket timeout applies per operation. A slowly trickling response
    # can keep read() alive indefinitely. Only the CLI main thread owns SIGALRM.
    def expired(*_args: object) -> None:
        raise TimeoutError("Session transfer timed out")

    arm = threading.current_thread() is threading.main_thread() and signal.getsignal(signal.SIGALRM) == signal.SIG_DFL
    if arm:
        signal.signal(signal.SIGALRM, expired)
    try:
        if arm:
            signal.setitimer(signal.ITIMER_REAL, _remaining(deadline))
        with urllib.request.urlopen(request, timeout=min(30, _remaining(deadline))) as response:
            data = response.read()
        _remaining(deadline)
        return data
    except urllib.error.HTTPError as error:
        # An error body may also stall or echo credentials.
        error.close()
        raise
    finally:
        if arm:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, signal.SIG_DFL)


def do_handoff(args: argparse.Namespace) -> None:
    """Execute the handoff subcommand."""
    server = args.server.rstrip("/")
    token = _session_token(args)

    # Determine project dir
    project_dir = Path(args.project_dir) if args.project_dir else get_project_dir()

    if args.session_id:
        jsonl_path = project_dir / f"{args.session_id}.jsonl"
        if not jsonl_path.exists():
            print(f"Error: Session file not found: {jsonl_path}", file=sys.stderr)
            sys.exit(1)
    else:
        # Discover and let user pick
        sessions = discover_sessions(project_dir)
        if not sessions:
            print(f"No sessions found in {project_dir}", file=sys.stderr)
            sys.exit(1)

        print(f"Found {len(sessions)} session(s) in {project_dir}:\n")
        for i, s in enumerate(sessions, 1):
            print(f"  {i}. {s['session_id'][:12]}...  {s['preview']}")
        print()

        try:
            choice = input(f"Select session (1-{len(sessions)}): ").strip()
            idx = int(choice) - 1
            if idx < 0 or idx >= len(sessions):
                raise ValueError
        except (ValueError, EOFError, KeyboardInterrupt):
            print("\nAborted.", file=sys.stderr)
            sys.exit(1)

        jsonl_path = sessions[idx]["path"]

    # Build payload
    try:
        payload = build_import_payload(jsonl_path, name=args.name)
    except (OSError, ValueError) as error:
        print(f"Error: Could not read the local session: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    msg_count = len(payload["messages"])
    print(f"Importing session with {msg_count} messages...")

    # POST to server
    url = f"{server}/api/sessions/import"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    req.add_unredirected_header("Authorization", f"Bearer {token}")

    try:
        result = json.loads(_read_response(req, monotonic() + 30).decode("utf-8"))
        if (not isinstance(result, dict) or not isinstance(result.get("id"), str) or not result["id"]
                or not isinstance(result.get("name"), str) or type(result.get("message_count")) is not int
                or result["message_count"] < 0):
            raise ValueError("Invalid import receipt")
    except urllib.error.HTTPError as error:
        print(f"Error: HTTP {error.code}", file=sys.stderr)
        raise SystemExit(1) from None
    except (OSError, http.client.HTTPException, ValueError, RecursionError) as error:
        reason = "Request timed out" if isinstance(error, TimeoutError) else "No valid receipt"
        print(f"Error: {reason}. Import outcome is unknown. Check the server before retrying.", file=sys.stderr)
        raise SystemExit(1) from None
    print(f"Session imported: {result['id']}")
    print(f"  Name: {result['name']}")
    print(f"  Messages: {result['message_count']}")
    print(f"  URL: {server}/sessions/{result['id']}")


def do_pull(args: argparse.Namespace) -> None:
    """Read fixed members completely before publishing a local native transcript."""
    from .harness import get_harness
    from .models import MessageContent, MessageExportPage

    server = args.server.rstrip("/")
    token = _session_token(args)
    session_id = args.session_id

    url = f"{server}/api/sessions/{urllib.parse.quote(session_id, safe='')}/message-export"
    temporary: Path | None = None
    replaced = False
    deadline = monotonic() + _PULL_SECONDS

    def fetch(query: dict[str, str | int] | None = None) -> MessageExportPage:
        request = urllib.request.Request(
            url + ("?" + urllib.parse.urlencode(query) if query else ""),
            method="GET",
        )
        request.add_unredirected_header("Authorization", f"Bearer {token}")
        body = _read_response(request, deadline)
        try:
            return MessageExportPage.model_validate(json.loads(body))
        except (ValueError, TypeError, RecursionError):
            # Validation diagnostics can include credentials or message bodies.
            raise ValueError("Invalid message export response") from None

    try:
        first = fetch()
        snapshot = first.snapshot
        if snapshot.session_id != session_id or (snapshot.expected_count == 0) != (snapshot.max_seq is None):
            raise ValueError("Invalid message export identity or membership")
        harness = get_harness(snapshot.backend)
        codec = harness.transcript_codec
        if codec is None:
            raise ValueError(f"pull isn't supported for the {snapshot.backend.value} harness — it has no on-disk transcript format.")
        claude_session_id = snapshot.claude_session_id
        if not claude_session_id:
            import uuid
            claude_session_id = str(uuid.uuid4())
            print(f"Note: No claude_session_id on server — generated {claude_session_id}")
        if claude_session_id in {".", ".."} or "/" in claude_session_id or "\\" in claude_session_id:
            raise ValueError("Unsafe native session filename")
        working_dir = args.cwd or snapshot.working_dir or str(Path.cwd())
        project_dir = Path(args.project_dir) if args.project_dir else get_project_dir(working_dir)
        out_path = project_dir / f"{claude_session_id}.jsonl"
        count = 0
        verified = False

        def messages() -> Iterator[MessageContent]:
            nonlocal count, verified
            page = first
            last_seq: int | None = None
            while True:
                if page.snapshot != snapshot:
                    raise ValueError("Message export snapshot changed between pages")
                before = count
                for message in page.messages:
                    seq = message.seq
                    if (seq is None or seq < 0 or last_seq is not None and seq <= last_seq
                            or snapshot.max_seq is None or seq > snapshot.max_seq):
                        raise ValueError("Invalid or duplicate message export sequence")
                    count += 1
                    if count > snapshot.expected_count:
                        raise ValueError("Message export exceeds its captured membership")
                    last_seq = seq
                    yield message
                if not page.has_more:
                    if (page.next_after_seq is not None or count != snapshot.expected_count
                            or last_seq != snapshot.max_seq):
                        raise ValueError("Incomplete message export membership")
                    verified = True
                    return
                if (count == before or page.next_after_seq != last_seq
                        or last_seq is None or count >= snapshot.expected_count):
                    raise ValueError("Message export cursor did not advance")
                page = fetch({"snapshot": snapshot.model_dump_json(), "after_seq": last_seq})

        project_dir.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=f".{claude_session_id}.", suffix=".tmp", dir=project_dir)
        temporary = Path(name)
        try:
            stream = os.fdopen(descriptor, "wb")
        except BaseException:
            os.close(descriptor)
            raise
        with stream:
            codec.write_file(str(temporary), messages(), claude_session_id, working_dir)
            if not verified:
                raise ValueError("Transcript codec did not consume the complete export")
            stream.flush()
            os.fsync(stream.fileno())
        _remaining(deadline)
        os.replace(temporary, out_path)
        replaced = True
        sync_directory(project_dir)
    except Exception as error:
        detail = f"HTTP {error.code}" if isinstance(error, urllib.error.HTTPError) else str(error)
        if replaced:
            detail = f"Export replaced the target, but directory synchronization is unconfirmed; the new file may already be active. {detail}"
        print(f"Error: {detail}", file=sys.stderr)
        sys.exit(1)
    finally:
        if temporary is not None and not replaced:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as error:
                print(f"Error: Could not remove temporary export {temporary}: {error}", file=sys.stderr)

    if count == 0:
        print("Warning: Session has no messages.", file=sys.stderr)
    print(f"Pulled session with {count} messages → {out_path}")
    print(f"\nResume with:\n  claude --resume {claude_session_id}")


def do_serve(args: argparse.Namespace) -> None:
    """Execute the serve subcommand (default)."""
    import os
    import subprocess

    # Resolve CLI overrides before checking the managed installation contract.
    if getattr(args, "tunnel", None) is not None:
        os.environ["OCTOPUS_ENABLE_TUNNEL"] = str(args.tunnel).lower()

    from .config import settings
    from .db.schema import UnsupportedMainStorage
    from .service_installation import (
        InstallationError,
        read_service_profile,
        start_with_confirmation,
    )

    try:
        profile = read_service_profile(settings)
        confirm = frozenset(getattr(args, "confirm_app_writers_exited", ()))
        if confirm and getattr(args, "service_process", False):
            raise InstallationError("Use serve --confirm-app-writers-exited once, outside the managed unit")
        if confirm and settings.debug:
            raise InstallationError("Exit confirmation must be supplied to the serving process without reload")
        if getattr(args, "service_process", False) and profile is None:
            raise InstallationError("--service-process requires a configured managed installation")
        if profile is not None and not getattr(args, "service_process", False):
            command = ["systemctl", *(["--user"] if profile.manager == "user" else []), "start", "--", profile.unit]
            if confirm:
                start_with_confirmation(settings, profile, command, confirm)
            else:
                subprocess.run(command, check=True)
            print(f"Using {profile.unit}; readiness: http://127.0.0.1:{profile.port}/ready")
            return
    except (InstallationError, UnsupportedMainStorage, OSError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(78) from error

    dist_index = Path(__file__).resolve().parent.parent / "web" / "dist" / "index.html"
    if not dist_index.exists():
        print(
            "Warning: Built frontend not found (web/dist/index.html).\n"
            "  The API will work, but no UI will be served.\n"
            "  Run `cd web && bun run build` to build the frontend.\n"
        )

    from .main import app, run
    app.state.confirm_app_writers_exited = confirm
    run()


class _CLIParser(argparse.ArgumentParser):
    def parse_args(self, args: Iterable[str] | None = None, namespace=None):
        argv = list(sys.argv[1:] if args is None else args)
        if argv[:1] == ["monitor"]:
            # argparse may mistake a window such as -.5d for a short option.
            # Only -h is a monitor short option. Leave long options intact.
            for i in range(len(argv) - 2, 0, -1):
                value = argv[i + 1]
                if argv[i] == "--since" and value.startswith("-") and not value.startswith("--") and value != "-h":
                    argv[i:i + 2] = ["--since=" + value]
        return super().parse_args(argv, namespace)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = _CLIParser(
        prog="octopus",
        description="Octopus — remote Claude Code controller",
    )
    subparsers = parser.add_subparsers(dest="command")

    review = subparsers.add_parser("review-wiki-delete", help="Inspect a pending delete on a stopped installation")
    review.add_argument("user_id", help="Original account ID")
    review.add_argument("--receipt", type=Path, help="Signed original delete or non-dispatch audit record "
                        "(host public key /etc/octopus/wiki-delete-audit.pub)")

    export_parser = subparsers.add_parser("export-account", help="Export current account data to a portable archive")
    export_parser.add_argument("user_id", help="Original account ID")
    export_parser.add_argument("archive", type=Path, help="New archive path, outside the selected account")
    export_parser.add_argument("--home", type=Path, default=Path.home(), help="Source home layout prefix")
    export_parser.add_argument("--token-file", type=Path, help="Administrator bearer for a running managed source")
    export_parser.add_argument("--wait", type=float, default=1800, help="Seconds to wait for natural source idle")
    export_parser.add_argument("--pause-command", help="Program and arguments to drain/stop external writers")
    export_parser.add_argument("--resume-command", help="Program and arguments to restore those writers")
    import_parser = subparsers.add_parser("import-account", help="Import an account archive into empty data locations")
    import_parser.add_argument("archive", type=Path)
    import_parser.add_argument("--home", type=Path, default=Path.home(), help="Target home layout prefix")

    # serve (default)
    serve_parser = subparsers.add_parser("serve", help="Start the Octopus server")
    serve_parser.add_argument(
        "--confirm-app-writers-exited", action="append", default=[], metavar="APP_ID",
        help="Confirm this App's unobservable writers have stopped. Keep external writers stopped until ready.",
    )
    serve_parser.add_argument(
        "--tunnel",
        action="store_true",
        default=None,
        help="Enable Cloudflare Tunnel for public HTTPS access",
    )
    serve_parser.add_argument(
        "--service-process", action="store_true",
        help="Run the managed server inside its configured systemd unit",
    )

    # handoff
    handoff_parser = subparsers.add_parser(
        "handoff", help="Import a local Claude Code session"
    )
    handoff_parser.add_argument(
        "--session-id",
        help="Claude Code session UUID (skips interactive selection)",
    )
    handoff_parser.add_argument(
        "--project-dir",
        help="Path to Claude Code project directory (default: auto-detect from cwd)",
    )
    handoff_parser.add_argument(
        "--server",
        default="http://localhost:8000",
        help="Octopus server URL (default: http://localhost:8000)",
    )
    handoff_parser.add_argument(
        "--name",
        help="Name for the imported session",
    )

    # pull
    pull_parser = subparsers.add_parser(
        "pull", help="Pull a session from Octopus and write as Claude Code JSONL"
    )
    pull_parser.add_argument(
        "session_id",
        help="Octopus session ID to pull",
    )
    pull_parser.add_argument(
        "--server",
        default="http://localhost:8000",
        help="Octopus server URL (default: http://localhost:8000)",
    )
    for transfer in (handoff_parser, pull_parser):
        auth = transfer.add_mutually_exclusive_group()
        auth.add_argument("--token-file", type=Path, help="Private file containing the Octopus auth token (mode 600)")
        auth.add_argument("--token", help="Explicit auth token (visible in process arguments)")
    pull_parser.add_argument(
        "--project-dir",
        help="Path to Claude Code project directory (default: auto-detect from working_dir)",
    )
    pull_parser.add_argument(
        "--cwd",
        help="Override the working directory stored in the session",
    )

    monitor_parser = subparsers.add_parser(
        "monitor",
        help="Read what the server has recorded about itself",
        description=(
            "Canned reports over octopus-metrics.db. The data is plain SQLite, "
            "so anything not listed here is a sqlite3 query away."
        ),
    )
    monitor_parser.add_argument(
        "report",
        nargs="?",
        default="overview",
        help=("overview (default), turns, antigravity_attempts, codex, codex_turns, codex_runs, codex_retirement, "
              "codex_native_usage, codex_steers, codex_anomalies, errors, connectors, schedules, resources, http"),
    )
    monitor_parser.add_argument(
        "--since",
        default="7d",
        metavar="WINDOW",
        help="How far back to look: 30m, 24h, 7d (default 7d)",
    )

    return parser


def do_monitor(args) -> None:
    """Print one report as an aligned table.

    Formatting lives here rather than in `monitor/query.py` so the same
    functions serve the API without carrying presentation with them.
    """
    import asyncio
    import sqlite3

    from .config import settings
    from .db.schema import UnsupportedMainStorage
    from .monitor import query, read_snapshot
    from .monitor.files import installed_metrics_path

    async def run() -> int:
        try:
            metrics_path = installed_metrics_path(settings)
        except (OSError, ValueError, UnsupportedMainStorage, sqlite3.Error) as error:
            print(f"Metrics unavailable: {error}")
            return 1
        if not metrics_path.exists():
            print(f"No metrics file yet at {settings.metrics_db_path}.")
            print("It is created when the server starts; give it a few minutes of traffic.")
            return 1
        try:
            async with read_snapshot(metrics_path, settings.metrics_retention_days) as snapshot:
                conn = snapshot.conn
                if args.report == "overview":
                    data = await query.overview(conn, args.since)
                    print(f"Octopus — last {data['window']}\n")
                    _table("event samples", data["counts"])
                    _table("connectors — logical resource requests", data["connectors"])
                    _table("turns", data["turns"])
                    _table("Codex effective output TPS (including reasoning)", data["codex"])
                    _table("top error event samples", data["errors"])
                    _table("resources", data["resources"])
                    return 0
                fn = query.REPORTS.get(args.report)
                if fn is None:
                    print(f"Unknown report {args.report!r}.")
                    print("Available: overview, " + ", ".join(sorted(query.REPORTS)))
                    return 2
                window, _ = query.report_window(args.since)
                rows = await fn(conn, window)
                print(f"{args.report} — last {window}\n")
                _table("connectors — logical resource requests" if args.report == "connectors" else args.report, rows)
                return 0
        except (OSError, ValueError, sqlite3.Error) as error:
            print(f"Metrics unavailable: {error}")
            return 1

    raise SystemExit(asyncio.run(run()))


def _table(title: str, rows) -> None:
    """Minimal aligned table. Empty is stated rather than shown as blank, so
    "nothing recorded" never reads as "nothing wrong"."""
    if not rows:
        print(f"  {title}: (nothing recorded in this window)\n")
        return
    cols = list(rows[0].keys())
    widths = {
        c: max(len(str(c)), *(len(_fmt(r.get(c))) for r in rows)) for c in cols
    }
    print(f"  {title}")
    print("    " + "  ".join(str(c).ljust(widths[c]) for c in cols))
    print("    " + "  ".join("-" * widths[c] for c in cols))
    for r in rows:
        print("    " + "  ".join(_fmt(r.get(c)).ljust(widths[c]) for c in cols))
    print()


def _fmt(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:,.1f}"
    if isinstance(v, int):
        return f"{v:,}"
    return str(v)


def do_portability(args: argparse.Namespace) -> None:
    """Thin local adapter; domain operations own all package and restore rules."""
    import shlex
    import sqlite3
    import subprocess
    import zipfile
    from contextlib import contextmanager

    from .config import settings
    from .portability import export_account, import_account
    from .portability_lifecycle import managed_source

    try:
        if args.command == "import-account":
            config = import_account(args.archive, home=args.home)
            result = {"imported": True, "environment": config.db_path + ".import.env"}
        else:
            if bool(args.pause_command) != bool(args.resume_command):
                raise ValueError("External writer pause and resume commands must be supplied together")
            if args.wait < 0:
                raise ValueError("Wait must not be negative")
            token = args.token_file.read_text().strip() if args.token_file else ""

            @contextmanager
            def source_lifecycle():
                external_touched = False
                try:
                    if args.pause_command:
                        external_touched = True
                        subprocess.run(shlex.split(args.pause_command), check=True)
                    with managed_source(settings, token=token, timeout=args.wait):
                        yield
                finally:
                    if external_touched:
                        subprocess.run(shlex.split(args.resume_command), check=True)

            result = export_account(settings, args.user_id, args.archive, home=args.home, pause=source_lifecycle())
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, RuntimeError, sqlite3.Error, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        print(f"Account migration failed: {error}", file=sys.stderr)
        raise SystemExit(1) from error


def main() -> None:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args()

    if args.command is None or args.command == "serve":
        do_serve(args)
    elif args.command == "handoff":
        do_handoff(args)
    elif args.command == "pull":
        do_pull(args)
    elif args.command == "monitor":
        do_monitor(args)
    elif args.command in {"export-account", "import-account"}:
        do_portability(args)
    elif args.command == "review-wiki-delete":
        import sqlite3

        from .wiki.store import WikiError
        from .wiki.trash_review import reconcile

        try:
            print(json.dumps(reconcile(args.user_id, args.receipt), ensure_ascii=False))
        except (OSError, ValueError, RuntimeError, WikiError, sqlite3.Error) as error:
            parser.error(str(error))
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
