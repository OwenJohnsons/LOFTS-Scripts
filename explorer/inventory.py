#!/usr/bin/env python
"""Live per-scan inventory for the LOFTS explorer (one station, configured by site.json).

Same rules as census/common_export.py (the CSV sent to the Manager session), but:
  * voltages and voltage headers are found by walking cfg['voltage_roots'] on every scan (not a stored index);
  * per-scan file lists (voltages, filterbanks) are returned for the explorer's expand panel;
  * 'in_progress' = .raw/.partial files in the scan's filterbank dir, or a .fil written in the last 10 min
    (no hard-coded queue list);
  * sheet membership uses the master-sheet CSV on disk (cfg['sheet_csv']).
Self-contained (header reader and lane-duplication check copied from bandpass-bug/detect_lane_dup_standalone.py)
so the same file runs on SE607. Read-only on all data.
"""
import os, re, csv, glob, math, time, struct, datetime, collections as C
import numpy as np

LOFTS = re.compile(r'LOFTS\d{4}')
ISO = re.compile(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)')
FILRE = re.compile(r'^(?P<t>.+)\.rawspec\.(?P<p>000[0-2])(?P<s>(?:_bugged|_diced|_partial)?(?:_8bit)?)\.fil$')
MJD0 = datetime.datetime(1858, 11, 17)
SB_PER_LANE, NCOARSE, COARSE_BW = 122, 412, 0.1953125


# ---------- Sigproc header + lane-duplication check (copied from detect_lane_dup_standalone.py) ----------
def read_header(fn):
    h = {}
    with open(fn, 'rb') as f:
        def rs():
            n = struct.unpack('i', f.read(4))[0]; return f.read(n).decode()
        assert rs() == 'HEADER_START'
        while True:
            k = rs()
            if k == 'HEADER_END': break
            if k in ('source_name', 'rawdatafile'): h[k] = rs()
            elif k in ('telescope_id', 'machine_id', 'data_type', 'nchans', 'nbits', 'nifs', 'nbeams', 'ibeam', 'barycentric', 'pulsarcentric'):
                h[k] = struct.unpack('i', f.read(4))[0]
            else:
                h[k] = struct.unpack('d', f.read(8))[0]
        h['hdrlen'] = f.tell()
    return h


def check(fn, nspec=8):
    h = read_header(fn)
    dt = {32: np.float32, 16: np.uint16, 8: np.uint8}[h['nbits']]
    nch, nif = h['nchans'], h['nifs']
    L = SB_PER_LANE * int(round(nch / NCOARSE))
    mm = np.memmap(fn, dtype=dt, mode='r', offset=h['hdrlen'])
    nsamp = mm.size // (nch * nif)
    mm = mm[:nsamp * nch * nif].reshape(nsamp, nif, nch)
    used, e01, e12 = 0, [], []
    for i in np.linspace(0, nsamp - 1, min(nspec * 2, nsamp)).astype(int):
        s = np.asarray(mm[i, 0, :3 * L])
        if not s[:L].any() or not s[L:2 * L].any(): continue
        e01.append(np.mean(s[:L] == s[L:2 * L])); e12.append(np.mean(s[L:2 * L] == s[2 * L:3 * L])); used += 1
        if used == nspec: break
    if used == 0: return 'NO_DATA'
    e01, e12 = float(np.mean(e01)), float(np.mean(e12))
    return 'BUGGED' if e01 > 0.99 and e12 > 0.99 else 'CLEAN' if e01 < 0.01 and e12 < 0.01 else 'CHECK_BY_EYE'


