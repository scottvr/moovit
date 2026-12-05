#!/bin/sh
# e2e.sh HEALTHY.mp4 WORKDIR [CUT]: crash-simulate, recover blind, compare decoded frames (framemd5).
set -e
H=$1; W=$2; CUT=${3:-0.6}; mkdir -p "$W"
D=$(cd "$(dirname "$0")" && pwd); PY=$D/../.venv/bin/python
SZ=$(stat -f %z "$H")
# moov at end (no faststart): keep the first CUT of the file => moov gone, mdat cut mid-packet
head -c $(python3 -c "print(int($SZ*$CUT))") "$H" > "$W/broken.mp4"
$PY -m moovit recover "$W/broken.mp4" "$W"
md() { ffmpeg -v error -i "$1" -map 0:$2 -f framemd5 - | grep -v '^#' | awk -F, '{print $NF}'; }
for s in v a; do
  md "$H" $s > "$W/orig.$s"; md "$W/recovered.mp4" $s > "$W/rec.$s" || true
  n=$(wc -l < "$W/rec.$s" | tr -d " "); m=$(head -n "$n" "$W/orig.$s" | diff - "$W/rec.$s" | grep -c '^>' || true)
  echo "  $s: recovered $n of $(wc -l < "$W/orig.$s") frames; mismatched in prefix: $m"
done
