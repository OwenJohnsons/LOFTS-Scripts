#!/usr/bin/env python3
"""Per-user job runner for the LOFTS explorer: runs, as the user who started it, the explorer jobs that user submitted.

The explorer server runs as one account and cannot start processes as anyone else (no root, sudo needs a password).
It knows who submitted each job (the SSH tunnel's socket belongs to that user), schedules it (queue order, GPU slot,
disk gate), and then hands it to that user's runner:

  <state_dir>/jobs/requests/<user>/<job id>.json   written by the server: cmd, cwd, env (only the server can write here)
  <state_dir>/jobs/runners/<user>/heartbeat.json   written by this runner every 5 s; the server hands jobs only to a
                                                   runner whose heartbeat is less than 60 s old
  <state_dir>/jobs/runners/<user>/<job id>.pid     written by this runner when it starts the job: pid, log
  <state_dir>/jobs/runners/<user>/logs/<id>.log    the job's output, with '# exit rc=N' as its last line

The server follows the process (/proc/<pid>) and reads the exit line from the log, as for its own jobs.
Safety checks before running a request: the request directory belongs to the server's account and is not
writable by group or others, the request names this user, and the command is one of the explorer job scripts
(a file under the explorer code directory, LOFTS-Scripts/ or partial-lanes/ of the LOFTS root), optionally behind
nice/ionice/bash.

Start once per login session (only one runner per user runs; a second start exits at once):
  nohup <code dir>/runner.py <state_dir> <lofts_root> >/dev/null 2>&1 &
runner.sh does this and can be called from ~/.ssh/rc.
Each job runs in its own tmux session of this user (tmuxjob.py): `tmux attach -t lofts-<job id>` shows it live;
without tmux on the machine it runs as a detached background process, as before.
"""
import os, sys, json, time, glob, fcntl, pwd, signal, socket, subprocess, datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import tmuxjob   # noqa: E402
STATE = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else HERE
ROOT = os.path.abspath(sys.argv[2]) if len(sys.argv) > 2 else os.path.dirname(STATE)
ME = pwd.getpwuid(os.getuid()).pw_name
REQ = os.path.join(STATE, 'jobs', 'requests', ME)
OWN = os.path.join(STATE, 'jobs', 'runners', ME)
ALLOWED = [os.path.realpath(HERE), os.path.realpath(os.path.join(ROOT, 'LOFTS-Scripts')), os.path.realpath(os.path.join(ROOT, 'partial-lanes'))]
WRAPPERS = {'nice', 'ionice', 'bash'}


def now(): return datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')


def script_of(cmd):
    """The job script a command runs, skipping nice/ionice/bash and their options; None if there is none."""
    i = 0
    while i < len(cmd):
        a = os.path.basename(cmd[i])
        if a == 'bash':                                   # bash <script>: no options (bash -c would run any text)
            if i + 1 < len(cmd) and cmd[i + 1].startswith('-'): return None
            i += 1; continue
        if a in WRAPPERS:                                 # nice -n N / ionice -cN -nN
            i += 1
            while i < len(cmd) and cmd[i].startswith('-'):
                i += 2 if cmd[i] in ('-n', '-c') else 1
            continue
        return cmd[i]
    return None


def allowed(cmd):
    s = script_of(cmd)
    if not s or not os.path.isabs(s): return False, f'not an absolute script path: {s}'
    rp = os.path.realpath(s)
    if not os.path.isfile(rp): return False, f'no such script {s}'
    if not any(rp.startswith(a + os.sep) for a in ALLOWED): return False, f'{s} is not an explorer job script'
    return True, ''


def req_dir_ok():
    try: st = os.stat(REQ)
    except OSError: return False
    return not (st.st_mode & 0o022)                         # only its owner (the server's account) can write requests


def main():
    os.makedirs(os.path.join(OWN, 'logs'), exist_ok=True)
    os.chmod(OWN, 0o755); os.chmod(os.path.join(OWN, 'logs'), 0o755)
    lock = open(os.path.join(OWN, 'runner.lock'), 'w')
    try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError: print(f'a runner for {ME} is already running'); return
    os.umask(0o002)
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    kids = {}
    while True:
        hb = os.path.join(OWN, 'heartbeat.json')
        with open(hb + '.tmp', 'w') as f: json.dump({'user': ME, 'pid': os.getpid(), 'host': socket.gethostname(), 'utc': now()}, f)
        os.replace(hb + '.tmp', hb)
        for p in list(kids):
            if kids[p].poll() is not None: del kids[p]           # reap finished jobs
        if req_dir_ok():
            for rf in sorted(glob.glob(os.path.join(REQ, '*.json'))):
                jid = os.path.basename(rf)[:-5]; pidf = os.path.join(OWN, jid + '.pid')
                if os.path.exists(pidf): continue
                log = os.path.join(OWN, 'logs', jid + '.log')
                try:
                    r = json.load(open(rf))
                    if r.get('user') != ME: raise ValueError(f"request is for {r.get('user')}, not {ME}")
                    ok, why = allowed(r['cmd'])
                    if not ok: raise ValueError(why)
                    env = dict(os.environ); env.update({k: str(v) for k, v in (r.get('env') or {}).items()})
                    tm = tmuxjob.session_name(jid) if tmuxjob.available() else None
                    with open(log, 'a') as lf:
                        lf.write(f"# {now()} run by {ME}'s runner (pid {os.getpid()}): {' '.join(r['cmd'])}\n")
                        if tm: lf.write(f"# tmux session {tm} (as {ME}: tmux attach -t {tm})\n")
                        lf.flush()
                        if not tm:
                            p = subprocess.Popen(['bash', '-c', '"$@"; rc=$?; echo "# exit rc=$rc"; exit $rc', 'job'] + r['cmd'],
                                                 stdout=lf, stderr=subprocess.STDOUT, start_new_session=True, cwd=r.get('cwd') or None, env=env)
                            kids[p.pid] = p
                    pid = tmuxjob.launch(tm, r['cmd'], log, os.path.join(OWN, 'env'), cwd=r.get('cwd'), env=env) if tm else p.pid
                    info = {'pid': pid, 'log': log, 'started': now(), 'tmux': tm}
                except Exception as e:
                    with open(log, 'a') as lf: lf.write(f'# {now()} refused by {ME}\'s runner: {type(e).__name__}: {e}\n# exit rc=126\n')
                    info = {'pid': None, 'log': log, 'started': now(), 'refused': f'{type(e).__name__}: {e}'}
                with open(pidf + '.tmp', 'w') as f: json.dump(info, f)
                os.replace(pidf + '.tmp', pidf)
        time.sleep(5)


if __name__ == '__main__':
    main()
