#!/usr/bin/env python
"""Plot narrowband hits from a turboSETI-format .dat file (BLISS `-o file dat` or turboSETI output):
x = frequency [MHz], y = drift rate [Hz/s], marker area scales with SNR. Uses scienceplots.

Usage: bliss_plot.py <hits.dat> [more.dat ...] <out.png>
Several .dat files (e.g. turboSETI split parts) are combined into one plot.
"""
import sys, os
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import scienceplots  # noqa: F401  (registers the 'science' styles)


def read_dat(fn):
    rows, src, mjd = [], '', ''
    for line in open(fn, errors='replace'):
        if line.startswith('#'):
            if 'Source:' in line: src = line.split('Source:')[1].split()[0]
            if 'MJD:' in line: mjd = line.split('MJD:')[1].split()[0]
            continue
        p = line.split()
        if len(p) >= 5:
            try: rows.append((float(p[3]), float(p[1]), float(p[2])))     # Uncorrected_Frequency, Drift_Rate, SNR
            except ValueError: pass
    return np.array(rows).reshape(-1, 3), src, mjd


def main(dats, out):
    hits, src, mjd = [], '', ''
    for d in dats:
        h, s, m = read_dat(d); hits.append(h); src = src or s; mjd = mjd or m
    h = np.vstack(hits) if hits else np.zeros((0, 3))
    plt.style.use(['science', 'no-latex'])
    fig, ax = plt.subplots(figsize=(7, 4))
    size = lambda snr: 4 + 0.6 * np.clip(snr, 0, 1000)         # marker area grows linearly with SNR
    if len(h):
        order = np.argsort(h[:, 2])                              # largest SNR drawn last
        ax.scatter(h[order, 0], h[order, 1], s=size(h[order, 2]), facecolors='none', edgecolors='k', linewidths=0.6, alpha=0.8)
        for v in (10, 50, 200):
            ax.scatter([], [], s=size(v), facecolors='none', edgecolors='k', linewidths=0.6, label=f'SNR {v}')
        ax.legend(loc='upper right', frameon=True, fontsize=7, title='Marker size', title_fontsize=7)
    else:
        ax.text(0.5, 0.5, 'No hits above threshold', transform=ax.transAxes, ha='center', va='center')
    ax.axhline(0, color='0.6', lw=0.5, zorder=0)
    ax.set_xlabel('Frequency [MHz]')
    ax.set_ylabel('Drift rate [Hz/s]')
    ax.set_title(f"{src or os.path.basename(dats[0]).split('.')[0]}  MJD {mjd}  ({len(h)} hits)", fontsize=8)
    fig.savefig(out, dpi=200, bbox_inches='tight')
    print(f'Saved {out} ({len(h)} hits)')


if __name__ == '__main__':
    if len(sys.argv) < 3: sys.exit(__doc__)
    main(sys.argv[1:-1], sys.argv[-1])
