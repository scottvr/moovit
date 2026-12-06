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
`corpus/synthetic_crash.mp4` is the first 1 MiB of `bluebulb-coloredlight2.mp4` (x265 4.1, preset
ultrafast, crf 23, 1624x750, 60 fps, video only).

- **No settings string survives.** When FFmpeg drives libx265 for MP4 output, x265's header output,
  including its settings SEI, goes into the `hvcC` box in the `moov`, not into the stream. All three
  x265 files in the corpus have the string only in the `moov`; all four x264 files have it in the first
  frame. The stream also carries no VPS/SPS/PPS. So FFmpeg-made x265 files are the hard case, not the
  easy one.
- **The encoder's defaults stand in for the missing settings.** VPS/SPS/PPS taken from a 2-frame
  x265 encode with the same preset (ultrafast) at the right size decode all 135 complete frames in the
  crash file byte-identical to the original. x265's PPS is identical for crf 18, 23, 28 and 35, so the
  rate setting need not be recovered.
- **FFmpeg's HEVC decoder cannot judge candidates.** It decodes wrong widths (1600, 1616), wrong
  heights (736, 768) and the wrong preset without a single message. Only grossly wrong sizes fail.
- **libde265 (`dec265`) can.** It reports a wrong width ("end_of_sub_stream_one_bit not set", from the
  wavefront substream ends), a too-tall picture ("CTB outside of image area"), a too-short one and a
  wrong preset ("coded parameter out of range"). Candidates that share the coded grid and differ only
  in the conformance window (1624x750, 1624x752, 1632x750) all decode cleanly: that is the display
  crop, undecidable as with H.264.

### M3 result: blind HEVC recovery

Implemented (METHODS.md section H): an HEVC frame walker, x265 preset header candidates, a keyframe
header consistency filter, picture height from wavefront entry points, geometry judged by `dec265`,
and `hvc1`/`hvcC` output.

