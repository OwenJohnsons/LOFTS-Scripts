#!/usr/bin/env python3
"""Check that a station's site file matches this machine, before (re)starting the explorer there.
Read-only: it only stats paths, imports Python modules and asks `singularity --version`.

For every path in the site file and every external tool a job needs, prints OK / MISSING, and for each
job kind that the site file enables (presto, voltage, bliss, turboseti, transientx, spandak) whether everything it needs is here.
Usage: check_site.py [site.<STATION>.json]       (default: site.json)
"""
import os, sys, json, glob, shutil, subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
fn = sys.argv[1] if len(sys.argv) > 1 else os.environ.get('LOFTS_SITE', 'site.json')
c = json.load(open(fn if os.path.isabs(fn) else os.path.join(HERE, fn)))
root = c['lofts_root']
D = {  # values the job scripts fall back to when the key is absent (the IE613 paths)
    'presto_container': '/datax2/obs/singularity/pulsar-gpu-dsp_latest.simg',
    'transientx_container': f'{root}/software/transientX.sif',
}
bad = {}


def check(label, ok, need_by=(), detail=''):
    print(f"  {'OK     ' if ok else 'MISSING'} {label}{'  ' + detail if detail else ''}")
    if not ok:
        for k in need_by: bad.setdefault(k, []).append(label)


print(f"station {c['station']} ({fn}) on host {os.uname().nodename}")
print('data')
check(f'lofts_root {root}', os.path.isdir(root), ['*'])
roots = c.get('voltage_roots', [])
for r in roots: check(f'voltage_root {r}', os.path.isdir(r), [], '(skipped if absent)')
check('at least one voltage_root exists', any(os.path.isdir(r) for r in roots), ['*'])
for d in c.get('disks', []): check(f'disk {d}', os.path.isdir(d), ['*'])
check(f"sheet_csv {c.get('sheet_csv')}", os.path.isfile(c.get('sheet_csv') or ''), [], '(sheet columns blank if absent)')
check(f"bug_tsv_glob {c.get('bug_tsv_glob')}", bool(glob.glob(c.get('bug_tsv_glob') or '/nonexistent')), [], '(bug flags only from live check if absent)')
check(f"LOFTS-Scripts {root}/LOFTS-Scripts/pipeline", os.path.isdir(f'{root}/LOFTS-Scripts/pipeline'), ['voltage', 'transientx', 'plots'])

print('python')
py = c.get('python') or sys.executable
check(f'python {py}', os.access(py, os.X_OK), ['*'], '' if c.get('python') else '(not set: serve.sh uses python3)')
if os.access(py, os.X_OK):
    for mod, need in (('numpy', ['*']), ('psrqpy', ['presto', 'atnf']), ('astropy', ['presto']), ('slack_sdk', []), ('sigpyproc', ['spandak']),
                      ('matplotlib', ['plots', 'transientx', 'bliss', 'turboseti']), ('your', ['plots']), ('scienceplots', ['bliss', 'turboseti']),
                      ('blimpy', ['bliss', 'turboseti']), ('turbo_seti', ['turboseti'])):
        r = subprocess.run([py, '-c', f'import {mod}'], capture_output=True)
        check(f'python module {mod}', r.returncode == 0, need)
    if c.get('turboseti_gpu'):          # turboSETI -g y: cupy must import and see a GPU
        r = subprocess.run([py, '-c', 'import cupy; print(cupy.__version__, cupy.cuda.runtime.getDeviceCount())'], capture_output=True, text=True)
        check(f"python module cupy (turboseti_gpu) {r.stdout.strip()}", r.returncode == 0, ['turboseti'])

