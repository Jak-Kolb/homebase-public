#!/usr/bin/env bash
# agent-env setup (experimental): sudo ./agent-env/setup.sh --config FILE [--apply]
# Without --apply it only prints every change (a dry run). With --apply it makes them and rolls them
# back on its own after 2 minutes unless you run: sudo ./agent-env/confirm
set -euo pipefail
here=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
cmd=plan
args=()
for a in "$@"; do
  case $a in
    --apply) cmd=apply ;;
    --dry-run) cmd=plan ;;
    *) args+=("$a") ;;
  esac
done
exec python3 "$here/agentenv.py" "$cmd" "${args[@]}"
