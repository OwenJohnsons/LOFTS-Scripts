#!/usr/bin/env python3
"""Summary plot of one SPANDAK run (spandak_job.sh step 3), written to <outdir>/spandak_summary.png.

Left: arrival time vs DM of every clustered Heimdall candidate (coincidencer's *_all.cand, the file
frb_detector_bl.py reads), marker area ~ S/N; the candidates SPANDAK kept (FRBcand) are ringed.
Right: S/N vs DM of the same candidates.
Columns used, as frb_detector_bl.py names them: *_all.cand  snr samp_idx time filter dm_trial dm members ...
                                                FRBcand     snr time samp_idx dm filter prim_beam
Usage: spandak_summary.py <run dir>
"""
import os, sys, glob, json
import numpy as np
import matplotlib; matplotlib.use('Agg')
import matplotlib.pyplot as plt


def load(fn, cols):
    rows = []
    for line in open(fn, errors='replace'):
        c = line.split()
        if len(c) > max(cols.values()):
            try: rows.append([float(c[i]) for i in cols.values()])
            except ValueError: pass
    return np.array(rows).reshape(-1, len(cols))


def main():
    out = os.path.abspath(sys.argv[1])
    subs = [d for d in glob.glob(os.path.join(out, '*')) if os.path.isdir(d)]
    allc = [load(f, {'snr': 0, 'time': 2, 'filter': 3, 'dm': 5}) for d in subs for f in glob.glob(os.path.join(d, '*_all.cand'))]
    frb = [load(os.path.join(d, 'FRBcand'), {'snr': 0, 'time': 1, 'dm': 3, 'filter': 4}) for d in subs if os.path.exists(os.path.join(d, 'FRBcand'))]
    A = np.vstack(allc) if allc else np.zeros((0, 4))
    F = np.vstack(frb) if frb else np.zeros((0, 4))
    try: p = json.load(open(os.path.join(out, 'params.json')))
    except (OSError, ValueError): p = {}
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(13, 5), gridspec_kw={'width_ratios': [2, 1]})
    sz = lambda s: 4 + 3 * np.clip(s - 5, 0, 40)
    if len(A):
        a1.scatter(A[:, 1], A[:, 3], s=sz(A[:, 0]), c='#4c72b0', alpha=.45, lw=0, label=f'Heimdall candidates after coincidencer ({len(A)})')
        a2.scatter(A[:, 3], A[:, 0], s=6, c='#4c72b0', alpha=.45, lw=0)
    if len(F):
        a1.scatter(F[:, 1], F[:, 2], s=sz(F[:, 0]) + 30, facecolors='none', edgecolors='#dd5500', lw=1.4, label=f'kept by SPANDAK, FRBcand ({len(F)})')
        a2.scatter(F[:, 2], F[:, 0], s=30, facecolors='none', edgecolors='#dd5500', lw=1.4)
    a1.set_xlabel('Arrival time [s]'); a1.set_ylabel('DM [pc cm$^{-3}$]'); a1.legend(loc='upper right', fontsize=9)
    a2.set_xlabel('DM [pc cm$^{-3}$]'); a2.set_ylabel('S/N'); a2.set_yscale('log')
    if not len(A): a1.text(.5, .5, 'No Heimdall candidates', transform=a1.transAxes, ha='center')
    title = os.path.basename(os.path.dirname(os.path.dirname(out)))
    if p: title += f"  ·  DM {p.get('lodm', '?'):g}-{p.get('hidm', '?'):g}, S/N >= {p.get('snr_cut', '?'):g}, {p.get('ffactor', '?')}x channel average"
    fig.suptitle(title, fontsize=11)
    fig.tight_layout()
    fig.savefig(os.path.join(out, 'spandak_summary.png'), dpi=110)
    print(f'{len(A)} Heimdall candidates, {len(F)} kept by SPANDAK -> {out}/spandak_summary.png')


if __name__ == '__main__':
    main()
