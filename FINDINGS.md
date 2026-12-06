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
| audio frame boundaries | shortest prefix that libavcodec decodes as exactly one clean AAC frame (observed, not specified: the accepted lengths form a window `[true, true+k)`; METHODS B3) | `segment.py` |
| audio config | the ASC that exactly tiles the most audio gaps; channels from the first syntax element | `segment.py` |
| SPS/PPS | in-band sets if present; else parse the x264 SEI options → one dummy x264 encode → patch `pic_init_qp` (= int(crf) or qp) → rewrite the geometry per candidate → decode check; height from concealment counts (METHODS E1–E4) | `recover.py`, `h264.py` |
| presentation order | POC from slice headers (type 0) → ctts | `h264.py` |
| timing | video AUs ÷ (AAC frames × 1024/sr), snapped to standard fps; this also breaks the 44.1k/48k tie | `recover.py` |
| output | original bytes kept in place + new moov whose stco points at them (no remux) | `mp4mux.py` |

## How results here were checked

Three kinds of check appear in this document. They are not interchangeable:

1. **The tool's own decoder check**, run during every recovery with no original available: candidate
   headers are decoded by one decoder over the first few frames and must decode without complaint.
   This is what the report's `verified` tag means (METHODS.md F2). It shows that the syntax is
   consistent among the candidates that were tried; it does not show that the result matches the
   original picture.
2. **Agreement between independent decoders**: not done yet. For HEVC two decoders are used, but in
   sequence and for different jobs (libde265 accepts or rejects a candidate; FFmpeg's decoder supplies
   the pixels that are compared between candidates). Neither is checked against the other's output.
3. **Comparison against the original**, possible only in testing, where the healthy file exists: every
   frame boundary against `ffprobe`, and every decoded frame against `ffmpeg -f framemd5` of the
   original (METHODS.md G). Words like *exact*, *frame-exact* and *byte-identical* below always mean
   this kind of check.

## Results (blind; each file cut at 60%, so the moov is gone and the mdat is cut mid-packet)
Measured with the first prototype (93f2f43). Segmentation scored against ffprobe ground truth:
**100% exact** on 9 files (a 10th, fragmented, is out of scope). The files cover:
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
  | 2010 | 96 | **differ**: `log2_max_frame_num` 9 vs 4, POC lsb width 10 vs 6, POC type 0 vs 2 (baseline) | byte-identical | failed at 93f2f43; recovers since 678e7b6 (below) |

  So regeneration with a modern x264 alone holds for roughly 2012 onward. **Solved in 678e7b6:**
  the `frame_num` width is now read off the bitstream and the POC fields are searched (METHODS E3),
  and a file whose best candidate still decodes with errors is refused instead of written
  (METHODS E6). A core 96 test file (640x360, 3 B-frames, AAC), cut mid-file, now
  recovers 150 video frames; the only unattributed bytes are the 1,081 after the last frame, and the
  result decodes with no FFmpeg warnings. It has not been compared frame by frame with
  its original since the change.
- **In-band parameter sets. Solved in 678e7b6** (METHODS E1). Some muxing paths (e.g.
  `ffmpeg -i raw.264 -c copy out.mp4`) keep SPS/PPS inside the first sample; they are now used as-is
  when they decode cleanly. Test: a raw x264 stream muxed that way recovered 50 frames, identical to
  the original except the frame at the cut. (That original has no composition offsets, because the
  raw stream carried no timestamps, so its timing is not a usable reference.)
- **Silent audio.** The audio is still synthetic noise, but the one-hour test below alternates noise with
  digital silence (87k six-byte AAC frames). Speech and music are untested.
- **Frame rate.** `dev/compare.py` checks timestamps. With audio, fps comes from the A/V frame ratio:
  exact on long files, but 30 vs 29.97 is ambiguous on short clips (they differ by one frame every 33 s;
  the resulting drift on a 12 s clip is about 7 ms). Video-only files have nothing to time against.
  **Mitigated:** the 30 fps default is reported as a guess (a04f469) and `--fps` overrides it (0110388);
  a stream that carries its own SPS with VUI timing uses that rate (70d1a39). Regenerated x264 headers
  carry no usable timing, so a video-only x264 file without in-band SPS still gets 30 unless `--fps`
  is given. Variable-frame-rate sources (screen recordings) can only be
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
  complete x265 files in the corpus (`bluebulb-coloredlight2`, `bulbous-inferno`, `infernobulb`) have
  the string only in the `moov`; all four x264 files (`bbtest`, `chromodisko1`, `infernobulb2`,
  `inverse-balloons`) have it in the first frame. (The corpus also holds `synthetic_crash.mp4`, a cut
  of `bluebulb-coloredlight2`, and `bbcl.mpg`, an MPEG-1 program stream that is outside moovit's scope.
  All corpus files are video only.) The stream also carries no VPS/SPS/PPS. So FFmpeg-made x265 files are the hard case, not the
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

- **All three x265 sources in the corpus**: `infernobulb.mp4` (720x1280, cut at 60%) frame-exact
  fully blind; `bulbous-inferno.mp4` (658x606, cut at 60%) coded size and width right blind, but the
  2-pixel height crop is below the 3-line evidence threshold (608 inferred, flagged `<- check`),
  frame-exact with `--size 658x606`; `bluebulb-coloredlight2.mp4` through its 1 MiB cut
  `synthetic_crash.mp4`, as above.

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

## Status of recorded limitations

