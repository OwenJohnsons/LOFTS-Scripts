#!/usr/bin/env python
"""LOFTS pointing explorer: a small localhost web app, one instance per station (configured by site.json).

* /api/rows     live per-scan inventory of THIS station (inventory.py), rescanned every cfg['rescan_seconds']
* /api/jobs     what is running on this machine (extraction, rawspec, dicing, plotting) + disk space
* /api/site     station name, peers (other stations' explorer URLs, as seen from the viewer's browser)
* /api/peer-cache  GET/POST: the browser stores the last copy of a peer station's rows here, so a viewer
                   connected to only one station still sees the other station's last-known state
* /api/simbad, /api/sky  SIMBAD cone search and CDS hips2fits sky image (server-side, cached)
* /api/gaia              Gaia DR3 stars (parallax > 10 sigma) in the beam, for the HR diagram (GAVO TAP, cached)
* /file         PNG plots under the LOFTS date dirs, the repo RFI spectrum plots, or explorer/plots

Only coordinates are sent to external services. Binds to 127.0.0.1 only; view it through an SSH tunnel.
Cross-origin requests are accepted only from http://localhost:<port> / http://127.0.0.1:<port> pages.
Usage: python server.py [--port N]   (default: "port" in the site file, else 8765)
"""
import os, re, sys, csv, glob, json, time, shutil, hashlib, argparse, threading, datetime, subprocess
import urllib.parse, urllib.request, pwd
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
SITE_FILE = os.environ.get('LOFTS_SITE') or os.path.join(HERE, 'site.json')   # site.json -> site.<STATION>.json
CFG = json.load(open(SITE_FILE if os.path.isabs(SITE_FILE) else os.path.join(HERE, SITE_FILE)))
# Station-specific paths used by the job scripts (inherited through the environment; the scripts fall back
# to the IE613 values when a key is absent from the site file)
os.environ['LOFTS_BIND'] = ','.join(CFG.get('disks', ['/datax', '/datax2']))
for _k, _env in (('presto_container', 'PRESTO_CONTAINER'), ('presto_ld_library_path', 'PRESTO_LIBS')):
    if CFG.get(_k): os.environ[_env] = CFG[_k]
ROOT = CFG['lofts_root']
# Runtime data (cache, plots, job queue/logs, PRESTO dirs) lives in state_dir, not next to the code, so the code
# can run straight from a git checkout (LOFTS-Scripts/explorer) and be updated with `git pull`.
STATE_DIR = CFG.get('state_dir') or f'{ROOT}/explorer'
os.environ['LOFTS_STATE'] = STATE_DIR
# Job scripts call bare `python` (e.g. plot-bandpass.py in filterbank-gen-lofts.sh); the server's own PATH
# can put /usr/bin/python (2.7) first, so voltage jobs get the site python's bin dir at the front of PATH (see presto_queue._run).
os.environ['LOFTS_PYBIN'] = os.path.dirname(CFG.get('python') or sys.executable)
# queue jobs run in their own tmux session (tmuxjob.py) unless the site file says "job_tmux": false
os.environ['LOFTS_JOB_TMUX'] = '1' if CFG.get('job_tmux', True) else '0'
CACHE = os.path.join(STATE_DIR, 'cache')
PEERS = os.path.join(CACHE, 'peers')
MIRROR = os.path.join(STATE_DIR, 'plots')        # plots made by plot_missing.py for non-writable scan dirs
SPECTRUM_DIR = f'{ROOT}/LOFTS-Scripts/RFI/spectrum-plots'
SIMBAD_TAP = ['https://simbad.cds.unistra.fr/simbad/sim-tap/sync',
              'https://simbad.u-strasbg.fr/simbad/sim-tap/sync',
              'https://simbad.harvard.edu/simbad/sim-tap/sync']
HIPS2FITS = 'https://alasky.cds.unistra.fr/hips-image-services/hips2fits'
HIPS = {'SDSS9': 'CDS/P/SDSS9/color', 'DSS2': 'CDS/P/DSS2/color'}
UA = {'User-Agent': 'lofts-explorer/1.0 (python-urllib)'}
ORIGIN_OK = re.compile(r'^http://(localhost|127\.0\.0\.1):\d{2,5}$')
PIPELINES = ['bliss', 'spandak', 'blipss', 'transientx', 'presto', 'turboseti']
os.makedirs(PEERS, exist_ok=True)

GROUPS = {
    'pulsar': ['Psr'],
    'radio': ['Rad', 'mR', 'cm', 'mm', 'smm', 'HI', 'rB', 'Mas', 'rG'],
    'planet': ['Pl', 'Pl?'],
    'galaxy': ['G', 'GiG', 'GiC', 'GiP', 'BiC', 'AGN', 'QSO', 'Sy1', 'Sy2', 'SyG', 'LIN', 'BLL', 'Bla',
               'H2G', 'SBG', 'EmG', 'LSB', 'bCG', 'IG', 'PaG', 'GrG', 'CGG', 'ClG', 'SCG', 'HzG'],
}
GROUP_OF = {o: g for g, os_ in GROUPS.items() for o in os_}


PRESTO_MIRROR = os.path.join(STATE_DIR, 'presto')   # PRESTO work dirs for scans whose own dir is not writable
FIELD_R = CFG.get('field_radius_deg', 3.0)
BEAM_FWHM = CFG.get('beam_fwhm_deg', 2.59)


def allowed_roots():
    return [os.path.realpath(p) for p in glob.glob(f'{ROOT}/20[0-9][0-9]-[0-9][0-9]-[0-9][0-9]')] + \
           [os.path.realpath(SPECTRUM_DIR), MIRROR, PRESTO_MIRROR]


# ---------------- external services ----------------
def fetch(url, timeout=60):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read(), r.headers.get('Content-Type', '')


def cached(key, ext, producer):
    fn = os.path.join(CACHE, hashlib.sha1(key.encode()).hexdigest() + ext)
    if os.path.exists(fn):
        return open(fn, 'rb').read()
    data = producer()
    open(fn + '.tmp', 'wb').write(data); os.replace(fn + '.tmp', fn)
    return data


def simbad(ra, dec, radius, cat, top):
    """'notable' = one query per group (each capped at top), so rare classes are not crowded out by galaxies."""
    if cat == 'notable':
        parts = [json.loads(simbad(ra, dec, radius, g, top)) for g in GROUPS]
        objs = sorted((o for p in parts for o in p['objects']), key=lambda o: o['dist'])
        trunc = [g for g, p in zip(GROUPS, parts) if p['truncated']]
        return json.dumps(dict(source=parts[0]['source'], query='; '.join(p['query'] for p in parts), n=len(objs),
                               truncated=bool(trunc), truncated_groups=trunc, objects=objs)).encode()
    where = f"CONTAINS(POINT('ICRS',ra,dec),CIRCLE('ICRS',{ra:.6f},{dec:.6f},{radius:.4f}))=1"
    if cat != 'all':
        where += ' AND otype IN (' + ','.join(f"'{c}'" for c in GROUPS[cat]) + ')'
    q = (f"SELECT TOP {int(top)} main_id, ra, dec, otype, "
         f"DISTANCE(POINT('ICRS',ra,dec),POINT('ICRS',{ra:.6f},{dec:.6f})) AS dist "
         f"FROM basic WHERE {where} ORDER BY dist")
    params = urllib.parse.urlencode({'REQUEST': 'doQuery', 'LANG': 'ADQL', 'FORMAT': 'csv', 'QUERY': q})
    errors = []
    for base in SIMBAD_TAP:
        try:
            body, ctype = fetch(f'{base}?{params}', timeout=90)
            if 'csv' not in ctype and not body.startswith(b'main_id'):
                errors.append(f'{base}: non-CSV reply'); continue
            rows = list(csv.DictReader(body.decode('utf-8', 'replace').splitlines()))
            out = [dict(name=r['main_id'], ra=float(r['ra']), dec=float(r['dec']), otype=r['otype'],
                        dist=float(r['dist']), group=GROUP_OF.get(r['otype'], 'other')) for r in rows if r.get('ra')]
            return json.dumps(dict(source=base, query=q, n=len(out), truncated=len(out) >= int(top), objects=out)).encode()
        except Exception as e:
            errors.append(f'{base}: {type(e).__name__}: {e}')
    raise RuntimeError('all SIMBAD mirrors failed: ' + ' | '.join(errors))


GAIA_TAP = CFG.get('gaia_tap', 'https://dc.zah.uni-heidelberg.de/tap/sync')   # GAVO; table gaia.dr3lite (Gaia DR3 subset)


def gaia(ra, dec, radius, top):
    """Gaia DR3 stars in a cone with parallax > 10 sigma and BP and RP photometry, nearest (largest parallax) first.
    Returned compactly as rows [source_id, G, BP-RP, parallax mas, parallax_error mas, RUWE, separation deg]."""
    q = (f"SELECT TOP {int(top)} source_id, ra, dec, phot_g_mean_mag, phot_bp_mean_mag - phot_rp_mean_mag AS bp_rp, "
         f"parallax, parallax_error, ruwe FROM gaia.dr3lite "
         f"WHERE 1=CONTAINS(POINT('ICRS',ra,dec),CIRCLE('ICRS',{ra:.6f},{dec:.6f},{radius:.4f})) "
         f"AND parallax > 10*parallax_error AND phot_bp_mean_mag IS NOT NULL AND phot_rp_mean_mag IS NOT NULL "
         f"ORDER BY parallax DESC")
    params = urllib.parse.urlencode({'REQUEST': 'doQuery', 'LANG': 'ADQL', 'FORMAT': 'csv', 'QUERY': q})
    body, ctype = fetch(f'{GAIA_TAP}?{params}', timeout=120)
    if not body.startswith(b'source_id'):
        raise RuntimeError(f'Gaia TAP returned no table ({ctype}): ' + body[:300].decode('utf-8', 'replace'))
    c0, d0 = math.radians(ra), math.radians(dec)
    out = []
    for r in csv.DictReader(body.decode('utf-8', 'replace').splitlines()):
        a, d = math.radians(float(r['ra'])), math.radians(float(r['dec']))
        sep = math.degrees(2 * math.asin(math.sqrt(min(1.0, math.sin((d - d0) / 2) ** 2 + math.cos(d) * math.cos(d0) * math.sin((a - c0) / 2) ** 2))))
        f = lambda k: round(float(r[k]), 5) if r.get(k) not in (None, '') else None
        out.append([r['source_id'], f('phot_g_mean_mag'), f('bp_rp'), f('parallax'), f('parallax_error'), f('ruwe'), round(sep, 5)])
    return json.dumps(dict(source=GAIA_TAP, table='gaia.dr3lite (Gaia DR3)', query=q, radius=radius, n=len(out),
                           truncated=len(out) >= int(top), cols=['source_id', 'g', 'bp_rp', 'plx', 'plx_err', 'ruwe', 'sep'],
                           stars=out)).encode()


def sky(ra, dec, fov, survey, size):
    params = urllib.parse.urlencode({'hips': HIPS[survey], 'width': size, 'height': size, 'fov': fov,
                                     'projection': 'TAN', 'coordsys': 'icrs', 'ra': f'{ra:.6f}',
                                     'dec': f'{dec:.6f}', 'format': 'jpg', 'stretch': 'linear'})
    body, ctype = fetch(f'{HIPS2FITS}?{params}', timeout=120)
    if not ctype.startswith('image/'):
        raise RuntimeError(f'hips2fits returned {ctype}')
    return body


# ---------------- live inventory ----------------
import sys, math
sys.path.insert(0, HERE)
import inventory   # noqa: E402
import presto_queue   # noqa: E402

# ---------------- ATNF catalogue (psrqpy) ----------------
_ATNF = {'df': None, 'version': None, 'error': None}
_submit_lock = threading.Lock()
_atnf_lock = threading.Lock()


def atnf():
    with _atnf_lock:
        if _ATNF['df'] is None:
            try:
                import psrqpy
                q = psrqpy.QueryATNF(params=['PSRJ', 'PSRB', 'RAJD', 'DECJD', 'F0', 'F1', 'F2', 'PEPOCH', 'P0', 'DM', 'W50', 'W10'])
                _ATNF['df'], _ATNF['version'] = q.pandas, q.get_version
            except Exception as e:
                _ATNF['error'] = f'{type(e).__name__}: {e}'
                raise
        return _ATNF['df']


def _num(v):
    try:
        v = float(v); return None if v != v else v
    except (TypeError, ValueError):
        return None


def atnf_near(ra, dec, radius, mjd=None):
    df = atnf()
    d2r = math.pi / 180
    out = []
    for r in df.itertuples():
        pra, pdec = _num(r.RAJD), _num(r.DECJD)
        if pra is None or pdec is None or abs(pdec - dec) > radius: continue
        c = math.sin(dec * d2r) * math.sin(pdec * d2r) + math.cos(dec * d2r) * math.cos(pdec * d2r) * math.cos((pra - ra) * d2r)
        sep = math.degrees(math.acos(max(-1, min(1, c))))
        if sep > radius: continue
        f0, f1, f2, pep, p0, dm = (_num(r.F0), _num(r.F1), _num(r.F2), _num(r.PEPOCH), _num(r.P0), _num(r.DM))
        if f0 is None and p0: f0 = 1 / p0
        f0e = f0
        if f0 is not None and mjd is not None and pep is not None:
            dt = (mjd - pep) * 86400
            f0e = f0 + (f1 or 0) * dt + 0.5 * (f2 or 0) * dt * dt
        out.append({'psrj': r.PSRJ, 'psrb': r.PSRB if isinstance(r.PSRB, str) else '', 'ra': pra, 'dec': pdec,
                    'sep': round(sep, 4), 'p0': (1 / f0) if f0 else p0, 'dm': dm, 'f0': f0e,
                    'w50_ms': _num(getattr(r, 'W50', None)), 'w10_ms': _num(getattr(r, 'W10', None)),
                    'in_beam': sep <= BEAM_FWHM / 2, 'foldable': f0e is not None and dm is not None})
    return sorted(out, key=lambda x: x['sep'])


STATION_LOC = {'IE613': (53.0952, -7.9218, 75.0), 'SE607': (57.3990, 11.9300, 20.0)}   # lat, lon (deg), height (m), approximate


