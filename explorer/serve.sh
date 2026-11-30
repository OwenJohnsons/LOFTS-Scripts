#!/bin/bash
# Start the LOFTS explorer for this station on 127.0.0.1:${1:-8765} (log: explorer/server.log)
cd "$(dirname "$0")"
PY=${PYTHON:-/home/owen/.conda/envs/IATP38/bin/python}
[ -x "$PY" ] || PY=$(command -v python3)
"$PY" -c 'import numpy' 2>/dev/null || { echo "need a python with numpy (set PYTHON=/path/to/python)"; exit 1; }
nohup setsid nice -n 10 "$PY" -I server.py --port "${1:-8765}" >> server.log 2>&1 < /dev/null &
echo "started pid $! on http://127.0.0.1:${1:-8765}/ ($(grep -o '"station": *"[A-Z0-9]*"' site.json))"
