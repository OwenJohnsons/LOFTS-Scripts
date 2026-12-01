"""Job queue for the explorer's Run buttons (PRESTO folds, voltage -> filterbank generation, BLISS searches).

* One job per (kind, scan). Submitting a scan that already has a queued, running or finished job of that kind
  returns the existing job instead of adding another, so a Run button can be clicked any number of times.
  A failed or interrupted job is queued again on the next submit.
* Each kind runs one job at a time, in submission order, in its own worker thread. A worker can be given a
  gate (e.g. "no other extraction running and enough free disk") that must pass before its next job starts.
* State lives in jobs/queue.json. On server restart a job whose process is still alive is monitored to the end;
  a job whose process died is put back at the front of its queue (all job scripts skip finished steps).
Jobs created before kinds existed are PRESTO folds (key 'night|dir').
"""
import os, re, json, time, glob, threading, datetime, subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
JOBS = os.path.join(os.environ.get('LOFTS_STATE') or HERE, 'jobs')   # state_dir from the site file (set by server.py)
LOGS = os.path.join(JOBS, 'logs')
QFILE = os.path.join(JOBS, 'queue.json')
SCRIPT = os.path.join(HERE, 'presto_atnf.sh')
os.makedirs(LOGS, exist_ok=True)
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
    try: os.kill(pid, 0); return True
    except (OSError, TypeError): return False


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
    return {'running': [{'kind': kind_of(j), 'scan': f"{j['night_date']}/{j['dir']}", 'step': j['step'], 'started': j['started']} for j in q if j['state'] == 'running'],
            'queued': [f"{KIND_LABEL[kind_of(j)]}: {j['night_date']}/{j['dir']}" for j in q if j['state'] == 'queued'],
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


def _run(j, ncpus):
    _update(j['id'], state='running', started=_now(), step='starting')
    cmd = ['nice', '-n', '10', 'ionice', '-c2', '-n7'] + _cmd(j, ncpus)
    # the wrapper writes the exit code to the log, so a job that outlives a server restart is still judged right
    args = ['bash', '-c', '"$@"; rc=$?; echo "# exit rc=$rc"; exit $rc', 'job'] + cmd
    env = dict(os.environ)
    if kind_of(j) == 'voltage' and os.environ.get('LOFTS_PYBIN'):   # container jobs keep the server's PATH
        env['PATH'] = os.environ['LOFTS_PYBIN'] + os.pathsep + env.get('PATH', '')
    with open(j['log'], 'a') as log:
        log.write(f"# {_now()} {' '.join(cmd)}\n"); log.flush()
        p = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT, start_new_session=True, cwd=j.get('cwd') or None, env=env)
    _update(j['id'], pid=p.pid)
    while p.poll() is None:
        time.sleep(5)
        _update(j['id'], step=_last_step(j['log']))
    _finish(j, p.returncode)


def worker(kind='presto', ncpus=8, gate=None):
    with _lock:
        q = _load()
        for j in q:
            if kind_of(j) == kind and j['state'] == 'running' and not _alive(j.get('pid')):
                j['state'] = 'queued'; j['step'] = 'requeued after restart'
        _save(q)
    for j in [x for x in _load() if kind_of(x) == kind and x['state'] == 'running']:
        while _alive(j['pid']):
            time.sleep(10); _update(j['id'], step=_last_step(j['log']))
        _finish(j)
    while True:
        qd = [x for x in _load() if kind_of(x) == kind and x['state'] == 'queued']
        nxt = next((x for x in qd if x.get('step') == 'requeued after restart'), qd[0] if qd else None)
        if nxt is None:
            _wake.wait(30); _wake.clear(); continue
        if gate:
            ok, why = gate()
            if not ok:
                _update(nxt['id'], step=f'waiting: {why}')
                time.sleep(60); continue
        try:
            _run(nxt, ncpus)
        except Exception as e:
            _update(nxt['id'], state='failed', finished=_now(), step=f'worker error: {type(e).__name__}: {e}')