def topo_f0(f0_bary, ra, dec, mjd):
    """Topocentric spin frequency seen at the station: f_topo = f_bary * (1 + v/c), v = observer velocity towards the
    source relative to the solar-system barycentre (astropy radial_velocity_correction, 'barycentric')."""
    from astropy.coordinates import SkyCoord, EarthLocation
    from astropy.time import Time
    import astropy.units as u
    lat, lon, h = STATION_LOC[CFG['station']]
    v = SkyCoord(ra * u.deg, dec * u.deg).radial_velocity_correction('barycentric', obstime=Time(mjd, format='mjd', scale='utc'),
                                                                     location=EarthLocation.from_geodetic(lon * u.deg, lat * u.deg, h * u.m))
    return f0_bary * (1 + v.to(u.m / u.s).value / 299792458.0), v.to(u.km / u.s).value


def mjd_of(utc):
    return (datetime.datetime.strptime(utc, '%Y-%m-%dT%H:%M:%S') - datetime.datetime(1858, 11, 17)).total_seconds() / 86400


def find_row(night, d):
    p = STATE['payload']
    if not p: return None
    return next((r for r in p['rows'] if r['night_date'] == night and r['dir'] == d), None)


def presto_spec(r):
    """Choose the .0001 product and pulsars for a scan; raise ValueError with a reason if it cannot run."""
    if r['ra_deg'] == '' or not r['utc_start']: raise ValueError('scan has no coordinates or start time')
    f1 = {f['variant']: f['path'] for f in r['fil_files'] if f['product'] == '0001'}
    ign = ''
    if r['bandpass_bug'] == 'BUGGED':
        if 'diced' in f1: src = f1['diced']
        elif 'bugged' in f1 or 'original' in f1: src = f1.get('bugged') or f1['original']; ign = 'lanes'
        else: raise ValueError('no .0001 filterbank')
    elif 'original' in f1: src = f1['original']
    elif 'partial' in f1: src = f1['partial']
    else: raise ValueError('no .0001 filterbank for this scan')
    nchan = inventory.read_header(src)['nchans']
    if ign == 'lanes':      # bandpass-bug file without a _diced copy: fold lane 0 only
        L = 122 * int(round(nchan / 412)); ign = f'{L}:{nchan - 1}'
    mid = mjd_of(r['utc_start']) + (float(r['fil_tobs_s'] or 0) / 2) / 86400
    psrs = [p for p in atnf_near(float(r['ra_deg']), float(r['dec_deg']), FIELD_R, mid) if p['foldable']]
    if not psrs: raise ValueError(f'no ATNF pulsars with F0 and DM within {FIELD_R} deg')
    for p in psrs:
        p['f0_bary'] = p['f0']
        p['f0'], p['v_kms'] = topo_f0(p['f0_bary'], p['ra'], p['dec'], mid)
    d = f"{ROOT}/{r['night_date']}/{r['dir']}"
    workdir = d if os.access(d, os.W_OK) else os.path.join(PRESTO_MIRROR, r['night_date'], r['dir'])
    return dict(key=f"{r['night_date']}|{r['dir']}", station=CFG['station'], night_date=r['night_date'], dir=r['dir'], id=r['id'],
                src=src, workdir=workdir, nchan=nchan, ignorechan=ign,
                pulsars=[{'psrj': p['psrj'], 'f0': p['f0'], 'f0_bary': p['f0_bary'], 'v_kms': round(p['v_kms'], 3), 'dm': p['dm'], 'sep': p['sep']} for p in psrs])


# ---------------- voltage -> filterbank generation, BLISS ----------------
PIPE = f'{ROOT}/LOFTS-Scripts/pipeline'
PARTIAL = f'{ROOT}/partial-lanes/filterbank-gen-partial.sh'


def requester(h):
    """Unix user behind an HTTP request. Browsers reach the server through an SSH tunnel, whose connection to the
    server is made by that user's own sshd process, so the client end of the TCP connection (local port = the
    request's source port, remote port = the server's port) is owned by that user's uid in /proc/net/tcp[6].
    None when the request is not from this machine or the socket cannot be found."""
    host, port = h.client_address[:2]
    if host not in ('127.0.0.1', '::1', '::ffff:127.0.0.1'): return None
    sport = h.server.server_address[1]
    for fn in ('/proc/net/tcp', '/proc/net/tcp6'):
        for ln in _rd(fn).splitlines()[1:]:
            p = ln.split()
            try:
                if int(p[1].rsplit(':', 1)[1], 16) == port and int(p[2].rsplit(':', 1)[1], 16) == sport:
                    return pwd.getpwuid(int(p[7])).pw_name
            except (IndexError, ValueError, KeyError):
                continue
    return None


def runner_note(user):
    if not user or user == presto_queue.ME: return ''
    ok, why = presto_queue.runner_state(user)
    return '' if ok else f"{why}: the job waits until it runs (on {CFG['station']}: {os.path.join(HERE, 'runner.sh')})"


def busy_elsewhere(r):
    """Is this scan already being handled outside the explorer queue (running script, or a run_queue still to reach it)?"""
    ps = subprocess.run(['ps', '-e', '-o', 'args='], capture_output=True, text=True).stdout
    if re.search(r'(scan_|/)' + re.escape(r['dir']) + r'\b', ps) and re.search(r'filterbank-gen|lofar_udp_extractor|rawspec', ps):
        for l in ps.splitlines():
            if r['dir'] in l and re.search(r'filterbank-gen|lofar_udp_extractor|rawspec', l): return 'a filterbank job for this scan is running now'
    for a in active_jobs():
        if a['job'] == 'Processing queue' and re.search(r'remaining: .*\b' + re.escape(r['id']) + r'\b', a['text']):
            return f"already waiting in {a['target']}"
    return ''


def stage_scan(r, lanes, header):
    """Symlink tree that filterbank-gen-lofts.sh accepts (same layout used for 0045/0052/0067/0012/0268/0269):
    staging/sess_sid<night>T<hhmmss>_<ST>/scan_<id>/<ST>_<yyyymmdd>_<hhmmss>_staged_bfs/ with symlinks to the
    voltages, a COPY of the header (*_bfs.h), and scan_<id>/staging_pointer.log whose line 4 is 'path: <lane-0 link>'
    (the script's find -type f does not follow symlinks; it falls back to that log line)."""
    st, pre = CFG['station'], CFG['port_prefix']
    iso = re.search(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3})', os.path.basename(lanes[0]['path'])).group(1)
    hms = iso[11:19].replace(':', '')
    scan = os.path.join(CFG['staging'], f"sess_sid{r['night_date'].replace('-', '')}T{hms}_{st}", f"scan_{r['dir']}")
    bfs = os.path.join(scan, f"{st}_{r['night_date'].replace('-', '')}_{hms}_staged_bfs")
    os.makedirs(bfs, exist_ok=True)
    links = []
    for f in lanes:
        ln = os.path.join(bfs, f"udp_{st}_{pre}{f['lane']}.{CFG.get('udp_host', 'blc00.bl.pvt')}.{iso}.zst")
        if not os.path.lexists(ln): os.symlink(f['path'], ln)
        links.append(ln)
    hdr = os.path.join(bfs, f"{r['night_date'].replace('-', '')}_{hms}_bfs.h")
    if not os.path.exists(hdr): shutil.copy2(header, hdr)
    ptr = os.path.join(scan, 'staging_pointer.log')
    if not os.path.exists(ptr):
        open(ptr, 'w').write(f"# staging pointer for filterbank-gen-lofts.sh (created {datetime.datetime.utcnow():%Y-%m-%d} by the LOFTS explorer)\n"
                             f"# the *_bfs dir holds symlinks to the real voltages; header copied from {header}\n#\npath: {links[0]}\n")
    return scan


def voltage_spec(r, dry=False):
    """dry: check only, without creating the staging symlink tree (batch preview)."""
    if r.get('project'): raise ValueError('other-project files are listed only')
    if not CFG.get('voltage_enabled'): raise ValueError(f"filterbank generation is disabled on {CFG['station']}")
    if r['status'] != 'unprocessed_real_voltages': raise ValueError(f"status is {r['status']}: no unprocessed voltages")
    if 'in_progress' in r['flags']: raise ValueError('this scan is being processed now')
    why = busy_elsewhere(r)
    if why: raise ValueError(why)
    vf = sorted((f for f in r['voltage_files'] if f['size'] > 13 and not f.get('broken_symlink')), key=lambda f: f['lane'])
    lanes = {}
    for f in vf: lanes.setdefault(f['lane'], f)
    n = 0
    while n in lanes: n += 1
    if n == 0: raise ValueError('lane 0 voltages missing: cannot extract (extractor starts at port 0)')
    if not r.get('voltage_header'): raise ValueError('no voltage header (.h) found: reconstruct the pointing from the schedule first')
    use = [lanes[i] for i in range(n)]
    free = shutil.disk_usage(ROOT).free / 1e12
    spec = dict(kind='voltage', key=presto_queue.make_key('voltage', r['night_date'], r['dir']), station=CFG['station'],
                night_date=r['night_date'], dir=r['dir'], id=r['id'], workdir=f"{ROOT}/{r['night_date']}/{r['dir']}",
                detail=f"{n} of 4 lanes · header {r['voltage_header']} · {free:.1f} TB free at submit")
    code = CFG.get('sheet_station', CFG['station'][:2])
    if n == 4:
        if dry: return dict(spec, cmd=['filterbank-gen-lofts.sh'], lanes=n)
        scan = stage_scan(r, use, r['voltage_header'])
        spec.update(cmd=['bash', f'{PIPE}/filterbank-gen-lofts.sh', scan, code], cwd=PIPE,
                    detail=spec['detail'] + f' · filterbank-gen-lofts.sh on {scan}')
    else:
        if not os.path.isfile(PARTIAL): raise ValueError(f'only lanes 0-{n - 1} present and {PARTIAL} is not on this machine')
        p0 = use[0]['path']; pre = CFG['port_prefix']
        pat = re.sub(rf'{pre}0(\.[^/]*$)', rf'{pre}[[port]]\1', p0)
        if pat == p0 or any(pat.replace('[[port]]', str(i)) != use[i]['path'] for i in range(n)):
            raise ValueError('lane files are not in one directory with one naming pattern; partial run needs manual setup')
        spec.update(cmd=['bash', PARTIAL, r['id'], r['night_date'], pat, str(n), r['voltage_header']],
                    detail=spec['detail'] + f' · filterbank-gen-partial.sh (lanes 0-{n - 1}, outputs *_partial.fil)')
    return spec


def gpu_table():
    """[(index, uuid)] of this machine's GPUs from nvidia-smi; [] when there is none or nvidia-smi fails."""
    try:
        out = subprocess.run(['nvidia-smi', '--query-gpu=index,uuid', '--format=csv,noheader'], capture_output=True, text=True, timeout=20).stdout
        return [(int(a), b.strip()) for a, b in (l.split(',', 1) for l in out.splitlines() if ',' in l)]
    except Exception:
        return []


def voltage_gpus():
    """GPUs that filterbank-generation jobs may use: site key voltage_gpus, "all" (default) or a list of nvidia-smi indices."""
    allowed = CFG.get('voltage_gpus', 'all')
    return [g for g in gpu_table() if allowed == 'all' or g[0] in allowed]


def voltage_slots():
    """Filterbank-generation jobs run at once: one per usable GPU, at most voltage_max_parallel (site key).
    No GPU found by nvidia-smi: 1, the earlier one-at-a-time behaviour."""
    n = len(voltage_gpus()) or 1
    return max(1, min(n, int(CFG.get('voltage_max_parallel', n))))


EXTRACT_RE = re.compile(r'lofar_udp_extractor |(^|/)rawspec |filterbank-gen-(lofts|partial)\.sh')


def outside_extractions():
    """Extraction / rawspec runs not started by this queue, counted per process session (one manual run = one)."""
    ours = {j['pid'] for j in presto_queue.running_jobs('voltage') if j.get('pid')}
    ps = subprocess.run(['ps', '-e', '-o', 'sid=', '-o', 'args='], capture_output=True, text=True).stdout
    sids = set()
    for l in ps.splitlines():
        sid, _, args = l.strip().partition(' ')
        if EXTRACT_RE.search(args) and sid.isdigit() and int(sid) not in ours: sids.add(int(sid))
    return len(sids)


def voltage_assign(running):
    """A GPU for the next job: one in voltage_gpus that no running queue job holds and no rawspec outside the
    queue is using (nvidia-smi compute apps). Passed by UUID, as nvidia-smi and CUDA may number GPUs differently."""
    gl = voltage_gpus()
    if not gl: return {}, {}, ''                           # no GPU information: rawspec picks its default device, as before
    held = {j.get('gpu') for j in running}
    try:
        apps = subprocess.run(['nvidia-smi', '--query-compute-apps=gpu_uuid,process_name', '--format=csv,noheader'],
                              capture_output=True, text=True, timeout=20).stdout
        busy = {a.split(',')[0].strip() for a in apps.splitlines() if 'rawspec' in a}
    except Exception:
        busy = set()
    for i, uuid in gl:
        if i not in held and uuid not in busy:
            return {'CUDA_VISIBLE_DEVICES': uuid}, {'gpu': i}, ''
    return None, None, f'all {len(gl)} GPU(s) in use'


def voltage_batch(dry=True, user=None):
    """Every scan of this station with unprocessed voltages (status unprocessed_real_voltages), oldest night first.
    dry: report what would be queued and why the others cannot be, without staging or queueing anything."""
    if not CFG.get('voltage_enabled'): raise ValueError(f"filterbank generation is disabled on {CFG['station']}")
    p = STATE['payload']
    if not p: raise ValueError('inventory not ready yet')
    cand = sorted((r for r in p['rows'] if r['status'] == 'unprocessed_real_voltages' and not r.get('project')),
                  key=lambda r: (r['night_date'], r['utc_start'], r['dir']))
    out = dict(station=CFG['station'], dry=dry, user=user, runner_note=runner_note(user), slots=voltage_slots(), gpus=[g[0] for g in voltage_gpus()],
               free_tb=round(shutil.disk_usage(ROOT).free / 1e12, 2), min_free_tb_per_job=CFG.get('voltage_min_free_tb', 2.5),
               queued=[], would_queue=[], already=[], skipped=[])
    for r in cand:
        scan = f"{r['night_date']}/{r['dir']}"
        st = presto_queue.status(presto_queue.make_key('voltage', r['night_date'], r['dir']))
        if st and st['state'] in ('queued', 'running', 'done'):
            out['already'].append(dict(scan=scan, state=st['state'])); continue
        try:
            with _submit_lock:
                spec = dict(voltage_spec(r, dry=dry), user=user)
                if not dry: presto_queue.submit(spec)
            out['would_queue' if dry else 'queued'].append(dict(scan=scan, id=r['id'], lanes=r['lanes_present']))
        except ValueError as e:
            out['skipped'].append(dict(scan=scan, reason=str(e)))
    return out


