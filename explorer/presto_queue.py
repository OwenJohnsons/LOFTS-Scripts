"""Job queue for the explorer's Run buttons (PRESTO folds, voltage -> filterbank generation, BLISS searches).

* One job per (kind, scan). Submitting a scan that already has a queued, running or finished job of that kind
  returns the existing job instead of adding another, so a Run button can be clicked any number of times.
  A failed or interrupted job is queued again on the next submit.
* Each kind has its own worker thread and runs its jobs in submission order, one at a time by default. A worker
  can be given several slots (voltage jobs: one per GPU) and an assign() callback that picks the resources for the
  next job (e.g. a free GPU, passed as CUDA_VISIBLE_DEVICES) and a gate (e.g. "enough free disk for one more job")
  that must pass before the next job starts.
* State lives in jobs/queue.json. On server restart a job whose process is still alive is monitored to the end;
  a job whose process died is put back at the front of its queue (all job scripts skip finished steps).
Jobs created before kinds existed are PRESTO folds (key 'night|dir').
"""
import os, re, json, time, glob, threading, datetime, subprocess, pwd
import tmuxjob

HERE = os.path.dirname(os.path.abspath(__file__))
JOBS = os.path.join(os.environ.get('LOFTS_STATE') or HERE, 'jobs')   # state_dir from the site file (set by server.py)
LOGS = os.path.join(JOBS, 'logs')
QFILE = os.path.join(JOBS, 'queue.json')
SCRIPT = os.path.join(HERE, 'presto_atnf.sh')
os.makedirs(LOGS, exist_ok=True)
ME = pwd.getpwuid(os.getuid()).pw_name          # the server's account
REQS = os.path.join(JOBS, 'requests')            # <user>/<job id>.json: jobs handed to that user's runner (runner.py)
RUNNERS = os.path.join(JOBS, 'runners')          # <user>/heartbeat.json, <job id>.pid, logs/: written by the user's runner
RUNNER_STALE_S = 60
USE_TMUX = os.environ.get('LOFTS_JOB_TMUX', '1') == '1' and tmuxjob.available()   # site key job_tmux (default true)
FORCE_RUNNER = os.environ.get('LOFTS_FORCE_RUNNER') == '1'   # tests only: send the server account's own jobs through its runner too
_lock = threading.Lock()
_wake = threading.Event()
KIND_LABEL = {'presto': 'PRESTO fold', 'voltage': 'Filterbank generation from voltages', 'bliss': 'BLISS search', 'transientx': 'TransientX search', 'spandak': 'SPANDAK search', 'turboseti': 'turboSETI search'}


def _now(): return datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')
def kind_of(j): return j.get('kind', 'presto')
def make_key(kind, night, d): return f'{night}|{d}' if kind == 'presto' else f'{kind}:{night}|{d}'


def _load():
    try: return json.load(open(QFILE))
    except (OSError, ValueError): return []


def _save(q):
    with open(QFILE + '.tmp', 'w') as f:          # flush + fsync first: after the 2026-12-01 SE607 crash a
        f.write(json.dumps(q, indent=1)); f.flush(); os.fsync(f.fileno())   # rename without it left queue.json 0 bytes
    os.replace(QFILE + '.tmp', QFILE)


def _alive(pid):
    # /proc, not kill(pid, 0): that raises EPERM for another user's process (jobs run by a user's runner)
    return isinstance(pid, int) and os.path.exists(f'/proc/{pid}')


def via_runner(j):
    u = j.get('user')
    return bool(u) and (u != ME or FORCE_RUNNER)


def runner_state(user):
    """(alive, detail) for a user's runner, from its heartbeat file."""
    hb = os.path.join(RUNNERS, user, 'heartbeat.json')
    try:
        age = time.time() - os.path.getmtime(hb)
    except OSError:
        return False, f"{user}'s job runner has never run on this machine"
    if age > RUNNER_STALE_S: return False, f"{user}'s job runner stopped {int(age // 60)} min ago"
    return True, f"{user}'s job runner is running"


def _ready(j):
    return runner_state(j['user']) if via_runner(j) else (True, '')