# ---------- helpers ----------
def iso_from_mjd(m): return (MJD0 + datetime.timedelta(days=m)).strftime('%Y-%m-%dT%H:%M:%S')
def mjd_from_iso(s): return (datetime.datetime.strptime(s, '%Y-%m-%dT%H:%M:%S') - MJD0).total_seconds() / 86400
def sexa(v, ra):
    s = -1 if v < 0 else 1; v = abs(v); a = int(v // 10000); b = int((v % 10000) // 100); c = v % 100
    return s * (a + b / 60 + c / 3600) * (15 if ra else 1)


def target_of(path):
    parts = path.split('/')
    for i, p in enumerate(parts):
        if p.startswith('sess_sid') and i + 1 < len(parts):
            t = parts[i + 1]
            return (t[5:] if t.startswith('scan_') else t), p[8:16]
        m = re.match(r'^(\d{14})(.+)$', p)
        if m: return m.group(2), m.group(1)[:8]
    return None, None


_hcache, _bcache = {}, {}          # path -> (size, mtime, value)


def cached_by_stat(cache, path, fn):
    st = os.stat(path); k = (st.st_size, st.st_mtime)
    if path in cache and cache[path][0] == k: return cache[path][1]
    v = fn(path); cache[path] = (k, v); return v


def walk_files(roots):
    """Yield (inode, size, path, link_state) for files. Symlinks are followed when the target exists
    (size/inode of the target, so they dedupe with the real file); broken symlinks are yielded with
    size 0 and link_state 'broken' so they are reported, never counted as data."""
    for root in roots:
        if not os.path.isdir(root): continue
        for dp, dns, fns in os.walk(root, followlinks=False):
            for f in fns:
                p = os.path.join(dp, f)
                try:
                    if os.path.islink(p):
                        if os.path.exists(p):
                            st = os.stat(p); yield st.st_ino, st.st_size, p, 'ok'
                        else:
                            yield ('broken', p), 0, p, 'broken'
                    else:
                        st = os.lstat(p); yield st.st_ino, st.st_size, p, ''
                except OSError:
                    continue


# ---------- main ----------
def build(cfg):
    t0 = time.time()
    ROOT, station = cfg['lofts_root'], cfg['station']
    PORT = re.compile(rf"udp_(?:{station}_)?{cfg['port_prefix']}(\d)")
    warnings = []

    # voltages + headers
    vgroups = C.defaultdict(lambda: {'ports': {}, 'files': {}, 'dirs': set(), 'night': set()})
    headers, ino_key = {}, {}
    entries = sorted(walk_files(cfg['voltage_roots']), key=lambda x: ('/lane' in x[2], x[3] == 'ok'))
    for ino, size, p, link in entries:
        b = os.path.basename(p)
        if b.endswith('_bfs.h') or b == 'metadata.h':
            headers.setdefault(os.path.dirname(p), p); continue
        if not b.endswith('.zst'): continue
        m, pm = ISO.search(b), PORT.search(b)
        tid, night = target_of(p)
        if not (m and pm and tid):
            warnings.append(f'unparsed voltage path {p}'); continue
        lid = LOFTS.search(p); tid = lid.group(0) if lid else tid
        key = ino_key.setdefault(ino, (tid, m.group(1)))
        g = vgroups[key]; port = int(pm.group(1))
        g['ports'][port] = max(g['ports'].get(port, 0), size)
        if link == 'broken': g['broken'] = g.get('broken', 0) + 1
        fe = g['files'].setdefault(ino, {'path': p, 'size': size, 'lane': port, 'aliases': [], 'broken_symlink': link == 'broken'})
        if fe['path'] != p: fe['aliases'].append(p)
        g['dirs'].add(os.path.dirname(p)); g['night'].add(night)
    for hp in glob.glob(f"{cfg.get('staging', '')}/sess_sid*/scan_*/*/*_bfs.h"):
        headers.setdefault(os.path.dirname(hp), hp)

    def header_radec(g, tid, night):
        cands = [c for d in g['dirs'] for c in (headers.get(d), headers.get(os.path.dirname(d))) if c]
        if not cands:
            cands = [h for h in headers.values() if '/staging/' in h and f'scan_{tid}/' in h and f'sess_sid{night}' in h]
        for hp in cands:
            txt = open(hp, errors='replace').read()
            m = re.search(r'--digdir=([-\d.eE]+),([-\d.eE]+)', txt) or re.search(r'--anadir=([-\d.eE]+),([-\d.eE]+)', txt)
            if m: return math.degrees(float(m.group(1))), math.degrees(float(m.group(2))), txt.startswith('# RECONSTRUCTED'), hp
        return None, None, False, ''

    # filterbanks
    fgroups = C.defaultdict(lambda: C.defaultdict(dict)); extra = set(); fsize = {}
    for p in glob.glob(f'{ROOT}/20[0-9][0-9]-[0-9][0-9]-[0-9][0-9]/*/*.fil'):
        date, tdir, b = p.split('/')[-3:]
        m = FILRE.match(b)
        if not m: extra.add((date, tdir)); continue
        fgroups[(date, tdir)][m.group('p')][m.group('s') or ''] = p
        try: fsize[p] = os.path.getsize(p)
        except OSError: pass

    bug = {}
    for tsv in sorted(glob.glob(cfg.get('bug_tsv_glob', '') or '/nonexistent')):
        for r in csv.DictReader(open(tsv), delimiter='\t'):
            bug[tuple(r['file'].split('/')[-3:-1])] = r['verdict']
    in_sheet = set()
    if os.path.exists(cfg.get('sheet_csv', '')):
        for r in csv.DictReader(open(cfg['sheet_csv'])):
            if r.get('station') == cfg['sheet_station'] and r.get('filename'):
                in_sheet.add(tuple(r['filename'].split('/')[-3:-1]))
    running = os.popen('ps -eo args').read()
    dicing_running = 'dice_bugged' in running

    def hdr(f): return cached_by_stat(_hcache, f, read_header)

    def fil_info(prods):
        pick = lambda pr: prods.get(pr, {}).get('') or prods.get(pr, {}).get('_bugged') or prods.get(pr, {}).get('_partial')
        tobs, tstart, ra, dec = 0.0, None, None, None
        for pr in prods:
            f = pick(pr) or prods[pr].get('_diced')
            h = hdr(f)
            ns = (fsize.get(f, os.path.getsize(f)) - h['hdrlen']) // (h['nchans'] * h['nifs'] * h['nbits'] // 8)
            tobs = max(tobs, ns * h['tsamp'])
            if tstart is None: tstart = h['tstart']; ra = sexa(h['src_raj'], True); dec = sexa(h['src_dej'], False)
        fch1 = fres = None
        f1 = pick('0001')
        if f1: h = hdr(f1); fch1, fres = h['fch1'], h['foff'] * 1e3
        return tobs, tstart, ra, dec, fch1, fres

    # match filterbank dirs to voltage scans
    staged, used_v = [], set()
    for (date, tdir), prods in sorted(fgroups.items()):
        try:
            tobs, tstart, ra, dec, fch1, fres = fil_info(prods)
        except Exception as e:
            warnings.append(f'header read failed in {date}/{tdir}: {e}'); continue
        tid = LOFTS.search(tdir).group(0) if LOFTS.search(tdir) else tdir
        flags, best = [], None
        for k in vgroups:
            if k not in used_v and k[0] == tid and abs((mjd_from_iso(k[1]) - tstart) * 86400) < 3600: best = k; break
        if best is None:
            for k in vgroups:
                if k not in used_v and abs((mjd_from_iso(k[1]) - tstart) * 86400) < 300:
                    best = k; flags.append(f'voltage_id_differs:{k[0]}'); break
        if best: used_v.add(best)
        staged.append(dict(date=date, tdir=tdir, tid=tid, prods=prods, tobs=tobs, tstart=tstart, ra=ra, dec=dec,
                           fch1=fch1, fres=fres, g=vgroups[best] if best else None, flags=flags, viso=best[1] if best else None))
    for k, g in sorted(vgroups.items(), key=lambda x: x[0][1]):
        if k in used_v: continue
        night = sorted(g['night'])[0]
        staged.append(dict(date=f'{night[:4]}-{night[4:6]}-{night[6:]}', tdir=k[0], tid=k[0], prods={}, tobs=None,
                           tstart=None, ra=None, dec=None, fch1=None, fres=None, g=g, flags=[], viso=k[1]))

    rows = []
    for r in sorted(staged, key=lambda r: (r['date'], r['tid'])):
        g, prods, flags, tid = r['g'], r['prods'], r['flags'], r['tid']
        kind = 'survey' if LOFTS.fullmatch(tid) else 'other'
        real = sorted(p for p, s in (g['ports'].items() if g else []) if s > 13)
        d = f"{ROOT}/{r['date']}/{r['tdir']}"
        fil_files = sorted(({'path': p, 'size': fsize.get(p, 0), 'product': pr, 'variant': s.strip('_') or 'original'}
                            for pr, v in prods.items() for s, p in v.items()), key=lambda x: x['path'])
        dir_files = os.listdir(d) if os.path.isdir(d) else []
        raw_present = any(f.endswith('.raw') for f in dir_files)
        job_on_dir = d in running or f"/{r['tdir']}.rawspec" in running or f"{r['tdir']}.[[iter]]" in running
        in_prog = raw_present and job_on_dir
        if raw_present and not job_on_dir: flags.append('raw_files_present_no_job_running')
        if any(f.endswith('.partial') for f in dir_files) and dicing_running: flags.append('dicing_in_progress')
        if in_prog:
            flags.append('in_progress'); prods = {}
            r.update(tobs=None, tstart=None, ra=None, dec=None, fch1=None, fres=None)
        full = set(prods) >= {'0000', '0001', '0002'}
        if prods and not full: flags.append('missing_products')
        status = ('processed_voltages_remain' if real else 'processed') if prods else ('unprocessed_real_voltages' if real else 'no_data')
        if r['tstart'] is not None: utc = iso_from_mjd(r['tstart'])
        elif g: utc = r.get('viso') or ''; flags.append('utc_from_voltage_filename')
        else: utc = ''
        ra, dec = r['ra'], r['dec']
        vra, vdec, recon, vhdr = header_radec(g, tid, r['date'].replace('-', '')) if g else (None, None, False, '')
        if ra is None and vra is not None:
            ra, dec = vra, vdec; flags.append('radec_from_voltage_header')
            if recon: flags.append('reconstructed_header')
        elif ra is not None and vra is not None:
            sep = math.degrees(math.acos(min(1, math.sin(math.radians(dec)) * math.sin(math.radians(vdec)) +
                  math.cos(math.radians(dec)) * math.cos(math.radians(vdec)) * math.cos(math.radians(ra - vra)))))
            if sep > 0.1: flags.append(f'fil_radec_differs_from_voltage_header_by_{sep:.2f}deg')
        key = (r['date'], r['tdir'])
        if not prods or '0002' not in prods: bb = 'NA'
        elif key in bug: bb = bug[key]
        elif any(s == '_partial' for pr in prods.values() for s in pr): bb = 'NA'
        elif cfg.get('live_bug_check'):
            f = prods['0002'].get('') or prods['0002'].get('_bugged')
            try: bb = cached_by_stat(_bcache, f, check) if f else 'NA'
            except Exception: bb = 'ERROR'
            bb = bb if bb in ('BUGGED', 'CLEAN', 'NA') else 'ERROR'
        else: bb = 'NA'
        if bb == 'BUGGED':
            if all('_diced' in prods[p] for p in prods): diced = 'yes'
            elif not os.access(d, os.W_OK): diced = 'blocked'
            else:
                diced = 'no'
                if dicing_running and 'dicing_in_progress' not in flags: flags.append('dicing_in_progress')
        else: diced = 'na'
        if any('_partial' in prods[p] for p in prods): flags.append('partial')
        if kind == 'survey' and r['tobs'] is not None and r['tobs'] < 4500: flags.append('truncated')
        if kind == 'survey' and prods and key not in in_sheet: flags.append('not_in_sheet')
        if key in extra: flags.append('extra_non_rawspec_fil')
        if g and len({x for x in g['dirs'] if '/lane' not in x}) > 1: flags.append('voltage_copies_in_multiple_dirs')
        if r['fres'] is not None and r['fres'] < 0: flags.append('descending_band')
        if g and g.get('broken'): flags.append(f"{g['broken']}_voltage_files_are_broken_symlinks")
        vfiles = sorted(g['files'].values(), key=lambda x: (x['lane'], x['path'])) if g else []
        rows.append({
            'station': station, 'night_date': r['date'], 'id': tid, 'dir': r['tdir'], 'kind': kind, 'utc_start': utc,
            'status': status, 'n_real_voltage_files': len(real), 'lanes_present': ''.join(map(str, real)),
            'fil_products': ';'.join(str(int(p)) for p in sorted(prods)),
            'fil_tobs_s': '' if r['tobs'] is None else f"{r['tobs']:.1f}",
            'fch1_mhz': '' if r['fch1'] is None else f"{r['fch1']:.5f}", 'fres_khz': '' if r['fres'] is None else f"{r['fres']:.5f}",
            'bandpass_bug': bb, 'diced': diced, 'ra_deg': '' if ra is None else f'{ra:.4f}', 'dec_deg': '' if dec is None else f'{dec:.4f}',
            'flags': ';'.join(flags), 'voltage_files': vfiles, 'voltage_header': vhdr, 'fil_files': fil_files, 'fil_dir': d if os.path.isdir(d) else '',
        })
    prow, pwarn = project_rows(cfg, hdr)
    rows += prow; warnings += pwarn
    return {'station': station, 'generated_utc': datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
            'scan_seconds': round(time.time() - t0, 1), 'warnings': warnings[:50], 'n_warnings': len(warnings), 'rows': rows}


PROJRE = re.compile(r'^(?P<t>.+?)\.(?P<f>rawspec|bary|topo)\.(?P<p>\d{4})(?P<s>[^.]*)\.fil$')
DATERE = re.compile(r'(?<!\d)(20\d\d-\d\d-\d\d)(?!\d)')


def project_rows(cfg, hdr):
    """Filterbanks of other projects, listed but not processed by the explorer. Site key project_fil_roots:
    [{"root": dir, "exclude": [subdirs], "tags": {subdir: tag}}]. Every *.fil under each non-excluded subdir of root
    (symlinks not followed) becomes part of one row per (directory, target): target and product from
    <target>.<rawspec|bary|topo>.<NNNN>[suffix].fil, otherwise the whole file name is the target. kind = the tag of
    the subdir, or the subdir name; night_date = the first YYYY-MM-DD in the path, else the header start date."""
    rows, warnings = [], []
    for spec in cfg.get('project_fil_roots', []):
        root = spec['root']; excl = set(spec.get('exclude', [])); tags = spec.get('tags', {})
        if not os.path.isdir(root): continue
        groups = C.defaultdict(list)
        for proj in sorted(os.listdir(root)):
            top = os.path.join(root, proj)
            if proj in excl or proj.startswith('.') or not os.path.isdir(top): continue
            for dp, dns, fns in os.walk(top, onerror=lambda e: None):
                dns.sort()
                for f in sorted(fns):
                    if not f.endswith('.fil'): continue
                    m = PROJRE.match(f)
                    if m: t, pr, var = m.group('t'), m.group('p'), (m.group('s').strip('_') or ('original' if m.group('f') == 'rawspec' else m.group('f')))
                    else: t, pr, var = f[:-4], '', 'other'
                    groups[(proj, dp, t)].append((os.path.join(dp, f), pr, var))
        for (proj, dp, t), files in sorted(groups.items()):
            flags, fil_files, tobs, h0 = [], [], None, None
            for p, pr, var in files:
                try: size = os.path.getsize(p)
                except OSError: continue
                fil_files.append({'path': p, 'size': size, 'product': pr, 'variant': var})
                if size == 0: flags.append(f'empty_file:{os.path.basename(p)}'); continue
                try:
                    h = hdr(p)
                    ns = (size - h['hdrlen']) // (h['nchans'] * h['nifs'] * h['nbits'] // 8)
                    tobs = max(tobs or 0.0, ns * h['tsamp'])
                    if h0 is None or pr == '0001': h0 = h
                except Exception as e:
                    flags.append(f'header_unreadable:{os.path.basename(p)}'); warnings.append(f'project header {p}: {e}')
            md = DATERE.search(os.path.relpath(dp, root))
            night = md.group(1) if md else (iso_from_mjd(h0['tstart'])[:10] if h0 else '')
            if not md: flags.append('date_from_header' if h0 else 'no_date')
            ra = sexa(h0['src_raj'], True) if h0 else None; dec = sexa(h0['src_dej'], False) if h0 else None
            prods = sorted({f['product'] for f in fil_files})
            rows.append({
                'station': cfg['station'], 'night_date': night, 'id': t, 'dir': os.path.relpath(dp, root) + '/' + t,
                'kind': tags.get(proj, proj), 'project': proj, 'utc_start': iso_from_mjd(h0['tstart']) if h0 else '',
                'status': 'processed', 'n_real_voltage_files': 0, 'lanes_present': '',
                'fil_products': ';'.join(str(int(p)) if p else 'fil' for p in prods),
                'fil_tobs_s': '' if tobs is None else f'{tobs:.1f}',
                'fch1_mhz': f"{h0['fch1']:.5f}" if h0 else '', 'fres_khz': f"{h0['foff'] * 1e3:.5f}" if h0 else '',
                'bandpass_bug': 'NA', 'diced': 'na', 'ra_deg': '' if ra is None else f'{ra:.4f}', 'dec_deg': '' if dec is None else f'{dec:.4f}',
                'flags': ';'.join(['other_project'] + flags), 'voltage_files': [], 'voltage_header': '', 'fil_files': fil_files, 'fil_dir': dp,
            })
    return rows, warnings


if __name__ == '__main__':
    import json, sys
    cfg = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'site.json')))
    out = build(cfg)
    print(out['generated_utc'], out['scan_seconds'], 's', len(out['rows']), 'rows', out['n_warnings'], 'warnings')
    print(C.Counter(r['status'] for r in out['rows']))