def voltage_gate(n_running=0):
    ext = outside_extractions()
    if n_running + ext >= voltage_slots():
        return False, (f'{ext} extraction / rawspec run(s) outside the queue' if ext else 'all slots busy') + f' ({voltage_slots()} slot(s))'
    for j in active_jobs():
        if j['job'] == 'Processing queue' and 'remaining: none' not in j['text']:
            return False, f"{j['target']} still has scans to process ({j['text'].split('remaining: ')[-1]})"
    need = CFG.get('voltage_min_free_tb', 2.5) * (n_running + 1)     # voltage_min_free_tb for each job running, plus the new one
    free = shutil.disk_usage(ROOT).free / 1e12
    if free < need: return False, f'only {free:.1f} TB free on {ROOT} (need {need:g} TB for {n_running + 1} job(s))'
    return True, ''


# ---------------- BLISS / turboSETI windows (seti_job.sh) ----------------
# Defaults = the earlier turboSETI study (logs in <turboseti_root>/<date>/<ID>/*.log, /datax2/oto/bary.sh):
# barycentre_seti -site <bary_site>, max_drift 4 Hz/s, min_drift 0, snr 10, n_coarse_chan = nchans / 65536.
# BLISS has no minimum drift: |drift| <= max is searched as -md -max -MD max, zero-drift hits kept (--nofilter-zero-drift)
# as turboSETI min_drift 0 keeps them.
SETI_KINDS = ('bliss', 'turboseti')
SETI_NAME = {'bliss': 'BLISS', 'turboseti': 'turboSETI'}
SETI_FINE = 65536                     # fine channels per coarse channel in the LOFTS .0000 product
SETI_DEFAULTS = dict(snr=10.0, max_drift=4.0, min_drift=0.0, bary=True, zero_drift=True, cc_first=0, cc_count=0,
                     maxplot=20, keep=False, nparallel=1)
SETI_LIMITS = dict(snr=(3, 10000), max_drift=(0.01, 100), min_drift=(0, 100), cc_first=(0, 100000), cc_count=(0, 100000),
                   maxplot=(0, 200), nparallel=(1, 64))
SETI_INT = ('cc_first', 'cc_count', 'maxplot', 'nparallel')


def seti_enabled(kind):
    if kind == 'bliss':
        return bool(CFG.get('bliss_enabled')), '' if CFG.get('bliss_enabled') else (CFG.get('bliss_disabled_reason') or f"BLISS runs are disabled on {CFG['station']}")
    return bool(CFG.get('turboseti_enabled')), '' if CFG.get('turboseti_enabled') else (CFG.get('turboseti_disabled_reason') or f"turboSETI runs are disabled on {CFG['station']}")


def seti_source(r):
    """The .0000 product searched: the original, or for bandpass-bug scans the lane-0 _diced file."""
    f0 = {f['variant']: f['path'] for f in r['fil_files'] if f['product'] == '0000'}
    if r['bandpass_bug'] == 'BUGGED':
        if 'diced' not in f0: raise ValueError('bandpass-bug scan without a _diced .0000 yet: dice it first')
        return f0['diced']
    if 'original' in f0: return f0['original']
    raise ValueError('no .0000 filterbank for this scan')


def seti_work(r):
    d = f"{ROOT}/{r['night_date']}/{r['dir']}"
    return d if os.access(d, os.W_OK) else os.path.join(PRESTO_MIRROR, r['night_date'], r['dir'])


def seti_params(kind, raw, ncoarse=None):
    p = dict(SETI_DEFAULTS)
    for k, (lo, hi) in SETI_LIMITS.items():
        if k in raw and raw[k] not in ('', None):
            v = float(raw[k])
            if not lo <= v <= hi: raise ValueError(f'{k}={v:g} outside [{lo}, {hi}]')
            p[k] = int(v) if k in SETI_INT else v
    for k in ('bary', 'zero_drift', 'keep'):
        if k in raw: p[k] = bool(raw[k])
    if kind == 'bliss': p['min_drift'] = 0.0; p['nparallel'] = 1        # not BLISS options
    else: p['zero_drift'] = p['min_drift'] == 0                          # turboSETI keeps zero drift only when min_drift is 0
    if p['min_drift'] >= p['max_drift']: raise ValueError('minimum drift must be below maximum drift')
    if ncoarse is not None:
        if p['cc_first'] >= ncoarse: raise ValueError(f'first coarse channel must be below {ncoarse}')
        if p['cc_count'] == 0 or p['cc_first'] + p['cc_count'] > ncoarse: p['cc_count'] = ncoarse - p['cc_first']
    return p


def seti_device(kind):
    return CFG.get('bliss_device', 'cuda:0') if kind == 'bliss' else ('GPU' if CFG.get('turboseti_gpu') else 'CPU')


def seti_args(kind, p, ncoarse):
    if kind == 'turboseti':
        a = ['-M', f"{p['max_drift']:g}", '-m', f"{p['min_drift']:g}", '-s', f"{p['snr']:g}", '-n', str(ncoarse),
             '-g', 'y' if CFG.get('turboseti_gpu') else 'n']
        # GPU: double precision (-S n), as the earlier study (its logs: gpu_backend=True, precision=2). Checked 2026-12-01 on
        # 59823.43889 (2080 Ti, cupy-cuda110 12.3.0): 2.3 min vs 4.1 min on the CPU; 349 of the CPU's 361 hits found again,
        # the others are neighbouring drift steps at the same frequencies.
        if CFG.get('turboseti_gpu'): a += ['-S', 'n']
        if p['nparallel'] > 1: a += ['-p', str(p['nparallel'])]
        if p['cc_count'] < ncoarse: a += ['-c', ','.join(str(c) for c in range(p['cc_first'], p['cc_first'] + p['cc_count']))]
        return a
    return ['-d', CFG.get('bliss_device', 'cuda:0'), '-s', f"{p['snr']:g}", '-md', f"{-p['max_drift']:g}", '-MD', f"{p['max_drift']:g}",
            '-c', str(p['cc_first']), '--number-coarse', str(p['cc_count']), '--nchan-per-coarse', str(SETI_FINE),
            '--nofilter-zero-drift' if p['zero_drift'] else '--filter-zero-drift']


def seti_spec(kind, r, raw):
    ok, why = seti_enabled(kind)
    if not ok: raise ValueError(why)
    src = seti_source(r); h = inventory.read_header(src)
    if h['nchans'] % SETI_FINE: raise ValueError(f"{h['nchans']} channels are not a multiple of {SETI_FINE} (not a .0000 product?)")
    ncoarse = h['nchans'] // SETI_FINE
    p = seti_params(kind, raw, ncoarse)
    hp = dict(p, keep=None, maxplot=None)
    if kind == 'turboseti' and CFG.get('turboseti_gpu'): hp['device'] = 'GPU'   # GPU results differ slightly: its own run (CPU hashes unchanged)
    hsh = hashlib.sha1(json.dumps(hp, sort_keys=True).encode()).hexdigest()[:8]
    outdir = os.path.join(seti_work(r), kind, f'run_{hsh}')
    os.makedirs(outdir, exist_ok=True)
    p = dict(p, device=seti_device(kind))
    json.dump(dict(p, source=src, n_coarse=ncoarse), open(os.path.join(outdir, 'params.json'), 'w'), indent=1)
    args = seti_args(kind, p, ncoarse)
    site = CFG.get('bary_site', 'n') if p['bary'] else 'none'
    cc = 'all' if p['cc_count'] == ncoarse else f"coarse {p['cc_first']}-{p['cc_first'] + p['cc_count'] - 1}"
    return dict(kind=kind, key=presto_queue.make_key(kind, r['night_date'], r['dir']) + '#' + hsh, station=CFG['station'],
                night_date=r['night_date'], dir=r['dir'], id=r['id'], workdir=outdir, src=src, params=p, hash=hsh,
                cmd=[os.path.join(HERE, 'seti_job.sh'), kind, outdir, src, site, CFG.get('barycentre_exe', ''),
                     CFG.get('python', sys.executable), CFG.get('bliss_container', ''), str(p['maxplot']),
                     '1' if p['keep'] else '0', '--'] + args,
                detail=f"{os.path.basename(src)} · {'barycentred' if p['bary'] else 'topocentric'} · {cc} of {ncoarse} coarse channels"
                       f" · |drift| {p['min_drift']:g}-{p['max_drift']:g} Hz/s · SNR >= {p['snr']:g}")


def seti_outputs(outdir):
    hits, dats = [], sorted(glob.glob(os.path.join(outdir, '*.dat')))
    for dat in dats:
        for line in open(dat, errors='replace'):
            if line.startswith('#'): continue
            c = line.split()
            if len(c) >= 11:
                try: hits.append(dict(drift=float(c[1]), snr=float(c[2]), freq=float(c[3]), fcorr=float(c[4]), coarse=int(float(c[10]))))
                except ValueError: pass
    # turboSETI reports SNR inf (or nan) in a coarse channel whose data are constant, e.g. all zeros (2025-08-27 B1508+55:
    # coarse channel 411 of the .0000 is all zeros -> 2411 hits with SNR inf). json.dumps would write Infinity/NaN, which
    # JSON.parse rejects, and they would fill the top of the ranking. They are counted and listed by coarse channel
    # instead; the ranking (and seti_hits.py's hit_NNNN.png numbering) uses finite-SNR hits only.
    bad = [h for h in hits if not math.isfinite(h['snr'])]
    top = sorted((h for h in hits if math.isfinite(h['snr'])), key=lambda x: -x['snr'])
    plots = []
    for png in sorted(glob.glob(os.path.join(outdir, 'hit_*.png'))):
        m = re.match(r'hit_(\d{4})\.png$', os.path.basename(png))
        if m:
            k = int(m.group(1)); plots.append(dict(path=png, rank=k, **(top[k] if k < len(top) else {})))
    return {'summary': sorted(glob.glob(os.path.join(outdir, '*_hits.png'))), 'plots': plots, 'n_hits': len(hits),
            'n_nonfinite': len(bad), 'nonfinite_coarse': sorted({h['coarse'] for h in bad}), 'hits': top[:500], 'dat': dats}


# ---------------- TransientX ----------------
import ddplan as ddplan_mod   # noqa: E402
TX_SIF = CFG.get('transientx_container', f'{ROOT}/software/transientX.sif')
TX_SUMMARY = f'{ROOT}/LOFTS-Scripts/transientX/transientX-summary.py'
# defaults = Owen's command: transientx_fil -v -t 64 --iqr -l 10 --dms 56 --ddm 0.01 --overlap 0.1 --ndm 100
#            --minw 0.003 --maxw 0.05 --thre 7.3 -o ... -f ... -r 16 -k 3   (--dms/--ddm/--ndm replaced by --ddplan)
TX_DEFAULTS = dict(threads=64, seglen=10.0, overlap=0.1, minw=0.003, maxw=0.05, thre=7.3, radius=16.0, neighbors=3,
                   iqr=True, verbose=True, dmin=3.0, dmax=600.0, snrloss=0.1)
TX_LIMITS = dict(threads=(1, 256), seglen=(0.1, 600), overlap=(0, 0.9), minw=(1e-5, 5), maxw=(1e-5, 5), thre=(3, 100),
                 radius=(0.01, 1000), neighbors=(1, 100), dmin=(0, 5000), dmax=(0.1, 5000), snrloss=(0.01, 0.9))


def tx_source(r):
    f1 = {f['variant']: f['path'] for f in r['fil_files'] if f['product'] == '0001'}
    if r['bandpass_bug'] == 'BUGGED':
        if 'diced' in f1: return f1['diced']
        raise ValueError('bandpass-bug scan without a _diced .0001 yet: dice it first')
    if 'original' in f1: return f1['original']
    if 'partial' in f1: return f1['partial']
    raise ValueError('no .0001 filterbank for this scan')


def tx_params(raw):
    p = dict(TX_DEFAULTS)
    for k, (lo, hi) in TX_LIMITS.items():
        if k in raw and raw[k] not in ('', None):
            v = float(raw[k])
            if not lo <= v <= hi: raise ValueError(f'{k}={v} outside [{lo}, {hi}]')
            p[k] = int(v) if k in ('threads', 'neighbors') else v
    for k in ('iqr', 'verbose'):
        if k in raw: p[k] = bool(raw[k])
    if p['minw'] >= p['maxw']: raise ValueError('minimum width must be below maximum width')
    if p['dmin'] >= p['dmax']: raise ValueError('minimum DM must be below maximum DM')
    return p


def tx_plan(src, p):
    flow, ftop, df, dt = ddplan_mod.band_from_header(inventory.read_header(src))
    segs = ddplan_mod.plan(flow, ftop, df, p['dmin'], p['dmax'])
    return dict(band=[flow, ftop], df=df, dt_ms=dt, segments=segs, trials=sum(s[3] for s in segs),
                text=ddplan_mod.ddplan_text(segs, p['snrloss'], p['maxw']))


def tx_args(src, outdir, base, p):
    a = (['-v'] if p['verbose'] else []) + ['-t', str(p['threads'])] + (['--iqr'] if p['iqr'] else []) + \
        ['-l', f"{p['seglen']:g}", '--ddplan', os.path.join(outdir, 'ddplan.txt'), '--overlap', f"{p['overlap']:g}",
         '--minw', f"{p['minw']:g}", '--maxw', f"{p['maxw']:g}", '--thre', f"{p['thre']:g}",
         '-o', base, '-f', src, '-r', f"{p['radius']:g}", '-k', str(p['neighbors'])]
    return a


