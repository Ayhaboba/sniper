#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
py=python3
if [[ -x .venv/bin/python ]]; then py=.venv/bin/python; fi
if [[ ${1:-} == live || ${1:-} == compare ]] && ! "$py" -c 'from websockets.asyncio.client import connect' 2>/dev/null; then
    if [[ ! -x .venv/bin/python ]]; then python3 -m venv .venv; fi
    py=.venv/bin/python
    "$py" -m pip install -r requirements.txt
fi
exec "$py" -m sniper "$@"
