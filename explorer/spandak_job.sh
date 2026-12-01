#!/bin/bash
# SPANDAK single-pulse search of one LOFTS .0001 filterbank, queued by the explorer's SPANDAK window.
# Runs a PATCHED copy of SPANDAK (software/repos/SPANDAK_LOFTS, branch lofts-explorer of gajjarv/SPANDAK_ATA at
# 3dc99bf; `git -C <that dir> diff 3dc99bf` lists every change). The patches only:
#   * import psrchive lazily (no Python-3 psrchive here; extractPlotCand does not use it),
#   * fix extractPlotCand's arrival time (samp_idx*(1/tsamp) -> samp_idx*tsamp; upstream skips every plot),
#   * replace /home/vishalg and /home/sonata paths (frb_detector_bl.py and waterfaller_vg.py from the checkout,
#     sigproc `header` from PATH), import pandas only for --logs, and allow a cap on the number of plots.
# Steps (skipped if their output already exists):
#   1. channel-average the input with spandak_prep.py (numpy, same arithmetic as sigpyproc downsample; fch1 corrected;
#      an ascending band is written channel-reversed and unknown telescope_id/machine_id are set to 0, see that file)
#      into ../input_f<ffactor>.fil,
#      then 8 bits with digifil -b 8 if the input is wider (SPANDAK expects <= 8 bits and <= 8192 channels)
#   2. SP_search_BL.py --fil <that> --outdir <outdir> --nodsamp <window settings>
#      (Heimdall -> coincidencer -> frb_detector_bl.py -> waterfaller_vg.py plots of the brightest candidates)
#   3. spandak_summary.py: DM-time and S/N-DM plots of all Heimdall candidates, SPANDAK's candidates marked
# heimdall, coincidencer, header, rfifind and digifil run inside PRESTO_CONTAINER (explorer/spandak_bin wrappers);
# waterfaller_vg.py runs with python3 inside the presto.sif container (it needs PRESTO's python package).
# Usage: spandak_job.sh <outdir> <input .fil> <ffactor> <python> <SP_search_BL.py> <presto.sif> <max plots> -- <SP_search_BL args>
set -u
outdir=$1; src=$2; ff=$3; py=$4; spbl=$5; psif=$6; maxplot=$7; shift 7; [[ "${1:-}" == "--" ]] && shift
here=$(cd "$(dirname "$0")" && pwd)
step() { echo "STEP: $*"; }
export PATH="$here/spandak_bin:$(dirname "$py"):$PATH"
export SPANDAK_PYPRESTO="singularity exec --bind ${LOFTS_BIND:-/datax,/datax2} $psif python3"
export SPANDAK_MAXPLOT=$maxplot
export MPLBACKEND=Agg
cd "$outdir" || exit 1
inp="$(dirname "$outdir")/input_f${ff}.fil"

step "reduce channels by $ff and convert to 8 bits"
if [[ -s "$inp" ]]; then echo "Found existing $inp"
else
  read -r nbits state < <("$py" "$here/spandak_prep.py" --info "$src") && [[ -n "$state" ]] || { echo "ERROR cannot read $src"; exit 2; }
  echo "input: $nbits bit, header/band: $state"
  if [[ "$nbits" -le 8 ]]; then
    if [[ "$ff" -eq 1 && "$state" == ok ]]; then ln -s "$src" "$inp"
    else "$py" "$here/spandak_prep.py" "$src" "$inp" "$ff" || { echo "ERROR spandak_prep.py failed"; exit 2; }; fi
  else
    mid="$(dirname "$outdir")/reduced_f${ff}_${nbits}bit.fil"
    if [[ "$ff" -eq 1 && "$state" == ok ]]; then mid="$src"
    else "$py" "$here/spandak_prep.py" "$src" "$mid" "$ff" || { echo "ERROR spandak_prep.py failed"; exit 2; }; fi
    digifil -b 8 -o "$inp.part" "$mid" || { echo "ERROR digifil -b 8 failed"; exit 2; }
    mv "$inp.part" "$inp"
    [[ "$mid" != "$src" ]] && rm -f "$mid"      # this job's own intermediate float file
  fi
fi

step "SPANDAK (SP_search_BL.py: heimdall, coincidencer, frb_detector_bl.py, waterfaller_vg.py)"
if [[ -e spandak.done ]]; then echo "Found existing SPANDAK results"
else
  echo "SP_search_BL.py --fil $inp --outdir $outdir --nodsamp $*"
  "$py" "$spbl" --fil "$inp" --outdir "$outdir" --nodsamp "$@" 2>&1 | tee spandak.log
  rc=${PIPESTATUS[0]}
  grep -q '^HEIMDALL_ERROR=[1-9]' spandak.log && { echo "ERROR heimdall failed (see spandak.log)"; exit 3; }
  [[ $rc -ne 0 ]] && { echo "ERROR SP_search_BL.py exited with $rc"; exit 3; }
  touch spandak.done
fi

step "summary plot (spandak_summary.py)"
"$py" "$here/spandak_summary.py" "$outdir" || { echo "ERROR summary failed"; exit 4; }
chmod -R o+r . 2>/dev/null || true
echo "DONE"
