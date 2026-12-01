#!/bin/bash
# Create the patched SPANDAK checkout that spandak_job.sh runs (site key spandak_script, default
# <lofts_root>/software/repos/SPANDAK_LOFTS/FRBsearching/SP_search_BL.py):
#   git clone https://github.com/gajjarv/SPANDAK_ATA.git <dest>; checkout 3dc99bf on a new branch lofts-explorer;
#   git apply spandak_lofts.patch (every changed line is marked "# LOFTS-explorer patch:").
# Refuses to touch an existing <dest>. Usage: setup_spandak.sh [dest]
set -eu
here=$(cd "$(dirname "$0")" && pwd)
dest=${1:-/datax2/projects/LOFTS/software/repos/SPANDAK_LOFTS}
[[ -e "$dest" ]] && { echo "$dest already exists; not touching it. Check it with: git -C $dest diff 3dc99bf"; exit 1; }
git clone https://github.com/gajjarv/SPANDAK_ATA.git "$dest"
git -C "$dest" checkout -b lofts-explorer 3dc99bf
git -C "$dest" apply "$here/spandak_lofts.patch"
git -C "$dest" diff --stat 3dc99bf
echo "Patched SPANDAK ready in $dest"
