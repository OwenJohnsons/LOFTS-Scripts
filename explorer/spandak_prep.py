#!/usr/bin/env python3
"""Channel-average a filterbank for SPANDAK/Heimdall (used by spandak_job.sh).

Heimdall does not get through the full 3296-channel LOFTS .0001 product in reasonable time, and the fork's own
reducer (bl_sigproc sum_fil) is not installed here, so channels are averaged here with numpy.
The averaging is the same arithmetic as sigpyproc 1.1.0 FilReader.downsample(ffactor), which this script used before:
mean of ffactor adjacent channels, summed in float64, written back as uint8 (truncated) for 8-bit input or float32
for 32-bit input; nbits unchanged. sigpyproc is no longer used to read the file, because its header parser raises
KeyError on telescope_id values it does not know (the LOFTS rawspec products carry telescope_id = -1).

Output header = the INPUT header, same keys in the same order, with these values changed:
  nchans = nchans_in / ffactor
  descending input band (foff < 0): foff = foff_in * ffactor, fch1 = fch1_in + (ffactor-1)/2 * foff_in
  ascending input band  (foff > 0): CHANNEL ORDER REVERSED so the output runs from high to low frequency, as in the
      files SPANDAK was tested on: foff = -foff_in * ffactor, fch1 = centre of the highest output channel
      = fch1_in + (nchans_in - 1 - (ffactor-1)/2) * foff_in
  telescope_id / machine_id not in sigpyproc's tables (e.g. -1) -> 0, so sigproc/sigpyproc tools can read the file.
The input file is only read. A built-in check recomputes sampled output spectra from the input and compares them.

Usage: spandak_prep.py <input.fil> <output.fil> <ffactor>
       spandak_prep.py --info <input.fil>   -> prints "<nbits> ok" or "<nbits> fix:<reasons>"
         (ok = an 8-bit, descending-band file with known IDs that SPANDAK can read as it is)
"""
import os, sys, struct
import numpy as np
from sigpyproc.params import header_keys
from sigpyproc.io.sigproc import telescope_ids, machine_ids

FMT = {'I': 'i', 'd': 'd', 'b': 'b'}
DTYPE = {8: np.uint8, 32: np.float32}
KNOWN = {'telescope_id': set(telescope_ids.values()), 'machine_id': set(machine_ids.values())}


def read_header(fn):
    """[(key, value, fmt)] in file order, and the header length in bytes."""
    out = []
    with open(fn, 'rb') as f:
        def s():
            n = struct.unpack('i', f.read(4))[0]; return f.read(n).decode('latin-1')
        if s() != 'HEADER_START': raise SystemExit(f'{fn}: not a sigproc filterbank')
        while True:
            k = s()
            if k == 'HEADER_END': return out, f.tell()
            t = header_keys.get(k)
            if t is None: raise SystemExit(f'{fn}: unknown header key {k!r}')
            if t == 'str': out.append((k, s(), 'str'))
            else:
                fmt = FMT[t]; out.append((k, struct.unpack(fmt, f.read(struct.calcsize(fmt)))[0], fmt))


def pack(items):
    w = lambda x: struct.pack('i', len(x)) + x.encode('latin-1')
    b = w('HEADER_START')
    for k, v, fmt in items:
        b += w(k) + (w(v) if fmt == 'str' else struct.pack(fmt, v))
    return b + w('HEADER_END')


def fixes(h):
    r = [f'{k}={h[k]}->0' for k in ('telescope_id', 'machine_id') if k in h and h[k] not in KNOWN[k]]
    if h['foff'] > 0: r.append('ascending band->reversed')
    return r


