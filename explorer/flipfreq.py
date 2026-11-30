#!/usr/bin/env python
"""Write a copy of a Sigproc filterbank with the channel order reversed (high -> low frequency).

SPANDAK's SP_search_BL.py / Heimdall expect "negative bw and high to low freq order"; LOFTS filterbanks are
ascending (foff > 0). This reverses the channel axis of every spectrum and patches only fch1 and foff in the
header (all other header bytes copied unchanged), so channel i of the output is channel nchans-1-i of the input:
    fch1_new = fch1 + (nchans - 1) * foff,   foff_new = -foff
Verified after writing: 20 spectra compared bit-for-bit against the reversed input, and the file size.
Usage: flipfreq.py <in.fil> <out.fil>
"""
import os, sys, struct
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from inventory import read_header

DT = {32: np.float32, 16: np.uint16, 8: np.uint8}


def patch(raw, key, fmt, value):
    k = struct.pack('i', len(key)) + key.encode()
    pos = raw.find(k)
    if pos < 0 or raw.find(k, pos + 1) >= 0: raise RuntimeError(f'header key {key} not unique')
    v = pos + len(k)
    raw[v:v + struct.calcsize(fmt)] = struct.pack(fmt, value)


def main(src, dst):
    h = read_header(src)
    if h['foff'] < 0: raise SystemExit(f'{src} is already descending (foff={h["foff"]})')
    n, nif = h['nchans'], h['nifs']
    raw = bytearray(open(src, 'rb').read(h['hdrlen']))
    patch(raw, 'fch1', 'd', h['fch1'] + (n - 1) * h['foff'])
    patch(raw, 'foff', 'd', -h['foff'])
    mm = np.memmap(src, dtype=DT[h['nbits']], mode='r', offset=h['hdrlen'])
    ns = mm.size // (n * nif)
    data = mm[:ns * n * nif].reshape(ns, nif, n)
    step = max(1, (256 * 2**20) // (n * nif * mm.itemsize))
    tmp = dst + '.partial'
    with open(tmp, 'wb') as out:
        out.write(raw)
        for i in range(0, ns, step):
            out.write(np.ascontiguousarray(data[i:i + step, :, ::-1]).tobytes())
    g = read_header(tmp)
    out = np.memmap(tmp, dtype=DT[h['nbits']], mode='r', offset=g['hdrlen'])[:ns * n * nif].reshape(ns, nif, n)
    idx = np.linspace(0, ns - 1, min(20, ns)).astype(int)
    assert np.array_equal(np.asarray(out[idx]), np.asarray(data[idx, :, ::-1])), 'data check failed'
    assert os.path.getsize(tmp) == g['hdrlen'] + ns * n * nif * mm.itemsize, 'size check failed'
    os.replace(tmp, dst)
    print(f'wrote {dst}: {ns} spectra x {n} ch, fch1 {g["fch1"]:.6f} MHz, foff {g["foff"]:.6f} MHz (verified)')


if __name__ == '__main__':
    if len(sys.argv) != 3: sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
