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

## Pipeline (moovit/)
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
- **Cross-version x264** (`dev/xver.sh`, real x264 builds from 2010–2024, in-band SPS/PPS stripped):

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
- **Silent audio.** The audio is still synthetic noise, but the one-hour test below alternates noise with
  digital silence (87k six-byte AAC frames). Speech and music are untested.
- **Frame rate.** `dev/compare.py` checks timestamps. With audio, fps comes from the A/V frame ratio:
  exact on long files, but 30 vs 29.97 is ambiguous on short clips (they differ by one frame every 33 s;
  the resulting drift on a 12 s clip is about 7 ms). Video-only files have nothing to time against, so fps is
  a flagged guess unless `--fps` is given. Variable-frame-rate sources (screen recordings) can only be
  recovered at a constant rate: per-frame timing lived in the lost moov.
- **Former real failure, now fixed.** `wtffmpeg3_converted.mp4` (1280x756, faststart) failed for two
  reasons: the crash simulation left the original moov in front, and 756 was not a listed size. It now
  recovers frame-exact over 17,383 frames, blind.
- **Audio-only files** recover. The 44.1k/48k tie is a flagged guess unless `--sample-rate` is given.
- **Long file.** One hour of x264 `ultrafast` (CAVLC, the setting where wrong headers fail silently) with
  stereo AAC alternating noise and silence: 236,734 packets segmented 100% exact; recovered video 97,326
  frames with 0 mismatches and exact timing; audio exact except the frame at the cut. About 6 min to
  segment and 9.5 min end to end on a 2015-class laptop.
- **Padding.** Zero runs (1 byte to 4 KiB) and `free` boxes inserted between packets: every packet
  still found exactly (`dev/padtest.py`, 4 files × 5 random layouts).

Run it: `sh dev/mkcorpus.sh OUT [real.mp4]`, `python dev/score.py file.mp4 0.7`,
`sh dev/e2e.sh healthy.mp4 WORKDIR 0.6`.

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
- **Memory and disk use.** Recovery reads the whole file into RAM and writes a full copy plus the new
  moov. Large files want mmap, streaming, and an append-in-place mode (write only the moov).
- **Derail recovery.** Random bytes pass the NAL check at about 1 in 44k offsets. Weak calls are now vetted
  by what follows them, and no mislabel appeared in the one-hour test, but a general backtrack on a
  burst of unknown bytes is not implemented.
- **Edit lists.** Audio priming is assumed to be 1024 samples (ffmpeg-aac); fdk-aac and HE-AAC differ.
- HEVC; encoders without an options SEI; real speech/music audio; fragmented MP4.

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

Closest published work: Altinisik & Sencar, "Automatic Generation of H.264 Parameter Sets to Recover
Video File Fragments" (IEEE TIFS 2021, arXiv:2104.14522). It generates SPS/PPS blindly for
forensic fragment carving, using a prevalence-ranked dictionary of 10 core header fields learned from
~100K videos, a CABAC/CAVLC classifier and FFmpeg error messages, averaging 11.3 decoding trials per
video. It targets a single coded I frame and does not reconstruct the container, audio, frame order or
timing. Its findings agree with ours: only a handful of header fields vary in practice, and a phone
model almost always uses one fixed SPS/PPS pair (31 models, 21 unique pairs). The paper cites the NFI's
Defraser, a fragment-carving tool that uses a library of known headers.
