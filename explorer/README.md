# LOFTS explorer

Localhost web viewer for the LOFTS survey: scan table with SIMBAD/SDSS fields, ATNF pulsars, waterfall
plots, disk-usage pies, active jobs/history, and queued PRESTO folds, voltage generation, and windows that queue BLISS, turboSETI,
TransientX and SPANDAK runs. One server runs per station (IE613, SE607); the browser joins them.

## One code base, one config file per station

Everything station-specific lives in `site.<STATION>.json` (`site.IE613.json`, `site.SE607.json`).
The station is passed to `serve.sh`/`watchdog.sh`/`install_watchdog.sh` (or `site.json`, a per-machine
symlink not in git); the code itself is identical at both stations. New features must follow this rule: no host paths in code, put them in the site file with
the IE613 value as the default, and gate a job kind with `<kind>_enabled` (+ an optional reason).

Keys read from the site file (besides station names and data roots): `python`, `disks` (also the
singularity bind list, `$LOFTS_BIND`), `presto_container`, `presto_ld_library_path`, `transientx_container`,
`bliss_container`, `bliss_device`, `turboseti_gpu` (needs cupy in the site python: IE613 has cupy-cuda110 12.3.0 for its CUDA 11.0 toolkit; runs turboSETI `-g y -S n`, double precision as in the earlier study), `barycentre_exe`, `bary_site`, `udp_host`, `peers`, `state_dir`, `raid_prom` (RAID status file for the drive-health grid, default /var/run/prometheus/megacli.prom), `*_enabled`,
`voltage_gpus` ("all", the default, or a list of nvidia-smi GPU indices that filterbank-generation jobs may use; the queue runs one job per
free GPU, pinned with CUDA_VISIBLE_DEVICES=<GPU UUID>), `voltage_max_parallel` (cap on jobs at once, default the number of GPUs),
`voltage_min_free_tb` (free space needed per running job plus the new one), `project_fil_roots` (other projects' filterbanks to list,
read-only: `[{"root": "/datax2/projects", "exclude": ["LOFTS"], "tags": {"dual-site-seti": "2023_paper"}}]`; each subdirectory's
rows get kind = its tag or its name, and no runs).

Each queue job runs in its own detached tmux session, `lofts-<job id>`, owned by the account that runs it (`tmux ls`,
`tmux attach -t lofts-<job id>`; Active jobs shows the name). Output also goes to the job log, as before; the session
closes when the job ends. Site key `job_tmux: false` goes back to plain background processes. The job's environment is
passed in a mode-600 file that the job deletes on start (tmux 2.1 has no new-session -e), never on a command line.

Jobs run as the person who launched them. The server knows who sent a request (the SSH tunnel's socket belongs to that
user) and schedules the job (queue order, GPU, disk gate). Jobs of the server's own account run directly; anyone else's
are handed to that user's job runner (runner.py, started with `runner.sh`, e.g. from ~/.ssh/rc), which runs them as
that user: requests in <state_dir>/jobs/requests/<user>/ (written only by the server), heartbeat, pid files and logs in
<state_dir>/jobs/runners/<user>/. A job waits while its user's runner is not running. The runner only runs the
explorer job scripts (under the explorer code dir, LOFTS-Scripts/ or partial-lanes/). Other users need write
access to the output directories.

Batch: "Queue all unprocessed voltages…" (Active jobs) asks each connected station for a dry run (`POST /api/run/batch
{kind: voltage, dry: true}`: what would be queued, what is already queued/done, and why the rest cannot run), then queues on confirmation.

## Deploy / update a station (code from git, data outside it)

The code runs straight from a checkout of LOFTS-Scripts (`explorer/`); runtime data (cache, plots, job
queue and logs, server/watchdog logs) goes to `state_dir` from the site file (default `<lofts_root>/explorer`),
so `git pull` never touches it.

1. First time: `git clone https://github.com/OwenJohnsons/LOFTS-Scripts.git` into `<lofts_root>` (or use the
   existing clone), `cd LOFTS-Scripts/explorer`.
   Update later: `git pull` there, then restart the server (`pkill -f 'server.py --port'`; the watchdog
   starts it again within 5 min, or run `./watchdog.sh SE607` to do it now). Queued jobs survive a restart.
2. `python3 check_site.py site.SE607.json`: lists every path/tool/module the site file needs and which job
   kinds are ready. Fix, or disable, anything flagged `NOT ready` for an enabled kind.
3. `./install_watchdog.sh SE607`: checks every 5 min that the server answers and (re)starts it if not
   (also restarts a server that hangs). Uses cron where the crontab is writable (with `@reboot`); on the
   diskless BL nodes the root image is read-only, so it runs a background loop instead and prints the one
   line an admin must add for start at boot. Log: `<state_dir>/watchdog.log`.
4. Ports: `"port"` in the site file (8080 at both stations). Laptop `~/.ssh/config`: IE613 host
   `LocalForward 8080 127.0.0.1:8080`, SE607 host `LocalForward 8081 127.0.0.1:8080`; open http://localhost:8080.
   (`peers` in each site file is the OTHER station's URL as seen from the laptop.) With both tunnels up, IE613 keeps a copy of
   SE607's rows (`cache/peers/SE607.json`).

What the server does: walks `voltage_roots` (metadata only), reads Sigproc headers (cached), lists PNGs, runs
`ps`. It writes only under `state_dir` (cache, plots, jobs) and job output dirs, and only runs jobs a user queues.
SE607 currently has every job kind disabled (light book-keeping only).
