#!/bin/bash
set -euo pipefail

if (( $# == 1 )) && [[ "$1" == -h || "$1" == --help ]]; then
  echo "Usage: $0"
  exit 0
fi
if (( $# != 0 )); then
  echo 'Set OpenAPI generator options in scripts/generate-contracts.sh.' >&2
  exit 2
fi

root="$(CDPATH="" cd -- "$(dirname "$0")/.." && pwd)"
source_root="${OCTOPUS_CONTRACTS_SOURCE:-$root}"
. "$source_root/scripts/toolchain-env.sh"
# Checks supply their source and toolchain separately from the publication path.
toolchain="${OCTOPUS_CONTRACTS_TOOLCHAIN:-$root}"
output="${OCTOPUS_CONTRACTS_OUTPUT:-$root/web/src/api/contracts.ts}"

tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT

# Run in an empty directory so the FastAPI schema is the generator's only input.
(
  CDPATH="" cd -- "$tmp"
  "$toolchain/.venv/bin/python" -B "$source_root/scripts/dump-openapi.py" --typescript |
    "$toolchain/web/node_modules/.bin/openapi-typescript" > contracts.ts
)
mv -- "$tmp/contracts.ts" "$output"
