#!/usr/bin/env python
"""Make the bandpass/waterfall PNGs that the Slack step would have made, for scans that have none.
NOTHING is sent to Slack: slack-bandpass.py is never called.

Method: the plot_0000 / plot_0001 / plot_0002 functions are imported unchanged from
LOFTS-Scripts/pipeline/plot-bandpass.py and called with the station code from site.json ('IE'/'SE'), exactly as
filterbank-gen-lofts.sh does. Differences from running plot-bandpass.py directly (stated explicitly):
  * the product is chosen from the file name pattern X.rawspec.000N[_diced|_bugged].fil, because
    plot-bandpass.py's own check ('0000.fil' in name) rejects _diced/_bugged names;
    for bandpass-bug pointings the _diced (lane-0) file is plotted; a _bugged file is used only
    if no original/_diced file exists;
  * the PNG is named after the file plotted (X.rawspec.0000_diced.png etc.) and written next to it,
    or, if that directory is not writable, to explorer/plots/<date>/<id>/ (the explorer shows both).
Skipped: products that already have a PNG; directories still being processed (.raw or .partial files
present, or a file modified in the last 15 min); bugged products whose _diced file is not written yet.

Usage: plot_missing.py [--dry-run] [--workers N]
"""
import os, re, sys, glob, time, argparse, datetime, traceback, importlib.util
from concurrent.futures import ProcessPoolExecutor, as_completed

import json
_HERE = os.path.dirname(os.path.abspath(__file__))
_SITE = os.environ.get('LOFTS_SITE') or os.path.join(_HERE, 'site.json')
CFG = json.load(open(_SITE if os.path.isabs(_SITE) else os.path.join(_HERE, _SITE)))
ROOT = CFG['lofts_root']
STATION, CODE = CFG['station'], CFG.get('sheet_station', CFG['station'][:2])
MIRROR = os.path.join(CFG.get('state_dir') or f'{ROOT}/explorer', 'plots')
LOG = f'{ROOT}/logs/plots/plot_missing_{STATION}_{datetime.date.today().isoformat()}.tsv'
PB = f'{ROOT}/LOFTS-Scripts/pipeline/plot-bandpass.py'
PAT = re.compile(r'^(?P<b>.+\.rawspec\.(?P<p>000[0-2]))(?P<s>|_diced|_bugged)\.fil$')


def plan():
    jobs, skipped = [], []
    for d in sorted(glob.glob(f'{ROOT}/20[0-9][0-9]-[0-9][0-9]-[0-9][0-9]/*/')):
        d = d.rstrip('/')
        date, tid = d.split('/')[-2:]
        files = os.listdir(d)
        if any(f.endswith(('.raw', '.partial')) for f in files):
            skipped.append((d, 'in progress (.raw/.partial present)')); continue
        if any(time.time() - os.path.getmtime(os.path.join(d, f)) < 900 for f in files if f.endswith('.fil')):
            skipped.append((d, 'a .fil was modified in the last 15 min')); continue
        prods = {}
        for f in files:
            m = PAT.match(f)
            if m: prods.setdefault(m.group('p'), {})[m.group('s')] = os.path.join(d, f)
        mirror_d = os.path.join(MIRROR, date, tid)
        have = set(os.listdir(d)) | (set(os.listdir(mirror_d)) if os.path.isdir(mirror_d) else set())
        for p, v in sorted(prods.items()):
            if any(h.endswith('.png') and f'.rawspec.{p}' in h for h in have):
                continue
            if '_bugged' in v and '_diced' not in v and '' not in v:
                skipped.append((v['_bugged'], 'bugged, _diced not written yet')); continue
            src = v.get('') or v.get('_diced') or v.get('_bugged')
            png_name = os.path.basename(src)[:-4] + '.png'
            out = os.path.join(d, png_name) if os.access(d, os.W_OK) else os.path.join(mirror_d, png_name)
            jobs.append((src, p, out))
    return jobs, skipped


def run_one(src, p, out):
    import matplotlib; matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    spec = importlib.util.spec_from_file_location('plot_bandpass', PB)
    pb = importlib.util.module_from_spec(spec); spec.loader.exec_module(pb)
    import your
    os.makedirs(os.path.dirname(out), exist_ok=True)
    t0 = time.time()
    fil = your.Your(src)
    getattr(pb, f'plot_{p}')(fil, fil.your_header, out, station=CODE)
    plt.close('all')
    return time.time() - t0


def main():
    ap = argparse.ArgumentParser(); ap.add_argument('--dry-run', action='store_true'); ap.add_argument('--workers', type=int, default=2)
    a = ap.parse_args()
    jobs, skipped = plan()
    print(f'{len(jobs)} plots to make; {len(skipped)} skipped', flush=True)
    for s in skipped: print('SKIP', *s, flush=True)
    if a.dry_run:
        for j in jobs: print('PLAN', *j)
        return
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    new = not os.path.exists(LOG)
    with open(LOG, 'a') as log:
        if new: log.write('utc\tsource_fil\tproduct\tpng\tstatus\tseconds_or_error\n')
        with ProcessPoolExecutor(a.workers) as ex:
            futs = {ex.submit(run_one, *j): j for j in jobs}
            for f in as_completed(futs):
                src, p, out = futs[f]
                now = datetime.datetime.utcnow().isoformat(timespec='seconds')
                try:
                    dt = f.result(); log.write(f'{now}\t{src}\t{p}\t{out}\tOK\t{dt:.0f}\n'); print('OK', out, flush=True)
                except Exception as e:
                    log.write(f'{now}\t{src}\t{p}\t{out}\tERROR\t{type(e).__name__}: {e}\n'); print('ERROR', src, e, flush=True)
                log.flush()


if __name__ == '__main__':
    main()
