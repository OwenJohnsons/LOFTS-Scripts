#!/usr/bin/env python
"""De-dispersion plan for TransientX, computed with the method of Owen Johnson's DM-me-maybe.py
(OwenJohnsons/pulsar-scripts @ bd5dc70, DM-Calculations/DM-me-maybe.py). The functions dmdelay_exact,
optimize_ddm, magnitudes, nearest_value and the "Suggested DM Plan" loop are copied from that script unchanged
in logic; only the printing/plotting is dropped and the plan is returned as data.

Output is TransientX's ddplan.txt format (ypmen/TransientX examples/ddplan.txt):
    # td fd dms ddm ndm snrloss maxwidth(s)
DM-me-maybe.py gives dms (segment start), ddm and ndm per segment. It does not choose time/frequency
downsampling, so td = fd = 1 for every segment; snrloss and maxwidth are taken from the TransientX settings.

Usage: ddplan.py <file.fil> <dmin> <dmax> [snrloss] [maxwidth_s]
"""
import sys
import numpy as np

DM_constant = 4.148064239e3  # MHz^2 pc^-1 cm^3 s  (as in DM-me-maybe.py)


def dmdelay_exact(DM, f_high_mhz, f_low_mhz):
    DM = np.asarray(DM, dtype=float)
    fh2 = np.asarray(f_high_mhz, dtype=float) ** 2
    fl2 = np.asarray(f_low_mhz, dtype=float) ** 2
    return DM_constant * DM * (1.0 / fl2 - 1.0 / fh2)


def optimize_ddm(dm_grid, f_low_mhz, f_high_mhz, df_mhz):
    dm_grid = np.asarray(dm_grid, dtype=float)
    fl = np.arange(f_low_mhz, f_high_mhz, df_mhz)
    fh = np.clip(fl + df_mhz, None, f_high_mhz)
    valid = fh > fl
    fl, fh = fl[valid], fh[valid]
    inv2_span = (fl ** -2 - fh ** -2)
    t_chan_max_s = np.max(DM_constant * dm_grid[:, None] * inv2_span[None, :], axis=1)
    band_span_inv2 = (f_low_mhz ** -2 - f_high_mhz ** -2)
    return (2.0 * t_chan_max_s) / (DM_constant * band_span_inv2)


def nearest_value(value, array):
    return int((np.abs(np.asarray(array) - value)).argmin())


def magnitudes(arr, step=0.5):
    arr = np.array(arr)
    log_vals = np.log10(arr)
    result = [arr[0]]
    cur_val = log_vals[0] - step
    for val, logv in zip(arr[1:], log_vals[1:]):
        if logv <= cur_val:
            result.append(val)
            cur_val = logv - step
    return np.array(result)


def plan(flow, ftop, df, dmin, dmax):
    """Segments [(dm_start, dm_stop, ddm, n_trials)] exactly as DM-me-maybe.py's 'Suggested DM Plan'."""
    dms = np.linspace(dmin, dmax, 1000)
    with np.errstate(divide='ignore'):
        ddms = optimize_ddm(dms, flow, ftop, df)
        ndms = 1 / ddms
    plan_lims = magnitudes(ndms, step=0.5)
    plan_idxs = [nearest_value(val, ndms) for val in plan_lims]
    segs = []
    for i in range(len(plan_idxs) - 1):
        start_idx, stop_idx = plan_idxs[i], plan_idxs[i + 1]
        dm_start, dm_stop, delta_dm = dms[start_idx], dms[stop_idx], ddms[stop_idx]
        segs.append((float(dm_start), float(dm_stop), float(delta_dm), int(np.ceil((dm_stop - dm_start) / delta_dm))))
        if i == len(plan_idxs) - 2 and dm_stop < dmax:           # fill to maxDM
            stop_idx = len(dms) - 1
            dm_start, dm_stop, delta_dm = dm_stop, dmax, ddms[stop_idx]
            segs.append((float(dm_start), float(dm_stop), float(delta_dm), int(np.ceil((dm_stop - dm_start) / delta_dm))))
    if not segs:                                                # range too narrow for a magnitude step: one segment
        delta_dm = ddms[-1]
        segs.append((float(dmin), float(dmax), float(delta_dm), int(np.ceil((dmax - dmin) / delta_dm))))
    return segs


def band_from_header(h):
    """flow/ftop/df [MHz] and dt [ms] from a Sigproc header (channel edges, ascending or descending band)."""
    df = abs(h['foff']); n = h['nchans']
    f_first = h['fch1'] - 0.5 * h['foff']
    f_last = f_first + n * h['foff']
    return min(f_first, f_last), max(f_first, f_last), df, h['tsamp'] * 1e3


def ddplan_text(segs, snrloss=0.1, maxwidth=0.05):
    lines = ['# td fd dms ddm ndm snrloss maxwidth(s)']
    for s0, s1, ddm, n in segs:
        lines.append(f'1 1 {s0:.3f} {ddm:.4f} {n} {snrloss} {maxwidth}')
    return '\n'.join(lines) + '\n'


if __name__ == '__main__':
    import os
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from inventory import read_header
    fn, dmin, dmax = sys.argv[1], float(sys.argv[2]), float(sys.argv[3])
    snrloss = float(sys.argv[4]) if len(sys.argv) > 4 else 0.1
    maxw = float(sys.argv[5]) if len(sys.argv) > 5 else 0.05
    flow, ftop, df, dt = band_from_header(read_header(fn))
    segs = plan(flow, ftop, df, dmin, dmax)
    print(f'# band {flow:.3f}-{ftop:.3f} MHz, df {df:.6f} MHz, dt {dt:.5f} ms, DM {dmin}-{dmax}; {sum(s[3] for s in segs)} trials')
    print(ddplan_text(segs, snrloss, maxw), end='')
