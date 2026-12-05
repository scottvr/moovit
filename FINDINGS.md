# moovit: spike findings

**Question:** can a moov-less, truncated H.264/AAC MP4 be made playable *without* a reference file,
and is ML the way to do it?

**Answer:** yes for x264-encoded files, and ML turned out not to be needed for
the part the IDEATION doc targets. Stream classification and boundary detection come out exact with
deterministic parsing plus libavcodec as an oracle. The real job of a reference file is to supply
**codec configuration** (SPS/PPS, AudioSpecificConfig) and **timing**, and for x264 output those
can be reconstructed blind.

## What the bytes actually look like (corrects IDEATION Phase 1 assumptions)
- In MP4 the video is **AVCC**: each NAL is prefixed by a 4-byte length. There are no Annex-B start codes.
- The audio is **raw AAC**: there are no ADTS headers and no sync word at all.
- SPS/PPS live **only in the moov** (`avcC`), so they are lost with it.
- x264 writes its full options string in a SEI in the first frame.
- ffmpeg's muxer tiles the mdat with no gaps and interleaves very finely (1–2 packets per run).

## Pipeline (spike/)
| step | how | file |
|---|---|---|
| video AU boundaries | walk length prefixes; sanity-check NAL header, slice header, trailing bits | `segment.py` |
| audio frame boundaries | shortest prefix that libavcodec decodes as exactly one clean AAC frame (lengths accepted form a window `[true, true+k)`) | `segment.py` |
| audio config | the ASC that exactly tiles the most audio gaps; channels from the first syntax element | `segment.py` |
| SPS/PPS | parse the x264 SEI options → dummy x264 encode per candidate resolution → patch `pic_init_qp` (= int(crf) or qp) → decode oracle; pick the **largest** error-free MB grid | `recover.py`, `h264.py` |
| presentation order | POC from slice headers (type 0) → ctts | `h264.py` |
| timing | video AUs ÷ (AAC frames × 1024/sr), snapped to standard fps; this also breaks the 44.1k/48k tie | `recover.py` |
| output | original bytes kept in place + new moov whose stco points at them (no remux) | `mp4mux.py` |

## Results (blind; each file cut at 60%, so the moov is gone and the mdat is cut mid-packet)
Segmentation scored against ffprobe ground truth: **100% exact** on 9 files (a 10th, fragmented, is out of scope):
- baseline/CAVLC
- main
- high + 3 B-frames
- CQP
- 4 slices/frame
- ffmpeg-aac
- fdk-aac
- HE-AAC
- 32 kHz mono
- a real 720x486 clip

