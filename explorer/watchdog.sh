#!/bin/bash
# Keep the LOFTS explorer served: run from cron every 5 min and at boot (see install_watchdog.sh).
# Usage: watchdog.sh [port] [STATION] [--boot] [--loop]     (STATION as for serve.sh)
#   --loop: stay running and repeat the check every 5 min (for machines where cron cannot be used, e.g. the
#           diskless BL nodes whose root image is read-only); only one loop per state_dir runs.
#   * the server answers /api/site on 127.0.0.1:<port>      -> nothing to do
#   * no explorer server.py running (from this directory)    -> start it with serve.sh
#   * one is running but has not answered 3 tries x 20 s     -> stop it (TERM, then KILL), start a new one
#   --boot waits (up to 10 min) for the data disks in the site file to be mounted before starting.
# Every action is logged to <state_dir>/watchdog.log; "OK" checks are not logged.
# Queued explorer jobs run in their own sessions, so a restart does not stop them (the queue recovers them).
cd "$(dirname "$(readlink -f "$0")")" || exit 1
port=""; st=""; boot=""; loop=""
for a in "$@"; do case $a in --boot) boot=1;; --loop) loop=1;; [0-9]*) port=$a;; *) st=$a;; esac; done
here=$PWD
site=site.json; [[ -n "$st" ]] && site=site.$st.json
read -r disks state cfgport < <(python3 -c 'import json,sys; c=json.load(open(sys.argv[1])); print(",".join(c.get("disks",[])) or "-", c.get("state_dir") or c["lofts_root"]+"/explorer", c.get("port", 8765))' "$site") || exit 1
port=${port:-$cfgport}                                          # default: "port" in the site file
mkdir -p "$state"; log=$state/watchdog.log
say() { echo "$(date -u +%FT%TZ) $*" >> "$log"; }
if [[ -n "$loop" ]]; then
  exec 8> "$state/.watchdog_loop.lock"; flock -n 8 || { echo "a watchdog loop is already running for $state"; exit 0; }
  say "watchdog loop started (pid $$, port $port${st:+, $st}, every 5 min)"
  first=${boot:+--boot}
  while true; do "$0" "$port" $st $first 8>&-; first=""; sleep 300 8>&-; done
fi
exec 9> "$state/.watchdog.lock"; flock -n 9 || exit 0         # one watchdog at a time
export PATH=/usr/local/bin:/usr/bin:/bin:$PATH                 # cron's PATH is minimal (singularity, convert, ps)

alive() { curl -s -m 20 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$port/api/site" | grep -q '^200$'; }
ours() {   # PIDs of explorer server.py processes on this port started from this directory
  for p in $(pgrep -f "server.py --port $port\$"); do
    [[ "$(readlink -f /proc/$p/cwd 2>/dev/null)" == "$here" ]] && echo "$p"
  done
}

if [[ -n "$boot" ]]; then
  disks=${disks//,/ }; [[ "$disks" == - ]] && disks=""
  for i in $(seq 60); do
    ok=1; for d in $disks; do mountpoint -q "$d" || ok=0; done
    [[ $ok == 1 ]] && break; sleep 10
  done
  [[ $ok == 1 ]] || say "boot: disks ($disks) not all mounted after 10 min; trying anyway"
fi

alive && exit 0
pids=$(ours)
if [[ -n "$pids" ]]; then
  for i in 1 2; do sleep 20; alive && exit 0; done
  say "server pid(s) $pids running but not answering on port $port for ~1 min: restarting"
  kill $pids 2>/dev/null; sleep 10
  for p in $pids; do kill -0 "$p" 2>/dev/null && kill -9 "$p"; done
else
  say "no explorer server on port $port${boot:+ (boot)}: starting"
fi
./serve.sh "$port" $st >> "$log" 2>&1 9>&-      # 9>&-: the server must not inherit the lock
for i in $(seq 12); do sleep 5; alive && { say "server answering on port $port"; exit 0; }; done
say "WARNING: started but not answering on port $port after 60 s (see server.log)"
exit 1
