# moovit

Make truncated or moov-less MP4 files playable, **without a reference file** where the stream
allows it.

When a recording or download dies before the MP4 index (the `moov` atom) is written, the audio and
video are still in the file, but nothing says where each frame starts or how to decode it. Today's
open tools (untrunc and its forks) need a healthy "reference" file from the same source. moovit
reconstructs what the reference would have supplied from the broken file itself:

- frame boundaries
- codec configuration
- frame order
- timing

**Status: early prototype.** H.264 + AAC files from x264 recover frame-exact in testing. See
[FINDINGS.md](FINDINGS.md) for what works and what doesn't yet, and [ROADMAP.md](ROADMAP.md) for
the plan: HEVC, phone/camera files, and where machine learning fits.

## Install

Requires Python 3.10+ and `ffmpeg` with libx264 on `PATH`.

```sh
git clone <repo-url> moovit && cd moovit
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/moovit scan broken.mp4              # diagnose; writes nothing
.venv/bin/moovit recover broken.mp4 outdir/   # writes outdir/recovered.mp4
```

For developers, `dev/e2e.sh healthy.mp4 workdir/ 0.6` simulates a crash at 60%, recovers blind and
compares the decoded frames with the original. `dev/score.py` scores frame-boundary detection
against ground truth, and `dev/xver.sh` runs the cross-version x264 tests.

## Corpus

`corpus/` holds screen recordings of volumetric-fractal demos from
[KNIFE](https://github.com/scottvr/KNIFE), encoded with x264 and x265, plus `synthetic_crash.mp4`
(the first 1 MiB of `bluebulb-coloredlight2.mp4`, cut with `dd`). Other test inputs are generated
synthetically by `dev/mkcorpus.sh`.

## License

LGPL-2.1-or-later, the same as FFmpeg. See [LICENSE](LICENSE).
