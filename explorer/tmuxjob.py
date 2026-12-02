"""Start an explorer job in its own detached tmux session (used by presto_queue.py and runner.py).

  tmux new-session -d -s <name> -c <cwd> "bash -c '<load env file; wrapper>' job <env file> <cmd...>"

* The session belongs to the account that starts it (the server's, or a user's runner), on that account's default
  tmux server: `tmux ls` lists the jobs, `tmux attach -t <name>` shows one live. The session closes when the job ends;
  the log file keeps everything.
* Output goes to the screen and, through tee, to the job's log file, followed by '# exit rc=N' (the job's own exit
  code, PIPESTATUS[0]), so the explorer reads progress and results from the log exactly as before.
* tmux 2.1 (blc00) has no `new-session -e`, and a new session gets the tmux server's environment, not the caller's,
  so the job's variables (PATH, LOFTS_*, CUDA_VISIBLE_DEVICES, the Slack token the bandpass upload uses, ...) are
  written to <env_dir>/<session>.env (mode 600, only the job's own account can read it), which the job sources and
  deletes as it starts. They are never on a command line, where any user could read them with ps.
* Returns the pid of the pane's process. tmux starts it with setsid, so it leads the job's process session, as
  Popen(start_new_session=True) did: the explorer still follows /proc/<pid> and matches job processes by session id.
"""
import os, re, shlex, shutil, subprocess, time

WRAP = 'set -a; . "$1"; set +a; rm -f "$1"; shift; "$@" 2>&1 | tee -a "$LOFTS_JOB_LOG"; rc=${PIPESTATUS[0]}; echo "# exit rc=$rc" | tee -a "$LOFTS_JOB_LOG"; exit $rc'


SKIP = {'TMUX', 'TMUX_PANE', 'SHELLOPTS', 'BASHOPTS', 'EUID', 'UID', 'PPID', 'BASH_VERSINFO', '_'}   # tmux's own / bash read-only


def available():
    return bool(shutil.which('tmux'))


def session_name(job_id):
    return 'lofts-' + re.sub(r'[^A-Za-z0-9_-]', '_', job_id)[:80]


def launch(name, cmd, log, env_dir, cwd=None, env=None):
    """Start cmd (list) in tmux session `name`; returns the pane pid (None if the job already ended).
    Raises RuntimeError when tmux cannot start the session."""
    env = {k: v for k, v in (env or {}).items() if k not in SKIP and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', k)}
    env['LOFTS_JOB_LOG'] = log
    os.makedirs(env_dir, mode=0o700, exist_ok=True); os.chmod(env_dir, 0o700)
    ef = os.path.join(env_dir, name + '.env')
    fd = os.open(ef, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        for k, v in env.items(): f.write(f'{k}={shlex.quote(v)}\n')
    line = ' '.join(['bash', '-c', shlex.quote(WRAP), 'job', shlex.quote(ef)] + [shlex.quote(c) for c in cmd])
    args = ['tmux', 'new-session', '-d', '-s', name] + (['-c', cwd] if cwd else []) + [line]
    r = subprocess.run(args, capture_output=True, text=True, timeout=30)
    if r.returncode != 0: raise RuntimeError(f'tmux new-session failed: {r.stderr.strip()}')
    for _ in range(20):
        r = subprocess.run(['tmux', 'list-panes', '-t', name, '-F', '#{pane_pid}'], capture_output=True, text=True, timeout=10)
        p = r.stdout.split()
        if r.returncode == 0 and p and p[0].isdigit(): return int(p[0])
        time.sleep(0.2)
    return None          # session already gone: the job ended at once; its log has the exit line