def tx_spec(r, raw):
    if not CFG.get('transientx_enabled'): raise ValueError(f"TransientX runs are disabled on {CFG['station']}")
    p = tx_params(raw); src = tx_source(r)
    h = hashlib.sha1(json.dumps(p, sort_keys=True).encode()).hexdigest()[:8]
    d = f"{ROOT}/{r['night_date']}/{r['dir']}"
    work = d if os.access(d, os.W_OK) else os.path.join(PRESTO_MIRROR, r['night_date'], r['dir'])
    outdir = os.path.join(work, 'transientx', f'run_{h}')
    os.makedirs(outdir, exist_ok=True)
    pl = tx_plan(src, p)
    open(os.path.join(outdir, 'ddplan.txt'), 'w').write(pl['text'])
    json.dump(dict(p, source=src, ddplan=pl['segments']), open(os.path.join(outdir, 'params.json'), 'w'), indent=1)
    base = r['id']
    # transientX-summary.py names its plot from the .cands input-file column (split('.')[0], joined to -i),
    # so the input is passed as a bare file name: a symlink to the filterbank inside the run directory.
    link = os.path.join(outdir, os.path.basename(src))
    if not os.path.lexists(link): os.symlink(src, link)
    args = tx_args(os.path.basename(src), outdir, base, p)
    return dict(kind='transientx', key=presto_queue.make_key('transientx', r['night_date'], r['dir']) + '#' + h, station=CFG['station'],
                night_date=r['night_date'], dir=r['dir'], id=r['id'], workdir=outdir, src=src, params=p, hash=h,
                cmd=[os.path.join(HERE, 'transientx_job.sh'), outdir, TX_SIF, CFG.get('python', sys.executable), TX_SUMMARY,
                     f"{p['thre']:g}", '--'] + args,
                detail=f"{os.path.basename(src)} · DM {p['dmin']:g}-{p['dmax']:g} ({pl['trials']} trials) · width {p['minw']:g}-{p['maxw']:g} s · S/N {p['thre']:g}")


def tx_outputs(outdir, n=5):
    """Summary plot + the n brightest candidates: replot_fil PNGs in top5/ (made by transientx_job.sh), else the
    candidate PNGs written by transientx_fil itself."""
    summ = sorted(glob.glob(os.path.join(outdir, '*_transx_t*.png')))
    t5 = os.path.join(outdir, 'top5', 'top5_short.cands')
    if os.path.exists(t5):
        top = []
        for line in open(t5, errors='replace'):
            c = line.split()
            if line.startswith('#') or len(c) < 9: continue
            png = os.path.join(outdir, 'top5', c[8].replace('.png', '_replot.png'))
            if os.path.exists(png): top.append({'path': png, 'snr': float(c[5]), 'dm': float(c[3]), 'width': float(c[4])})
        ncand = sum(1 for cf in glob.glob(os.path.join(outdir, '*.cands')) for l in open(cf, errors='replace') if not l.startswith('#'))
        if top: return {'summary': summ, 'top': top, 'n_cands': ncand}
    cands = []
    for cf in glob.glob(os.path.join(outdir, '*.cands')):
        for line in open(cf, errors='replace'):
            if line.startswith('#'): continue
            c = line.split()
            if len(c) > 8:
                try: cands.append((float(c[5]), float(c[3]), float(c[4]), c[8]))
                except ValueError: pass
    cands.sort(reverse=True)
    top = []
    for snr, dm, w, png in cands:
        pth = png if os.path.isabs(png) else os.path.join(outdir, os.path.basename(png))
        if os.path.exists(pth):
            top.append({'path': pth, 'snr': snr, 'dm': dm, 'width': w})
        if len(top) == n: break
    return {'summary': summ, 'top': top, 'n_cands': len(cands)}


# ---------------- SPANDAK (patched copy, see spandak_job.sh) ----------------
SPK_SCRIPT = CFG.get('spandak_script', f'{ROOT}/software/repos/SPANDAK_LOFTS/FRBsearching/SP_search_BL.py')
SPK_PRESTO_SIF = CFG.get('presto_python_container', f'{ROOT}/software/presto.sif')   # python3 + PRESTO package (waterfaller_vg.py)
# defaults = SP_search_BL.py's own defaults, except hidm 600 (its default 1000 sweeps 350525 samples across the LOFTS band,
# more than Heimdall's 262144-sample block: "No. samples < maximum delay"; SP_search_BL.py's --heimdall option, which
# could pass -nsamps_gulp, is registered as "--heimdall " with a trailing space and cannot be given), plus the two
# settings the explorer adds (channel averaging, plot cap)
HEIMDALL_GULP = 262144
SPK_DEFAULTS = dict(lodm=0.0, hidm=600.0, boxcar_max=16, snr_cut=6.0, filter_cut=16, maxCsec=5.0, min_members_cut=3.0,
                    ffactor=8, maxplot=20, zap='', dorfi=False, time=2.0, timesig=10.0, freqsig=4.0, chanfrac=0.5,
                    intfrac=0.3, max_percent=20.0)
SPK_LIMITS = dict(lodm=(0, 5000), hidm=(0.1, 5000), boxcar_max=(1, 4096), snr_cut=(3, 100), filter_cut=(0, 16),
                  maxCsec=(0.01, 1000), min_members_cut=(1, 10000), ffactor=(1, 64), maxplot=(1, 200), time=(0.1, 60),
                  timesig=(1, 100), freqsig=(1, 100), chanfrac=(0.01, 1), intfrac=(0.01, 1), max_percent=(1, 100))
SPK_INT = ('boxcar_max', 'filter_cut', 'ffactor', 'maxplot')


def spk_dm_max(h, ff):
    """Largest DM whose sweep across the averaged band fits in 98% of one Heimdall block (dm_delay as in SP_search_BL.py)."""
    fch1 = h['fch1'] + (ff - 1) / 2 * h['foff']; foff = h['foff'] * ff; n = h['nchans'] // ff
    f1, f2 = fch1, fch1 + foff * (n - 1)
    per_dm = 4148.808 * abs(1 / min(f1, f2) ** 2 - 1 / max(f1, f2) ** 2) / h['tsamp']
    return int(0.98 * HEIMDALL_GULP / per_dm)


def spk_params(raw, hdr=None):
    p = dict(SPK_DEFAULTS)
    for k, (lo, hi) in SPK_LIMITS.items():
        if k in raw and raw[k] not in ('', None):
            v = float(raw[k])
            if not lo <= v <= hi: raise ValueError(f'{k}={v} outside [{lo}, {hi}]')
            p[k] = int(v) if k in SPK_INT else v
    if 'dorfi' in raw: p['dorfi'] = bool(raw['dorfi'])
    z = str(raw.get('zap', '') or '').replace(' ', '')
    if z and not re.fullmatch(r'\d+(:\d+)?(,\d+(:\d+)?)*', z): raise ValueError('zap channels must look like 2,5,7:9')
    p['zap'] = z
    if p['lodm'] >= p['hidm']: raise ValueError('minimum DM must be below maximum DM')
    if hdr is not None:
        nchans = hdr['nchans']
        if nchans % p['ffactor']: raise ValueError(f"{nchans} channels are not divisible by {p['ffactor']}")
        if nchans // p['ffactor'] > 8192: raise ValueError(f"{nchans // p['ffactor']} channels after averaging: SPANDAK needs <= 8192")
        dmx = spk_dm_max(hdr, p['ffactor'])
        if p['hidm'] > dmx: raise ValueError(f"maximum DM {p['hidm']:g} sweeps longer than one Heimdall block here; at most {dmx}")
    return p


def spk_args(p):
    a = ['--lodm', f"{p['lodm']:g}", '--hidm', f"{p['hidm']:g}", '--boxcar_max', str(p['boxcar_max']),
         '--snr_cut', f"{p['snr_cut']:g}", '--filter_cut', str(p['filter_cut']), '--maxCsec', f"{p['maxCsec']:g}",
         '--min_members_cut', f"{p['min_members_cut']:g}"]
    if p['zap']: a += ['-Z', p['zap']]
    if p['dorfi']:
        a += ['--dorfi'] + [x for k in ('time', 'timesig', 'freqsig', 'chanfrac', 'intfrac', 'max_percent') for x in (f'--{k}', f'{p[k]:g}')]
    return a


def spk_spec(r, raw):
    if not CFG.get('spandak_enabled'): raise ValueError(f"SPANDAK runs are disabled on {CFG['station']}")
    src = tx_source(r)
    p = spk_params(raw, inventory.read_header(src))
    h = hashlib.sha1(json.dumps(p, sort_keys=True).encode()).hexdigest()[:8]
    d = f"{ROOT}/{r['night_date']}/{r['dir']}"
    work = d if os.access(d, os.W_OK) else os.path.join(PRESTO_MIRROR, r['night_date'], r['dir'])
    outdir = os.path.join(work, 'spandak', f'run_{h}')
    os.makedirs(outdir, exist_ok=True)
    json.dump(dict(p, source=src), open(os.path.join(outdir, 'params.json'), 'w'), indent=1)
    args = spk_args(p)
    return dict(kind='spandak', key=presto_queue.make_key('spandak', r['night_date'], r['dir']) + '#' + h, station=CFG['station'],
                night_date=r['night_date'], dir=r['dir'], id=r['id'], workdir=outdir, src=src, params=p, hash=h,
                cmd=[os.path.join(HERE, 'spandak_job.sh'), outdir, src, str(p['ffactor']), CFG.get('python', sys.executable),
                     SPK_SCRIPT, SPK_PRESTO_SIF, str(p['maxplot']), '--'] + args,
                detail=f"{os.path.basename(src)} · {p['ffactor']}x channel average · DM {p['lodm']:g}-{p['hidm']:g} · boxcar <= {p['boxcar_max']} · S/N >= {p['snr_cut']:g}")


def spk_outputs(outdir):
    """SPANDAK's candidates (FRBcand: snr time samp_idx dm filter beam), its waterfaller PNGs and the summary plot."""
    subs = [d for d in glob.glob(os.path.join(outdir, '*')) if os.path.isdir(d)]
    cands, pngs, nall = [], [], 0
    for sd in subs:
        fc = os.path.join(sd, 'FRBcand')
        if os.path.exists(fc):
            for line in open(fc, errors='replace'):
                c = line.split()
                if len(c) >= 5:
                    try: cands.append(dict(snr=float(c[0]), time=float(c[1]), dm=float(c[3]), filter=int(float(c[4]))))
                    except ValueError: pass
        for ac in glob.glob(os.path.join(sd, '*_all.cand')):
            nall += sum(1 for _ in open(ac, errors='replace'))
        for png in sorted(glob.glob(os.path.join(sd, '*_*sec_DM*.png'))):     # waterfaller_vg.py adds a category prefix, e.g. B_0000_...
            m = re.match(r'(?:[A-Za-z*]+_)?(\d{4})_([\d.]+)sec_DM([\d.]+)\.png$', os.path.basename(png))
            if m: pngs.append(dict(path=png, rank=int(m.group(1)), time=float(m.group(2)), dm=float(m.group(3))))
    pngs.sort(key=lambda x: x['rank'])
    snr_of = {}
    for c in cands: snr_of.setdefault((round(c['dm'], 2)), []).append(c)
    for pg in pngs:          # S/N for the caption: the FRBcand row with this DM and (rounded) arrival time
        for c in snr_of.get(round(pg['dm'], 2), []):
            if abs(c['time'] - pg['time']) < 1: pg['snr'] = c['snr']; pg['filter'] = c['filter']; break
    return {'summary': sorted(glob.glob(os.path.join(outdir, 'spandak_summary*.png'))), 'plots': pngs,
            'n_cands': len(cands), 'n_heimdall': nall, 'cands': sorted(cands, key=lambda c: -c['snr'])[:500]}


def run_flags():
    return {'presto': (bool(CFG.get('presto_enabled')), '' if CFG.get('presto_enabled') else f"PRESTO runs are disabled on {CFG['station']}"),
            'voltage': (bool(CFG.get('voltage_enabled')), '' if CFG.get('voltage_enabled') else f"filterbank generation is disabled on {CFG['station']}"),
            'bliss': seti_enabled('bliss'), 'turboseti': seti_enabled('turboseti'),
            'transientx': (bool(CFG.get('transientx_enabled')), '' if CFG.get('transientx_enabled') else f"TransientX runs are disabled on {CFG['station']}"),
            'spandak': (bool(CFG.get('spandak_enabled')), '' if CFG.get('spandak_enabled') else f"SPANDAK runs are disabled on {CFG['station']}")}


# ---------------- disk usage breakdown ----------------
_DU = {}


def du_bytes(path, ttl=3600):
    t, v = _DU.get(path, (0, None))
    if v is None or time.time() - t > ttl:
        try:
            out = subprocess.run(['du', '-sb', path], capture_output=True, text=True, timeout=1800).stdout.split()
            v = int(out[0]) if out else 0
        except Exception:
            v = v or 0
        _DU[path] = (time.time(), v)
    return v


RAID_PROM = CFG.get('raid_prom', '/var/run/prometheus/megacli.prom')


def disk_health():
    """Per-drive health of the RAID controller, read from the Prometheus text file that root's cron writes every
    15 min (/etc/cron.d/megacli2prom -> /usr/local/sbin/megacli2prom.py, world-readable). No root access needed.
    Exporter facts used as-is: pd_info type=state is 255 for MegaCli "Online, Spun Up" and 0 for ANY other
    firmware state (Failed, Unconfigured, Hot Spare, Rebuild ... are not distinguished by the exporter);
    megacli_drives gives the controller's own virtual/physical totals (incl. Degraded VDs and Failed PDs).
    A drive is 'bad' if its state is not Online, or SMART alert is set, or its predictive-failure count > 0."""
    if not RAID_PROM or not os.path.exists(RAID_PROM):
        return {'available': False, 'source': RAID_PROM or '', 'reason': 'no RAID status file on this station'}
    slots, summary, ctrl = {}, {}, {}
    for line in open(RAID_PROM):
        if line.startswith('#'): continue
        m = re.match(r'(\w+)\{(.*)\}\s+(\S+)', line)
        if not m: continue
        name, lab, val = m.groups()
        L = dict(re.findall(r'(\w+)="([^"]*)"', lab))
        try: v = float(val)
        except ValueError: continue
        if name == 'megacli_drives': summary[f"{L.get('type')}_{L.get('state')}"] = int(v)
        elif name == 'megacli_controller': ctrl = {k: L[k] for k in ('product_name', 'firmware_version') if k in L}
        elif 'slot' in L:
            d = slots.setdefault((int(L.get('adapter', 0)), int(L['enclosure']), int(L['slot'])), {})
            if name == 'megacli_pd_info': d[L['type']] = v
            elif name == 'megacli_pd_errors': d['err_' + L['type']] = int(v)
            elif name == 'megacli_pd_temperature' and L.get('type') == 'celsius': d['temp_c'] = v
    out = []
    for (a, e, s), d in sorted(slots.items()):
        online = d.get('state') == 255
        why = [w for w, c in (('not Online (exporter state code %d)' % d.get('state', -1), not online),
                              ('SMART alert', d.get('smart_alert', 0) > 0),
                              ('predictive-failure count %d' % d.get('err_predictive', 0), d.get('err_predictive', 0) > 0)) if c]
        out.append(dict(adapter=a, enclosure=e, slot=s, ok=not why, why=why, online=online,
                        disk_group=int(d['disk_group']) if 'disk_group' in d else None,
                        smart_alert=bool(d.get('smart_alert')), err_media=d.get('err_media', 0), err_other=d.get('err_other', 0),
                        err_predictive=d.get('err_predictive', 0), temp_c=d.get('temp_c'), size_tb=round(d.get('size_raw', 0) / 1e12, 2)))
    mt = os.path.getmtime(RAID_PROM)
    return {'available': True, 'source': RAID_PROM, 'updated_utc': datetime.datetime.utcfromtimestamp(mt).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'age_min': round((time.time() - mt) / 60, 1), 'controller': ctrl, 'summary': summary, 'drives': out}


