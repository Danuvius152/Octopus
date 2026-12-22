#!/bin/bash
# Compare generated types in the checkout or in the exact staged source snapshot.
set -euo pipefail

mode="worktree"
if (( $# > 1 )); then
  echo "Usage: $0 [--staged]" >&2
  exit 2
elif (( $# == 1 )); then
  case "$1" in
    -h|--help)
      echo "Usage: $0 [--staged]"
      exit 0
      ;;
    --staged)
      mode="staged"
      ;;
    *)
      echo "Unknown argument: $1" >&2
      echo "Usage: $0 [--staged]" >&2
      exit 2
      ;;
  esac
fi

CDPATH="" cd -- "$(dirname "$0")/.."
root="$PWD"
. ./scripts/toolchain-env.sh

tmp="$(mktemp -d)"
tmp="$(CDPATH="" cd -- "$tmp" && pwd -P)"
trap 'rm -rf -- "$tmp"' EXIT

source_root="$root"
if [[ "$mode" == staged ]]; then
  source_root="$tmp/source"
  .venv/bin/python -B scripts/snapshot-contract-source.py "$source_root"
fi

contract="web/src/api/contracts.ts"
expected="$source_root/$contract"
if [[ ! -f "$expected" || -L "$expected" ]]; then
  echo "$contract is missing or is not a regular file. Regenerate it and include it with the schema changes." >&2
  exit 1
fi
manifest="$source_root/web/package.json"
if [[ ! -f "$manifest" || -L "$manifest" ]]; then
  echo "web/package.json is missing or is not a regular file." >&2
  exit 1
fi

command_root="$source_root"
if [[ "$mode" == staged ]]; then
  # Keep the old bytes and leave the publication path empty for this run.
  mv -- "$expected" "$tmp/expected.ts"
  expected="$tmp/expected.ts"
else
  # Isolate the Bun command's publication path while Python reads the working tree.
  command_root="$tmp/command"
  mkdir -p "$command_root/scripts" "$command_root/web/src/api"
  ln -s -- "$root/scripts/generate-contracts.sh" "$command_root/scripts/generate-contracts.sh"
  for input in package.json bun.lock bunfig.toml; do
    if [[ -f "$root/web/$input" ]]; then
      ln -s -- "$root/web/$input" "$command_root/web/$input"
    fi
  done
fi

(
  CDPATH="" cd -- "$command_root/web"
  unset OCTOPUS_CONTRACTS_OUTPUT
  TMPDIR="$tmp" OCTOPUS_CONTRACTS_SOURCE="$source_root" OCTOPUS_CONTRACTS_TOOLCHAIN="$root" \
    bun run generate:contracts
)
generated="$command_root/$contract"
if [[ ! -f "$generated" || -L "$generated" ]]; then
  echo "generate:contracts did not produce a regular $contract file." >&2
  exit 1
fi

if cmp -s "$expected" "$generated"; then
  echo "contracts.ts is in sync with the OpenAPI schema"
  exit 0
fi

cat >&2 <<'MSG'
contracts.ts is STALE. Regenerate it with 'cd web && bun run generate:contracts'.
When committing, stage the generated types along with the schema inputs.
MSG
diff -u --label "$contract" --label "freshly generated $contract" "$expected" "$generated" | head -n 40 >&2 || true
exit 1