print('tools')
check('singularity', bool(shutil.which('singularity')), ['presto', 'transientx', 'bliss'])
pc = c.get('presto_container') or D['presto_container']
check(f'presto_container {pc}', os.path.isfile(pc), ['presto'], '' if c.get('presto_container') else '(default)')
tc = c.get('transientx_container') or D['transientx_container']
check(f'transientx_container {tc}', os.path.isfile(tc), ['transientx'])
check(f"bliss_container {c.get('bliss_container')}", os.path.isfile(c.get('bliss_container') or ''), ['bliss'])
check(f"barycentre_exe {c.get('barycentre_exe')}", os.access(c.get('barycentre_exe') or '', os.X_OK), ['bliss', 'turboseti'])
for tool in ('fil2h5', 'turboSETI'):     # seti_job.sh runs them from the python's bin directory
    check(f'{tool} next to {py}', os.access(os.path.join(os.path.dirname(py), tool), os.X_OK), ['bliss', 'turboseti'] if tool == 'fil2h5' else ['turboseti'])
check('flock', bool(shutil.which('flock')), ['bliss', 'turboseti'])
check('convert (ImageMagick)', bool(shutil.which('convert')), ['presto'])
check(f'presto_container {pc} (heimdall, coincidencer, digifil for SPANDAK)', os.path.isfile(pc), ['spandak'])
sp = c.get('spandak_script') or f'{root}/software/repos/SPANDAK_LOFTS/FRBsearching/SP_search_BL.py'
check(f'spandak_script {sp} (patched SPANDAK checkout, branch lofts-explorer)', os.path.isfile(sp), ['spandak'])
ppy = c.get('presto_python_container') or f'{root}/software/presto.sif'
check(f'presto_python_container {ppy} (python3 + PRESTO package for waterfaller_vg.py)', os.path.isfile(ppy), ['spandak'])
check(f'partial-lanes script {root}/partial-lanes/filterbank-gen-partial.sh', os.path.isfile(f'{root}/partial-lanes/filterbank-gen-partial.sh'), [], '(needed only for <4-lane scans)')
check(f"staging dir {c.get('staging')}", os.path.isdir(os.path.dirname((c.get('staging') or '/').rstrip('/'))), ['voltage'])
# filterbank-gen-lofts.sh hard-codes these (lines 82, 214, 233, 248-251 of the pipeline script)
check('lofar_udp_extractor container /datax2/obs/singularity/lofar-upm_latest.simg',
      os.path.isfile('/datax2/obs/singularity/lofar-upm_latest.simg'), ['voltage'])
check('rawspec on PATH', bool(shutil.which('rawspec')), ['voltage'], shutil.which('rawspec') or '')
check('log dir /datax2/projects/LOFTS/logs/filgen writable', os.access('/datax2/projects/LOFTS/logs/filgen', os.W_OK), ['voltage'])
check(f'plot-bandpass.py {root}/LOFTS-Scripts/pipeline', os.path.isfile(f'{root}/LOFTS-Scripts/pipeline/plot-bandpass.py'), ['voltage'])
check('SLACK_API_TOKEN in environment', bool(os.environ.get('SLACK_API_TOKEN')), [], '(bandpass plots are not posted to Slack without it)')

print('job kinds')
for kind, key in (('presto', 'presto_enabled'), ('voltage', 'voltage_enabled'), ('bliss', 'bliss_enabled'), ('turboseti', 'turboseti_enabled'), ('transientx', 'transientx_enabled'), ('spandak', 'spandak_enabled')):
    miss = bad.get(kind, []) + bad.get('*', [])
    state = 'enabled' if c.get(key) else 'disabled'
    verdict = 'ready' if not miss else 'NOT ready: ' + '; '.join(miss)
    print(f"  {kind:<10} {state:<8} {verdict}{'  <- fix before enabling' if miss and c.get(key) else ''}")
for kind in ('atnf', 'plots'):
    miss = bad.get(kind, []) + bad.get('*', [])
    print(f"  {kind:<10} {'':<8} {'ready' if not miss else 'NOT ready: ' + '; '.join(miss)}")
sys.exit(1 if bad.get('*') or any(bad.get(k) and c.get(f'{k}_enabled') for k in ('presto', 'voltage', 'bliss', 'turboseti', 'transientx', 'spandak')) else 0)
