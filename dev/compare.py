"""compare.py ORIGINAL RECOVERED: frame-by-frame comparison of two files' decoded streams.

For each of video and audio: decode with ffmpeg's framemd5, align the recovered frames to the
original by content hash (the recovered file is a prefix, possibly shifted by edit-list
differences), then report
  - frames recovered / original
  - offset: how many frames the alignment shifted (edit-list / priming differences)
  - mismatched: aligned frames whose content differs (the real error count)
  - timing: max |pts error| in ms after removing the constant offset, and the rate ratio
"""
import subprocess
import sys
from fractions import Fraction


def has_stream(path, sel):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", sel, "-show_entries",
                        "stream=index", "-of", "csv=p=0", path], capture_output=True, text=True)
    return bool(r.stdout.strip())


def framemd5(path, sel):
    if not has_stream(path, sel):
        return []
    out = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-map", f"0:{sel}?", "-f", "framemd5", "-"],
                         capture_output=True, text=True).stdout
    tb, frames = None, []
    for line in out.splitlines():
        if line.startswith("#tb"):
            num, den = line.split(":")[1].strip().split("/")
            tb = Fraction(int(num), int(den))
        elif line and not line.startswith("#"):
            f = [x.strip() for x in line.split(",")]
            frames.append((int(f[2]) * tb, f[5]))  # (pts seconds, hash)
    return frames


def compare(orig, rec):
    if not rec:
        return None
    pos = {h: i for i, (_, h) in reversed(list(enumerate(orig)))}
    # offset = the most common (original index - recovered index) among matching hashes
    votes = {}
    for j, (_, h) in enumerate(rec):
        if h in pos:
            votes[pos[h] - j] = votes.get(pos[h] - j, 0) + 1
    if not votes:
        return dict(n=len(rec), of=len(orig), offset=None, mismatched=len(rec), max_ms=None, ratio=None)
    off = max(votes, key=votes.get)
    pairs = [(orig[j + off], rec[j]) for j in range(len(rec)) if 0 <= j + off < len(orig)]
    mism = sum(o[1] != r[1] for o, r in pairs)
    d0 = pairs[0][0][0] - pairs[0][1][0]
    err = max(abs(float(o[0] - r[0] - d0)) for o, r in pairs) * 1000
    span_o, span_r = pairs[-1][0][0] - pairs[0][0][0], pairs[-1][1][0] - pairs[0][1][0]
    ratio = float(span_r / span_o) if span_o else 1.0
    return dict(n=len(rec), of=len(orig), offset=off, mismatched=mism, max_ms=err, ratio=ratio)


if __name__ == "__main__":
    for sel, name in (("v", "video"), ("a", "audio")):
        r = compare(framemd5(sys.argv[1], sel), framemd5(sys.argv[2], sel))
        if r is None:
            continue
        print(f"  {name}: {r['n']}/{r['of']} frames, offset {r['offset']}, mismatched {r['mismatched']}, "
              + (f"timing max err {r['max_ms']:.1f} ms, rate ratio {r['ratio']:.5f}" if r['max_ms'] is not None else ""))
