# moovit roadmap

Goal: an open tool that makes moov-less or truncated MP4/MOV files playable **without a reference
file** where the stream allows it, and says honestly how it did so. See FINDINGS.md for the spike
that motivated it.

## Architecture (target)

```
 user hints ──────────────┐  (--fps, --sample-rate, --size, ...: highest priority, tagged "given")
                          ▼
                ┌─────────────── shared pipeline ───────────────┐
 broken file ─► locate mdat ─► segment (V/A tiles) ─► config ─► order+timing ─► write moov ─► report
                                                   │
                         config providers, tried in order of confidence:
                           0 in-band       SPS/PPS carried in the stream itself
                           1 encoder-sei   x264/x265 options string → SPS/PPS(/VPS)
                           1b encoder-defaults  x265 preset/tune headers, searched (no string in stream)
                           2 reference     healthy file from same source (untrunc-compatible)
                           3 profile       known device settings DB (contributed from healthy clips)
                           4 search        decoder-checked parameter search, optionally ML-ranked
```

- **One tool; the providers are the only part that differs between easy and hard cases.**
  Segmentation, the audio decoder check, ASC detection, POC ordering and the muxer are shared.
- **Provenance is per field, not per provider.** One recovery mixes sources: codec config from the
  x264 options string, fps from the A/V ratio, crop from a size prior, sample rate from the user.
  Every recovered field carries one of these tags:

  | tag | meaning | example |
  |---|---|---|
  | `given` | supplied by the user | `--fps 60` |
  | `verified` | passed the decoder check, among the candidates tried, over the first few frames (METHODS F2) | resolution grid (decoded MBs fill whole rows) |
  | `derived` | read deterministically off the bitstream | `frame_num` width, channel count |
  | `estimated` | measured but noisy | fps from the A/V frame ratio |
  | `inferred` | heuristic plus prior | display crop |
  | `guessed` | default, no evidence | fps of a video-only file |

  User hints are the highest-priority source for the fields they name, not a separate provider. A
  `--reference` file is simply a source that supplies many fields at once. A hint that contradicts a
  `verified` field (e.g. a `--size` that will not decode) is reported, not silently obeyed.
- **Every output carries a recovery report** (human-readable, plus `report.json`):
  - each field with its value, tag and source
  - how many packets were recovered and how many bytes were unknown

  A user should know whether to trust the result, and which values to supply if it is wrong.
- **Original bytes are never rewritten.** Output = the original mdat in place + a new moov. An
  optional `--remux` produces a clean copy.

CLI:
- `moovit scan FILE`: diagnose only. Reports codec, encoder string, packet counts and which provider applies.
- `moovit recover FILE [--reference F | --profile P]`: picks the provider automatically unless one is given.
- `moovit profile add HEALTHY…`: builds or contributes device profiles.

---

## M0 Harness and corpus (do first; everything else is measured against it)
- `corpus/manifest.json` lists every file with its provenance:
  - device or app, encoder string, era, whether a healthy original exists, license (can it be shared?)
- Scoreboard script that runs the crash simulator at several cut points per file and reports:
  - **boundary exactness** against ffprobe ground truth
  - **frame exactness** (framemd5) for video and audio
  - **timing** (pts/duration against the original). This is missing today.
  - the recovery report's confidence claims checked against reality
- Generated cross-version x264 corpus: build historical x264 releases (about 2010 onward) and encode a
  test grid with each. This removes the dependency on finding old files for the cross-version question.

**Exit:** one command produces a table for the whole corpus. Results are tracked in git as a regression baseline.

## M1 Spike → core library, hardened for H.264/AAC
- Package layout (`moovit/`), CLI with `scan` and `recover`, tests run against the scoreboard.
- **Backtracking:** a derail (a burst of unknown bytes) revisits the last V/A decision.
- Skip padding explicitly: zero runs, plus `free`/`skip`/`wide` boxes inside the mdat region.
- Missing or garbage mdat header: raw scan for the first plausible tile.
- 64-bit mdat, multiple mdats, video-only files (fps flagged as a guess), audio-only files.
- **Long-file stress test** (an hour or more) to measure the real mislabel rate.
- Tiny silent AAC frames; real speech, music and silence corpus.
- Diagnose and fix the `wtffmpeg3_converted.mp4` failure.

**Exit:** 100% boundary exactness and frame-exact video on the M0 H.264 corpus, including long files.
Every failure is reported as such, never as silent garbage.

