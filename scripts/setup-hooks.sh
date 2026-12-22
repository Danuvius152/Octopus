#!/bin/bash
# Install the lefthook git hooks for this repo. Idempotent.
#
# Usage: ./scripts/setup-hooks.sh

set -euo pipefail

CDPATH="" cd -- "$(dirname "$0")/.."
. ./scripts/toolchain-env.sh

if [ "${1:-}" = "--check" ]; then
  hook="$(git rev-parse --git-path hooks/pre-commit)"
  if [ ! -x "$hook" ] || ! command -v lefthook >/dev/null 2>&1 || ! lefthook check-install; then
    echo "Pre-commit hook is missing. Run ./scripts/setup-hooks.sh" >&2
    exit 1
  fi
  echo "Lefthook pre-commit hook is installed"
  exit 0
fi

if ! command -v lefthook >/dev/null 2>&1; then
  echo "lefthook not on PATH. Install with one of:"
  echo "  brew install lefthook"
  echo "  npm install -g lefthook"
  echo "  go install github.com/evilmartians/lefthook@latest"
  exit 1
fi

lefthook install
test -x "$(git rev-parse --git-path hooks/pre-commit)"

echo "Hooks installed. From now on, commits will run:"
echo "  - eslint + typecheck (tsc -b)   (for selected frontend inputs)"
echo "  - Vitest with automatic worktree coverage reuse   (for staged project inputs)"
echo "  - ruff + mypy + architecture advice   (for selected Python inputs)"
echo "  - hermetic pytest with automatic worktree coverage reuse   (for staged backend inputs)"
echo "  - OpenAPI drift check        (when server package, generator inputs, or contracts.ts change)"
echo "  - docs index check         (when contracts, plans or their index change)"
echo
echo "During implementation, run focused checks; code commits require full checks (AGENTS.md)."
echo "For the full commit/integration checks, including the hermetic backend suite:"
echo "  ./scripts/check.sh            (add --e2e for Playwright)"