def disk_usage(rows):
    devs = {}
    for dsk in CFG.get('disks', []):
        try: devs[os.stat(dsk).st_dev] = dsk
        except OSError: pass
    dev_cache = {}

    def disk_of(p):
        d = os.path.dirname(p)
        if d not in dev_cache:
            try: dev_cache[d] = devs.get(os.stat(d).st_dev)
            except OSError: dev_cache[d] = None
        return dev_cache[d]
    cats = {dsk: {} for dsk in devs.values()}
    detail = {dsk: {} for dsk in devs.values()}
    under_root = 0
    seen = set()

    def add(dsk, cat, n, sub=None, path=None):
        nonlocal under_root
        if dsk is None or n <= 0: return
        cats[dsk][cat] = cats[dsk].get(cat, 0) + n
        if sub: detail[dsk].setdefault(cat, {})[sub] = detail[dsk].setdefault(cat, {}).get(sub, 0) + n
        if path and path.startswith(ROOT + '/'): under_root += n
    for r in rows:
        if r.get('project'): continue                 # other projects' files count as non-LOFTS data
        for f in r.get('voltage_files', []):
            if f['path'] in seen or f['size'] <= 13: continue
            seen.add(f['path'])
            add(disk_of(f['path']), 'LOFTS survey voltages' if r['kind'] == 'survey' else 'Other-target voltages', f['size'], path=f['path'])
        for f in r.get('fil_files', []):
            if f['path'] in seen: continue
            seen.add(f['path'])
            v = f['variant']
            cat = {'original': 'Filterbanks', 'partial': 'Filterbanks', 'bugged': 'Bugged originals', 'diced': 'Diced (lane 0)'}.get(v, 'Processing intermediates')
            add(disk_of(f['path']), cat, f['size'], sub={'partial': 'partial-lane'}.get(v, v if cat == 'Processing intermediates' else None), path=f['path'])
    for d in glob.glob(f'{ROOT}/20[0-9][0-9]-[0-9][0-9]-[0-9][0-9]/*/'):
        for e in os.scandir(d):
            if e.name.endswith(('.raw', '.partial')) and e.is_file(follow_symlinks=False):
                add(disk_of(e.path), 'Processing intermediates', e.stat(follow_symlinks=False).st_size,
                    sub='GUPPI .raw' if e.name.endswith('.raw') else 'dicing in progress', path=e.path)
    root_disk = disk_of(ROOT + '/census')
    other_root = max(0, du_bytes(ROOT) - under_root)
    add(root_disk, 'Other LOFTS files', other_root, sub='rest of ' + ROOT)
    for dd in CFG.get('derived_dirs', []):
        if os.path.isdir(dd): add(disk_of(dd + '/.'), 'Other LOFTS files', du_bytes(dd), sub=dd)
    out = []
    for dsk, c in cats.items():
        u = shutil.disk_usage(dsk)
        lofts = sum(c.values())
        out.append({'disk': dsk, 'total': u.total, 'used': u.used, 'free': u.free,
                    'categories': c, 'detail': detail[dsk], 'non_lofts': max(0, u.used - lofts)})
    return out


_CPU = {'prev': None}
_SYS = {'t': 0, 'v': None}


def _cpu_times():
    with open('/proc/stat') as f:
        v = [int(x) for x in f.readline().split()[1:]]
    return sum(v), v[3] + (v[4] if len(v) > 4 else 0)   # total, idle + iowait


def _rd(p, default=''):
    try:
        with open(p) as f: return f.read().strip()
    except OSError: return default


def disk_device_health():
    """Per data disk, without root: block-device state, I/O error counter, RAID-controller firmware state,
    and kernel-log I/O / filesystem errors. SMART needs root (smartctl), so it is not read here."""
    mounts = {}
    for ln in _rd('/proc/mounts').splitlines():
        p = ln.split()
        if len(p) > 2: mounts[p[1]] = (p[0], p[2])
    try:
        klog = subprocess.run(['dmesg'], capture_output=True, text=True, timeout=5)
        klog = klog.stdout.splitlines() if klog.returncode == 0 else None
    except Exception:
        klog = None
    out = []
    for dsk in CFG.get('disks', []):
        src, fs = mounts.get(dsk, ('', ''))
        part = os.path.basename(os.path.realpath(src)) if src.startswith('/dev/') else ''
        blk = part if not part or os.path.exists(f'/sys/block/{part}') else re.sub(r'p?\d+$', '', part)
        dev = f'/sys/block/{blk}/device'
        h = {'disk': dsk, 'device': src, 'fs': fs, 'model': _rd(dev + '/model'), 'state': _rd(dev + '/state'),
             'io_errors': None, 'fw': '', 'klog_errors': None, 'problems': []}
        try: h['io_errors'] = int(_rd(dev + '/ioerr_cnt', '0'), 0)
        except ValueError: pass
        host = glob.glob(f'{dev}/../../scsi_host/host*/fw_crash_state') if blk else []   # megaraid_sas only
        if host: h['fw'] = _rd(host[0])
        if klog is not None and blk:
            pat = re.compile(rf'\b{re.escape(blk)}\d*\b.*(error|fail|corrupt|shutdown)', re.I)
            h['klog_errors'] = sum(1 for ln in klog if pat.search(ln))
        if not src: h['problems'].append('not mounted')
        if h['state'] and h['state'] != 'running': h['problems'].append(f"device state {h['state']}")
        if h['fw'] not in ('', '0'): h['problems'].append(f"RAID firmware crash state {h['fw']}")
        if h['klog_errors']: h['problems'].append(f"{h['klog_errors']} kernel-log errors since boot")
        h['status'] = 'problem' if h['problems'] else 'ok'
        h['blk'] = blk
        out.append(h)
    return out


_DSK = {'prev': None}


def _diskstats():
    """{device: (t, bytes read, bytes written, ms busy)} from /proc/diskstats (sectors are 512 B)."""
    t, d = time.time(), {}
    for ln in _rd('/proc/diskstats').splitlines():
        p = ln.split()
        if len(p) >= 13: d[p[2]] = (t, int(p[5]) * 512, int(p[9]) * 512, int(p[12]))
    return d


def disk_activity(devs):
    """Read/write MB/s and % busy per block device, averaged since the previous call (>= 0.5 s)."""
    cur = _diskstats()
    if _DSK['prev'] is None:
        _DSK['prev'] = cur; time.sleep(0.5); cur = _diskstats()
    prev, out = _DSK['prev'], {}
    for dv in devs:
        if dv in cur and dv in prev and cur[dv][0] > prev[dv][0]:
            dt = cur[dv][0] - prev[dv][0]
            out[dv] = {'read_mbs': round((cur[dv][1] - prev[dv][1]) / dt / 1e6, 2),
                       'write_mbs': round((cur[dv][2] - prev[dv][2]) / dt / 1e6, 2),
                       'busy_pct': round(min(100.0, (cur[dv][3] - prev[dv][3]) / (dt * 10)), 1),
                       'window_s': round(dt, 1)}
    _DSK['prev'] = cur
    return out


def _core_times():
    out = {}
    for ln in _rd('/proc/stat').splitlines():
        p = ln.split()
        if p and p[0].startswith('cpu') and p[0][3:].isdigit():
            v = [int(x) for x in p[1:]]; out[int(p[0][3:])] = (sum(v), v[3] + (v[4] if len(v) > 4 else 0))
    return out


def _user_of(pid):
    try:
        return pwd.getpwuid(os.stat(f'/proc/{pid}').st_uid).pw_name
    except (OSError, KeyError):
        return '?'


def cpu_users(n=15):
    """Per-core busy % over ~0.5 s (from /proc/stat), and the processes using CPU now: top's second sample
    (the first is the average since each process started), with the core each last ran on (ps psr) and, when it
    belongs to an explorer queue job, that job (its process session id = the job's pid)."""
    c0 = _core_times()
    out = subprocess.run(['top', '-b', '-n', '2', '-d', '0.5', '-c', '-w', '400', '-o', '%CPU'], capture_output=True, text=True, timeout=20).stdout
    c1 = _core_times()
    cores = [round(100 * (1 - (c1[i][1] - c0[i][1]) / max(1, c1[i][0] - c0[i][0])), 1) for i in sorted(c1) if i in c0]
    blk = out.split('\ntop - ')[-1].splitlines()
    hdr = next((k for k, l in enumerate(blk) if l.strip().startswith('PID')), None)
    procs = []
    for l in (blk[hdr + 1:] if hdr is not None else []):
        p = l.split(None, 11)
        if len(p) < 12: continue
        try: pct = float(p[8])
        except ValueError: continue
        if pct < 5 or len(procs) >= n: break
        if p[11].startswith('top -b -n 2 -d 0.5'): continue        # this sampler itself
        procs.append({'pid': int(p[0]), 'user': p[1], 'cpu_pct': pct, 'cmd': p[11][:160]})
    if procs:
        ps = subprocess.run(['ps', '-o', 'pid=', '-o', 'sid=', '-o', 'psr=', '-p', ','.join(str(x['pid']) for x in procs)], capture_output=True, text=True).stdout
        info = {int(a): (int(b), int(c)) for a, b, c in (l.split() for l in ps.splitlines() if len(l.split()) == 3)}
        jobs = {j['pid']: j for k in presto_queue.KIND_LABEL for j in presto_queue.running_jobs(k) if j.get('pid')}
        for x in procs:
            sid, psr = info.get(x['pid'], (None, None))
            x['core'] = psr
            j = jobs.get(sid)
            x['job'] = f"{presto_queue.KIND_LABEL[presto_queue.kind_of(j)]}: {j['night_date']}/{j['dir']}" if j else ''
    return cores, procs


def system_status():
    """CPU, RAM (with ECC error counts), GPU and data-disk health. Cached for 10 s; cheap reads only."""
    now = time.time()
    if _SYS['v'] and now - _SYS['t'] < 10: return _SYS['v']
    tot, idle = _cpu_times()
    if _CPU['prev'] is None or tot == _CPU['prev'][0]:
        _CPU['prev'] = (tot, idle); time.sleep(0.3); tot, idle = _cpu_times()
    pt, pi = _CPU['prev']; _CPU['prev'] = (tot, idle)
    cpu = {'pct': round(100 * (1 - (idle - pi) / max(1, tot - pt)), 1), 'ncpu': os.cpu_count(),
           'load': [round(x, 2) for x in os.getloadavg()]}
    try:
        cpu['cores'], cpu['procs'] = cpu_users()
    except Exception as e:
        cpu['cores'], cpu['procs'], cpu['procs_error'] = [], [], f'{type(e).__name__}: {e}'
    mi = {}
    for ln in _rd('/proc/meminfo').splitlines():
        k, _, v = ln.partition(':')
        if v.split(): mi[k] = int(v.split()[0]) * 1024
    ce = ue = 0; edac = glob.glob('/sys/devices/system/edac/mc/mc*/')
    for m in edac:
        ce += int(_rd(m + 'ce_count', '0') or 0); ue += int(_rd(m + 'ue_count', '0') or 0)
    ram = {'total': mi.get('MemTotal', 0), 'available': mi.get('MemAvailable', 0),
           'swap_total': mi.get('SwapTotal', 0), 'swap_free': mi.get('SwapFree', 0),
           'ecc': {'corrected': ce, 'uncorrected': ue} if edac else None}
    num = lambda x: float(x) if re.fullmatch(r'[\d.]+', x) else None
    gpus = []
    if shutil.which('nvidia-smi'):
        try:
            r = subprocess.run(['nvidia-smi', '--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw',
                                '--format=csv,noheader,nounits'], capture_output=True, text=True, timeout=10)
            for ln in r.stdout.strip().splitlines():
                p = [x.strip() for x in ln.split(',')]
                if len(p) < 7: continue
                gpus.append({'index': p[0], 'name': p[1], 'util': num(p[2]), 'mem_used_mib': num(p[3]),
                             'mem_total_mib': num(p[4]), 'temp_c': num(p[5]), 'power_w': num(p[6]), 'procs': []})
            uu = {u.strip(): i.strip() for i, u in (l.split(',', 1) for l in subprocess.run(['nvidia-smi', '--query-gpu=index,uuid', '--format=csv,noheader'],
                  capture_output=True, text=True, timeout=10).stdout.splitlines() if ',' in l)}
            apps = subprocess.run(['nvidia-smi', '--query-compute-apps=gpu_uuid,pid,process_name,used_memory', '--format=csv,noheader,nounits'],
                                  capture_output=True, text=True, timeout=10).stdout
            for ln in apps.splitlines():
                a = [x.strip() for x in ln.split(',')]
                if len(a) < 4 or not a[1].isdigit(): continue
                g = next((g for g in gpus if g['index'] == uu.get(a[0])), None)
                if g is not None: g['procs'].append({'pid': int(a[1]), 'user': _user_of(a[1]), 'name': os.path.basename(a[2]), 'mem_mib': num(a[3])})
        except Exception:
            pass
    disks = disk_device_health()
    act = disk_activity([h['blk'] for h in disks if h.get('blk')])
    for h in disks: h['activity'] = act.get(h.get('blk'))
    v = {'station': CFG['station'], 'utc': datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
         'cpu': cpu, 'ram': ram, 'gpus': gpus, 'disks': disks}
    _SYS.update(t=now, v=v)
    return v