## M2 encoder-sei provider, made version-proof
- **Write SPS/PPS natively from the options string** (reimplement x264's header rules) instead of
  running a dummy x264 encode. This brings three benefits:
  - no x264 binary needed
  - no GPL entanglement from shelling out to x264
  - it can match *old* x264 behaviour, selected by the core version in the same SEI
- **Clean-room rule (x264 is GPL, moovit is LGPL).** Header syntax is written from the H.264 spec.
  x264's version-specific *choices* (field widths, POC type, init QP and so on) are learned
  black-box, by encoding with the historical x264 builds and observing the output, never by
  porting x264 source. The x264 binaries are test fixtures only and are never shipped.
- Validate field by field against the true avcC across the cross-version corpus from M0. This is
  required because on CAVLC streams a wrong field decodes cleanly with wrong pixels.
- Resolution: search the macroblock grid directly instead of a fixed list. Cropping comes from priors and is flagged as guessed.
- Timing: better fps estimation on short clips, and VUI timing when available.
- **OBS crash files as the flagship validation target** (x264 + MP4 + crash = the classic case).

**Exit:** exact avcC (or a decode-equivalent one, with the differing fields documented) for every x264 build in the corpus.

## M3 HEVC / x265
- ~~HEVC NAL walk (2-byte NAL header), POC and ordering.~~ Done.
- ~~First real test: `corpus/synthetic_crash.mp4`.~~ Done: blind, frame-exact with `--size`.
- Exit met: all three x265 corpus files frame-exact (two need `--size`, because their display crop
  is not visible in the pixels; the report flags it).
- ~~hvcC regeneration~~ done via x265 preset and tune defaults (FFmpeg-made MP4s carry no settings
  SEI in the stream), 8- and 10-bit, cached per libx265 build.
- ~~Honest "verified"~~ done: candidates compared by decoded pixels; reordering excludes zerolatency;
  `--x265` for the rest.
- Next:
  - **field-level header search**: survey which VPS/SPS/PPS fields vary across x265 presets, tunes
    and versions; classify each as parse-affecting (a decoder can check it), reconstruction-only
    (changes pixels only) or neutral (buffer sizes, VUI); search each class at the cheapest stage
    that exercises it (no decode / keyframe / P-B frames); then a spec-based header writer for the
    observed value ranges. Covers custom `-x265-params` and other x265 versions.
  - libde265 in-process instead of one `dec265` process per check.
  - the in-stream x265 settings SEI path (raw x265 CLI output).

**Exit:** frame-exact recovery of the x265 files in the corpus.

## M4 reference and profile providers
- `--reference`: take avcC/hvcC/esds/timescales from a healthy file. Do it better than untrunc
  by using our segmenter rather than its heuristics.
- Profile DB: `moovit profile add` extracts {codec config, timescales, interleave pattern, priming,
  padding habits} from healthy clips, keyed by device/app fingerprint (brands, handler names,
  encoder strings). This is the open equivalent of the commercial device databases.
- **Waypoint survey:** run `moovit scan` over healthy clips from each device and record what it
  leaves in the stream: repeated SPS/PPS, vendor SEI, telemetry tracks (GoPro GPMF, DJI), vendor
  boxes before the `mdat`, padding habits. Results go in the device table in
  [docs/HOW-IT-WORKS.md](docs/HOW-IT-WORKS.md). Also check OpenH264 and commercial software
  encoders for settings strings.
- QuickTime/MOV specifics (iPhone and camera files are often `.mov`): `wide` boxes, PCM audio, timecode tracks.

**Exit:** files from each device in the corpus recover via their profile alone, and each device has
an entry in the waypoint table.

## M5 search provider, where ML earns its place
- Define the SPS/PPS parameter space for non-x264 encoders:
  - profile/level
  - resolution grid
  - log2_max_frame_num, POC type and bit widths
  - reference frames, entropy coder, init QP, chroma offset, and so on
- A decoder-checked search with a hand-built ranking as the baseline.
- **Start from published work.** Altinisik & Sencar (IEEE TIFS 2021, arXiv:2104.14522) already
  define and measure this search for H.264: 10 "core" SPS/PPS fields, a prevalence-ranked dictionary
  built from ~48K videos, a byte-statistics classifier for CABAC vs CAVLC (AUC 0.97–0.98), FFmpeg
  error messages used to prune the search (width set to one MB: "left block unavailable" means only the
  width is wrong), and 11.3 decoding trials per video on average. **The method is the subject of a pending US
  patent application (US 2023/0319280 A1; see docs/RELATED-WORK.md).** Do not reimplement its
  dictionary, entropy-mode classifier or dictionary-update steps without a decision on that first.
  Its published measurements are still useful as a comparison point. moovit's own additions: frame_num width read off the bitstream, exact height from
  concealment counts, x264/x265 settings strings, and multi-frame checks (frame_num/POC continuity
  across P/B frames, not only the first I frame).
- **ML component A: parameter ranker.** Byte statistics and early slice headers → likely encoder
  family and parameters. Trained on the profile corpus (M4), public smartphone datasets used in that
  paper (VISION; check licenses), plus synthetic encodes.
- **ML component B: plausibility scorer.** "Does this decoded frame look like natural video?" This is
  an oracle for the cases where the decoder is silent (CAVLC wrong-QP, wrong crop, wrong
  chroma offset). It could come from a small pretrained vision model; no custom training may be needed at first.
- **ML component C (maybe): resync classifier** for corrupted regions. This is the original IDEATION idea,
  aimed where it actually helps.
- Compute: local first; Colab (tools/COLAB.md) only for training runs.

**Exit:** no-SEI files from devices *not* in the profile DB recover, with a reported confidence that is calibrated against the scoreboard.

## B Benchmark (parallel track; grows out of the M0 scoreboard)
An open, reproducible, vendor-neutral benchmark for MP4 recovery tools. None exists for this niche.
- **Evidence tracks**, so tools are compared on equal information:

  | track | available to the tool |
  |---|---|
  | R0 | `mdat` only |
  | R1 | `mdat` plus surviving container boxes (`ftyp`, vendor boxes, partial indexes) |
  | R2 | the encoder family is known |
  | R3 | the device and recording settings are known |
  | R4 | an imperfect reference file (same device, different settings) |
  | R5 | a matching reference file |
  | R6 | payload corruption in addition to metadata loss |

- **Control:** in R0–R3 the healthy originals stay hidden from the tool under test, so the benchmark
  measures inference, not a header library that already contains the answer.
- **Deterministic corruption recipes** published with the corpus, so anyone can regenerate every
  broken file from the healthy ones.
- **Test set:** crash-simulated files with ground truth (healthy originals), across encoders, devices,
  cut points, padding and real crashes (OBS kill, phone power loss). Only shareable files.
- **Tools:** moovit, untrunc forks, ntrnghia/recover-mp4, basinski, and commercial tools (see
  docs/RELATED-WORK.md) run as an ordinary customer would run them.
- **Measured, not claimed:**
  - video and audio sample-boundary precision and recall
  - percentage of the original encoded payload recovered
  - frames recovered, exact vs. damaged (framemd5 against the original)
  - presentation-order accuracy
  - timing error, A/V sync and drift
  - metadata accuracy (resolution, crop, frame rate, sample rate, channels)
  - false recovery rate: output written that is wrong
  - accuracy of the tool's own confidence or provenance claims
  - whether a reference file is needed, and how close a match it must be
  - claims made by the tool or its marketing, checked against the result
  - run time, memory, price, license, and whether files leave the machine (uploads to a service)
- **Reporting:** a results table per tool and version, with the harness public so anyone can rerun it.
  Results are reported factually; no tool is described beyond what the measurements show.

## F Forensic use (cross-cutting)
Forensic examiners recover video from carved fragments and damaged devices, and need to defend how a
result was produced. Much of moovit already fits; to make it explicit:
- **Never modify the input.** Already true (output is a new file); add a mode that writes only the
  report and new `moov`, plus input and output hashes.
- **Reproducible report:** tool version, every decision with its provenance tag, the candidates tried
  and rejected, so a second examiner can rerun and get the same result.
- **Align with forensic practice:** SWGDE's "Fundamentals of H.264 Coded Video for Examiners" and
  related best-practice documents; talk to examiners about what a report must contain.
- **Fragments without an `mdat` header:** start the frame walker at an arbitrary offset (carved
  blocks, the paper's setting), not only at the start of an `mdat`.

## M6 Release
- License decision (likely LGPL/GPL-compatible; PyAV/libav is LGPL, native SPS writing avoids x264).
- pip package; later a static binary (Rust or C core) if speed demands it.
- GitHub repo with the corpus manifest and scoreboard in CI; model weights on Hugging Face if M5 ships one.
- A "send us a `scan` report" path for bug reports, so users never have to share private video.

---

## Ordering rationale
M0 → M1 → M2 delivers the "easy restore" as a solid, honest tool. That alone likely helps the
OBS-crash crowd. M3 widens it cheaply. M4 covers the devices we have samples for. M5 is the
research bet, and it comes last on purpose: it needs M0's scoreboard to be measurable and M4's
profiles as training data.
