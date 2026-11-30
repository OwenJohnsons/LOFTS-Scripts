#!/bin/bash
# BLISS narrowband search of one LOFTS .0000 filterbank, queued by the explorer. Safe to re-run: finished
# steps are skipped. Parameters match the earlier turboSETI study, as recorded in its own log
# (/datax2/oto/split_filterbanks/.../LOFTS0005.bary.0000_part000.log and /datax2/oto/bary.sh):
#   barycentre_seti <fil> -site <n|p> -verbose      (bary.sh)
#   turboSETI: max_drift=4.0, min_drift=0.0, snr=10.0, n_coarse_chan=412
# BLISS equivalents used here: -md -4 -MD 4 (|drift| <= 4 Hz/s), -s 10, --number-coarse <n_coarse>,
# --nofilter-zero-drift (turboSETI min_drift=0 keeps zero-drift hits).
# Differences, stated explicitly:
#   * BLISS reads HDF5, so the barycentred filterbank is converted with blimpy fil2h5 first;
#   * the search runs on the whole .0000 file (turboSETI in the study ran on 10 split parts);
#   * for bandpass-bug scans the lane-0 _diced file is searched with 122 coarse channels.
# Usage: bliss_job.sh <src .0000.fil> <workdir> <site n|p> <barycentre_seti path> <n_coarse> <device> <bliss.sif> <python>
set -u
src=$1; workdir=$2; site=$3; bary_exe=$4; ncoarse=$5; device=$6; sif=$7; py=$8
here=$(cd "$(dirname "$0")" && pwd)
step() { echo "STEP: $*"; }
mkdir -p "$workdir/bliss" && cd "$workdir/bliss" || exit 1
b=$(basename "$src" .fil); bb=${b/rawspec/bary}
fil="$bb.fil"; h5="$bb.h5"; dat="$bb.dat"; png="${bb}_hits.png"

step "barycentre_seti -site $site"
if [[ -f "$fil" ]]; then echo "Found $fil"
else "$bary_exe" "$src" -site "$site" -verbose > "$fil.tmp" 2> bary.err && mv "$fil.tmp" "$fil" || { echo "ERROR barycentre_seti failed"; tail -3 bary.err; exit 2; }; fi

step "fil2h5"
if [[ -f "$h5" ]]; then echo "Found $h5"
else "$(dirname "$py")/fil2h5" "$fil" -o "$PWD/" || { echo "ERROR fil2h5 failed"; exit 3; }; fi

step "bliss_find_hits (-s 10, |drift| <= 4 Hz/s, $ncoarse coarse channels, $device)"
if [[ -f "$dat" ]]; then echo "Found $dat"
else
  singularity exec --nv -B "${LOFTS_BIND:-/datax,/datax2}" "$sif" bliss_find_hits "$h5" -d "$device" -s 10 -md -4 -MD 4 \
      --number-coarse "$ncoarse" --nofilter-zero-drift -o "$dat.tmp" dat || { echo "ERROR bliss_find_hits failed"; exit 4; }
  mv "$dat.tmp" "$dat"
fi

step "plot hits"
"$py" "$here/bliss_plot.py" "$dat" "$png" || { echo "ERROR plot failed"; exit 5; }
chmod o+r ./* 2>/dev/null || true
echo "DONE"
