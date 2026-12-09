"""Git paths used by OpenAPI generation and its pre-commit trigger."""

import subprocess
import sys

# The dump imports the FastAPI app and its models. Keep their whole package,
# including data files, together with the generator and its toolchain inputs.
SNAPSHOT_PATHS = (
    "server",
    "scripts/dump-openapi.py",
    "scripts/generate-contracts.sh",
    "scripts/pytest_worker/sitecustomize.py",
    "scripts/toolchain-env.sh",
    "pyproject.toml",
    "constraints-python.txt",
    "constraints-wiki.txt",
    "web/package.json",
    "web/bun.lock",
    "web/bunfig.toml",
    "web/src/api/contracts.ts",
)
HOOK_PATHS = (*SNAPSHOT_PATHS, "lefthook.yml", "scripts/check-contracts.sh", "scripts/contract_inputs.py",
              "scripts/snapshot-contract-source.py", "scripts/staged_source.py")


if __name__ == "__main__":
    # Include both sides of a rename through Git's removal/addition view.
    sys.exit(subprocess.call(["git", "diff", "--cached", "--quiet", "--no-renames", "--", *HOOK_PATHS]))
