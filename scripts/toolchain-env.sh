#!/bin/sh
# Sourced by checks and Git hooks, including GUI/noninteractive Git callers.
# When Git launches a hook it prepends its internal helper directory. Use
# the same published tool entry points from a hook and a manual check.
case "${0##*/}" in
  pre-commit)
    # The backend check compares the real worktree against the active index.
    # Keep Lefthook from hiding unstaged hunks before its jobs run.
    set -- --no-stage-fixed "$@"
    ;;
esac
if [ "${GIT_PREFIX+x}" ] && [ -n "${GIT_EXEC_PATH:-}" ]; then
  case "$PATH" in
    "$GIT_EXEC_PATH":*) export PATH="${PATH#*:}" ;;
  esac
fi

octopus_toolchain_path="$HOME/.local/bin"
octopus_nvm_dir="$HOME/.nvm/versions/node"
if [ -d "$octopus_nvm_dir" ]; then
  if [ ! -r "$octopus_nvm_dir" ] || [ ! -x "$octopus_nvm_dir" ]; then
    printf 'toolchain-env.sh: warning: %s is not readable or searchable; skipping nvm node PATH setup\n' "$octopus_nvm_dir" >&2
  else
    octopus_node_bin=""
    for octopus_node_entry in "$octopus_nvm_dir"/*; do
      if [ -d "$octopus_node_entry/bin" ]; then
        octopus_node_bin="${octopus_node_bin}${octopus_node_bin:+
}${octopus_node_entry##*/}"
      fi
    done
    if [ -n "$octopus_node_bin" ]; then
      octopus_node_version=$(printf '%s\n' "$octopus_node_bin" | sort -V | tail -n 1)
      octopus_toolchain_path="$octopus_nvm_dir/$octopus_node_version/bin:$octopus_toolchain_path"
      unset octopus_node_version
    else
      printf 'toolchain-env.sh: warning: no Node.js installation found in %s; skipping nvm node PATH setup\n' "$octopus_nvm_dir" >&2
    fi
    unset octopus_node_bin octopus_node_entry
  fi
fi
unset octopus_nvm_dir
case "$PATH" in
  "$octopus_toolchain_path"|"$octopus_toolchain_path":*) ;;
  *) export PATH="$octopus_toolchain_path:$PATH" ;;
esac
unset octopus_toolchain_path
