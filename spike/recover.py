"""recover.py BROKEN.mp4 OUTDIR: reference-free recovery of a moov-less, truncated x264/AAC MP4.

1. segment the mdat (segment.py) into H.264 AUs and raw AAC frames
2. rebuild SPS/PPS: parse x264's SEI options string, re-encode a 2-frame dummy with the same
   options at each candidate resolution, keep the first whose SPS/PPS decode the real IDR cleanly
3. AAC: config from detect_asc, channels from the first syntax element, wrap frames in ADTS
4. timing: fps / sample-rate tie broken by the A/V frame ratio, snapped to standard rates
5. mux with ffmpeg -c copy
"""
import os, re, struct, subprocess, sys, tempfile
sys.path.insert(0, os.path.dirname(__file__))
from segment import find_mdat, segment, AacOracle, detect_asc, asc_bytes
from h264 import parse_sps, rewrite_pps_qp, rewrite_sps, frame_num_bits, presentation_order
import mp4mux

RES = [(w, h) for w, h in [
    (1920, 1080), (1280, 720), (854, 480), (848, 480), (640, 480), (640, 360), (720, 480),
    (720, 576), (720, 486), (720, 404), (480, 360), (480, 270), (426, 240), (320, 240), (320, 180),
    (352, 288), (176, 144), (960, 540), (1024, 576), (1440, 1080), (2560, 1440), (3840, 2160),
    (1080, 1920), (720, 1280), (480, 854), (360, 640), (1366, 768), (1600, 900), (800, 600),
    (1024, 768), (1280, 960), (1280, 1024), (960, 720), (1920, 1088)]]
FPS = [23.976, 24, 25, 29.97, 30, 48, 50, 59.94, 60, 15, 12.5, 10]
SR = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000]
SR_TIES = {3: [3, 4], 4: [3, 4], 6: [6, 7], 7: [6, 7], 9: [9, 10], 10: [9, 10]}
PASS = ("cabac ref 8x8dct bframes b_pyramid weightb weightp open_gop interlaced "
        "constrained_intra chroma_qp_offset keyint keyint_min direct bluray_compat slices "
        "fake_interlaced").split()


def nals(au):
    p, out = 0, []
    while p + 4 <= len(au):
        n = struct.unpack_from(">I", au, p)[0]
        out.append(au[p + 4:p + 4 + n])
        p += 4 + n
    return out


def annexb(nal_list):
    return b"".join(b"\x00\x00\x00\x01" + n for n in nal_list)


def x264_opts(first_au):
    for n in nals(first_au):
        if n[0] & 31 == 6:
            m = re.search(rb"options: ([^\x00]*)", n)
            if m:
                return dict(kv.split("=", 1) for kv in m.group(1).decode().split() if "=" in kv)
    return None


def x264_params(o):
    p = [f"{k}={o[k]}" for k in PASS if k in o]
    if "deblock" in o:
        en, a, b = o["deblock"].split(":")
        p.append("no-deblock=1" if en == "0" else f"deblock={a}:{b}")
    p.append(f"qp={o['qp']}" if o.get("rc") == "cqp" else f"crf={o.get('crf', '23')}")
    p.append("psy=0")  # the logged chroma_qp_offset already includes psy's adjustment
    return ":".join(p)


def sps_pps_for(params, w, h, tmp):
    out = os.path.join(tmp, f"d{w}x{h}.h264")
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"color=s={w}x{h}:r=30", "-frames:v", "2", "-pix_fmt", "yuv420p",
                        "-c:v", "libx264", "-x264-params", params, out], capture_output=True)
    if r.returncode:
        return None
    data = open(out, "rb").read()
    parts = [x for x in re.split(b"\x00\x00\x00\x01|\x00\x00\x01", data) if x]
    sps = next(x for x in parts if x[0] & 31 == 7)
    pps = next(x for x in parts if x[0] & 31 == 8)
    return sps, pps


BAD = re.compile(r"error|conceal|unavailable|corrupt|invalid|mmco|reference", re.I)


def decode_errors(stream, tmp):
    """Count decoder complaints. Concealment is logged at info level, not error: a too-tall
    candidate decodes cleanly, then silently conceals the macroblocks the slice never reached."""
    path = os.path.join(tmp, "probe.h264")
    open(path, "wb").write(stream)
    r = subprocess.run(["ffmpeg", "-v", "info", "-f", "h264", "-i", path, "-f", "null", "-"],
                       capture_output=True, text=True)
    return sum(1 for l in r.stderr.splitlines() if BAD.search(l)) + (r.returncode != 0)


def adts(frame, aot, sri, ch):
    L = len(frame) + 7
    h = (0xFFF << 44) | (1 << 40) | ((aot - 1) << 38) | (sri << 34) | (ch << 30) | (L << 13) | (0x7FF << 2)
    return h.to_bytes(7, "big") + frame


def grid(w, h):
    return (w + 15) // 16, (h + 15) // 16


