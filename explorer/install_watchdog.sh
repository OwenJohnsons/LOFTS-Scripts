#!/bin/bash
# Keep the explorer served: check every 5 min and start it after a reboot.
#   1. tries this user's crontab (*/5 check + @reboot);
#   2. if crontab cannot be written (diskless BL nodes: read-only root image), starts the watchdog as a background
#      loop instead (survives logout, NOT a reboot) and prints the one line an admin must add for boot start.
# Idempotent. Usage: install_watchdog.sh STATION [port]      e.g. install_watchdog.sh SE607
#                    install_watchdog.sh --remove             (crontab lines and running loop)
set -u
here=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
keep=$(crontab -l 2>/dev/null | grep -vF "$here/watchdog.sh" || true)
if [[ "${1:-}" == "--remove" ]]; then
  printf '%s\n' "$keep" | sed '/^$/d' | crontab - 2>/dev/null && echo "removed watchdog lines from crontab"
  pkill -f "^/bin/bash $here/watchdog.sh .*--loop" && echo "stopped watchdog loop"; exit 0
fi
st=${1:?station, e.g. IE613 or SE607}; port=${2:-}   # empty: watchdog uses "port" from the site file
[[ -f "$here/site.$st.json" ]] || { echo "no $here/site.$st.json"; exit 1; }
if { printf '%s\n' "$keep" | sed '/^$/d'
     echo "*/5 * * * * $here/watchdog.sh ${port:+$port }$st >/dev/null 2>&1"
     echo "@reboot $here/watchdog.sh ${port:+$port }$st --boot >/dev/null 2>&1"; } | crontab - 2>/dev/null; then
  echo "installed in crontab:"; crontab -l | grep -F "$here/watchdog.sh"; exit 0
fi
echo "crontab not writable here ($(findmnt -no OPTIONS -T /var/spool/cron | cut -d, -f1) root image): using a background loop"
nohup setsid /bin/bash "$here/watchdog.sh" ${port:+"$port"} "$st" --loop >/dev/null 2>&1 < /dev/null &
sleep 2; pgrep -af "^/bin/bash $here/watchdog.sh .*--loop"
cat <<MSG

The loop checks every 5 min but does not survive a reboot. For start at boot an admin (root) must add, e.g.
in /etc/cron.d/lofts-explorer of this node's root image:
  @reboot $(id -un) $here/watchdog.sh ${port:+$port }$st --boot --loop
(or run: sudo loginctl enable-linger $(id -un), then a systemd --user service can do the same).
MSG