def latest(key, q=None):
    q = _load() if q is None else q
    js = [j for j in q if j['key'] == key]
    return max(js, key=lambda j: (j.get('created') or '', j['id'])) if js else None    # newest submission


def outputs(workdir, kind='presto'):
    if kind == 'bliss':
        return sorted(glob.glob(os.path.join(workdir, 'bliss', '*_hits.png')))
    f = os.path.join(workdir, 'folding')
    return sorted(p for p in glob.glob(f + '/*_8bit_*0fold_fullband*.png') + glob.glob(f + '/*_8bit_*mask_rfifind*.png'))


def status(key):
    with _lock:
        q = _load(); j = latest(key, q)
        if not j: return None
        j = dict(j, kind=kind_of(j))
        if j['state'] == 'queued':
            j['position'] = [x['id'] for x in q if x['state'] == 'queued' and kind_of(x) == j['kind']].index(j['id']) + 1
        j['log_tail'] = ''
        if os.path.exists(j['log']):
            txt = open(j['log'], errors='replace').read()[-20000:]
            txt = re.sub(r'[^\n]*\r', '', txt)
            j['log_tail'] = '\n'.join(txt.splitlines()[-12:])[-3000:]
        return j


def submit(spec):
    """spec: kind, key, night_date, dir, id, workdir, and either cmd (list) or the PRESTO fields
    (src, nchan, ignorechan, pulsars[{psrj,f0,dm,sep}], ncpus)."""
    kind = spec.get('kind', 'presto')
    with _lock:
        q = _load(); j = latest(spec['key'], q)
        if j and j['state'] in ('queued', 'running', 'done'):
            return dict(j, note='already ' + j['state'])
        jid = f"{kind}_{re.sub(r'[^A-Za-z0-9+_.-]', '_', spec['dir'])}_{spec['night_date']}_{int(time.time())}"
        job = dict(spec, kind=kind, id=jid, state='queued', step='', created=_now(), started=None, finished=None, rc=None,
                   pid=None, log=os.path.join(LOGS, jid + '.log'))
        if kind == 'presto':
            job['psr_tsv'] = os.path.join(JOBS, jid + '.tsv')
            with open(job['psr_tsv'], 'w') as f:
                for p in spec['pulsars']: f.write(f"{p['psrj']}\t{p['f0']:.12f}\t{p['dm']}\n")
        q.append(job); _save(q)
    _wake.set()
    return dict(job, note='queued')


def summary(kind=None):
    with _lock:
        q = _load()
    q = [j for j in q if kind is None or kind_of(j) == kind]
    return {'running': [{'kind': kind_of(j), 'scan': f"{j['night_date']}/{j['dir']}", 'step': j['step'], 'started': j['started'], 'gpu': j.get('gpu'), 'user': j.get('user') or ME, 'tmux': j.get('tmux')} for j in q if j['state'] == 'running'],
            'queued': [f"{KIND_LABEL[kind_of(j)]}: {j['night_date']}/{j['dir']} ({j.get('user') or ME})" for j in q if j['state'] == 'queued'],
            'done': sum(j['state'] == 'done' for j in q), 'failed': sum(j['state'] == 'failed' for j in q)}


def all_jobs():
    with _lock:
        return [dict(j, kind=kind_of(j)) for j in _load()]


def _update(jid, **kw):
    with _lock:
        q = _load()
        for j in q:
            if j['id'] == jid: j.update(kw)
        _save(q)


def _last_step(log):
    try:
        steps = [l[6:].strip() for l in open(log, errors='replace') if l.startswith('STEP: ')]
        return steps[-1] if steps else ''
    except OSError:
        return ''


