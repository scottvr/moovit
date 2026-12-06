# Changelog

moovit follows [Semantic Versioning](https://semver.org/). While the version is 0.x, any release
may change the command line, the report format or the output; 1.0 will mark a stable interface.
Methods are specified in [docs/METHODS.md](docs/METHODS.md), each with the commit that first
published it.

## 0.1.0 (2026-12-06)

The first versioned release. It covers everything up to this point:

- Blind recovery of truncated or moov-less MP4 files with H.264 (x264, or any stream carrying
  in-band SPS/PPS) or HEVC (x265 presets and tunes, 8- and 10-bit 4:2:0) video and AAC (LC, HE) audio,
  plus audio-only and video-only files and files still being written.
- `moovit scan` and `moovit recover`, with `--fps`, `--sample-rate`, `--size`, `--x265` and `--force`.
- A recovery report (`report.json`) that tags every recovered value with how it was obtained.
- Documentation: the meaning of `verified` is now defined once (METHODS.md F2) as a decoder check
  within bounded candidates, one decoder and the first few units, and the recovery-time check is
  separated from comparison against the original (testing only). The AAC frame-length method
  (METHODS.md B3) now separates what the AAC standard specifies from what was observed with FFmpeg's
  decoder. FINDINGS.md lists each recorded limitation with the commit that changed its status.

### Before versioning

Development before 0.1.0, by commit (dates are commit dates, all 2026-12-05):

| commit | change |
|---|---|
| 93f2f43 | prototype: AVCC walk, AAC decoder oracle, x264 header regeneration, POC ordering, new `moov` |
| 678e7b6 | in-band SPS/PPS; old-x264 field widths; refusal when headers do not decode cleanly |
| b0c4f68 | resolution from concealment counts, no size list; crop inference; stale-`moov` fix |
| 91b20a1 | packaged as `moovit` with `scan`/`recover` |
| a04f469 | padding inside the `mdat`; audio-only recovery; timing checks |
| 0110388 | `--fps`, `--sample-rate` |
| e2df224 | channel count by majority vote |
| 70d1a39 | recovery report with per-field provenance; `--size`; SPS VUI frame rate |
| 0e390b0 | streaming for large inputs; docs/METHODS.md |
| 12cb8fd | blind HEVC recovery (x265 preset headers, libde265 geometry check) |
| b471f38 | x265 grain and animation tunes |
| 478d93c | HEVC candidates compared by decoded pixels; `--x265`; header cache |
| 6b24756 | 10-bit HEVC |
