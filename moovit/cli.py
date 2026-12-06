"""moovit command line: `moovit scan FILE` and `moovit recover FILE OUTDIR`."""
import argparse
import sys

from . import __version__


def scan(path):
    from .recover import nals, x264_opts
    from .segment import AacOracle, detect_asc, find_mdat, segment

    buf = memoryview(open(path, "rb").read())
    s, e = find_mdat(buf)
    print(f"file      {path} ({len(buf)} bytes)")
    print(f"mdat      payload at {s}, {'complete' if e < len(buf) else 'runs to end of file'}")
    n = int.from_bytes(buf[s:s + 4], "big")
    if 2 < n < e - s and buf[s + 4] & 0x81 == 0 and buf[s + 5] == 1 and (buf[s + 4] >> 1) in (*range(16, 22), 32, 33, 34, 35, 39):
        print("codec     looks like HEVC (length-prefixed H.265 NAL at mdat start): not supported yet")
        return 1
    sri, ch, (tiled, nreg) = detect_asc(buf, s, e)
    tiles = [t for t in segment(buf, s, e, AacOracle(sri, ch)) if t[1] + t[2] <= e]
    nv = sum(k == "V" for k, _, _ in tiles)
    na = sum(k == "A" for k, _, _ in tiles)
    unk = sum(n for k, _, n in tiles if k == "?")
    print(f"tiles     {nv} H.264 access units, {na} AAC frames, {unk} unknown bytes")
    known = sum(n for k, _, n in tiles if k != "?")
    vid = [bytes(buf[o:o + n]) for k, o, n in tiles if k == "V"][:8]
    if not vid or unk > known:
        print("provider  none: mostly unrecognized data; likely not H.264/AAC (HEVC and other codecs are not supported yet)")
        return 1
    inband = {n[0] & 31 for au in vid for n in nals(au)} >= {7, 8}
    opts = x264_opts(vid[0])
    if inband:
        print("provider  in-band SPS/PPS (stream carries its own parameter sets)")
    elif opts:
        print("provider  encoder-sei: x264 options string found")
    else:
        print("provider  none yet: no in-band parameter sets and no encoder options string")
        return 1
    if na:
        print(f"audio     AAC, config candidate sri={sri} ({tiled}/{nreg} probe gaps tiled)")
    return 0


def _size(v):
    try:
        w, h = (int(x) for x in v.lower().split("x"))
    except ValueError:
        raise argparse.ArgumentTypeError("expected WxH, e.g. 1280x720")
    if w <= 0 or h <= 0 or w % 2 or h % 2:
        raise argparse.ArgumentTypeError("width and height must be positive and even")
    return w, h


def main(argv=None):
    ap = argparse.ArgumentParser(prog="moovit", description=__doc__)
    ap.add_argument("--version", action="version", version=f"moovit {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("scan", help="diagnose a broken file; writes nothing")
    p.add_argument("file")
    p = sub.add_parser("recover", help="write OUTDIR/recovered.mp4")
    p.add_argument("file")
    p.add_argument("outdir")
    p.add_argument("--force", action="store_true", help="write output even if it does not decode cleanly")
    p.add_argument("--fps", type=float, help="video frame rate, when known (otherwise estimated or guessed)")
    p.add_argument("--sample-rate", type=int, help="audio sample rate, when known (e.g. 44100)")
    p.add_argument("--size", type=_size, help="display size WxH, when known (e.g. 1000x666)")
    p.add_argument("--x265", metavar="PRESET[/TUNE]",
                   help="x265 preset/tune the file was made with, when known (e.g. medium/animation)")
    a = ap.parse_args(argv)
    if a.cmd == "scan":
        sys.exit(scan(a.file))
    from .recover import main as recover
    recover(a.file, a.outdir, force=a.force, fps=a.fps, sample_rate=a.sample_rate, size=a.size, x265=a.x265)


if __name__ == "__main__":
    main()
