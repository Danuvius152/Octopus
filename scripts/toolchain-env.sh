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
if [ -d "$HOME/.nvm/versions/node" ]; then
  octopus_node_version=$(ls "$HOME/.nvm/versions/node" | sort -V | tail -1)
  octopus_toolchain_path="$HOME/.nvm/versions/node/$octopus_node_version/bin:$octopus_toolchain_path"
  unset octopus_node_version
fi
case "$PATH" in
  "$octopus_toolchain_path"|"$octopus_toolchain_path":*) ;;
  *) export PATH="$octopus_toolchain_path:$PATH" ;;
esac
unset octopus_toolchain_path