End to end, the decoded recovered file was compared to the original with framemd5. Every file
recovered with zero ffmpeg warnings, and the video was frame-exact except for at most one frame at the cut.
Audio was identical except for the last frame at the cut, plus the priming frame(s) for fdk and HE-AAC (the edit list assumes ffmpeg-aac's 1024; fdk uses 2048, which is not knowable blind).

**Caveats on these results:**
- **Cross-version x264** (`spike/xver.sh`, real x264 builds from 2010–2024, in-band SPS/PPS stripped):

  | x264 build | core | SPS core fields | PPS | video frames |
  |---|---|---|---|---|
  | 2012, 2014, 2016, 2018, 2020, 2022, 2024 | 125–164 | identical | byte-identical | exact except at most 2 B-frames at the cut |
  | 2010 | 96 | **differ**: `log2_max_frame_num` 9 vs 4, POC lsb width 10 vs 6, POC type 0 vs 2 (baseline) | byte-identical | **fail** (garbage or none) |

  So regeneration with a modern x264 holds for roughly 2012 onward. Older builds need the
  version-specific header choices (ROADMAP M2), or a search over those few field widths. The 2010
  failure is detectable (every candidate decodes with errors), but the spike still writes a file
  instead of refusing; that must change.
- **In-band parameter sets.** Some muxing paths (e.g. `ffmpeg -i raw.264 -c copy out.mp4`) keep SPS/PPS
  inside the first sample. The recovery should detect and use them directly.
- **Synthetic audio.** All test audio was noise. Speech, silence and quiet mono are untested.
- **Frame rate.** Timing is only approximate: two 30 fps sources came out as 29.97 (the ratio is too noisy on 12 s clips). framemd5 does not check timestamps.
- **Former real failure, now fixed.** `wtffmpeg3_converted.mp4` (1280x756, faststart) failed for two
  reasons: the crash simulation left the original moov in front, and 756 was not a listed size. It now
  recovers frame-exact over 17,383 frames, blind.
- **Audio-only files crash.** `mixed_audio.mp4` crashed (no video path).

Run it: `sh spike/mkcorpus.sh OUT [real.mp4]`, `python spike/score.py file.mp4 0.7`,
`sh spike/e2e.sh healthy.mp4 WORKDIR 0.6`.

## HEVC test case
`corpus/synthetic_crash.mp4` is the first 1 MiB of `bluebulb-coloredlight2.mp4`: **HEVC (libx265)**, video-only, 1624x750 at 60 fps. It is outside the H.264 scope of the spike, but it is the next case to handle. MP4 HEVC is also length-prefixed, and x265 writes its options in a SEI, so the same approach should carry over: hvcC/VPS/SPS/PPS regeneration instead of avcC.

## Resolution and crop, without a candidate list
- **Width and height:** decode only the IDR at a deliberately too-tall height. With the right width, the
  decoded macroblocks fill exactly the true number of rows and the rest is concealed, so decoded MBs =
  width_MBs × rows. Wrong widths either fail hard or leave a non-multiple. One decode per candidate
  width, about 60 s for a full sweep from 64 px to 3840 px. (ffmpeg does not check CABAC slice
  termination, which is why a too-short height never complains.)
- **Display crop:** not in the bitstream; inferred and flagged as such. x264 pads to the MB grid by
  repeating the last row, which is sometimes visible as a block of identical rows and sometimes
  texturized away by psy tuning. Preference: a common size within the visible padding, then a common size
  within one MB (prior only), then the visible padding.
- **`err_detect aggressive`** makes CAVLC report bits left over after the last macroblock.

## Open work
- **Backtracking.** Random bytes pass the NAL check at about 1 in 44k offsets, and the check runs about
  once per packet, so a 2-hour file could see a handful of mislabels. A derail (a burst of unknown
  bytes after a tile) should revisit the last V/A decision.
- **Long-file stress test** (an hour or more) to measure the real mislabel rate.
- **Tiny silent AAC frames** (about 6–10 bytes) and camera-style padding. Zero runs are never accepted as
  AAC, but padding is currently skipped by the slow byte-scan resync.
- Diagnose the `wtffmpeg3_converted.mp4` failure.
- Add timestamp checks to `e2e.sh` (framemd5 ignores timing).

## Known gaps / where learning *might* still earn a place
1. **Non-x264 encoders** (phones, cameras, NVENC/VideoToolbox) don't write the options SEI, so SPS/PPS
   need a search over the parameter space. Recording devices are the main commercial use case. A
   learned prior over (device → likely params) could rank that search.
2. **Video-only files**: with no audio there is nothing to estimate fps from. The spike defaults to 30.
3. **Corrupt regions** (not just truncation): the resync is a naive byte scan.
4. **Other codecs**: HEVC is similar (length-prefixed NALs, and x265 writes an options SEI too). Opus and AC-3 have other framing.
5. Not handled yet:
   - fragmented MP4 (easier: moofs index themselves)
   - 64-bit mdat headers
   - SPS/PPS scaling matrices
   - `poc_type` 1
   - interlaced input
   - resolutions outside the candidate list (it should search the MB grid)
6. **Speed**: the pure-Python bit parsing and per-candidate ffmpeg calls are fine for a spike. A real tool wants C/Rust or libav bindings.

## Prior art
untrunc (anthwlock, mcx forks) and movrepair both require a working reference file. Commercial
tools (Treasured, Wondershare, Stellar) are closed. We found no open reference-free tool.