STATE = {'payload': None, 'error': None, 'scanning': False}


def pipeline_index():
    idx = {'blipss': {}, 'tseti': {}}
    for f in glob.glob(f"{CFG.get('blipss_csv_dir', '/nonexistent')}/*_cands.csv"):
        idx['blipss'][os.path.basename(f).split('.')[0]] = f
    for dd in glob.glob(f"{CFG.get('turboseti_root', '/nonexistent')}/*/*/"):
        dats = glob.glob(dd + '*.dat')
        if dats:
            date, tid = dd.rstrip('/').split('/')[-2:]
            idx['tseti'][(date, tid)] = dats[0]
    return idx


def pipeline_evidence(r, idx):
    d, ev = f"{ROOT}/{r['night_date']}/{r['dir']}", {k: '' for k in PIPELINES}
    files = (glob.glob(d + '/*') + glob.glob(d + '/*/*')) if os.path.isdir(d) else []
    for f in files:
        b = os.path.basename(f).lower()
        if not ev['bliss'] and ('bliss' in b or b.endswith('.hits')): ev['bliss'] = f
        if not ev['spandak'] and 'spandak' in b: ev['spandak'] = f
        if not ev['transientx'] and b.endswith('.cands'): ev['transientx'] = f
        if not ev['presto'] and (b.endswith('rfifind.mask') or b.endswith('.pfd') or '_accel_' in b or b.endswith('.singlepulse')): ev['presto'] = f
        if not ev['turboseti'] and b.endswith('.dat') and '.bary.' in b: ev['turboseti'] = f
    for td in (d, os.path.join(PRESTO_MIRROR, r['night_date'], r['dir'])):
        cands = glob.glob(os.path.join(td, 'transientx', 'run_*', '*.cands'))
        if cands and not ev['transientx']: ev['transientx'] = cands[0]
        fcs = glob.glob(os.path.join(td, 'spandak', 'run_*', '*', 'FRBcand'))
        if fcs and not ev['spandak']: ev['spandak'] = fcs[0]
    for td in (d, os.path.join(PRESTO_MIRROR, r['night_date'], r['dir'])):
        for k in SETI_KINDS:
            dats = glob.glob(os.path.join(td, k, '*.dat')) + glob.glob(os.path.join(td, k, 'run_*', '*.dat'))
            if dats and not ev[k]: ev[k] = dats[0]
    pm = os.path.join(PRESTO_MIRROR, r['night_date'], r['dir'], 'folding')
    if not ev['presto'] and os.path.isdir(pm):
        pfds = glob.glob(pm + '/*.pfd')
        if pfds: ev['presto'] = pfds[0]
    if r['kind'] == 'survey' and r['id'] in idx['blipss']: ev['blipss'] = idx['blipss'][r['id']]
    if not ev['turboseti'] and (r['night_date'], r['id']) in idx['tseti']: ev['turboseti'] = idx['tseti'][(r['night_date'], r['id'])]
    return ev


def scan_once():
    STATE['scanning'] = True
    try:
        p = inventory.build(CFG)
        idx = pipeline_index()
        for r in p['rows']:
            d = f"{ROOT}/{r['night_date']}/{r['dir']}"
            if r.get('project'):
                r['plots'] = sorted(glob.glob(os.path.join(glob.escape(r['fil_dir']), glob.escape(r['id']) + '*.png')))
                r['spectrum_plot'] = ''; r['pipelines'] = {k: '' for k in PIPELINES}
                continue
            r['plots'] = (sorted(glob.glob(d + '/*.png')) if os.path.isdir(d) else []) + \
                         sorted(glob.glob(os.path.join(MIRROR, r['night_date'], r['dir'], '*.png')))
            spec = f"{SPECTRUM_DIR}/{r['id']}.png"
            r['spectrum_plot'] = spec if os.path.exists(spec) else ''
            r['pipelines'] = pipeline_evidence(r, idx)
        try:
            p['disk_usage'] = disk_usage(p['rows'])
        except Exception as e:
            p['disk_usage'] = []; p['warnings'].append(f'disk usage failed: {type(e).__name__}: {e}')
        try:
            p['disk_health'] = disk_health()
        except Exception as e:
            p['disk_health'] = {'available': False, 'reason': f'{type(e).__name__}: {e}'}
        p['presto_enabled'] = bool(CFG.get('presto_enabled'))
        p['run_flags'] = run_flags()
        p['body'] = json.dumps(p).encode()
        STATE['payload'], STATE['error'] = p, None
    except Exception as e:
        STATE['error'] = f'{type(e).__name__}: {e}'
    finally:
        STATE['scanning'] = False


def scanner():
    while True:
        scan_once()
        time.sleep(CFG.get('rescan_seconds', 300))


# ---------------- running jobs ----------------
JOB_PATTERNS = [
    ('extracting voltages', re.compile(r'lofar_udp_extractor .*-o (\S+)')),
    ('rawspec', re.compile(r'^rawspec .* (\S+)$')),
    ('bandpass plot', re.compile(r'plot-bandpass\.py -f (\S+)')),
    ('dicing bugged filterbanks', re.compile(r'dice_bugged(?:_standalone)?\.py')),
    ('making missing plots', re.compile(r'plot_missing\.py')),
    ('processing queue', re.compile(r'run_queue_\S+\.sh')),
    ('PRESTO fold', re.compile(r'presto_atnf\.sh (\S+)')),
]


def _raw_hdr(fn, keys=('STT_IMJD', 'STT_SMJD')):
    try:
        b = open(fn, 'rb').read(80 * 120).decode('ascii', 'replace')
    except OSError:
        return {}
    d = {}
    for i in range(0, len(b), 80):
        c = b[i:i + 80]
        if c.startswith('END'): break
        k, _, v = c.partition('=')
        if k.strip() in keys: d[k.strip()] = v.strip().strip("'").strip()
    return d


def _raw_files(d, target):
    pat = re.compile(re.escape(target) + r'\.(\d+)\.raw$')
    out = []
    try:
        for e in os.scandir(d):
            m = pat.match(e.name)
            if m: out.append((int(m.group(1)), e.path))
    except OSError:
        pass
    return sorted(out)


def _etime_s(et):
    d, _, hms = et.rpartition('-'); parts = [int(x) for x in hms.split(':')]
    while len(parts) < 3: parts.insert(0, 0)
    return (int(d) if d else 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]


def _count_lines(fn, prefixes):
    n = 0
    try:
        for l in open(fn, errors='replace'):
            if l.startswith(prefixes): n += 1
    except OSError:
        pass
    return n


def active_jobs():
    """Every pipeline stage running on this machine, with progress where it can be measured from files."""
    act = []
    ps = subprocess.run(['ps', '-e', '-o', 'pid=', '-o', 'etime=', '-o', 'args='], capture_output=True, text=True).stdout.splitlines()
    for line in ps:
        pid, et, args = (line.strip().split(None, 2) + ['', ''])[:3]
        if 'bin/bash -c' in args or args.startswith('grep'): continue
        j = None
        m = re.search(r'lofar_udp_extractor .*-o (\S+)\.\[\[iter\]\]\.raw', args)
        if m:
            out = m.group(1); d, target = os.path.dirname(out), os.path.basename(out)
            raws = _raw_files(d, target)
            text, prog = f'{len(raws)} .raw files written', None
            if len(raws) >= 2:
                a, b = _raw_hdr(raws[0][1]), _raw_hdr(raws[-2][1])
                try:
                    secs = (int(b['STT_IMJD']) - int(a['STT_IMJD'])) * 86400 + float(b['STT_SMJD']) - float(a['STT_SMJD'])
                    nominal = 4780 if target.startswith('LOFTS') else None
                    text = f'{secs / 60:.1f} min of data extracted' + (' of ~80 min (nominal LOFTS scan)' if nominal else '')
                    prog = min(1, secs / nominal) if nominal else None
                except (KeyError, ValueError):
                    pass
            if '-u ' in args: text += ' · partial lanes'
            j = dict(job='Voltage extraction (lofar_udp_extractor)', target=out.replace(ROOT + '/', ''), progress=prog, text=text)
        elif re.match(r'(\S*/)?rawspec ', args):
            stem = args.split()[-1]; d, target = os.path.dirname(stem), os.path.basename(stem)
            raws = _raw_files(d, target); cur = None
            try:
                for fd in os.listdir(f'/proc/{pid}/fd'):
                    t = os.readlink(f'/proc/{pid}/fd/{fd}')
                    mm = re.search(re.escape(target) + r'\.(\d+)\.raw$', t)
                    if mm: cur = int(mm.group(1))
            except OSError:
                pass
            n = len(raws)
            j = dict(job='Filterbank generation (rawspec)', target=stem.replace(ROOT + '/', ''),
                     progress=(cur + 1) / n if cur is not None and n else None,
                     text=f'reading .raw file {cur + 1} of {n}' if cur is not None else f'{n} .raw files')
        elif 'plot-bandpass.py' in args:
            m = re.search(r'-f (\S+)', args)
            j = dict(job='Bandpass plot (plot-bandpass.py)', target=(m.group(1) if m else '').replace(ROOT + '/', ''), progress=None, text='')
        elif 'slack-bandpass.py' in args:
            j = dict(job='Slack upload of bandpass plots', target=args.split()[-1].replace(ROOT + '/', ''), progress=None, text='')
        elif re.search(r'dice_bugged(_standalone)?\.py', args) and '--execute' in args:
            outs = sorted(glob.glob(f'{ROOT}/bandpass-bug/dice_stdout_{CFG["station"]}_*.txt'))
            text, prog = '', None
            if outs:
                lines = open(outs[-1], errors='replace').read().split('=== resume')[-1].splitlines()
                tot = next((int(x.split()[1]) for x in lines if x.startswith('EXECUTE:')), None)
                done = sum(1 for x in lines if re.match(r'^(DONE|ALREADY_DONE|ERROR|SKIP|VERIFY_FAILED|NO_SPACE|MISSING|CONFLICT|PARTIAL_EXISTS)\b', x))
                last = next((x.split()[1] for x in reversed(lines) if x.startswith('DONE ')), '')
                if tot: text, prog = f'{done} of {tot} files handled (this run) · last: {os.path.basename(last)}', done / tot
            j = dict(job='Bandpass-bug dicing', target='lane-0 cuts of BUGGED filterbanks', progress=prog, text=text)
        elif 'plot_missing.py' in args and '--workers' in args:
            outs = sorted(glob.glob(f'{ROOT}/logs/plots/plot_missing_stdout_*.txt'))
            text, prog = '', None
            if outs:
                first = open(outs[-1], errors='replace').readline()
                mm = re.match(r'(\d+) plots to make', first)
                ok = _count_lines(outs[-1], ('OK ', 'ERROR '))
                if mm: text, prog = f'{ok} of {mm.group(1)} plots made (not sent to Slack)', ok / int(mm.group(1))
            j = dict(job='Missing bandpass plots (plot_missing.py)', target='scans without PNGs', progress=prog, text=text)
        elif re.search(r'run_queue_\S+\.sh', args):
            script = re.search(r'(\S*run_queue_\S+\.sh)', args).group(1)
            try:
                order = list(dict.fromkeys(re.findall(r'LOFTS\d{4}', open(script).read())))
                logf = re.search(r'^L=(\S+)', open(script).read(), re.M).group(1)
                log = open(logf, errors='replace').read()
                started = [t for t in order if re.search(rf'START (partial )?\S*{t}', log)]
                ended = [t for t in order if re.search(rf'END (partial )?\S*{t}', log)]
                waiting = 'queue waiting for pids' in log and not started
                rem = [t for t in order if t not in ended]
                text = ('waiting for the current batch to finish · ' if waiting else '') + f'{len(ended)} of {len(order)} done · remaining: {", ".join(rem) or "none"}'
                prog = len(ended) / len(order) if order else None
            except (OSError, AttributeError):
                text, prog = '', None
            j = dict(job='Processing queue', target=os.path.basename(script), progress=prog, text=text)
        elif 'presto_atnf.sh' in args and not args.startswith(('nice', 'ionice')):
            continue        # reported from the PRESTO queue below (with step and percent)
        if j:
            j.update(elapsed=et, elapsed_s=_etime_s(et) if et else 0); act.append(j)
    seen = {}
    for j in act:
        k = (j['job'], j['target'])
        if k not in seen or j['elapsed_s'] > seen[k]['elapsed_s']: seen[k] = j
    act = list(seen.values())
    for r in presto_queue.summary()['running']:
        night, d = r['scan'].split('/', 1)
        st = presto_queue.status(presto_queue.make_key(r['kind'], night, d)) or {}
        pct = re.findall(r'(\d+(?:\.\d+)?)\s*%', (st.get('log_tail') or '')[-600:])
        extra = f" · {len(st.get('pulsars', []))} pulsar(s)" if r['kind'] == 'presto' else ''
        if r['kind'] == 'voltage': continue      # its extractor/rawspec processes are reported above with real progress
        act.append(dict(job=presto_queue.KIND_LABEL[r['kind']] + ' (explorer queue)', target=r['scan'], progress=float(pct[-1]) / 100 if pct else None,
                        text=f"{r['user']} · {r['step']}" + (f" · tmux attach -t {r['tmux']}" if r.get('tmux') else '') + (f' · {pct[-1]}% of this step' if pct else '') + extra, elapsed='', elapsed_s=0, started=r['started']))
    for q in presto_queue.all_jobs():
        if q['state'] == 'queued' and q['kind'] == 'voltage' and q.get('step', '').startswith('waiting'):
            act.append(dict(job='Filterbank generation from voltages (explorer queue)', target=f"{q['night_date']}/{q['dir']}", progress=None,
                            text=q['step'], elapsed='', elapsed_s=0, started=q['created']))
    for r in presto_queue.summary()['running']:                # which GPU each queued voltage job was given
        if r['kind'] == 'voltage':
            add = (f" · GPU {r['gpu']}" if r.get('gpu') is not None else '') + f" · {r['user']}" + (f" · tmux attach -t {r['tmux']}" if r.get('tmux') else '')
            for a in act:
                if a['target'].startswith(r['scan'] + '/') or a['target'] == r['scan']: a['text'] = (a.get('text') or '') + add
    nq = sum(1 for q in presto_queue.all_jobs() if q['state'] == 'queued' and q['kind'] == 'voltage')
    if nq > 1:
        act.append(dict(job='Filterbank generation from voltages (explorer queue)', target=f'{nq} scans queued', progress=None,
                        text=f'{voltage_slots()} at a time (one per GPU: {", ".join(str(g[0]) for g in voltage_gpus()) or "none found"})',
                        elapsed='', elapsed_s=0, started=''))
    return act