def _finish(j, rc=None):
    txt = open(j['log'], errors='replace').read() if os.path.exists(j['log']) else ''
    if rc is None:                          # process outlived the server that started it: read the exit line
        e = re.findall(r'^# exit rc=(\d+)$', txt, re.M)
        if e: rc = int(e[-1])
    if rc is not None:
        ok = rc == 0
    elif kind_of(j) == 'voltage':           # older jobs without the exit line: filterbank-gen-lofts.sh ends in
        ok = '===== Script finished at' in txt  # `} | tee`, so it exits 0 whenever it reaches its last line
    else:
        m = re.findall(r'^DONE(?: folds_failed=(\d+))?', txt, re.M)
        ok = bool(m) and m[-1] in ('', '0')
    _update(j['id'], state='done' if ok else 'failed', finished=_now(), rc=rc, step=_last_step(j['log']), pid=None)


def _cmd(j, ncpus):
    if j.get('cmd'): return j['cmd']
    c = [SCRIPT, j['src'], j['workdir'], str(j['nchan']), str(j.get('ncpus', ncpus)), j['psr_tsv']]
    return c + ([j['ignorechan']] if j.get('ignorechan') else [])


def _run(j, ncpus, extra_env=None):
    _update(j['id'], state='running', started=_now(), step='starting')
    cmd = ['nice', '-n', '10', 'ionice', '-c2', '-n7'] + _cmd(j, ncpus)
    # the wrapper writes the exit code to the log, so a job that outlives a server restart is still judged right
    args = ['bash', '-c', '"$@"; rc=$?; echo "# exit rc=$rc"; exit $rc', 'job'] + cmd
    if via_runner(j): return _run_via_runner(j, cmd, extra_env)
    env = dict(os.environ)
    if kind_of(j) == 'voltage' and os.environ.get('LOFTS_PYBIN'):   # container jobs keep the server's PATH
        env['PATH'] = os.environ['LOFTS_PYBIN'] + os.pathsep + env.get('PATH', '')
    env.update(extra_env or {})
    with open(j['log'], 'a') as log:
        log.write(f"# {_now()} {' '.join(cmd)}\n")
        if extra_env: log.write(f"# env {' '.join(f'{k}={v}' for k, v in extra_env.items())}\n")
        if USE_TMUX: log.write(f"# tmux session {tmuxjob.session_name(j['id'])} (tmux attach -t {tmuxjob.session_name(j['id'])})\n")
        log.flush()
        if not USE_TMUX:
            p = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT, start_new_session=True, cwd=j.get('cwd') or None, env=env)
    if USE_TMUX:
        # own tmux session; output to the screen and the log (tee), exit line from the wrapper: see tmuxjob.py
        pid = tmuxjob.launch(tmuxjob.session_name(j['id']), cmd, j['log'], os.path.join(JOBS, 'env'), cwd=j.get('cwd'), env=env)
        _update(j['id'], pid=pid, tmux=tmuxjob.session_name(j['id']))
        while _alive(pid):
            time.sleep(5)
            _update(j['id'], step=_last_step(j['log']))
        return _finish(j)
    _update(j['id'], pid=p.pid)
    while p.poll() is None:
        time.sleep(5)
        _update(j['id'], step=_last_step(j['log']))
    _finish(j, p.returncode)


def _job_env(j, extra_env):
    """What a runner adds to its own (the user's) environment: the server's job settings, not its identity."""
    env = {k: v for k, v in os.environ.items() if k.startswith(('LOFTS_', 'PRESTO_')) or k in ('PATH', 'LD_LIBRARY_PATH', 'MPLBACKEND')}
    if kind_of(j) == 'voltage' and os.environ.get('LOFTS_PYBIN'):
        env['PATH'] = os.environ['LOFTS_PYBIN'] + os.pathsep + env.get('PATH', '')
    env.update(extra_env or {})
    return env


