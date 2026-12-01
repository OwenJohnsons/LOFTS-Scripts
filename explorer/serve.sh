#!/bin/bash
# Start the LOFTS explorer on 127.0.0.1:<port>.
# Usage: serve.sh [port] [STATION]      (port default: "port" in the site file, else 8765)
#   STATION (IE613, SE607) selects site.<STATION>.json next to this script; without it site.json
#   (a per-machine symlink, not in git) is used. Log: <state_dir>/server.log (state_dir from the site file,
#   default <lofts_root>/explorer), so the code directory can be a plain git checkout.
cd "$(dirname "$(readlink -f "$0")")"
port=${1:-}
[[ -n "${2:-}" ]] && export LOFTS_SITE=site.$2.json
site=${LOFTS_SITE:-site.json}
[[ -f "$site" ]] || { echo "no $site: pass the station (serve.sh $port IE613) or 'ln -s site.<STATION>.json site.json'"; exit 1; }
read -r cfgpy state cfgport < <(python3 -c 'import json,sys; c=json.load(open(sys.argv[1])); print(c.get("python") or "-", c.get("state_dir") or c["lofts_root"]+"/explorer", c.get("port", 8765))' "$site")
port=${port:-$cfgport}
mkdir -p "$state" || exit 1
PY=${PYTHON:-$cfgpy}
[[ -x "$PY" ]] || PY=$(command -v python3)
"$PY" -c 'import numpy' 2>/dev/null || { echo "need a python with numpy (set PYTHON=/path/to/python or \"python\" in $site)"; exit 1; }
nohup setsid nice -n 10 "$PY" -I server.py --port "$port" >> "$state/server.log" 2>&1 < /dev/null &
echo "started pid $! on http://127.0.0.1:$port/ ($(grep -o '"station": *"[A-Z0-9]*"' "$site"), code $PWD, state $state, python $PY)"