- **`synthetic_crash.mp4`:** recovered blind in 44 s. The search finds ultrafast headers and the
  coded size 1632x752 (*verified*). The display size is not decidable from the pixels (the
  fractal's black background reaches both edges), so the report leaves it uncropped and flags it.
  With `--size 1624x750 --fps 60` all 135 frames decode **byte-identical** to the original.
- **Synthetic x265 files** (testsrc2, AAC, cut at 60%), blind:

  | preset | size | headers found | display size | video | audio |
  |---|---|---|---|---|---|
  | medium | 1280x720 | medium-group | 1280x720 inferred | exact, timing exact | exact but cut frame |
  | slow | 640x360 | medium-group | 640x360 inferred | exact, timing exact | exact but cut frame |
  | veryfast | 1920x1080 | medium-group | 1920x1080 inferred | exact except 2 at cut | exact but cut frame |
  | superfast | 854x480 (no audio) | superfast | 854x480 inferred | exact except 1 at cut | — |
  | ultrafast | 1000x666 | ultrafast | 1008x672 (flat edges: undecidable) | exact with `--size 1000x666` | exact but cut frame |

- **Codec detection by unit count, not bytes:** an H.264 reading of an HEVC file once claimed a 213 KB
  unit and "won" on byte coverage.
- **Keyframe-only checks are not enough:** before the header filter, wrong presets often produced a
  keyframe that libde265 accepted at some odd size (e.g. 5584x768); the following P/B frames then
  failed. Both the filter and the 12-frame confirmation stay.

- **All three x265 corpus files** (cut at 60% where whole): `infernobulb.mp4` (720x1280) frame-exact
  fully blind; `bulbous-inferno.mp4` (658x606) coded size and width right blind, but the 2-pixel
  height crop is below the 3-line evidence threshold (608 inferred, flagged `<- check`), frame-exact
  with `--size 658x606`; `synthetic_crash.mp4` as above.

- **"Decodes cleanly" is not "correct".** A `-preset medium -tune animation` file decoded cleanly
  under 4 header sets; the first one tried (plain medium) gave wrong pixels in all 106 frames while the
  report said *verified*. Fixed (METHODS H7a): all candidates are now tested at the chosen size;
  zerolatency headers are excluded when the stream reorders pictures; the rest are grouped by decoded
  pixels, and more than one group makes the result *inferred* with the alternatives listed (`--x265`
  chooses). Plain-vs-animation (deblocking strength only) stays undecidable without a picture-quality
  judgement (M5), so most x265 files now report *inferred* headers: accurate, if less flattering.
- **x265 4.1 files recover with x265 4.2 candidates** (all regression cases unchanged).

- **A file still being written recovers.** While FFmpeg writes an MP4, the `mdat` size field is 0,
  which ISO/IEC 14496-12 defines as "extends to the end of the file"; moovit reads it that way. A copy
  taken from a 10-bit x265 + AAC encode in progress (256 KiB written, 26 frames) recovered
  frame-exact and timing-exact against the finished file: Main 10, 1280x720, preset group
  medium found blind.
- **10-bit HEVC** (METHODS H4b): candidates at both depths. Before this, a 10-bit file was refused
  only after a very long search.

Not yet: x265 settings SEI when it *is* in the stream (raw x265 CLI output); 4:2:2/4:4:4 and 12-bit;
custom `-x265-params` beyond the presets and tunes (the planned field-level search); non-x265 HEVC
(phones), which is M4/M5 territory. Speed: the first HEVC recovery on a machine generates ~100 x265
header samples (then cached); each geometry check is a `dec265` process (~25 ms).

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
- **Disk use.** Recovery now memory-maps the input, keeps only frame offsets and slice headers, and
  copies in 16 MiB chunks: the one-hour file recovers in 5.3 min. Its peak resident size (2.2 GB)
  is mostly the mapped file's pages, which the OS can reclaim. The output is still a full copy of
  the input plus the new moov; a mode that writes only the moov is planned.
- **Derail recovery.** Random bytes pass the NAL check at about 1 in 44k offsets. Weak calls are now vetted
  by what follows them, and no mislabel appeared in the one-hour test, but a general backtrack on a
  burst of unknown bytes is not implemented.
- **Edit lists.** Audio priming is assumed to be 1024 samples (ffmpeg-aac); fdk-aac and HE-AAC differ.
- Encoders without an options SEI (beyond x265's presets); real speech/music audio; fragmented MP4.

## Known gaps / where learning *might* still earn a place
1. **Non-x264 encoders** (phones, cameras, NVENC/VideoToolbox) don't write the options SEI, so SPS/PPS
   need a search over the parameter space. Recording devices are the main commercial use case. A
   learned prior over (device → likely params) could rank that search.
2. **Video-only files**: with no audio there is nothing to estimate fps from. The spike defaults to 30.
3. **Corrupt regions** (not just truncation): the resync is a naive byte scan.
4. **Other codecs**: HEVC is done for x265 (section above). Opus and AC-3 have other framing.
5. Not handled yet:
   - fragmented MP4 (easier: moofs index themselves)
   - 64-bit mdat headers
   - SPS/PPS scaling matrices
   - `poc_type` 1
   - interlaced input
6. **Speed**: the pure-Python bit parsing and per-candidate ffmpeg/dec265 processes are fine for a
   prototype. Planned: libde265 called in-process, and a field-level HEVC header search that solves the
   geometry once per group of equivalent headers.
7. **Reconstruction-only header fields** (deblocking offsets, chroma QP offsets): a clean decode cannot
   tell them apart; deciding between the resulting pictures needs a picture-plausibility judgement.
   This is a concrete, measurable place for the M5 scorer.

## Prior art
See [docs/RELATED-WORK.md](docs/RELATED-WORK.md). An earlier version of this section said no open
reference-free tool existed; that was wrong. Several appeared in 2026 (ntrnghia/recover-mp4 for one
encoder family, basinski's `divine`), and blind SPS/PPS generation was published in 2021
(Altinisik & Sencar).
