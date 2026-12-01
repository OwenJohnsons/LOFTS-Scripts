#!/bin/bash
# Narrowband (technosignature) search of one LOFTS .0000 filterbank with BLISS or turboSETI, queued by the
# explorer's BLISS / turboSETI windows. The defaults repeat the earlier turboSETI study (its own logs in
# /datax2/oto/split_filterbanks/.../*.log and /datax2/oto/bary.sh): barycentre_seti -site <n|p>, then
# turboSETI max_drift 4, min_drift 0, snr 10, n_coarse_chan = nchans / 65536 (412 for a full .0000).
# Differences from that study, stated explicitly:
#   * the whole .0000 is searched as one file (the study split it into 10 parts in time with split_filterbank.py);
#   * turboSETI runs on the CPU here (-g n): this python has no cupy (the study's logs say gpu_backend=True);
#   * bandpass-bug scans: the lane-0 _diced .0000 is searched (nchans / 65536 coarse channels, e.g. 122).
# Steps:
#   1. shared input <scan work dir>/seti/<name>.h5, made once per scan and option (barycentred or not) and reused
#      by later BLISS and turboSETI runs: barycentre_seti -> <name>.fil -> blimpy fil2h5 -> <name>.h5; the
#      barycentred .fil (this job's own intermediate) is then removed. Built under flock, so two jobs never race.
#   2. search: turboSETI <h5> ... or bliss_find_hits <h5> ... (arguments after --, from the window), output <run dir>/<name>.dat
#   3. seti_hits.py: hits plot + dynamic spectra of the highest-SNR hits
#   4. unless "keep" is 1, remove the shared .h5 when no other job is using it (flock -n), so a later run rebuilds it.
# Usage: seti_job.sh <bliss|turboseti> <run dir> <src .0000.fil> <bary site n|p|none> <barycentre_seti>
#                    <python> <bliss.sif> <maxplot> <keep 0|1> -- <search arguments>
set -u
kind=$1; out=$2; src=$3; site=$4; bary_exe=$5; py=$6; sif=$7; maxplot=$8; keep=$9; shift 9; [[ "${1:-}" == "--" ]] && shift
here=$(cd "$(dirname "$0")" && pwd)
step() { echo "STEP: $*"; }
export MPLBACKEND=Agg
cd "$out" || exit 1
shared="$(dirname "$(dirname "$out")")/seti"; mkdir -p "$shared" || exit 1
b=$(basename "$src" .fil)
if [[ "$site" == none ]]; then name="$b"; else name=${b/rawspec/bary}; [[ "$name" == "$b" ]] && name="$b.bary"; fi
h5="$shared/$name.h5"; lock="$shared/$name.lock"

step "input: $([[ $site == none ]] && echo 'no barycentring' || echo "barycentre_seti -site $site") -> fil2h5 -> $h5"
exec 8>"$lock"
flock 8                                                   # exclusive while building; another job waits here
if [[ -s "$h5" ]]; then echo "Found $h5"
else
  if [[ "$site" == none ]]; then fil="$src"
  else
    fil="$shared/$name.fil"
    "$bary_exe" "$src" -site "$site" -verbose > "$fil.part" 2> "$shared/$name.bary.err" \
      && mv "$fil.part" "$fil" || { echo "ERROR barycentre_seti failed"; tail -3 "$shared/$name.bary.err"; rm -f "$fil.part"; exit 2; }
  fi
  tmpd="$shared/.h5_$name.$$"; mkdir -p "$tmpd"
  "$(dirname "$py")/fil2h5" "$fil" -o "$tmpd/" || { echo "ERROR fil2h5 failed"; exit 3; }
  mv "$tmpd/$(basename "$fil" .fil).h5" "$h5" && rmdir "$tmpd" || { echo "ERROR fil2h5 output missing"; exit 3; }
  [[ "$fil" != "$src" ]] && rm -f "$fil"                   # this job's own barycentred .fil; the .h5 holds the same data
fi
flock -u 8; flock -s 8                                    # shared while searching: the .h5 is not removed under us

step "$kind search"
dat="$out/$name.dat"
if [[ -s "$dat" ]]; then echo "Found $dat"
elif [[ "$kind" == turboseti ]]; then
  echo "turboSETI $h5 -o $out/ $*"
  "$(dirname "$py")/turboSETI" "$h5" -o "$out/" "$@" || { echo "ERROR turboSETI failed"; exit 4; }
  [[ -f "$dat" ]] || { echo "ERROR turboSETI wrote no $dat"; exit 4; }
else
  echo "singularity exec --nv $sif bliss_find_hits $h5 $* -o $dat.part dat"
  singularity exec --nv -B "${LOFTS_BIND:-/datax,/datax2}" "$sif" bliss_find_hits "$h5" "$@" -o "$dat.part" dat \
    || { echo "ERROR bliss_find_hits failed"; exit 4; }
  mv "$dat.part" "$dat"
fi

step "plots (seti_hits.py)"
"$py" "$here/seti_hits.py" "$dat" "$h5" "$out" "$maxplot" || { echo "ERROR plots failed"; exit 5; }

if [[ "$keep" != 1 ]]; then
  step "remove the shared .h5 (keep not set)"
  flock -u 8
  if flock -n 8; then rm -f "$h5"; echo "removed $h5"; else echo "another job is using $h5; left in place"; fi
fi
chmod -R o+r . 2>/dev/null || true
echo "DONE"
