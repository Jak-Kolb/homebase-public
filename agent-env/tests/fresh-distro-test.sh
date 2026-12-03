#!/usr/bin/env bash
# Run as root on a disposable Ubuntu systemd VM with nftables, sudo and Python 3.11+.
# Supply a reviewed config with an existing owner and unused agent/proxy IDs.
set -euo pipefail
[[ $EUID == 0 && $# == 1 && -f $1 ]] || { echo "usage (root): $0 CONFIG" >&2; exit 2; }
kit=$(cd "$(dirname "$0")/.." && pwd)
state=/var/lib/homebase-agents/state.json
[[ ! -e $state ]] || { echo "existing agent kit installation" >&2; exit 1; }
python3 "$kit/agentenv.py" preflight
"$kit/setup.sh" --config "$1" --dry-run
[[ ! -e $state ]]
trap '"$kit/rollback.sh"' EXIT
"$kit/setup.sh" --config "$1" --apply
python3 "$kit/agentenv.py" verify --config "$1"
"$kit/confirm"
"$kit/rollback.sh"
trap - EXIT
[[ ! -e $state && ! -e /etc/sudoers.d/homebase-agents ]]
if systemctl is-active --quiet homebase-egress-proxy.service; then exit 1; fi
echo "Install, verify and rollback passed."
