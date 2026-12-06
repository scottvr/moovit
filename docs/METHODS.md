# Methods

The exact record of what moovit does: each method's inputs, procedure, decision rules and failure
behaviour, precisely enough to reimplement. [HOW-IT-WORKS.md](HOW-IT-WORKS.md) is the plain-language
explainer; this document is the specification. It is kept current with each milestone. "First
published" gives the commit in which the method first appeared in this repository
(https://github.com/scottvr/moovit); the commit date is the publication date.

Notation: offsets are byte offsets into the input file. "The decoder" is FFmpeg's libavcodec, invoked
through PyAV (audio) or the `ffmpeg` command line (video); for HEVC geometry and header checks,
libde265's `dec265` command line (section H). H.264 syntax element names follow ITU-T H.264, HEVC
names ITU-T H.265; AAC names follow ISO/IEC 14496-3.

---

## A. Locating the media

### A1. Finding the `mdat`
Walk top-level boxes from offset 0 (32-bit size + type; size 1 means a 64-bit size follows; size 0 means
"to end of file"). The first box of type `mdat` gives the media start (after its header) and end
(`min(file length, box start + size)`, or file length if size is 0 or overruns). A truncated file
usually claims an `mdat` size beyond its end; the end is clamped to the bytes present. A file copied
while FFmpeg is still writing it has `mdat` size 0 (FFmpeg fills the size in at the end); tested with
a 10-bit HEVC + AAC encode in progress (FINDINGS.md).
Failure: no `mdat` header → refuse (a raw scan without a header is planned for forensic fragments).
A 64-bit (`largesize`) `mdat` header is parsed here, but recovery then refuses the file (the output
writer rewrites only a 32-bit `mdat` size), and so does an output whose recovered media exceeds
4 GiB. Sample offsets above 4 GiB would be written as `co64`.
*Code:* `segment.find_mdat`, `recover.main`, `mp4mux.write`. *First published:* 93f2f43.

---

## B. Segmenting the `mdat` into frames

The `mdat` is walked once from its start. At each position the walker tries, in order: a video access
unit (B1–B2), an audio frame (B3), padding (B5), and finally a resync (B6). Each position yields one
tile: `V` (video access unit), `A` (audio frame) or `?` (unattributed bytes).

### B1. Plausible H.264 NAL unit at an offset (AVCC, 4-byte length prefix)
A NAL unit is accepted at `pos` only if all hold:
1. length `n = u32be(pos)` with `2 ≤ n ≤ 8 MiB` and `pos + 4 + n ≤ end`;
2. `forbidden_zero_bit` = 0;
3. `nal_unit_type` ∈ {1, 5, 6, 7, 8, 9, 12};
4. type 5 (IDR) has `nal_ref_idc` ≠ 0; types 6, 9, 12 have `nal_ref_idc` = 0;
5. the last byte is non-zero (it holds `rbsp_stop_one_bit`), except for type 12 (filler);
6. for slices (types 1, 5): `first_mb_in_slice`, `slice_type` and `pic_parameter_set_id` parse as
   Exp-Golomb codes with `slice_type` ≤ 9, `pps_id` ≤ 255, and for IDR, `slice_type mod 5` = 2 (I);
7. for SEI (type 6): the first payload type byte ∈ {0, 1, 4, 5, 6, 47, 137}.

*Code:* `segment.nal_at`. *First published:* 93f2f43.

### B2. Access-unit boundaries
An access unit may **start** at `pos` if B1 accepts a NAL there and it is either a non-slice NAL or a
slice with `first_mb_in_slice` = 0. An access unit is **consumed** NAL by NAL; after its first slice,
the next NAL that is a non-slice or a slice with `first_mb_in_slice` = 0 begins the next access unit,
and a position where B1 fails ends it. A unit containing no slice NAL (type 1 or 5) is not a frame and
is dropped (e.g. SPS/PPS whose keyframe was cut off by truncation).
*Code:* `segment.au_start`, `segment.take_au`, `recover.main`. *First published:* 93f2f43; slice-less
units dropped in 70d1a39.

### B3. Raw AAC frame length from the decoder ("AAC oracle")
Raw AAC in MP4 has no sync word or length field. The length of the frame starting at `pos` is taken
to be the shortest prefix that the AAC decoder, configured with an AudioSpecificConfig (C1), accepts:
decoding the prefix as one packet yields exactly one frame and raises no error. One decoder context
is reused for all probes.

What is specified and what is only observed:
- *Specified* (ISO/IEC 14496-3): a `raw_data_block()` is a sequence of syntax elements ended by
  `ID_END`, then `byte_alignment()`. The MP4 sample holding it normally contains exactly that block,
  so its last byte holds `ID_END` or the alignment bits. Nothing in the specification says how a
  decoder treats a prefix of the wrong length.
- *Assumed* about FFmpeg's AAC decoder (through PyAV), not established for AAC streams in general:
  (a) every prefix shorter than the true frame is rejected; (b) the accepted lengths form one
  contiguous window `[true, true + k)`, because a longer prefix still decodes as one frame until its
  tail itself becomes a second frame. The search does not try every length, so (a) and (b) have not
  been checked frame by frame; they are the explanation for (c).
- *Observed:* (c) the length the search returned equalled the sample size the muxer wrote, for every
  frame scored against `ffprobe` (G): FFmpeg-AAC, fdk-aac, HE-AAC and 32 kHz mono files, a one-hour
  file with 87k six-byte silent frames, and the padding tests.
- *Not guaranteed:* a cut-short prefix could by chance parse through to an `ID_END`; an encoder could
  leave bytes after the alignment in the same sample; another decoder or FFmpeg version could accept
  different lengths. If (b) fails, step 2's bisection can return an accepted length that is not the
  shortest; if (c) fails, the boundary is wrong. B4's continuation test and C1's exact tiling between
  video units catch many such errors; nothing else checks them during recovery.

The procedure relies on (a)–(c):
1. Let `q` be the first offset ≥ `pos + 4` where an access unit may start (B2). If the prefix ending at
   `q` is accepted and the prefix one byte shorter is not, the length is `q − pos` (the common case of
   an audio frame immediately followed by video; it also covers windows narrower than the stride).
2. Otherwise step `L` upward from 4 in strides of 24 until a prefix is accepted, then bisect between
   the last rejected and first accepted length for the shortest accepted length.
3. If no stride lands in the window, repeat step 2 with stride 1.
4. Bounds: 4 ≤ L ≤ min(6144, end − pos). No accepted length → not an audio frame.

*Code:* `segment.AacOracle.frame_len`. *First published:* 93f2f43; specified/assumed/observed
split in 4e39b05.

### B4. Vetting weak audio calls
An accepted audio frame is kept immediately if it is at least 16 bytes long and does not start with a
zero byte. Otherwise (tiny frames such as 6-byte silence frames, or zero-led frames that could be the
start of an AVCC length prefix) it is kept only if what follows it is plausible: end of data, a zero
byte, a `free`/`skip`/`wide` box, an access-unit start (B2), or another accepted audio frame (B3).
*Code:* `segment.segment`, `segment.plausible_next`. *First published:* a04f469.

### B5. Padding inside the `mdat`
At a position that is neither video nor audio:
1. a box header of type `free`, `skip` or `wide` with a size between 8 and the remaining length is
   skipped whole;
2. a run of zero bytes is skipped. Because an AVCC length prefix begins with zero bytes, the next
   access unit may begin 1–3 bytes before the run ends: back-offs of 3, 2, then 1 byte are tried, and a
   back-off is accepted only if the access unit starting there is followed by something plausible
   (B4's test). Several back-offs can parse (e.g. `00 00 00 03 | 28 …` looks like a 3-byte PPS); the
   continuation test separates them;
3. otherwise an audio frame is tried at the last zero byte and at the first non-zero byte (a mono AAC
   frame can begin with 0x00).

*Code:* `segment.skip_padding`. *First published:* a04f469.

### B6. Resync
If nothing above applies, bytes are skipped one at a time to the next offset where an access unit may
start (B2), and the skipped span is reported as unattributed.
*Code:* `segment.segment`. *First published:* 93f2f43.

---

## C. Audio configuration

### C1. AudioSpecificConfig by exact tiling
Before audio can be segmented, its configuration must be known. A video-only walk (B1–B2, B6)
collects up to 40 gaps between access units. For each candidate configuration (AAC-LC, sampling
frequency index 3–11, 1 or 2 channels), the gaps are tiled with B3; the configuration that tiles the
most gaps **exactly** (the last frame ends at the gap's end) wins. Configurations that share
scale-factor-band tables (48/44.1 kHz, 24/22.05 kHz, 12/11.025 kHz) tie at this step; see D2.
HE-AAC streams with implicit SBR signalling are found as AAC-LC at the core rate.
*Code:* `segment.detect_asc`. *First published:* 93f2f43 (gap-based probing in later spike work).

### C2. Channel count
From the first syntax element of each frame: `id_syn_ele` 0 (SCE) = mono, 1 (CPE) = stereo. Majority
vote over the first 200 frames, ignoring other element types (an encoder's first frame can begin with a
FIL element). *Tag:* derived. *Code:* `recover.main`. *First published:* e2df224.

### C3. Audio start delay
The encoder delay ("priming") is recorded only in the lost index. 1024 samples (FFmpeg's AAC encoder)
is assumed and written as the audio edit list's media time. *Tag:* guessed.
*Code:* `mp4mux.write`. *First published:* 93f2f43.

---

## D. Timing

### D1. Frame rate
In order of preference:
1. `--fps` (*given*);
2. the stream's own SPS, if it carries one (E1), and its VUI declares `timing_info`:
   fps = `time_scale / (2 · num_units_in_tick)`; the track timescale/duration use those values
   directly (*derived*; a variable-frame-rate source declares only a nominal rate);
3. with audio: fps = video frames / (audio frames × 1024 / sample rate), snapped to the nearest of
   23.976, 24, 25, 29.97, 30, 48, 50, 59.94, 60, 15, 12.5, 10 by relative error (*estimated*);
4. otherwise 30 (*guessed*).

Regenerated SPS (E2) carry the dummy encode's timing, so rule 2 applies only to in-band SPS.
*Code:* `recover.main`. *First published:* 93f2f43; VUI timing in 70d1a39.

### D2. Sample-rate tie
When C1 leaves a tie (e.g. 48 kHz vs 44.1 kHz): `--sample-rate` (*given*); else, with video, the
candidate whose implied frame rate (D1 rule 3) lies closest to a standard rate, or to the SPS-declared
rate when known (*estimated*); else, audio-only, the 44.1 kHz family (*guessed*).
*Code:* `recover.main`. *First published:* 93f2f43; audio-only in a04f469.

### D3. Presentation order
For `pic_order_cnt_type` 0: from each access unit's first slice header, read `pic_order_cnt_lsb` and
reconstruct `PicOrderCntMsb` per H.264 8.2.1.1 (wrap detection at half the lsb range; only reference
pictures update the previous msb/lsb; an IDR resets them). Frames are ordered by (IDR period, POC).
For type 2, presentation order equals decode order. Composition offsets (`ctts`) are
`(presentation index − decode index + delay) × frame duration`, where `delay` is the largest
reordering depth, and the video edit list's media time is `delay × frame duration`.
*Tag:* derived. *Code:* `h264.presentation_order`, `mp4mux.write`. *First published:* 93f2f43.

---

## E. Video codec configuration (SPS/PPS)

Sources are tried in order; the first that decodes cleanly is used. "Decodes cleanly" means: the
candidate SPS/PPS followed by the first access units, decoded by `ffmpeg -err_detect aggressive`,
produce no error and no concealment messages.

### E1. In-band parameter sets
If SPS (type 7) and PPS (type 8) NAL units occur in the first 8 access units and decode cleanly, they
are used as-is. *Tag:* derived.
*Code:* `recover.choose_parameter_sets`. *First published:* 678e7b6.

### E2. Regeneration by the encoder from its own settings string
x264 writes its full settings (`x264 - core N … options: k=v …`) in an SEI user-data message in the
first access unit. moovit treats the encoder as an executable specification of its own header choices:
1. parse the options;
2. pass the header-relevant ones through unchanged (`cabac ref 8x8dct bframes b_pyramid weightb
   weightp open_gop interlaced constrained_intra chroma_qp_offset keyint keyint_min direct
   bluray_compat slices fake_interlaced`); map `deblock=E:A:B` to `no-deblock` (E = 0) or
   `deblock=A:B`; set `qp` (rate control `cqp`) or `crf`; set `psy=0` (the logged `chroma_qp_offset`
   already includes psy's adjustment);
3. encode a 2-frame 1920×1080 dummy with those options using the locally installed libx264 and take
   its SPS and PPS;
4. set the PPS `pic_init_qp` to the original's `crf` (rounded down) or `qp`, else 26;
5. rewrite the SPS geometry per candidate size (E4) and test each candidate for a clean decode.

The x264 binary is a black box: its output headers are used; its source is not copied.
*Tags:* parameter sets *verified*; encoder and `pic_init_qp` *derived* (`inferred` for rate-control
modes other than crf/cqp). *Code:* `recover.x264_params`, `recover.sps_pps_for`,
`h264.rewrite_pps_qp`. *First published:* 93f2f43.

### E3. Field widths that changed between x264 versions
If no geometry decodes cleanly with the modern encoder's headers, the stream may come from an older
x264 that chose other widths:
1. **`log2_max_frame_num`, read off the bitstream.** The first reference picture after the first IDR
   has `frame_num` = 1, so in its slice header (after `first_mb_in_slice`, `slice_type`,
   `pic_parameter_set_id`, and `colour_plane_id` if present) the field reads as zeros followed by a
   single 1; its width is the number of leading zeros + 1. (*derived*)
2. **POC type and `log2_max_pic_order_cnt_lsb`, searched** in likelihood order: (type 0, frame_num
   width + 1), (type 2), (type 0, frame_num width), (type 0, frame_num width + 2), then type 0 with
   every remaining width 4–16. Each candidate repeats the geometry search; the first clean decode wins.
   (*verified*)

The SPS is re-serialized bit by bit with only the changed fields replaced. *Code:*
`h264.frame_num_bits`, `h264.rewrite_sps`. *First published:* 678e7b6; ordering in a04f469.

### E4. Picture geometry without a candidate list
1. **Coarse:** try a list of common sizes (one per distinct 16-pixel grid). Among those that decode
   cleanly, prefer the largest grid: a too-tall grid produces concealment messages, but a too-short
   CABAC grid can end the slice early without any error, so the smallest clean grid is not trustworthy.
2. **Exact height by concealment count:** decode only the IDR with the candidate width and a
   deliberately too-tall height of 136 macroblock rows. With the correct width, the slice data fills
   exactly the true number of rows and the decoder conceals the rest, so
   `decoded MBs = width_in_MBs × 136 − concealed MBs` is an exact multiple of the width in MBs, and the
   quotient is the true height in MB rows. A wrong width fails to decode or leaves a non-multiple.
3. **Width sweep:** if no listed size decodes cleanly, apply step 2 for every width from 4 to 240 MBs
   and keep the widths that yield an exact multiple; the largest picture wins.

*Tags:* coded size *verified* when step 2 confirms it (or the sweep finds a single consistent width),
otherwise *inferred*. *Code:* `recover.choose_parameter_sets` (`search`, `exact_rows`,
`refine_height`, `sweep_width`). *First published:* b0c4f68.

### E5. Display size (crop)
The crop to the display size is not in the slice data. In order:
1. `--size WxH` (*given*); refused if its 16-pixel grid differs from the verified coded size;
2. in-band SPS: its crop fields (*derived*);
3. otherwise (*inferred*): decode 4 frames, take mean absolute differences between adjacent rows
   (columns) at the bottom (right) edge, and count the trailing run `k` of near-identical lines
   (difference ≤ 0.5 grey level, at most 15). x264 fills the padding by repeating the last real line.
   - `k` < 3: no evidence (a run of 1–2 lines occurs naturally); the block is 0.
   - otherwise the block is `min(k + 1, 15)` rounded down to even (4:2:0 crops come in steps of 2).
   - If the run fills the whole last macroblock (all 15 differences near zero), a flat edge reaches
     the border and the true edge cannot be seen: that axis is left uncropped.
   - Preference: a common size within the evidence block; else, when no padding is visible at all, a
     common size within 14 pixels; else the evidence block, with saturated axes uncropped.

*Code:* `recover.infer_crop`, `recover.choose_parameter_sets`. *First published:* b0c4f68; saturation
rule, threshold and `--size` in 70d1a39.

### E6. Refusal
If the best candidate still produces decoder complaints, recovery stops and writes nothing (`--force`
overrides, and the report tags the parameter sets *guessed*). No candidate source at all (no in-band
sets, no x264 settings string) also stops recovery.
*Code:* `recover.choose_parameter_sets`. *First published:* 678e7b6.

---

## F. Writing the output

### F1. New index over the original bytes
The output is a copy of the input up to the end of the last recovered frame, followed by a new `moov`.
Samples are referenced at their original offsets (one sample per chunk, `stco`), so media bytes are
never rewritten. The input file is never modified. In the copy:
- the `mdat` size field is set to cover exactly the recovered bytes;
- any `moov` box before the `mdat` (a stale index left by faststart muxing) is renamed `free`.

The new `moov` holds `mvhd`, and per track `tkhd`, an edit list (D3, C3), `mdhd`, `hdlr`, and a
sample table (`stsd` with `avcC`/`esds`, `stts`, `ctts` for video, `stss` from IDR access units,
`stsc`, `stsz`, `stco`). The input is memory-mapped and copied in 16 MiB chunks; only frame offsets,
sizes and the first 64 bytes of each frame's first slice are kept in memory.
*Code:* `mp4mux.write`, `recover.Units`. *First published:* 93f2f43; streaming in the commit that added this document.

### F2. Recovery report
Every recovered value is recorded with a tag (*given*, *verified*, *derived*, *estimated*, *inferred*,
*guessed*), its source, and for weak tags the option that would supply it.

**Definition of *verified*.** A value is *verified* when the decoder check accepted it, within three
limits that the tag does not remove:
1. *bounded candidates*: only candidates that moovit generated were tried (a size list or sweep, x264
   or x265 header sets, a list of POC field widths); a value outside that set is never considered;
2. *one decoder*: the check is one decoder's error reporting (FFmpeg for H.264 and AAC, libde265 for
   HEVC), and decoders do not check every rule of the syntax;
3. *a finite sample of the stream*: only the first few units are decoded, not the whole file.

What each *verified* field covers:

| field | decoder | units decoded | candidates and decision |
|---|---|---|---|
| H.264 `video.coded_size` | FFmpeg, `-err_detect aggressive` | IDR only for the row count; first 4 access units for the clean check | size list or width sweep (E4); verified when the concealment count confirms the height, or the sweep finds one consistent width |
| H.264 `video.parameter_sets` | FFmpeg | first 4 access units | one header set (E2), varied in geometry; verified = no complaint. Fields that change only pixels (`pic_init_qp` in CAVLC) are not checked by this |
| H.264 `video.poc` | FFmpeg | first 4 access units | E3 list in likelihood order; the first clean candidate is taken, later ones are not tried |
| HEVC `video.coded_size` | libde265 | first 12 access units | H7 search; verified when exactly one size is confirmed |
| HEVC `video.parameter_sets` | libde265 for syntax, FFmpeg for pixels | first 12 access units | all H4 candidates; verified when every clean candidate gives the same pixels (H7a) |
| HEVC `video.bit_depth` | libde265 | first 12 access units | 8 and 10 bit; verified when only one depth decodes |
| `audio.codec` | FFmpeg AAC | probe gaps (C1), then every frame | AAC-LC × rates × channels; frames tile the gaps exactly (B3's observed properties apply) |

A *verified* value is therefore consistent with the stream as far as that check reaches; it is not
proof that it equals the original. Comparison with the original is a test method (G), not part of
recovery. *Definition first published:* 4e39b05. Printed after recovery and
written as `report.json` with the tool versions, command line, frame counts, and SHA-256 hashes of the
input and output.
*Code:* `report.py`. *First published:* 70d1a39 (design in c336c1c).

---

## H. HEVC (H.265)

HEVC in MP4 is framed like H.264 (4-byte length prefixes), so sections A–D and F apply with the
changes below. All HEVC syntax is from ITU-T H.265; x265 is used only as a black box (its output
headers), never its source.

### H0. Which video codec
Walk the first 256 KiB of the `mdat` as each codec (B1/B2 or H1/H2) and count the access units
found; byte-by-byte resync between them is capped at 65,536 steps. The codec with more units wins.
Units, not bytes, are counted: one spurious multi-megabyte length prefix (H.264 reading of HEVC data
once claimed 213 KB) would otherwise outweigh many real units. Recorded as `video.codec` (*derived*).

### H1. Plausible HEVC NAL unit at an offset
At offset `p`: a 4-byte big-endian length `n`, 3 ≤ `n` ≤ 32 MiB, fitting in the `mdat`; then the
2-byte NAL header with
- `forbidden_zero_bit` 0, `nuh_layer_id` 0, `nuh_temporal_id_plus1` ≥ 1;
- `nal_unit_type` in {0–9, 16–21, 32–40}; for IRAP (16–23), VPS, SPS, EOS and EOB, temporal id 0;
- last byte non-zero (the RBSP stop bit), except filler data (38);
- slices (VCL): `slice_pic_parameter_set_id` ≤ 63, read after `first_slice_segment_in_pic_flag` and,
  for IRAP types, `no_output_of_prior_pics_flag`;
- SEI (39/40): first payload type in {0, 1, 4, 5, 6, 129, 132, 137, 144, 147}.

### H2. HEVC access-unit boundaries
A new access unit starts at an AUD, VPS, SPS, PPS or prefix SEI, or at a slice with
`first_slice_segment_in_pic_flag` = 1, once the current unit holds a slice. Suffix SEI (40) belongs
to the preceding picture. The AAC oracle (B3) and padding rules (B5) are unchanged; the walker takes
the codec as a parameter.

### H3. In-band VPS/SPS/PPS
If all three occur in the first 8 access units and libde265 decodes the first 12 units with no
complaint, they are used (*derived*); the display size comes from the SPS conformance window.

### H4. Header candidates from x265 presets
FFmpeg-made x265 MP4s keep x265's settings SEI only in the `moov` (`hvcC`), so it is lost with it.
Instead, for each x265 preset (medium, ultrafast, superfast, veryfast, faster, fast, slow, slower,
veryslow, placebo) × tune (none, zerolatency, fastdecode, grain, animation), encode 2 frames of a flat 1920x1080 8-bit
4:2:0 source with FFmpeg's libx265 and keep the VPS/SPS/PPS. Identical header sets are merged (x265
4.1 gives 5 distinct sets over the 10 presets without a tune: ultrafast; superfast;
veryfast–slow; slower–veryslow; placebo). The rate setting needs no search: x265's PPS was identical
for crf 18, 23, 28 and 35. Tunes `psnr` and `ssim` give the same headers as no tune; `grain` (SAO
off) and `animation` give new ones (added after a `-preset faster -tune grain` file, tested by the
project owner, matched no candidate).

### H5. Keyframe header consistency (no decode)
For each candidate, parse the first slice segment header of the first IDR picture through to
`byte_alignment()`, using the candidate SPS (SAO enabled, chroma format) and PPS (extra slice-header
bits, output flag, chroma QP offsets, deblocking control, wavefront/tiles, header extension):
slice type must be I; `num_entry_point_offsets` ≤ 1024, `offset_len_minus1` + 1 ≤ 32, and the
entry-point offsets must sum to less than the NAL length; then `alignment_bit_equal_to_one` must read
1 and the remaining alignment bits 0. A candidate whose wavefront/tiles flag is set but whose header
fails this is discarded without decoding. On the test file it kept 4 of 17 candidates (all
ultrafast/superfast variants), which is what made the search fast (44 s instead of 9 min).

### H6. Picture height from wavefront entry points
With wavefront parallel processing (x265's default) and one slice per picture, the IDR's
`num_entry_point_offsets` + 1 equals the number of coding-tree-block rows (verified for 4 presets and
4 sizes). The coded height is then one of `(rows − 1) × CTB + k × MinCb` for k = CTB/MinCb … 1
(*derived* row count, `video.ctb_rows`). Without wavefronts, heights come from the common-size list.

### H7. Geometry judged by libde265
FFmpeg's HEVC decoder decodes wrong widths, heights and presets silently, so the judge is libde265's
`dec265 -q` (an external program; not linked). A candidate is *clean* if the exit status is 0, no
output line contains `WARNING` or `error`, and the expected number of frames was decoded. Wrong widths
show as `end_of_sub_stream_one_bit not set` (the wavefront substream ends fall in the wrong place);
too tall as `CTB outside of image area`; too short or the wrong preset as `coded parameter out of range`.
Search, per surviving candidate, with checks run in parallel:
1. keyframe only: every height from H6 × the common widths (rounded up to MinCb), then × every width
   from 64 to 8192 in MinCb steps;
2. each keyframe hit must also decode the first 12 access units (P/B frames included) cleanly;
   keyframe-only matches that fail here are rejected (the wrong-preset candidates produced such
   matches before H5 removed them). After 8 such failures with no confirmed size the candidate is
   dropped: a candidate that passes H5 by coincidence (e.g. superfast/zerolatency, SAO off, against a
   grain-tuned file) otherwise yields thousands of keyframe-only matches.
The search order is unchanged by H7a: the first confirmed size fixes the geometry; H7a then decides
between header sets at that size.
The first stage with a confirmed size wins. One confirmed size: `video.coded_size` *verified*;
several: *inferred*, listed in the log. The SPS is rewritten with the coded size (bit-exact copy of
every other field; a round trip of an unchanged SPS reproduces it byte for byte).

### H7a. A clean decode verifies syntax, not the picture (first published 478d93c)
Header sets that differ only in reconstruction fields (deblocking offsets, chroma QP offsets, intra
smoothing) all decode without a complaint, and give different pixels: a `-preset medium -tune
animation` file decoded cleanly under 4 candidates, and the first (plain medium) was wrong in every
frame. So after H7 picks the size, **every** candidate is decoded at that size; those decoding cleanly
over the 12 access units are then:
1. **excluded by picture reordering** (*derived*): POC order over the first 240 access units gives the
   largest number of pictures that precede a picture in decode order and follow it in output order;
   a candidate whose SPS `sps_max_num_reorder_pics` is smaller cannot have produced the stream (x265's
   zerolatency headers declare 0; files with B-frames reorder 2);
2. **grouped by decoded pixels** (SHA-256 of FFmpeg's raw output for the 12 units).
One pixel group: `video.parameter_sets` *verified*. Several: *inferred*, the first candidate in
preset order is used, and the alternatives are listed; `--x265 PRESET[/TUNE]` picks one (*given*).
Deciding between pixel groups without outside information needs a judgement of picture quality
(roadmap M5).

### H4b. Bit depth
Candidates are generated at 8 and 10 bits (`yuv420p`, `yuv420p10le`); a 10-bit set is kept only if
its SPS really says 10 bits (an 8-bit-only libx265 silently encodes 8-bit). Bit depth does not change
slice-header syntax, so H5 cannot separate the two: each 8-bit candidate is searched together with its
10-bit sibling of the same preset/tune, and at every size of H7 both are tried. Recorded as
`video.bit_depth` (*verified* when both depths were available and only one decoded). Without this, a
10-bit file ran the full width sweep for every 8-bit candidate before refusing (stopped after 20
minutes in testing). First published: 6b24756.

### H4a. Candidate cache (first published 478d93c)
The candidates of H4 are cached in `~/.cache/moovit` (or `$MOOVIT_CACHE`), keyed by the libx265 build
string read from the settings SEI of a 1-frame encode (e.g. `x265 (build 216) - 4.2+1-…`) and the
preset/tune lists. Synthetic files encoded with x265 4.1 recovered unchanged with candidates from 4.2.

### H8. HEVC display size
As E5, with MinCb in place of the 16-pixel macroblock: `--size` (*given*, refused unless it rounds up
to the verified coded size), else in-band (*derived*), else padding evidence over 4 decoded frames
with runs up to MinCb − 1 (*inferred*). Written as an SPS conformance window (right/bottom offsets in
chroma units).

### H9. HEVC presentation order
POC per H.265 8.3.1: `pic_order_cnt_lsb` from each picture's first slice segment header (absent for
IDR, taken as 0); the MSB follows from the previous TemporalId-0 picture that is not RASL/RADL or a
sub-layer non-reference picture; IRAP pictures start a new period (CRA only at the start of the
stream). Pictures are ordered by (period, POC); sync samples are the IRAP pictures.

### H10. HEVC output
Sample entry `hvc1` with an `hvcC` (ISO/IEC 14496-15): the 12 general profile/tier/level bytes copied
from the SPS, chroma format and bit depths from the SPS, `lengthSizeMinusOne` 3, and one array each
for VPS, SPS and PPS with `array_completeness` 1.

*Code:* `segment.detect_video_codec`, `segment.Codec`, `hevc.py`, `hevc_search.py`,
`recover.choose_hevc`, `mp4mux.hvc1`. *First published:* 12cb8fd; grain/animation tunes and the
confirmation cap in b471f38.

## G. Test methods

Three kinds of evidence are kept apart in this repository:
1. **the decoder check during recovery** (sections E, H, F2): no original is needed; it backs the
   *verified* tag, within the limits given in F2;
2. **agreement between independent decoders**: not implemented. HEVC uses libde265 and FFmpeg in
   series for different jobs (H7, H7a); their outputs are not compared with each other, and
   `dev/compare.py` decodes both files with FFmpeg;
3. **comparison against the original** (this section): needs the healthy file, so it is done only in
   testing. Results called *exact*, *frame-exact* or *byte-identical* in FINDINGS.md come from it.

- **Crash simulation:** keep the first fraction of a healthy file (`head -c`), which removes a
  trailing `moov` and cuts the `mdat` mid-packet; recover blind; compare.
- **Frame comparison:** decode original and recovered streams with `ffmpeg -f framemd5`; align by the
  most common index offset among matching hashes; report recovered/original frames, offset,
  mismatched frames, maximum timestamp error after removing the constant offset, and the rate ratio.
  (`dev/compare.py`)
- **Boundary scoring:** every tile's offset and size against `ffprobe` packet positions.
  (`dev/score.py`)
- **Cross-version x264:** x264 releases from 2010 to 2024 built from source; each encodes a test grid
  whose in-band SPS/PPS are stripped (`filter_units=remove_types=7|8`) before recovery.
  (`dev/xver.sh`)
- **Padding:** zero runs of 1–7, 16, 512 and 4096 bytes and 264-byte `free` boxes inserted at 12
  random packet boundaries; every packet must still be found at its shifted offset.
  (`dev/padtest.py`)
