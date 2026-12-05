#!/bin/sh
# mkcorpus.sh OUTDIR [REAL_SOURCE.mp4]: a small grid of healthy, non-faststart H.264/AAC MP4s.
set -e
O=$1; R=$2; mkdir -p "$O"
SYN="-f lavfi -i mandelbrot=s=1280x720:r=30,noise=alls=10:allf=t,format=yuv420p"
SYN_A="-f lavfi -i anoisesrc=c=pink:a=0.3,aformat=channel_layouts=stereo"
enc() { name=$1; shift; ffmpeg -v error -y "$@" "$O/$name.mp4" && echo "$name"; }
enc base_cavlc_44k  $SYN $SYN_A -t 12 -s 640x360 -c:v libx264 -profile:v baseline -g 12 -c:a aac -ar 44100 -b:a 96k
enc main_g24_st192  $SYN $SYN_A -t 12 -s 854x480 -c:v libx264 -profile:v main -g 24 -c:a aac -b:a 192k
enc high_720_bf3    $SYN $SYN_A -t 12 -c:v libx264 -profile:v high -bf 3 -g 60 -crf 18 -c:a aac -b:a 128k
enc high_cqp_mono   $SYN -f lavfi -i anoisesrc=c=white:a=0.2 -t 12 -s 320x240 -c:v libx264 -qp 30 -c:a aac -ar 32000 -b:a 64k
enc fdk_aac         $SYN $SYN_A -t 12 -s 640x360 -c:v libx264 -c:a libfdk_aac -b:a 128k
enc he_aac          $SYN $SYN_A -t 12 -s 640x360 -c:v libx264 -c:a libfdk_aac -profile:a aac_he -b:a 48k
enc fps25_chunky    $SYN $SYN_A -t 12 -s 640x360 -r 25 -c:v libx264 -c:a aac -b:a 128k -frag_duration 2000000 -movflags +empty_moov+default_base_moof
enc slices4         $SYN $SYN_A -t 12 -s 640x360 -c:v libx264 -x264-params slices=4 -c:a aac
if [ -n "$R" ]; then
  enc real_src_copy -i "$R" -t 30 -c:v libx264 -preset veryfast -c:a aac -b:a 160k
fi
