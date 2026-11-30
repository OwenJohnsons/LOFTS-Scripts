# LOFTS explorer on SE607

Files: server.py, inventory.py, presto_queue.py, presto_atnf.sh, index.html, serve.sh, site.json (copied from site.SE607.json).
Needs python with numpy (+ psrqpy for the ATNF list; without it the ATNF section shows an error, everything else works).

1. On SE607: put the files in /datax2/projects/LOFTS/explorer/ (same layout as IE613) and rename
   site.SE607.json -> site.json.
2. Check the voltage_roots in site.json match where SE607 keeps its .zst files and headers; missing
   roots are simply skipped.
3. Start it: ./serve.sh 8765 (it rescans every 10 min and does no bandpass-bug detection itself;
   live_bug_check is false, to keep the load light on SE607).
4. On your laptop, add to ~/.ssh/config:
     Host blc00_irl ...  LocalForward 8765 127.0.0.1:8765
     Host blc00_swe ...  LocalForward 8766 127.0.0.1:8765
   then `ssh -N -f blc00_irl; ssh -N -f blc00_swe` and open http://localhost:8765.
   While both are connected, the IE613 server keeps a copy of SE607's data (cache/peers/SE607.json), so
   later viewers with only the IE613 tunnel see SE607 "as of" that time.

What the server does on SE607: walks voltage_roots (file metadata only), reads Sigproc headers of
filterbanks (cached), lists PNGs, runs `ps`. Read-only on data; writes only under explorer/cache/.

PRESTO folds: disabled on SE607 (site.json "presto_enabled": false) because of the faulty DIMM / light mode.
To enable later: set it true and check that presto_atnf.sh's container path
(/datax2/obs/singularity/pulsar-gpu-dsp_latest.simg) and Intel library path exist on SE607.