def _run_via_runner(j, cmd, extra_env):
    """Hand a scheduled job to its submitter's runner and follow it: request file -> runner starts it and writes
    <id>.pid (pid, log) -> poll /proc/<pid> -> exit code from the '# exit rc=N' line the runner's wrapper writes."""
    user = j['user']
    rq = os.path.join(REQS, user); os.makedirs(rq, exist_ok=True); os.chmod(REQS, 0o755); os.chmod(rq, 0o755)
    rf = os.path.join(rq, j['id'] + '.json'); pidf = os.path.join(RUNNERS, user, j['id'] + '.pid')
    with open(rf + '.tmp', 'w') as f:
        json.dump({'id': j['id'], 'user': user, 'cmd': cmd, 'cwd': j.get('cwd'), 'env': _job_env(j, extra_env), 'created': _now()}, f)
    os.chmod(rf + '.tmp', 0o644); os.replace(rf + '.tmp', rf)
    _update(j['id'], step=f"handed to {user}'s job runner")
    t0 = time.time()
    while not os.path.exists(pidf):
        if time.time() - t0 > 120:
            os.remove(rf)
            _update(j['id'], state='queued', started=None, step=f"waiting: {user}'s job runner did not pick the job up within 2 min")
            return
        time.sleep(3)
    info = json.load(open(pidf))
    _update(j['id'], pid=info.get('pid'), log=info['log'], run_by=user, tmux=info.get('tmux'))
    j = dict(j, log=info['log'], pid=info.get('pid'))
    while _alive(info.get('pid')):
        time.sleep(5)
        _update(j['id'], step=_last_step(j['log']))
    _finish(j)
    try: os.remove(rf)
    except OSError: pass


def running_jobs(kind):
    with _lock:
        return [dict(j) for j in _load() if kind_of(j) == kind and j['state'] == 'running']


def _watch(j):
    """A job whose process outlived the server that started it: follow it to the end."""
    while _alive(j['pid']):
        time.sleep(10); _update(j['id'], step=_last_step(j['log']))
    _finish(j)


def _guarded(fn, j, *a):
    try:
        fn(j, *a)
    except Exception as e:
        _update(j['id'], state='failed', finished=_now(), step=f'worker error: {type(e).__name__}: {e}')


def worker(kind='presto', ncpus=8, gate=None, slots=1, assign=None):
    """slots: jobs of this kind run at the same time (an int, or a callable returning one, re-read each loop).
    gate(n_running) -> (ok, why): checked before each start. assign(running_jobs) -> (env dict, fields to store on the
    job, '') or (None, None, why): resources for the next job, e.g. {'CUDA_VISIBLE_DEVICES': '1'}, {'gpu': 1}."""
    with _lock:
        q = _load()
        for j in q:
            if kind_of(j) == kind and j['state'] == 'running' and not _alive(j.get('pid')):
                j['state'] = 'queued'; j['step'] = 'requeued after restart'
        _save(q)
    active = {}
    for j in [x for x in _load() if kind_of(x) == kind and x['state'] == 'running']:
        t = threading.Thread(target=_guarded, args=(_watch, j), daemon=True); active[j['id']] = t; t.start()
    while True:
        for jid in [k for k, t in active.items() if not t.is_alive()]: del active[jid]
        qd = [x for x in _load() if kind_of(x) == kind and x['state'] == 'queued']
        qd = [x for x in qd if x.get('step') == 'requeued after restart'] + [x for x in qd if x.get('step') != 'requeued after restart']
        nxt = None
        for x in qd:                              # in order, skipping jobs whose submitter's runner is not running
            ok, why = _ready(x)
            if ok: nxt = x; break
            w = f'waiting: {why} (start it with runner.sh)'
            if x.get('step') != w: _update(x['id'], step=w)
        nslots = slots() if callable(slots) else slots
        if nxt is None or len(active) >= nslots:
            _wake.wait(30 if nxt is None else 10); _wake.clear(); continue
        if gate:
            ok, why = gate(len(active))
            if not ok:
                _update(nxt['id'], step=f'waiting: {why}')
                time.sleep(60); continue
        env, fields = None, {}
        if assign:
            env, fields, why = assign(running_jobs(kind))
            if env is None:
                _update(nxt['id'], step=f'waiting: {why}')
                time.sleep(60); continue
        _update(nxt['id'], state='running', started=_now(), step='starting', **(fields or {}))   # before the thread, so it is not picked twice
        t = threading.Thread(target=_guarded, args=(_run, dict(nxt, **(fields or {})), ncpus, env), daemon=True)
        active[nxt['id']] = t; t.start()
        time.sleep(2)
