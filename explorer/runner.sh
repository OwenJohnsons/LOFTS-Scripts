#!/bin/bash
# Start this user's LOFTS explorer job runner (runner.py), detached. Only one runner per user runs: a second start
# exits at once, so this can sit in ~/.ssh/rc (runs on every SSH login):
#   /datax2/projects/LOFTS/explorer/runner.sh >/dev/null 2>&1
# Uses the python and the state_dir / lofts_root of the station's site file (site.json next to this script, or $LOFTS_SITE).
here=$(cd "$(dirname "$0")" && pwd)
site=${LOFTS_SITE:-$here/site.json}
py=$(sed -n 's/^ *"python": *"\([^"]*\)".*/\1/p' "$site" | head -1); py=${py:-python3}
read -r state root < <("$py" -c "import json,sys;c=json.load(open(sys.argv[1]));r=c['lofts_root'];print(c.get('state_dir') or r+'/explorer', r)" "$site")
[[ -n "$state" ]] || { echo "cannot read $site"; exit 1; }
setsid nohup "$py" "$here/runner.py" "$state" "$root" >/dev/null 2>&1 < /dev/null &
echo "runner for $(id -un) started (or already running): $state/jobs/runners/$(id -un)"