def average(block, ff, dtype):
    """sigpyproc downsample_2d with tfactor=1: float64 mean of ff adjacent channels, cast to the input dtype."""
    n, c = block.shape
    return block.reshape(n, c // ff, ff).mean(axis=2, dtype=np.float64).astype(dtype)


def main():
    if sys.argv[1] == '--info':
        h = dict((k, v) for k, v, _ in read_header(sys.argv[2])[0])
        r = fixes(h)
        print(h['nbits'], 'fix:' + ','.join(r) if r else 'ok'); return
    src, out, ff = sys.argv[1], sys.argv[2], int(sys.argv[3])
    items, hlen = read_header(src)
    h = dict((k, v) for k, v, _ in items)
    nch, nbits, nifs = h['nchans'], h['nbits'], h.get('nifs', 1)
    if nbits not in DTYPE: raise SystemExit(f'{nbits}-bit data not supported (8 or 32 only, as sigpyproc downsample)')
    if nifs != 1: raise SystemExit(f'nifs={nifs} not supported')
    if nch % ff: raise SystemExit(f'{nch} channels are not divisible by {ff}')
    dt = DTYPE[nbits]
    nsamp = (os.path.getsize(src) - hlen) // (nch * np.dtype(dt).itemsize)
    flip = h['foff'] > 0
    new = {'nchans': nch // ff}
    if flip:
        new['foff'] = -h['foff'] * ff
        new['fch1'] = h['fch1'] + (nch - 1 - (ff - 1) / 2) * h['foff']
    else:
        new['foff'] = h['foff'] * ff
        new['fch1'] = h['fch1'] + (ff - 1) / 2 * h['foff']
    for k in ('telescope_id', 'machine_id'):
        if k in h and h[k] not in KNOWN[k]: new[k] = 0
    inp = np.memmap(src, dtype=dt, mode='r', offset=hlen, shape=(nsamp, nch))
    rows = max(1, (64 << 20) // (nch * np.dtype(dt).itemsize))
    with open(out + '.part', 'wb') as fo:
        fo.write(pack([(k, new.get(k, v), fmt) for k, v, fmt in items]))
        for i in range(0, nsamp, rows):
            o = average(np.asarray(inp[i:i + rows]), ff, dt)
            fo.write(np.ascontiguousarray(o[:, ::-1] if flip else o).tobytes())
    # checks: header keys/values, sample count, and sampled spectra recomputed from the input
    o_items, o_len = read_header(out + '.part')
    o = dict((k, v) for k, v, _ in o_items)
    if [k for k, _, _ in o_items] != [k for k, _, _ in items] or any(
            (abs(o[k] - v) > 1e-9 if isinstance(v, float) else o[k] != v) for k, v in new.items()):
        raise SystemExit('header check failed')
    nsamp_out = (os.path.getsize(out + '.part') - o_len) // (o['nchans'] * np.dtype(dt).itemsize)
    if nsamp_out != nsamp: raise SystemExit(f'sample count changed: {nsamp} -> {nsamp_out}')
    res = np.memmap(out + '.part', dtype=dt, mode='r', offset=o_len, shape=(nsamp, o['nchans']))
    for i in sorted({0, nsamp // 3, 2 * nsamp // 3, nsamp - 1}):
        ref = average(np.asarray(inp[i:i + 1]), ff, dt)[0]
        if flip: ref = ref[::-1]
        if not np.array_equal(ref, res[i]): raise SystemExit(f'data check failed at sample {i}')
        lo = ff * (o['nchans'] - 1) if flip else 0                  # input channels behind output channel 0
        fin = h['fch1'] + (lo + np.arange(ff)) * h['foff']
        if abs(fin.mean() - o['fch1']) > 1e-6: raise SystemExit('frequency check failed')
    del res, inp
    os.replace(out + '.part', out)
    print(f"{src}: {nch} ch x {nbits} bit, fch1 {h['fch1']:.6f}, foff {h['foff']:.6f} MHz, {nsamp} samples")
    print(f"{out}: {o['nchans']} ch x {nbits} bit, fch1 {o['fch1']:.6f}, foff {o['foff']:.6f} MHz, {nsamp_out} samples")
    print('changed in output header/data: ' + ', '.join([f'{k} {h.get(k)}->{v}' for k, v in new.items()] +
          (['channel order reversed (input band ascending)'] if flip else [])))


if __name__ == '__main__':
    main()
