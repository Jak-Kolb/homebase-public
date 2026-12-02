#!/usr/bin/env bash
# Undo the last agent-env apply.
exec python3 "$(cd "$(dirname "$(readlink -f "$0")")" && pwd)/agentenv.py" rollback