LOG_ROOTS = [f'{ROOT}/logs/filgen', f'{ROOT}/logs/plots', os.path.join(STATE_DIR, 'jobs', 'logs'), f'{ROOT}/bandpass-bug',
             os.path.join(STATE_DIR, 'jobs', 'runners')]      # jobs run by a user's runner.py log to runners/<user>/logs/


def _ts(txt):
    for fmt in ('%a %b %d %H:%M:%S %Z %Y', '%a %d %b %H:%M:%S %Z %Y'):
        try: return datetime.datetime.strptime(txt.strip(), fmt).strftime('%Y-%m-%dT%H:%M:%SZ')
        except ValueError: pass
    return ''


def history():
    """Past and current pipeline jobs on this station, rebuilt from the logs and queue files on disk."""
    H = []
    ps = subprocess.run(['ps', '-e', '-o', 'args='], capture_output=True, text=True).stdout
    today = datetime.datetime.utcnow().strftime('%Y-%m-%d')
    # 1. PRESTO ATNF folds (explorer queue)
    for j in presto_queue.all_jobs():
        det = (f"{len(j['pulsars'])} pulsar(s): " + ', '.join(p['psrj'] for p in j['pulsars'])[:200]) if j['kind'] == 'presto' else j.get('detail', '')
        H.append(dict(type=presto_queue.KIND_LABEL[j['kind']] + ' (explorer)', target=f"{j['night_date']}/{j['dir']}", started=j.get('started') or j['created'],
                      finished=j.get('finished') or '', result=j['state'], detail=f"by {j.get('user') or presto_queue.ME} · " + det + (f" · last step: {j['step']}" if j.get('step') else ''), log=j['log']))
    # 2. filterbank generation: exit codes from the batch/queue logs written by the Claude session
    exits = {}
    for f in glob.glob(f'{ROOT}/logs/filgen/claude_*.out'):
        for l in open(f, errors='replace'):
            m = re.match(r'=== (\S+) END (?:partial )?(\S+?)(?: exit (\d+))?$', l.strip())
            if m: exits[os.path.basename(m.group(2))] = (m.group(3), m.group(1))
    for f in sorted(glob.glob(f'{ROOT}/logs/filgen/*.out')):
        b = os.path.basename(f)
        if b.startswith('claude_'): continue
        txt = open(f, errors='replace').read()
        err = open(f[:-4] + '.err', errors='replace').read() if os.path.exists(f[:-4] + '.err') else ''
        if '_partial_' in b:
            m = re.search(r'target=(\S+)', txt)
            dry = 'Mode: DRY-RUN' in txt
            ok = re.search(r'done \(ok=(\w+)\)', txt)
            t = re.findall(r'===== (\S+) ', txt)
            H.append(dict(type='Partial-lane filterbanks' + (' (dry run)' if dry else ''), target=m.group(1) if m else b,
                          started=t[0] if t else '', finished=t[-1] if len(t) > 1 else '',
                          result=('done' if ok.group(1) == 'true' else 'failed') if ok else ('running' if not dry else 'unknown'),
                          detail='', log=f))
            continue
        st = re.search(r'Script started at (.+?) =====', txt); fi = re.search(r'Script finished at (.+?) =====', txt)
        targets = list(dict.fromkeys(re.findall(r'Processing Target : (\S+)', txt)))
        scan = targets[0] if targets else b.rsplit('_', 1)[0]
        ex = exits.get(f'scan_{scan}') or exits.get(scan)
        if re.search(r'FATAL|Failed to|Traceback', err + txt): res = 'failed'
        elif ex and ex[0] not in (None, '0'): res = 'failed'
        elif fi and ('Cleaning raw files' in txt or 'Uploaded:' in txt or (ex and ex[0] == '0')): res = 'done'
        elif not fi: res = 'running' if re.search(r'filterbank-gen-lofts\.sh \S*' + re.escape(scan) + r'\b', ps) else 'incomplete (no finish line)'
        else: res = 'finished (result not logged)'
        reason = next((l.strip() for l in (err + txt).splitlines() if re.search(r'FATAL|Failed to', l)), '')
        H.append(dict(type='Filterbank generation (filterbank-gen-lofts.sh)', target=', '.join(targets) or b,
                      started=_ts(st.group(1)) if st else '', finished=_ts(fi.group(1)) if fi else '',
                      result=res, detail=reason[:200], log=f))
    # 3. bandpass-bug dicing, grouped per day
    for tsv in glob.glob(f'{ROOT}/bandpass-bug/dice_log_{CFG["station"]}_*.tsv'):
        days = {}
        for r in csv.DictReader(open(tsv), delimiter='\t'):
            d = days.setdefault(r['utc'][:10], {'first': r['utc'], 'last': r['utc'], 'n': {}})
            d['last'] = max(d['last'], r['utc']); d['first'] = min(d['first'], r['utc'])
            d['n'][r['status']] = d['n'].get(r['status'], 0) + 1
        out = sorted(glob.glob(f'{ROOT}/bandpass-bug/dice_stdout_{CFG["station"]}_*.txt'))
        for day, d in days.items():
            H.append(dict(type='Bandpass-bug dicing', target='BUGGED filterbanks', started=d['first'] + 'Z', finished=d['last'] + 'Z',
                          result=('running' if day == today and re.search(r'dice_bugged\S*\.py .*--execute', ps) else 'done') if not d['n'].get('VERIFY_FAILED') else 'check', detail=', '.join(f'{k} {v}' for k, v in sorted(d['n'].items())),
                          log=out[-1] if out else tsv))
    # 4. missing-plot runs, grouped per day
    for tsv in glob.glob(f'{ROOT}/logs/plots/plot_missing_*.tsv'):
        days = {}
        for r in csv.DictReader(open(tsv), delimiter='\t'):
            d = days.setdefault(r['utc'][:10], {'first': r['utc'], 'last': r['utc'], 'n': {}})
            d['last'] = max(d['last'], r['utc']); d['first'] = min(d['first'], r['utc'])
            d['n'][r['status']] = d['n'].get(r['status'], 0) + 1
        outs = sorted(glob.glob(f'{ROOT}/logs/plots/plot_missing_stdout_*.txt'))
        for day, d in days.items():
            H.append(dict(type='Missing bandpass plots', target='scans without PNGs (no Slack)', started=d['first'] + 'Z', finished=d['last'] + 'Z',
                          result='running' if day == today and 'plot_missing.py --workers' in ps else 'done',
                          detail=', '.join(f'{k} {v}' for k, v in sorted(d['n'].items())), log=outs[-1] if outs else tsv))
    for h in H: h['station'] = CFG['station']; h['log'] = h['log'] if h['log'] and os.path.exists(h['log']) else ''
    return sorted(H, key=lambda h: h['started'] or h['finished'] or '', reverse=True)


def jobs():
    out = []
    ps = subprocess.run(['ps', '-e', '-o', 'etime=', '-o', 'args='], capture_output=True, text=True).stdout.splitlines()
    for line in ps:
        et, _, args = line.strip().partition(' ')
        if 'bin/bash -c' in args or 'grep' in args: continue
        for name, pat in JOB_PATTERNS:
            m = pat.search(args)
            if m:
                detail = m.group(1) if m.groups() else ''
                detail = re.sub(r'\.\[\[iter\]\]\.raw$', '', detail)
                out.append({'job': name, 'elapsed': et, 'detail': detail.replace(ROOT + '/', '')})
                break
    seen, uniq = set(), []
    for j in out:
        k = (j['job'], j['detail'])
        if k not in seen: seen.add(k); uniq.append(j)
    disks = []
    for dsk in CFG.get('disks', []):
        try:
            u = shutil.disk_usage(dsk); disks.append({'path': dsk, 'free_tb': round(u.free / 1e12, 2), 'used_pct': round(100 * u.used / u.total, 1)})
        except OSError:
            pass
    dice = sorted(glob.glob(f'{ROOT}/bandpass-bug/dice_log_{CFG["station"]}_*.tsv'))
    dice_summary = {}
    if dice:
        for r in csv.DictReader(open(dice[-1]), delimiter='\t'):
            dice_summary[r['status']] = dice_summary.get(r['status'], 0) + 1
    plots = sorted(glob.glob(f'{ROOT}/logs/plots/plot_missing_{CFG["station"]}_*.tsv'))
    plot_summary = {}
    if plots:
        for r in csv.DictReader(open(plots[-1]), delimiter='\t'):
            plot_summary[r['status']] = plot_summary.get(r['status'], 0) + 1
    return {'station': CFG['station'], 'utc': datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
            'presto_queue': presto_queue.summary(),
            'jobs': uniq, 'active': active_jobs(), 'disks': disks, 'dice_log': dice_summary, 'plot_log': plot_summary}


