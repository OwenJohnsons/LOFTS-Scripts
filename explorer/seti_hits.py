#!/usr/bin/env python3
"""Plots for one BLISS or turboSETI run (seti_job.sh, last step), written into <run dir>:
  <name>_hits.png        all hits, frequency vs drift rate, marker area ~ SNR (bliss_plot.py, unchanged)
  hit_NNNN.png           dynamic spectrum around each of the <maxplot> highest-SNR hits, read from the searched .h5
                         with blimpy Waterfall(f_start, f_stop) (only that frequency slice is loaded); the dashed line
                         is the hit's drift track (see below)
The hit table is the turboSETI-format .dat that both turboSETI and BLISS (`-o <file> dat`) write:
  Top_Hit_#  Drift_Rate  SNR  Uncorrected_Frequency  Corrected_Frequency  Index  freq_start  freq_end ...
Drift track: drawn as f(t) = f_hit + drift * t, t from the first spectrum, i.e. taking the reported frequency as the
frequency at the start of the scan. Checked on the 2026-12-01 turboSETI test (59823.43889): the track follows the signal
for hits with drift +1.58 and -1.60 Hz/s.
Usage: seti_hits.py <hits.dat> <searched.h5> <run dir> <maxplot>
"""
import os, sys, subprocess
import numpy as np
import matplotlib; matplotlib.use('Agg')
import matplotlib.pyplot as plt
from blimpy import Waterfall

HERE = os.path.dirname(os.path.abspath(__file__))


def read_hits(fn):
    rows = []
    for line in open(fn, errors='replace'):
        if line.startswith('#'): continue
        p = line.split()
        if len(p) >= 8:
            try: rows.append(dict(drift=float(p[1]), snr=float(p[2]), freq=float(p[3]), fstart=float(p[6]), fend=float(p[7])))
            except ValueError: pass
    return rows


def main():
    dat, h5, out, maxplot = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
    name = os.path.basename(dat)[:-4]
    subprocess.run([sys.executable, os.path.join(HERE, 'bliss_plot.py'), dat, os.path.join(out, f'{name}_hits.png')], check=True)
    # finite SNR only: turboSETI gives SNR inf in a constant (e.g. all-zero) coarse channel; same ranking as server.py
    hits = sorted((h for h in read_hits(dat) if np.isfinite(h['snr'])), key=lambda h: -h['snr'])[:maxplot]
    w0 = Waterfall(h5, load_data=False)
    tobs = w0.n_ints_in_file * w0.header['tsamp']
    df = abs(w0.header['foff'])                                   # MHz per fine channel
    for i, h in enumerate(hits):
        half = max(abs(h['drift']) * tobs * 1e-6, 64 * df)          # MHz: full drift excursion, at least 64 fine channels
        lo, hi = min(h['fstart'], h['fend'], h['freq'] - half), max(h['fstart'], h['fend'], h['freq'] + half)
        wf = Waterfall(h5, f_start=lo, f_stop=hi)
        d = wf.data[:, 0, :].astype(float)
        # frequencies of the loaded slice: blimpy 2.1.2 get_freqs() returns the whole band, not the selection
        f = wf.header['fch1'] + (wf.container.chan_start_idx + np.arange(d.shape[1])) * wf.header['foff']
        if f[0] > f[-1]: f, d = f[::-1], d[:, ::-1]
        nint = d.shape[0]; tsamp = wf.header['tsamp']
        t = np.arange(nint) * tsamp
        fig, ax = plt.subplots(figsize=(6, 4))
        x0 = h['freq']
        ext = [(f[0] - x0) * 1e6, (f[-1] - x0) * 1e6, t[-1] + tsamp, 0]
        lo_c, hi_c = np.percentile(d, [5, 99.5])                    # robust colour range (bright hits dominate the std)
        ax.imshow(d, aspect='auto', extent=ext, cmap='viridis', interpolation='nearest', vmin=lo_c, vmax=hi_c if hi_c > lo_c else None)
        ax.plot(h['drift'] * (t + tsamp / 2), t + tsamp / 2, 'w--', lw=0.8, alpha=0.7)
        ax.set_xlabel(f'Frequency − {x0:.6f} MHz [Hz]'); ax.set_ylabel('Time [s]')
        ax.set_title(f"#{i + 1}  SNR {h['snr']:.1f}  drift {h['drift']:+.4f} Hz/s", fontsize=10)
        fig.tight_layout(); fig.savefig(os.path.join(out, f'hit_{i:04d}.png'), dpi=90); plt.close(fig)
    allh = read_hits(dat); nbad = sum(not np.isfinite(h['snr']) for h in allh)
    print(f'{len(allh)} hits ({nbad} with non-finite SNR, not plotted); plotted the {len(hits)} highest-SNR -> {out}')


if __name__ == '__main__':
    main()
