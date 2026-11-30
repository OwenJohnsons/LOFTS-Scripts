#!/bin/bash
# Fold the ATNF pulsars in a LOFTS field with PRESTO. Queued by the explorer (server.py); safe to re-run:
# every step is skipped if its output already exists (as in Crab-Giant-Pulses/folding/foldCrab.sh).
#
# Steps, following foldCrab.sh (full band only):
#   1. digifil -b 8 -o <base>_8bit.fil <src.fil>
#   2. rfifind -time 1.0 <8bit> -o <base>_mask
#   3. rfifind -time 1.0 <8bit> -zerodm -mask <base>_mask_rfifind.mask -o <base>_0mask
#   4. per pulsar: prepfold -noxwin -f F0 -dm DM <8bit> -ncpus N -mask <base>_0mask_rfifind.mask -zerodm
#                  -nsub NCHAN -nopdsearch (+ -topo, see below) -ndmfact 4 -npfact 10 -n 256 -o <base>_<PSRJ>_0fold_fullband
#   5. every .ps in folding/ -> .png  (convert -density 300 -rotate 90, as commented in pipeline/presto.sh)
# Differences from foldCrab.sh, stated explicitly:
#   * no -zapchan / low- and high-frequency folds (full band only, as requested); no dspsr/paz/.par steps;
#   * F0 and DM come from the ATNF catalogue (psrqpy), with F0 propagated to the scan using F1/F2,
#     instead of the Jodrell Bank Crab ephemeris;
#   * prepfold runs with -topo: the LOFTS Sigproc headers carry a telescope id PRESTO cannot barycentre
#     ("I don't recognize the observatory (Fake)"), so the caller passes the TOPOCENTRIC F0 (barycentric F0
#     Doppler-shifted with astropy for the station position at mid-scan);
#   * for a bandpass-bug file that has no _diced version, -ignorechan removes the duplicated lanes 1-3;
#   * -ncpus is set by the caller (default 8, foldCrab.sh uses 16) to leave cores for other jobs.
#
# Usage: presto_atnf.sh <src.fil> <workdir> <nchan> <ncpus> <pulsars.tsv> [ignorechan]
#        pulsars.tsv: PSRJ<TAB>F0_at_epoch<TAB>DM   (one line per pulsar)
set -u
src=$1; workdir=$2; nchan=$3; ncpus=$4; psrs=$5; ignore=${6:-}
C=${PRESTO_CONTAINER:-/datax2/obs/singularity/pulsar-gpu-dsp_latest.simg}   # site.json presto_container
LIBS=${PRESTO_LIBS:-/opt/intel/oneapi/compiler/2021.1-beta10/linux/compiler/lib/intel64_lin:/home/soft/presto/lib:/usr/local/lib}   # site.json presto_ld_library_path
run() { singularity exec --bind "${LOFTS_BIND:-/datax,/datax2}" --env LD_LIBRARY_PATH=$LIBS "$C" "$@"; }
step() { echo "STEP: $*"; }
ign=(); [[ -n "$ignore" ]] && ign=(-ignorechan "$ignore")

mkdir -p "$workdir/folding" || exit 1
base=$(basename "$src" .fil)
fil="$workdir/${base}_8bit.fil"

step "digifil -b 8"
if [[ -f "$fil" ]]; then echo "Found 8-bit version: $fil"
else
  run digifil -b 8 -o "${fil%.fil}.tmp.fil" "$src" || { echo "ERROR digifil failed"; exit 2; }
  mv "${fil%.fil}.tmp.fil" "$fil"
fi
b8=$(basename "$fil" .fil)
cd "$workdir/folding" || exit 1

step "rfifind"
if [[ -f "${b8}_mask_rfifind.mask" ]]; then echo "Found existing rfifind mask"
else run rfifind ${ign[@]+"${ign[@]}"} -time 1.0 "$fil" -o "${b8}_mask" || { echo "ERROR rfifind failed"; exit 3; }; fi

step "rfifind -zerodm"
if [[ -f "${b8}_0mask_rfifind.mask" ]]; then echo "Found existing 0-DM rfifind mask"
else run rfifind ${ign[@]+"${ign[@]}"} -time 1.0 "$fil" -zerodm -mask "${b8}_mask_rfifind.mask" -o "${b8}_0mask" || { echo "ERROR rfifind -zerodm failed"; exit 4; }; fi

nfail=0
while IFS=$'\t' read -r psr f0 dm; do
  [[ -z "$psr" ]] && continue
  out="${b8}_${psr}_0fold_fullband"
  step "prepfold $psr (F0=$f0 Hz, DM=$dm)"
  if compgen -G "${out}*.pfd" > /dev/null; then echo "Found existing fold for $psr"; continue; fi
  run prepfold -noxwin -topo ${ign[@]+"${ign[@]}"} -f "$f0" -dm "$dm" "$fil" -ncpus "$ncpus" -mask "${b8}_0mask_rfifind.mask" \
      -zerodm -nsub "$nchan" -nopdsearch -ndmfact 4 -npfact 10 -n 256 -o "$out" || { echo "ERROR prepfold failed for $psr"; nfail=$((nfail+1)); }
done < "$psrs"

step "convert .ps -> .png"
for ps in *.ps; do
  [[ -e "$ps" ]] || continue
  [[ -f "${ps%.ps}.png" ]] || convert -density 300 -rotate 90 -background white -flatten "$ps" "${ps%.ps}.png" || echo "WARN convert failed for $ps"
done
chmod o+r ./* 2>/dev/null || true
echo "DONE folds_failed=$nfail"
[[ $nfail -eq 0 ]]
