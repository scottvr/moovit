#!/bin/sh
# e2e.sh HEALTHY.mp4 WORKDIR [CUT]: crash-simulate, recover blind, compare decoded frames and timing.
set -e
H=$1; W=$2; CUT=${3:-0.6}; mkdir -p "$W"
D=$(cd "$(dirname "$0")" && pwd); PY=$D/../.venv/bin/python
SZ=$(stat -f %z "$H" 2>/dev/null || stat -c %s "$H")
# keep the first CUT of the file: with the moov at the end it is gone and the mdat is cut mid-packet
head -c $(python3 -c "print(int($SZ*$CUT))") "$H" > "$W/broken.mp4"
$PY -m moovit recover "$W/broken.mp4" "$W"
$PY "$D/compare.py" "$H" "$W/recovered.mp4"
