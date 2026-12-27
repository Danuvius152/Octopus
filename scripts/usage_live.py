"""Run one opt-in Usage browser story with a private home and an audited proxy."""

import argparse
import os
from pathlib import Path
from typing import Any

from scripts import codex_live
from scripts.backend_inputs import metadata_identity
from scripts.check_runner import (
    Interrupted,
    atomic_json,
    live_path,
    validate_evidence_directory,
)


def run(provider: str, output: Path) -> int:
    if provider == "antigravity-cli":
        material = Path(".gemini/antigravity-cli/antigravity-oauth-token")
        source = Path.home() / material
    elif provider == "claude-code":
        material = Path(".claude/settings.json")
        source = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "settings.json"
    else:
        raise ValueError("Use scripts/codex_live.py for Codex")
    source = source.expanduser().resolve(strict=True)
    if not source.is_file():
        raise ValueError("Select a regular login file")
    before = metadata_identity(source)
    output = output.resolve()
    validate_evidence_directory(codex_live.ROOT, output)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    report = output / "browser.json"
    result: dict[str, Any] = {"provider": provider, "passed": False, "execution": {}, "exit_code": None}
    proxy = None
    upstream = os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")
    try:
        with (codex_live.live_runtime(result) as root,
              codex_live.proxy_server(upstream, output / "network.jsonl") as proxy):
            home = root / "home"
            target = home / material
            target.parent.mkdir(parents=True)
            env = {k: os.environ[k] for k in (
                "LANG", "OCTOPUS_TARGETED_CHECK_DIR", "PLAYWRIGHT_HOST_PLATFORM_OVERRIDE",
            ) if k in os.environ}
            env.update(
                PATH=live_path(), HOME=str(home), TMPDIR=str(root), OCTOPUS_ENV_FILE=str(root / "empty.env"),
                PLAYWRIGHT_BROWSERS_PATH=os.getenv("PLAYWRIGHT_BROWSERS_PATH") or str(Path.home() / ".cache/ms-playwright"),
                PLAYWRIGHT_JSON_OUTPUT_FILE=str(report), OCTOPUS_E2E_USAGE_PROVIDER=provider,
                OCTOPUS_E2E_LIVE_RUNTIME=str(root),
            )
            if provider == "claude-code":
                env["CLAUDE_CONFIG_DIR"] = str(target.parent)
            codex_live.set_proxy_environment(env, proxy)
            observation = result["execution"]["browser"] = {}
            with codex_live.observe_dispatch(proxy, observation):
                result["exit_code"] = codex_live.execute([
                    "bwrap", "--die-with-parent", "--bind", "/", "/", "--dev", "/dev",
                    "--ro-bind", str(source), str(target), "--", "bun", "run", "test:e2e:llm",
                    "provider-usage.spec.ts", "--reporter=line,json",
                ], env=env, cwd=codex_live.ROOT / "web", log=output / "browser.log", proxy=proxy)
        audit = proxy.summary()
        result["passed"] = bool(result["exit_code"] == 0 and proxy.audit_digest() and audit["tunnels"]
                                and not any(audit[k] for k in ("errors", "unsettled", "authentication_attempts", "stop_reason"))
                                and report.is_file() and codex_live.accepted(codex_live.browser_summary(report)))
    except Interrupted as error:
        result["interrupted"] = error.signum
        return 128 + error.signum
    except Exception as error:
        result["error"] = type(error).__name__
    finally:
        if proxy is not None:
            result["network"] = proxy.summary()
        try:
            result["login_unchanged"] = before == metadata_identity(source)
        except OSError:
            result["login_unchanged"] = False
        if not result["login_unchanged"]:
            result["passed"] = False
        atomic_json(output / "result.json", result)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=["antigravity-cli", "claude-code"])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raise SystemExit(run(args.provider, args.output))
