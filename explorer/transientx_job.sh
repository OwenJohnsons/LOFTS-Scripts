#!/bin/bash
# TransientX single-pulse search of one LOFTS filterbank, queued by the explorer's TransientX window.
# The explorer writes <outdir>/ddplan.txt (DM-me-maybe.py plan), links the input filterbank into <outdir>, and passes
# the transientx_fil arguments after "--" (input and -o rootname are RELATIVE: TransientX truncates candidate PNG
# paths at ~92 characters, so it runs inside <outdir> with short names).
# Steps (skipped if their output already exists):
#   1. transientx_fil <args> --ddplan ddplan.txt                       (container software/transientX.sif)
#   2. LOFTS-Scripts/transientX/transientX-summary.py -i <outdir> -t <S/N threshold>   (summary plot)
#   3. the 5 highest-S/N candidates are re-plotted with replot_fil into <outdir>/top5/ (top<i>_replot.png)
# Usage: transientx_job.sh <outdir> <transientX.sif> <python> <summary.py> <summary S/N threshold> -- <transientx_fil args...>
set -u
outdir=$1; sif=$2; py=$3; summary=$4; sthre=$5; shift 5; [[ "${1:-}" == "--" ]] && shift
step() { echo "STEP: $*"; }
cd "$outdir" || exit 1
input=""; prev=""
for a in "$@"; do [[ "$prev" == "-f" ]] && input="$a"; prev="$a"; done

step "transientx_fil"
if compgen -G "*.cands" > /dev/null; then echo "Found existing .cands"
else
  echo "transientx_fil $*"
  singularity exec --bind "${LOFTS_BIND:-/datax,/datax2}" "$sif" transientx_fil "$@" || { echo "ERROR transientx_fil failed"; exit 2; }
fi
ncand=$(cat *.cands 2>/dev/null | grep -vc '^#')

step "summary plot (transientX-summary.py)"
if compgen -G "*_transx_t*.png" > /dev/null; then echo "Found existing summary plot"
elif [[ "$ncand" -gt 0 ]]; then "$py" "$summary" -i "$outdir" -t "$sthre" || { echo "ERROR summary failed"; exit 3; }
else echo "No candidates: no summary plot"; fi

step "replot 5 brightest candidates (replot_fil)"
if compgen -G "top5/top*_replot.png" > /dev/null; then echo "Found existing top-5 plots"
elif [[ "$ncand" -gt 0 ]]; then
  mkdir -p top5 && cd top5 || exit 4
  ln -sf "../$input" in.fil
  { grep -h '^#' ../*.cands; grep -hv '^#' ../*.cands | sort -t$'\t' -k6,6gr | head -5 | awk -F'\t' 'BEGIN{OFS="\t"} {i++; $9="top" i ".png"; print}'; } > top5_short.cands
  singularity exec --bind "${LOFTS_BIND:-/datax,/datax2}" "$sif" replot_fil -v -t 4 --candfile top5_short.cands -f in.fil || { echo "ERROR replot_fil failed"; exit 5; }
  cd ..
else echo "No candidates: nothing to replot"; fi
chmod -R o+r . 2>/dev/null || true
echo "DONE"