# ---------------- HTTP ----------------
class H(BaseHTTPRequestHandler):
    def cors(self):
        o = self.headers.get('Origin', '')
        if ORIGIN_OK.match(o):
            self.send_header('Access-Control-Allow-Origin', o)
            self.send_header('Vary', 'Origin')

    def send(self, code, body, ctype='application/json', cache=False):
        self.send_response(code)
        self.cors()
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'max-age=86400' if cache else 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def err(self, code, msg):
        self.send(code, json.dumps({'error': msg}).encode())

    def log_message(self, fmt, *args):
        pass

    def do_OPTIONS(self):
        self.send_response(204); self.cors()
        self.send_header('Access-Control-Allow-Methods', 'GET, POST')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.end_headers()

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path not in ('/api/peer-cache', '/api/presto', '/api/run', '/api/run/batch'): return self.err(404, 'not found')
        o = self.headers.get('Origin', '')
        if o and not ORIGIN_OK.match(o): return self.err(403, 'origin not allowed')
        if 'application/json' not in self.headers.get('Content-Type', ''): return self.err(415, 'json only')
        n = int(self.headers.get('Content-Length', 0))
        if n <= 0 or n > 60 * 2**20: return self.err(413, 'bad size')
        who = requester(self)
        if u.path in ('/api/presto', '/api/run', '/api/run/batch') and not who:
            return self.err(403, 'cannot tell which user sent this (not through an SSH tunnel on this machine?)')
        if u.path == '/api/run/batch':
            try:
                req = json.loads(self.rfile.read(n))
                if req.get('kind') != 'voltage': return self.err(400, 'batch queueing is for kind voltage only')
                return self.send(200, json.dumps(voltage_batch(bool(req.get('dry', True)), who)).encode())
            except ValueError as e:
                return self.err(400, str(e))
            except Exception as e:
                return self.err(500, f'{type(e).__name__}: {e}')
        if u.path == '/api/run':
            try:
                req = json.loads(self.rfile.read(n))
                kind = req.get('kind')
                if kind not in ('voltage', 'transientx', 'spandak') + SETI_KINDS: return self.err(400, 'unknown kind')
                r = find_row(req['night_date'], req['dir'])
                if r is None: return self.err(404, 'scan not found')
                if r.get('project'): return self.err(400, 'other-project files are listed only; no runs from the explorer')
                if kind in ('transientx', 'spandak') + SETI_KINDS:
                    with _submit_lock:
                        if kind in SETI_KINDS: spec = seti_spec(kind, r, req.get('params', {}))
                        else: spec = (tx_spec if kind == 'transientx' else spk_spec)(r, req.get('params', {}))
                        job = presto_queue.submit(dict(spec, user=who))
                    return self.send(200, json.dumps(dict(presto_queue.status(spec['key']) or job, runner_note=runner_note(who))).encode())
                key = presto_queue.make_key(kind, r['night_date'], r['dir'])
                st = presto_queue.status(key)
                if st and st['state'] in ('queued', 'running', 'done'):
                    return self.send(200, json.dumps(dict(st, note='already ' + st['state'])).encode())
                with _submit_lock:
                    spec = voltage_spec(r)
                    presto_queue.submit(dict(spec, user=who))
                return self.send(200, json.dumps(dict(presto_queue.status(key), runner_note=runner_note(who))).encode())
            except ValueError as e:
                return self.err(400, str(e))
            except Exception as e:
                return self.err(500, f'{type(e).__name__}: {e}')
        if u.path == '/api/presto':
            if not CFG.get('presto_enabled'): return self.err(403, f"PRESTO runs are disabled on {CFG['station']}")
            try:
                req = json.loads(self.rfile.read(n))
                r = find_row(req['night_date'], req['dir'])
                if r is None: return self.err(404, 'scan not found')
                if r.get('project'): return self.err(400, 'other-project files are listed only; no runs from the explorer')
                key = f"{r['night_date']}|{r['dir']}"
                st = presto_queue.status(key)
                if st and st['state'] in ('queued', 'running', 'done'):
                    return self.send(200, json.dumps(dict(st, note='already ' + st['state'])).encode())
                spec = presto_spec(r)
                spec['ncpus'] = CFG.get('presto_ncpus', 8); spec['user'] = who
                job = presto_queue.submit(spec)
                return self.send(200, json.dumps(dict(presto_queue.status(key) or job, runner_note=runner_note(who))).encode())
            except ValueError as e:
                return self.err(400, str(e))
            except Exception as e:
                return self.err(500, f'{type(e).__name__}: {e}')
        try:
            data = json.loads(self.rfile.read(n))
            st = data['station']
            if not re.fullmatch(r'[A-Z]{2}\d{3}', st) or st == CFG['station'] or not isinstance(data.get('rows'), list):
                return self.err(400, 'bad payload')
            data['cached_utc'] = datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')
            fn = os.path.join(PEERS, f'{st}.json')
            open(fn + '.tmp', 'w').write(json.dumps(data)); os.replace(fn + '.tmp', fn)
            return self.send(200, json.dumps({'ok': True, 'cached_utc': data['cached_utc']}).encode())
        except Exception as e:
            return self.err(400, f'{type(e).__name__}: {e}')

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if u.path in ('/', '/index.html'):
                return self.send(200, open(os.path.join(HERE, 'index.html'), 'rb').read(), 'text/html; charset=utf-8')
            if u.path == '/api/site':
                p = STATE['payload']
                return self.send(200, json.dumps({'station': CFG['station'], 'peers': CFG.get('peers', []),
                                                  'generated_utc': p and p['generated_utc'], 'scanning': STATE['scanning'],
                                                  'rescan_seconds': CFG.get('rescan_seconds', 300), 'error': STATE['error']}).encode())
            if u.path == '/api/rows':
                if STATE['payload'] is None:
                    return self.err(503, 'first scan still running' if not STATE['error'] else STATE['error'])
                return self.send(200, STATE['payload']['body'])
            if u.path == '/api/jobs':
                return self.send(200, json.dumps(jobs()).encode())
            if u.path == '/api/me':
                who = requester(self)
                ok, why = presto_queue.runner_state(who) if who and who != presto_queue.ME else (True, 'jobs run by the server itself')
                return self.send(200, json.dumps({'station': CFG['station'], 'user': who, 'server_user': presto_queue.ME,
                                                  'runner_ok': ok, 'runner': why, 'start': os.path.join(HERE, 'runner.sh')}).encode())
            if u.path == '/api/system':
                return self.send(200, json.dumps(system_status()).encode())
            if u.path == '/api/peer-cache':
                st = q.get('station', '')
                if st:
                    fn = os.path.join(PEERS, f'{st}.json')
                    if not re.fullmatch(r'[A-Z]{2}\d{3}', st) or not os.path.exists(fn): return self.err(404, 'no cache')
                    return self.send(200, open(fn, 'rb').read())
                return self.send(200, json.dumps([os.path.basename(f)[:-5] for f in glob.glob(PEERS + '/*.json')]).encode())
            if u.path in ('/transientx', '/transientx.html'):
                return self.send(200, open(os.path.join(HERE, 'transientx.html'), 'rb').read(), 'text/html; charset=utf-8')
            if u.path in ('/spandak', '/spandak.html'):
                return self.send(200, open(os.path.join(HERE, 'spandak.html'), 'rb').read(), 'text/html; charset=utf-8')
            if u.path in ('/bliss', '/turboseti', '/seti.html'):
                return self.send(200, open(os.path.join(HERE, 'seti.html'), 'rb').read(), 'text/html; charset=utf-8')
            if u.path == '/api/seti/info':
                kind = q.get('kind')
                if kind not in SETI_KINDS: return self.err(400, 'kind must be bliss or turboseti')
                r = find_row(q['night_date'], q['dir'])
                if r is None: return self.err(404, 'scan not found')
                info = {k: r[k] for k in ('station', 'night_date', 'id', 'dir', 'utc_start', 'status', 'bandpass_bug', 'ra_deg', 'dec_deg', 'fil_tobs_s')}
                info.update(kind=kind, name=SETI_NAME[kind], defaults=SETI_DEFAULTS, limits=SETI_LIMITS, enabled=seti_enabled(kind),
                            bary_site=CFG.get('bary_site', 'n'), device=seti_device(kind), free_tb=shutil.disk_usage(ROOT).free / 1e12)
                try:
                    src = seti_source(r); h = inventory.read_header(src)
                    nint = (os.path.getsize(src) - h['hdrlen']) // (h['nchans'] * h['nbits'] // 8 * h.get('nifs', 1))
                    shared = os.path.join(seti_work(r), 'seti')
                    info.update(source=src, size_gb=os.path.getsize(src) / 1e9, nchans=h['nchans'], n_coarse=h['nchans'] // SETI_FINE,
                                fch1=h['fch1'], foff_hz=h['foff'] * 1e6, tsamp=h['tsamp'], nint=nint,
                                shared_h5=sorted(glob.glob(os.path.join(shared, '*.h5'))))
                    if h['nchans'] % SETI_FINE: info['error'] = f"{h['nchans']} channels are not a multiple of {SETI_FINE}"
                except ValueError as e:
                    info.update(source='', error=str(e))
                if kind == 'turboseti':          # the earlier study's .dat files for this pointing, if any
                    sd = os.path.join(CFG.get('turboseti_root') or '/nonexistent', r['night_date'], r['id'])
                    info['study'] = dict(dir=sd, dats=sorted(glob.glob(sd + '/*.dat')))
                return self.send(200, json.dumps(info).encode())
            if u.path == '/api/seti/runs':
                kind = q.get('kind')
                if kind not in SETI_KINDS: return self.err(400, 'kind must be bliss or turboseti')
                pref = presto_queue.make_key(kind, q['night_date'], q['dir']) + '#'
                runs = []
                for j in sorted((j for j in presto_queue.all_jobs() if j['key'].startswith(pref)), key=lambda j: j['created'], reverse=True):
                    st = presto_queue.status(j['key'])
                    if st['id'] != j['id']: continue
                    runs.append(dict(st, outputs=seti_outputs(j['workdir'])))
                return self.send(200, json.dumps(runs).encode())
            if u.path == '/api/spk/info':
                r = find_row(q['night_date'], q['dir'])
                if r is None: return self.err(404, 'scan not found')
                info = {k: r[k] for k in ('station', 'night_date', 'id', 'dir', 'utc_start', 'status', 'bandpass_bug', 'ra_deg', 'dec_deg', 'fil_tobs_s')}
                info.update(defaults=SPK_DEFAULTS, limits=SPK_LIMITS, enabled=run_flags()['spandak'])
                try:
                    src = tx_source(r); h = inventory.read_header(src)
                    flow, ftop, df, dt = ddplan_mod.band_from_header(h)
                    info.update(source=src, band=[flow, ftop], df=df, dt_ms=dt, nchans=h['nchans'], nbits=h['nbits'],
                                dm_max={str(f): spk_dm_max(h, f) for f in (1, 2, 4, 8, 16, 32, 64) if h['nchans'] % f == 0})
                except ValueError as e:
                    info.update(source='', error=str(e))
                return self.send(200, json.dumps(info).encode())
            if u.path == '/api/spk/runs':
                pref = presto_queue.make_key('spandak', q['night_date'], q['dir']) + '#'
                runs = []
                for j in sorted((j for j in presto_queue.all_jobs() if j['key'].startswith(pref)), key=lambda j: j['created'], reverse=True):
                    st = presto_queue.status(j['key'])
                    if st['id'] != j['id']: continue          # only the newest submission per parameter set
                    runs.append(dict(st, outputs=spk_outputs(j['workdir'])))
                return self.send(200, json.dumps(runs).encode())
            if u.path == '/api/tx/info':
                r = find_row(q['night_date'], q['dir'])
                if r is None: return self.err(404, 'scan not found')
                info = {k: r[k] for k in ('station', 'night_date', 'id', 'dir', 'utc_start', 'status', 'bandpass_bug', 'ra_deg', 'dec_deg', 'fil_tobs_s')}
                info.update(defaults=TX_DEFAULTS, limits=TX_LIMITS, enabled=run_flags()['transientx'], ncpu=os.cpu_count())
                try:
                    src = tx_source(r); h = inventory.read_header(src)
                    flow, ftop, df, dt = ddplan_mod.band_from_header(h)
                    info.update(source=src, band=[flow, ftop], df=df, dt_ms=dt, nchans=h['nchans'])
                except ValueError as e:
                    info.update(source='', error=str(e))
                return self.send(200, json.dumps(info).encode())
            if u.path == '/api/ddplan':
                r = find_row(q['night_date'], q['dir'])
                if r is None: return self.err(404, 'scan not found')
                p = tx_params({k: v for k, v in q.items() if k in TX_LIMITS})
                return self.send(200, json.dumps(tx_plan(tx_source(r), p)).encode())
            if u.path == '/api/tx/runs':
                pref = presto_queue.make_key('transientx', q['night_date'], q['dir']) + '#'
                runs = []
                for j in sorted((j for j in presto_queue.all_jobs() if j['key'].startswith(pref)), key=lambda j: j['created'], reverse=True):
                    st = presto_queue.status(j['key'])
                    if st['id'] != j['id']: continue          # only the newest submission per parameter set
                    runs.append(dict(st, outputs=tx_outputs(j['workdir'])))
                return self.send(200, json.dumps(runs).encode())
            if u.path == '/api/history':
                return self.send(200, json.dumps(history()).encode())
            if u.path == '/api/log':
                p = os.path.realpath(q.get('p', ''))
                if not any(p.startswith(os.path.realpath(a) + os.sep) for a in LOG_ROOTS) or not os.path.isfile(p) \
                        or not p.endswith(('.log', '.out', '.err', '.txt', '.tsv')):
                    return self.err(404, 'not found')
                with open(p, 'rb') as fh:
                    fh.seek(max(0, os.path.getsize(p) - 400000)); body = fh.read()
                body = re.sub(rb'[^\n]*\r', b'', body)          # keep only the last state of \r progress lines
                return self.send(200, body, 'text/plain; charset=utf-8')
            if u.path == '/api/atnf':
                ra, dec = float(q['ra']), float(q['dec'])
                mjd = mjd_of(q['utc']) if q.get('utc') else None
                psrs = atnf_near(ra, dec, min(float(q.get('r', FIELD_R)), 10.0), mjd)
                return self.send(200, json.dumps({'version': _ATNF['version'], 'radius': float(q.get('r', FIELD_R)),
                                                  'beam_fwhm': BEAM_FWHM, 'pulsars': psrs}).encode())
            if u.path == '/api/run':
                kind = q.get('kind', 'presto')
                key = presto_queue.make_key(kind, q['night_date'], q['dir'])
                st = presto_queue.status(key)
                ok, why = run_flags().get(kind, (False, 'unknown kind'))
                outs = presto_queue.outputs(st['workdir'], kind) if st else []
                if not outs and kind == 'bliss':
                    for wd in (f"{ROOT}/{q['night_date']}/{q['dir']}", os.path.join(PRESTO_MIRROR, q['night_date'], q['dir'])):
                        outs += presto_queue.outputs(wd, 'bliss')
                return self.send(200, json.dumps({'enabled': ok, 'reason': why, 'job': st, 'outputs': outs}).encode())
            if u.path == '/api/presto':
                if 'night_date' in q:
                    key = f"{q['night_date']}|{q['dir']}"
                    st = presto_queue.status(key)
                    r = find_row(q['night_date'], q['dir'])
                    wd = st['workdir'] if st else (f"{ROOT}/{q['night_date']}/{q['dir']}" if r and os.access(f"{ROOT}/{q['night_date']}/{q['dir']}", os.W_OK)
                                                   else os.path.join(PRESTO_MIRROR, q['night_date'], q['dir']))
                    return self.send(200, json.dumps({'enabled': bool(CFG.get('presto_enabled')), 'job': st,
                                                      'outputs': presto_queue.outputs(wd)}).encode())
                return self.send(200, json.dumps(presto_queue.summary()).encode())
            if u.path == '/api/simbad':
                ra, dec = float(q['ra']), float(q['dec'])
                radius = min(float(q.get('r', 3)), 5.0)
                cat = q.get('cat', 'notable')
                if cat not in ('all', 'notable', *GROUPS): return self.err(400, 'bad cat')
                top = min(int(q.get('top', 2000)), 10000)
                return self.send(200, cached(f'simbad|{ra:.4f}|{dec:.4f}|{radius}|{cat}|{top}', '.json', lambda: simbad(ra, dec, radius, cat, top)))
            if u.path == '/api/gaia':
                ra, dec = float(q['ra']), float(q['dec'])
                radius = round(min(float(q.get('r', BEAM_FWHM / 2)), 3.0), 4)
                top = min(int(q.get('top', 5000)), 20000)
                return self.send(200, cached(f'gaia|{ra:.4f}|{dec:.4f}|{radius}|{top}', '.json', lambda: gaia(ra, dec, radius, top)))
            if u.path == '/api/sky':
                ra, dec = float(q['ra']), float(q['dec'])
                fov = min(float(q.get('fov', 6.6)), 20.0)
                survey = q.get('survey', 'SDSS9')
                if survey not in HIPS: return self.err(400, 'bad survey')
                size = min(int(q.get('size', 800)), 1600)
                return self.send(200, cached(f'sky|{ra:.4f}|{dec:.4f}|{fov}|{survey}|{size}', '.jpg', lambda: sky(ra, dec, fov, survey, size)), 'image/jpeg', cache=True)
            if u.path == '/file':
                p = os.path.realpath(q.get('p', ''))
                if not p.endswith('.png') or not any(p.startswith(a + os.sep) for a in allowed_roots()) or not os.path.isfile(p):
                    return self.err(404, 'not found')
                return self.send(200, open(p, 'rb').read(), 'image/png', cache=True)
            return self.err(404, 'not found')
        except KeyError as e:
            return self.err(400, f'missing parameter {e}')
        except Exception as e:
            return self.err(502, f'{type(e).__name__}: {e}')


if __name__ == '__main__':
    ap = argparse.ArgumentParser(); ap.add_argument('--port', type=int, default=CFG.get('port', 8765))
    a = ap.parse_args()
    threading.Thread(target=scanner, daemon=True).start()
    if CFG.get('presto_enabled'):
        threading.Thread(target=presto_queue.worker, args=('presto', CFG.get('presto_ncpus', 8)), daemon=True).start()
    if CFG.get('voltage_enabled'):
        threading.Thread(target=presto_queue.worker, args=('voltage', 0, voltage_gate, voltage_slots, voltage_assign), daemon=True).start()
    for k in SETI_KINDS:
        if seti_enabled(k)[0]:
            threading.Thread(target=presto_queue.worker, args=(k, 0), daemon=True).start()
    if CFG.get('transientx_enabled'):
        threading.Thread(target=presto_queue.worker, args=('transientx', 0), daemon=True).start()
    if CFG.get('spandak_enabled'):
        threading.Thread(target=presto_queue.worker, args=('spandak', 0), daemon=True).start()
    print(f"LOFTS explorer ({CFG['station']}) on http://127.0.0.1:{a.port}/", flush=True)
    ThreadingHTTPServer(('127.0.0.1', a.port), H).serve_forever()
