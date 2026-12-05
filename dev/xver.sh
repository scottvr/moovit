#!/bin/sh
# xver.sh X264_BIN_DIR WORK: cross-version test. Encode a small grid with each historical x264 CLI,
# NOTE: remuxing raw .264 with genpts drops B-frame reordering (pts == dts), so timing comparisons
# on these files are meaningless; frame-content comparisons are valid.
# mux non-faststart MP4 with AAC (in-band SPS/PPS stripped, as with ffmpeg+libx264 output), crash at 60%, recover blind, compare frames and SPS/PPS bytes.
B=$1; W=$2; D=$(cd "$(dirname "$0")" && pwd); mkdir -p "$W"
[ -f "$W/src.y4m" ] || ffmpeg -v error -f lavfi -i "mandelbrot=s=640x360:r=30,noise=alls=10:allf=t,format=yuv420p" -t 8 "$W/src.y4m"
[ -f "$W/src.wav" ] || ffmpeg -v error -f lavfi -i "anoisesrc=c=pink:a=0.3" -t 8 -ac 2 "$W/src.wav"
for x in "$B"/x264-*; do v=${x##*-}
  for cfg in "default:" "baseline:--profile baseline" "bf3wp:--bframes 3 --weightp 2 --keyint 48"; do
    n=${cfg%%:*}; a=${cfg#*:}; o="$W/$v-$n"; mkdir -p "$o"
    $x $a --quiet -o "$o/v.264" "$W/src.y4m" 2>/dev/null || { echo "$v $n: encode failed"; continue; }
    ffmpeg -v error -y -fflags +genpts -r 30 -i "$o/v.264" -i "$W/src.wav" -c:v copy -bsf:v "filter_units=remove_types=7|8" -c:a aac -b:a 128k "$o/h.mp4" || continue
    ffmpeg -v error -i "$o/h.mp4" -frames:v 1 -c:v copy -bsf:v h264_mp4toannexb -f h264 - | python3 -c "
import sys,re; d=sys.stdin.buffer.read(); p=[x for x in re.split(b'\x00\x00\x00\x01|\x00\x00\x01',d) if x]
open('$o/true_sps.bin','wb').write([x for x in p if x[0]&31==7][0]); open('$o/true_pps.bin','wb').write([x for x in p if x[0]&31==8][0])"
    r=$(sh "$D/e2e.sh" "$o/h.mp4" "$o" 0.6 2>&1 | grep -E '  v:' | sed 's/.*recovered/rec/; s/frames; mismatched in prefix/mism/')
    pps=$(cmp -s "$o/pps.bin" "$o/true_pps.bin" && echo same || echo DIFF)
    sps=$("$D/../.venv/bin/python" -c "
import sys; from moovit.h264 import parse_sps
t,r=(parse_sps(open('$o/'+f,'rb').read()) for f in ('true_sps.bin','sps.bin'))
print({k:(t.get(k),r.get(k)) for k in set(t)|set(r) if t.get(k)!=r.get(k)} or 'same-core')" 2>&1 | tail -1)
    echo "x264 $v $n | $r | pps=$pps sps=$sps"
  done
done