def choose_parameter_sets(vid, force=False):
    """Returns (sps, pps, description). Order: in-band sets > x264-SEI regeneration with a
    modern x264 > the same with frame_num/POC widths fixed for old x264 builds. Refuses rather
    than returning sets that do not decode cleanly."""
    body = annexb([n for au in vid[:8] for n in nals(au)])
    inband = {t: n for au in vid[:8] for n in nals(au) for t in (7, 8) if n[0] & 31 == t}
    with tempfile.TemporaryDirectory() as tmp:
        if 7 in inband and 8 in inband:
            err = decode_errors(annexb([inband[7], inband[8]]) + body, tmp)
            if err == 0:
                return inband[7], inband[8], "in-band SPS/PPS found in the stream"
        opts = x264_opts(vid[0])
        if not opts:
            raise SystemExit("no in-band parameter sets and no x264 SEI: needs a reference, a "
                             "profile, or the (unimplemented) parameter search")
        params = x264_params(opts)
        rc = opts.get("rc", "crf")
        init_qp = int(float(opts["qp"])) if rc == "cqp" else int(float(opts["crf"])) if rc == "crf" else 26
        print("x264-params:", params, "| pic_init_qp", init_qp)
        dummies, seen = [], set()
        for w, h in RES:
            if grid(w, h) in seen:
                continue
            seen.add(grid(w, h))
            sp = sps_pps_for(params, w, h, tmp)
            if sp:
                dummies.append((w, h, sp[0], rewrite_pps_qp(sp[1], init_qp)))

        def search(fix):
            best = None
            for w, h, sps, pps in dummies:
                sps = fix(sps)
                err = decode_errors(annexb([sps, pps]) + body, tmp)
                # too-tall grids conceal (caught); too-short ones end the slice early *silently*
                # (CABAC stops at the last MB row), so prefer the largest error-free grid.
                key = (err, -grid(w, h)[0] * grid(w, h)[1])
                if best is None or key < best[0]:
                    best = (key, w, h, sps, pps)
            return best

        best = search(lambda sps: sps)
        how = f"regenerated from x264 SEI with local x264, {best[1]}x{best[2]}"
        if best[0][0]:
            # Old x264 builds chose other frame_num / POC widths. frame_num width is read off the
            # bitstream; POC type and lsb width are searched.
            slices = [next(n for n in nals(au) if n[0] & 31 in (1, 5)) for au in vid]
            fn = frame_num_bits(slices, parse_sps(dummies[0][2])["sep_colour"])
            print(f"modern x264 headers fail ({best[0][0]} decoder complaints); frame_num width "
                  f"from bitstream: {fn}; searching POC fields")
            for poc_type, lp in [(2, None)] + [(0, m) for m in range(4, 17)]:
                if fn is None:
                    break
                cand = search(lambda sps: rewrite_sps(sps, fn, poc_type, lp))
                if cand[0][0] == 0:
                    best = cand
                    how = (f"regenerated from x264 SEI, old-x264 field widths "
                           f"(frame_num {fn} bits, poc_type {poc_type}"
                           + (f", poc lsb {lp} bits" if lp else "") + f"), {cand[1]}x{cand[2]}")
                    break
        if best[0][0] and not force:
            raise SystemExit(f"REFUSING: best candidate still has {best[0][0]} decoder complaints; "
                             "output would be garbage (pass --force to write it anyway)")
        return best[3], best[4], how


def main(src, outdir, force=False):
    os.makedirs(outdir, exist_ok=True)
    raw = open(src, "rb").read()
    buf = memoryview(raw)
    s, e = find_mdat(buf)
    if bytes(buf[s - 4:s]) != b"mdat":
        raise SystemExit("64-bit (largesize) mdat header: not supported by the spike muxer")
    sri, ch_cfg, (tiled, nreg) = detect_asc(buf, s, e)
    tiles = [t for t in segment(buf, s, e, AacOracle(sri, ch_cfg)) if t[1] + t[2] <= e]
    V = [(o, n) for k, o, n in tiles if k == "V"]
    A = [(o, n) for k, o, n in tiles if k == "A"]
    vid = [bytes(buf[o:o + n]) for o, n in V]
    aud = [bytes(buf[o:o + n]) for o, n in A]
    unk = sum(n for k, o, n in tiles if k == "?")
    print(f"tiles: {len(vid)} video AUs, {len(aud)} audio frames, {unk} unknown bytes; "
          f"asc sri={sri} ({tiled}/{nreg} probe gaps tiled)")

    sps, pps, how = choose_parameter_sets(vid, force)
    print("parameter sets:", how)
    open(os.path.join(outdir, "sps.bin"), "wb").write(sps)
    open(os.path.join(outdir, "pps.bin"), "wb").write(pps)

    # timing: video AUs per AAC frame => fps for each sample rate the bitstream can't separate
    cands = []
    for si in SR_TIES.get(sri, [sri]):
        fps_est = len(vid) / (len(aud) * 1024 / SR[si]) if aud else 30
        f = min(FPS, key=lambda x: abs(x - fps_est) / x)
        cands.append((abs(f - fps_est) / f, si, f, fps_est))
    _, sri, fps, fps_est = min(cands)
    ch = 2 if aud and aud[0][0] >> 5 == 1 else 1
    print(f"audio {SR[sri]} Hz, {ch} ch; video {fps} fps (estimated {fps_est:.3f})"
          + ("" if aud else "  [no audio: fps is a guess]"))
    fps_num, fps_den = (round(fps * 1001), 1001) if fps != int(fps) else (int(fps) * 1000, 1000)

    spsd = parse_sps(sps)
    pres = presentation_order([next(n for n in nals(au) if n[0] & 31 in (1, 5)) for au in vid], spsd)
    sync = [i for i, au in enumerate(vid) if any(n[0] & 31 == 5 for n in nals(au))]
    out = os.path.join(outdir, "recovered.mp4")
    last = max(o + n for o, n in V + A)
    mp4mux.write(out, raw, s - 8, last,
                 dict(sps=sps, pps=pps, w=spsd["width"], h=spsd["height"], fps_num=fps_num,
                      fps_den=fps_den, offsets=[o for o, _ in V], sizes=[n for _, n in V],
                      pres=pres, sync=sync),
                 dict(asc=asc_bytes(sri, ch), ch=ch, sr=SR[sri], offsets=[o for o, _ in A],
                      sizes=[n for _, n in A]))
    print("wrote", out, f"({spsd['width']}x{spsd['height']}, {len(sync)} keyframes)")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--force"]
    main(args[0], args[1], force="--force" in sys.argv)