Each limitation recorded in this document, with the commit that changed its status (the commit date
is the date of the change; versions are tagged from 0.1.0 on, see CHANGELOG.md). *Solved*: handled,
with a test. *Mitigated*: still a limit, but reported in the recovery report and overridable.
*Open*: not handled.

| limitation | first recorded | status | changed in |
|---|---|---|---|
| x264 builds before ~2012 (core 96) chose other SPS field widths | 5355cad | solved | 678e7b6 |
| a file whose headers do not decode cleanly is still written | 5355cad | solved: refused unless `--force` | 678e7b6 |
| in-band SPS/PPS not used | 5355cad | solved | 678e7b6 |
| resolution from a fixed list of sizes; a 1280x756 file failed | 93f2f43 | solved: found from the bitstream | b0c4f68 |
| a stale `moov` left in front of the `mdat` (faststart) | b0c4f68 | solved: renamed `free` | b0c4f68 |
| zero padding and `free` boxes inside the `mdat` | 93f2f43 | solved | a04f469 |
| audio-only files | 93f2f43 | solved; 44.1/48 kHz tie mitigated (`--sample-rate`) | a04f469, 0110388 |
| video-only fps defaults to 30 | 93f2f43 | mitigated: flagged as a guess, `--fps`, in-band VUI timing | a04f469, 0110388, 70d1a39 |
| display crop not in the bitstream | b0c4f68 | mitigated: inferred and flagged, `--size` | b0c4f68, 70d1a39 |
| HEVC | 93f2f43 | solved for x265 8/10-bit 4:2:0 presets and tunes | 12cb8fd, b471f38, 6b24756 |
| HEVC headers that decode cleanly but give different pictures | 478d93c | mitigated: compared by pixels, flagged, `--x265` | 478d93c |
| file still being written (`mdat` size 0) | — | solved | handled since 93f2f43; test recorded in dcf7c52 |
| audio start delay (edit list) is assumed 1024 samples | 93f2f43 | open | — |
| derail recovery after a burst of unknown bytes | 93f2f43 | open (weak calls vetted since a04f469) | — |
| corrupt regions, not just truncation | 93f2f43 | open | — |
| fragmented MP4 | 93f2f43 | open | — |
| 64-bit (`largesize`) `mdat` header, or more than 4 GiB of recovered media | 93f2f43 | open: the size is read, but recovery refuses the file | — |
| encoders without a settings string (phones, cameras, hardware encoders) | 93f2f43 | open (M4/M5) | — |
| SPS/PPS scaling matrices, `poc_type` 1, interlaced input | 93f2f43 | open | — |
| real speech and music audio | 93f2f43 | open (untested) | — |

## Open work
- **Disk use.** Recovery now memory-maps the input, keeps only frame offsets and slice headers, and
  copies in 16 MiB chunks: the one-hour file recovers in 5.3 min. Its peak resident size (2.2 GB)
  is mostly the mapped file's pages, which the OS can reclaim. The output is still a full copy of
  the input plus the new moov; a mode that writes only the moov is planned.
- **Derail recovery.** Random bytes pass the NAL check at about 1 in 44k offsets. Weak calls are now vetted
  by what follows them, and no mislabel appeared in the one-hour test, but a general backtrack on a
  burst of unknown bytes is not implemented.
- **Edit lists.** Audio priming is assumed to be 1024 samples (ffmpeg-aac); fdk-aac and HE-AAC differ.
- **Large files.** A `largesize` (64-bit) `mdat` header is parsed, but recovery stops with "not
  supported", and more than 4 GiB of recovered media in a 32-bit `mdat` is not written either.
  Output offsets already switch to `co64` when needed; the `mdat` header rewrite does not.
- Encoders without an options SEI (beyond x265's presets); real speech/music audio; fragmented MP4.

## Known gaps / where learning *might* still earn a place
1. **Non-x264 encoders** (phones, cameras, NVENC/VideoToolbox) don't write the options SEI, so SPS/PPS
   need a search over the parameter space. Recording devices are the main commercial use case. A
   learned prior over (device → likely params) could rank that search.
2. **Video-only files**: with no audio there is nothing to estimate fps from. Mitigated (see the
   status table): a flagged guess of 30, `--fps`, or the stream's own VUI timing when it has one.
3. **Corrupt regions** (not just truncation): the resync is a naive byte scan.
4. **Other codecs**: HEVC is done for x265 (section above). Opus and AC-3 have other framing.
5. Not handled yet:
   - fragmented MP4 (easier: moofs index themselves)
   - 64-bit `mdat` headers (parsed, then refused; see Open work)
   - SPS/PPS scaling matrices
   - `poc_type` 1
   - interlaced input
6. **Speed**: the pure-Python bit parsing and per-candidate ffmpeg/dec265 processes are fine for a
   prototype. Planned: libde265 called in-process, and a field-level HEVC header search that solves the
   geometry once per group of equivalent headers.
7. **Reconstruction-only header fields** (deblocking offsets, chroma QP offsets): a clean decode cannot
   tell them apart; deciding between the resulting pictures needs a picture-plausibility judgement.
   This is a concrete, measurable place for the M5 scorer. The same holds for H.264 `pic_init_qp` in
   CAVLC streams, which moovit takes from the x264 settings string rather than checking.

## Prior art
See [docs/RELATED-WORK.md](docs/RELATED-WORK.md). An earlier version of this section said no open
reference-free tool existed; that was wrong. Several appeared in 2026 (ntrnghia/recover-mp4 for one
encoder family, basinski's `divine`), and blind SPS/PPS generation was published in 2021
(Altinisik & Sencar).
