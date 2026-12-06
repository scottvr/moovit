# moovit

Make truncated or moov-less MP4 files playable, **without a reference file** where the stream
allows it.

When a recording or download dies before the MP4 index (the `moov` atom) is written, the audio and
video are still in the file, but nothing says where each frame starts or how to decode it. The most
widely used open tools (untrunc and its forks) need a healthy "reference" file from the same source.
moovit reconstructs what the reference would have supplied from the broken file itself:

- frame boundaries
- codec configuration
- frame order
- timing

[How it works](docs/HOW-IT-WORKS.md) explains what survives in a broken file, how moovit uses it,
and what no tool can recover. [Methods](docs/METHODS.md) is the
exact specification of each step. [Related work](docs/RELATED-WORK.md) surveys other tools and research.

**Status: early prototype (0.x; see [CHANGELOG.md](CHANGELOG.md)).** H.264 + AAC files from x264, and HEVC files from x265, recover
frame-exact in testing. See
[FINDINGS.md](FINDINGS.md) for what works and what doesn't yet, and [ROADMAP.md](ROADMAP.md) for
the plan: phone/camera files, a benchmark, and where machine learning fits.

## Install

Requires Python 3.10+ and `ffmpeg` with libx264 (and libx265 for HEVC) on `PATH`. HEVC recovery
also needs libde265's `dec265` (e.g. `port install libde265`, `brew install libde265`,
`apt install libde265-examples`), because FFmpeg's HEVC decoder does not report wrong geometry.

```sh
git clone https://github.com/scottvr/moovit.git && cd moovit
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/moovit scan broken.mp4              # diagnose; writes nothing
.venv/bin/moovit recover broken.mp4 outdir/   # writes outdir/recovered.mp4
```

Recovery refuses rather than writing a file that does not decode cleanly (`--force` overrides). When a
value cannot be known from the bytes (frame rate of a video-only file, 44.1 vs 48 kHz for audio-only),
the output says it was guessed; `--fps`, `--sample-rate` and `--size` supply it. For HEVC files,
`--x265 PRESET[/TUNE]` (e.g. `medium/animation`) says which x265 settings made the file, when several
decode cleanly but give different pictures.

Every recovery prints a report and writes `outdir/report.json`: each recovered value with how it was
obtained (`given`, `verified`, `derived`, `estimated`, `inferred` or `guessed`) and where from, plus
input and output SHA-256 hashes and the tool versions used. Values marked `<- check` are the ones to
look at if the result plays wrong.

What works today: H.264 (x264-encoded, 2010 onward, or any stream carrying in-band SPS/PPS) with AAC
(LC or HE), in MP4, truncated anywhere, with the moov missing, plus audio-only and video-only files.
Resolution is found without a list of candidates. HEVC (H.265) from x265, 8- and 10-bit
(FFmpeg/HandBrake MP4s, which carry no settings string in the stream), recovers by searching x265's
preset and tune defaults; the generated candidates are cached in `~/.cache/moovit` (override with
`MOOVIT_CACHE`) per libx265 build, so only the first HEVC recovery on a machine is slow. Files that
were still being written when the copy was made (the `mdat` size not yet filled in) recover too.

For developers, `dev/e2e.sh healthy.mp4 workdir/ 0.6` simulates a crash at 60%, recovers blind and
compares the decoded frames with the original. `dev/score.py` scores frame-boundary detection
against ground truth, and `dev/xver.sh` runs the cross-version x264 tests.

## Corpus

`corpus/` holds screen recordings of volumetric-fractal demos from
[KNIFE](https://github.com/scottvr/KNIFE), encoded with x264 and x265, plus `synthetic_crash.mp4`
(the first 1 MiB of `bluebulb-coloredlight2.mp4`, cut with `dd`): four x264 files, three x265 files
and the cut, all video only. `bbcl.mpg` is an MPEG-1 program stream, outside moovit's scope, and
`checkmp4.py` is a helper script. Other test inputs, including all audio, are generated synthetically
by `dev/mkcorpus.sh`.

## License

LGPL-2.1-or-later, the same as FFmpeg. See [LICENSE](LICENSE).
