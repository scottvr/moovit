"""moovit recover BROKEN.mp4 OUTDIR: reference-free recovery of a moov-less, truncated x264/AAC MP4.

1. segment the mdat (segment.py) into H.264 AUs and raw AAC frames
2. rebuild SPS/PPS: parse x264's SEI options string, re-encode a 2-frame dummy with the same
   options at each candidate resolution, keep the first whose SPS/PPS decode the real IDR cleanly
3. AAC: config from detect_asc, channels from the first syntax element, wrap frames in ADTS
4. timing: fps / sample-rate tie broken by the A/V frame ratio, snapped to standard rates
5. write a new moov over the original bytes (mp4mux.py)
6. report every recovered value with how it was obtained (report.py)
"""
import mmap, os, re, struct, subprocess, sys, tempfile
from .segment import find_mdat, segment, AacOracle, detect_asc, asc_bytes
from .h264 import parse_sps, rewrite_pps_qp, rewrite_sps, frame_num_bits, presentation_order
from . import mp4mux
from .report import Report
from . import hevc, hevc_search
from .segment import H264, detect_video_codec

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


HEADER_BYTES = 64  # enough for every slice-header field up to and including the POC fields


def first_slice_header(au):
    """The start of the first picture slice of an access unit: frame_num and POC live there."""
    return next(n for n in nals(au) if n[0] & 31 in (1, 5))[:HEADER_BYTES]


class Units:
    """Frames as (offset, size) over the mapped file; bytes are read only when asked for, so a
    multi-GB recording is never held in memory."""

    def __init__(self, buf, spans):
        self.buf, self.spans = buf, spans

    def __len__(self):
        return len(self.spans)

    def __getitem__(self, i):
        if isinstance(i, slice):
            return [bytes(self.buf[o:o + n]) for o, n in self.spans[i]]
        o, n = self.spans[i]
        return bytes(self.buf[o:o + n])

    def __iter__(self):
        return (self[i] for i in range(len(self)))


def x264_core(au):
    """'x264 core N rXXXX' from the settings SEI, or None."""
    for n in nals(au):
        if n[0] & 31 == 6:
            m = re.search(rb"x264 - core (\d+)( r\d+)?", n)
            if m:
                return "x264 core " + m.group(1).decode() + (m.group(2) or b"").decode()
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
    m = re.search(rb"x264 - core (\d+)( r\d+)?", data)
    sps_pps_for.core = m and "libx264 core " + m.group(1).decode() + (m.group(2) or b"").decode()
    return sps, pps


BAD = re.compile(r"error|conceal|unavailable|corrupt|invalid|mmco|reference", re.I)
CONCEAL = re.compile(r"concealing|corrupt decoded frame", re.I)
CONCEAL_N = re.compile(r"concealing (\d+) DC")


def decode_report(stream, tmp):
    """(hard_errors, concealments) from decoding `stream`. Concealment is logged at info level:
    a too-tall grid decodes cleanly, then conceals the rows the slice never reached. With
    err_detect=aggressive, CAVLC also flags bits left over after the last macroblock (too-short
    grid); CABAC termination is not checked by ffmpeg at all, see refine_height()."""
    path = os.path.join(tmp, "probe.h264")
    open(path, "wb").write(stream)
    r = subprocess.run(["ffmpeg", "-v", "info", "-err_detect", "aggressive", "-f", "h264", "-i",
                        path, "-f", "null", "-"], capture_output=True, text=True)
    bad = [l for l in r.stderr.splitlines() if BAD.search(l)]
    conceal = sum(1 for l in bad if CONCEAL.search(l))
    decode_report.concealed_mbs = [int(m.group(1)) for l in bad for m in [CONCEAL_N.search(l)] if m]
    return len(bad) - conceal + (r.returncode != 0), conceal


def decode_errors(stream, tmp):
    return sum(decode_report(stream, tmp))


def adts(frame, aot, sri, ch):
    L = len(frame) + 7
    h = (0xFFF << 44) | (1 << 40) | ((aot - 1) << 38) | (sri << 34) | (ch << 30) | (L << 13) | (0x7FF << 2)
    return h.to_bytes(7, "big") + frame


def grid(w, h):
    return (w + 15) // 16, (h + 15) // 16


COMMON_SIZES = {r for r in RES if r != (1920, 1088)}


def infer_crop(sps, pps, body, w, h, tmp, frames=4, params=None, fmt="h264", maxpad=15):
    """x264 pads a picture up to the MB grid by repeating the last real row/column, so the
    padding shows up as a trailing run of (near-)identical rows/columns. Returns (crop_w, crop_h),
    each < 16: the largest crops consistent with the pixels, plus whether each run is saturated.
    A run that ends inside the last MB marks where the repeated block begins: the padding, or flat
    picture plus padding. A run that fills the whole last MB (e.g. a black background reaching the
    edge) says nothing about where the picture ends."""
    import numpy as np
    path = os.path.join(tmp, "crop." + fmt)
    open(path, "wb").write(annexb(params or [sps, pps]) + body)
    r = subprocess.run(["ffmpeg", "-v", "error", "-f", fmt, "-i", path, "-frames:v", str(frames),
                        "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True)
    y = np.frombuffer(r.stdout, np.uint8)
    n = len(y) // (w * h)
    if n == 0:
        return 0, 0, False, False
    y = y[:n * w * h].reshape(n, h, w).astype(np.int16)
    row = np.abs(np.diff(y, axis=1)).mean(axis=(0, 2))   # row i+1 vs row i
    col = np.abs(np.diff(y, axis=2)).mean(axis=(0, 1))

    def block(d):
        # padded rows are exact copies of each other; the first one differs from the last real
        # row only by coding noise. Identical block = run of ~zero diffs + 1 (it may include the
        # last real row); 4:2:0 crops come in steps of 2, so round down to even.
        k = 0
        while k < maxpad and d[len(d) - 1 - k] <= 0.5:
            k += 1
        # a run of 1-2 identical lines happens naturally; below 4 px it is not evidence
        return min(k + 1, maxpad) // 2 * 2 if k >= 3 else 0

    def saturated(d):
        return all(d[len(d) - 1 - k] <= 0.5 for k in range(maxpad))

    return block(col), block(row), saturated(col), saturated(row)


def choose_parameter_sets(vid, rep, force=False, size=None):
    """Returns (sps, pps, description). Order: in-band sets > x264-SEI regeneration with a
    modern x264 > the same with frame_num/POC widths fixed for old x264 builds. Refuses rather
    than returning sets that do not decode cleanly."""
    body = annexb([n for au in vid[:4] for n in nals(au)])
    inband = {t: n for au in vid[:8] for n in nals(au) for t in (7, 8) if n[0] & 31 == t}
    with tempfile.TemporaryDirectory() as tmp:
        if 7 in inband and 8 in inband:
            err = decode_errors(annexb([inband[7], inband[8]]) + body, tmp)
            if err == 0:
                rep.field("video.parameter_sets", "in-band", "derived",
                          "SPS/PPS carried in the stream; decode check clean")
                d = parse_sps(inband[7])
                rep.field("video.display_size", f"{d['width']}x{d['height']}", "derived", "SPS crop fields")
                return inband[7], inband[8], "in-band SPS/PPS found in the stream"
        opts = x264_opts(vid[0])
        if not opts:
            raise SystemExit("no in-band parameter sets and no x264 SEI: needs a reference, a "
                             "profile, or the (unimplemented) parameter search")
        params = x264_params(opts)
        rc = opts.get("rc", "crf")
        init_qp = int(float(opts["qp"])) if rc == "cqp" else int(float(opts["crf"])) if rc == "crf" else 26
        print("x264-params:", params, "| pic_init_qp", init_qp)
        rep.field("video.encoder", x264_core(vid[0]) or "x264", "derived", "settings SEI in the first frame")
        if rc in ("crf", "cqp"):
            rep.field("video.pic_init_qp", init_qp, "derived", f"x264 settings ({rc})")
        else:
            rep.field("video.pic_init_qp", init_qp, "inferred", f"default assumed for rc={rc}")
        geo = {}
        base = sps_pps_for(params, 1920, 1080, tmp)  # one dummy; geometry is rewritten per trial
        base = (base[0], rewrite_pps_qp(base[1], init_qp))

        def trial(w, h, fix):
            sps = fix(rewrite_sps(base[0], size=(w, h)))
            return decode_report(annexb([sps, base[1]]) + body, tmp), sps, base[1]

        def search(fix):
            best, seen = None, set()
            for w, h in RES:
                if grid(w, h) in seen:
                    continue
                seen.add(grid(w, h))
                t = trial(w, h, fix)
                if not t:
                    continue
                err = sum(t[0])
                # too-tall grids conceal (caught); too-short CABAC grids end the slice early
                # *silently*, so prefer the largest error-free grid, then refine_height().
                key = (err, -grid(w, h)[0] * grid(w, h)[1])
                if best is None or key < best[0]:
                    best = (key, w, h, t[1], t[2])
            geo.update(how="size list", tag="inferred")
            if best and best[0][0]:
                best = sweep_width(fix) or best
            return refine_height(best, fix) if best and best[0][0] == 0 else best

        idr = annexb(nals(next(au for au in vid if any(n[0] & 31 == 5 for n in nals(au)))))

        def exact_rows(w, fix, tall_rows=136):
            """Decode only the IDR at a deliberately too-tall height. With the right width the slice
            data fills exactly the true number of MB rows and the rest is concealed, so
            decoded MBs = width_mbs * true_rows. Wrong widths fail hard or leave a non-multiple."""
            wmb = (w + 15) // 16
            sps = fix(rewrite_sps(base[0], size=(wmb * 16, tall_rows * 16)))
            hard, _ = decode_report(annexb([sps, base[1]]) + idr, tmp)
            cm = decode_report.concealed_mbs
            if hard or not cm:
                return None
            decoded = wmb * tall_rows - cm[0]
            return decoded // wmb if decoded > 0 and decoded % wmb == 0 else None

        def refine_height(best, fix):
            key, w, h, sps, pps = best
            rows = exact_rows(w, fix)
            if rows == (h + 15) // 16:
                geo.update(how=geo["how"] + "; height confirmed by concealment count", tag="verified")
            elif rows:
                t = trial(w, rows * 16, fix)
                if t and sum(t[0]) == 0:
                    geo.update(how="height from concealment count", tag="verified")
                    return (0, -grid(w, rows * 16)[0] * rows), w, rows * 16, t[1], t[2]
            else:
                geo["how"] += "; height NOT confirmed (largest clean grid)"
            return best

        def sweep_width(fix):
            """No listed resolution decodes: try every width with exact_rows()."""
            found = []
            for wmb in range(4, 241):
                rows = exact_rows(wmb * 16, fix)
                if rows:
                    found.append((wmb * rows, wmb, rows))
            if not found:
                return None
            _, wmb, rows = max(found)
            print(f"width sweep: {wmb * 16}x{rows * 16} coded ({len(found)} width(s) consistent)")
            geo.update(how=f"width sweep + concealment count ({len(found)} width(s) consistent)",
                       tag="verified" if len(found) == 1 else "inferred")
            t = trial(wmb * 16, rows * 16, fix)
            return ((sum(t[0]), 0), wmb * 16, rows * 16, t[1], t[2]) if t else None

        best = search(lambda sps: sps)
        how = f"regenerated from x264 SEI with local x264, {best[1]}x{best[2]}"
        if best[0][0]:
            # Old x264 builds chose other frame_num / POC widths. frame_num width is read off the
            # bitstream; POC type and lsb width are searched.
            slices = [first_slice_header(au) for au in vid]
            fn = frame_num_bits(slices, parse_sps(base[0])["sep_colour"])
            print(f"modern x264 headers fail ({best[0][0]} decoder complaints); frame_num width "
                  f"from bitstream: {fn}; searching POC fields")
            # likeliest first: old x264 used poc lsb width = frame_num width + 1
            order = [(0, fn + 1), (2, None), (0, fn), (0, fn + 2)] if fn else []
            order += [(0, m) for m in range(4, 17) if (0, m) not in order]
            for poc_type, lp in order:
                if fn is None:
                    break
                cand = search(lambda sps: rewrite_sps(sps, fn, poc_type, lp))
                if cand[0][0] == 0:
                    best = cand
                    rep.field("video.frame_num_bits", fn, "derived",
                              "first reference frame after an IDR has frame_num 1")
                    rep.field("video.poc", f"type {poc_type}" + (f", lsb {lp} bits" if lp else ""),
                              "verified", "searched in likelihood order; first FFmpeg-clean candidate")
                    how = (f"regenerated from x264 SEI, old-x264 field widths "
                           f"(frame_num {fn} bits, poc_type {poc_type}"
                           + (f", poc lsb {lp} bits" if lp else "") + f"), {cand[1]}x{cand[2]}")
                    break
        cw, ch_ = grid(best[1], best[2])
        rep.field("video.coded_size", f"{cw * 16}x{ch_ * 16}", geo.get("tag", "inferred"),
                  "decode check; " + geo.get("how", "size list"), hint="--size WxH")
        if best[0][0] == 0 and (best[1], best[2]) in RES:
            rep.field("video.display_size", f"{best[1]}x{best[2]}", "inferred",
                      "common size for this coded grid; crop is not in the bitstream", hint="--size WxH")
        if best[0][0] == 0 and (best[1], best[2]) not in RES:
            bw, bh, flat_w, flat_h = infer_crop(best[3], best[4], body, best[1], best[2], tmp)
            # Every even crop up to the padding block is consistent with the pixels, but x264's
            # padding is not always visible after coding (psy tuning texturizes it). Preference:
            # common size within the evidence > common size within one MB (prior only) > block.
            def crops(mw, mh):
                return [(best[1] - cw, best[2] - ch) for ch in range(0, mh + 1, 2) for cw in range(0, mw + 1, 2)]
            ev = [c for c in crops(bw, bh) if c in COMMON_SIZES]
            pr = [c for c in crops(14, 14) if c in COMMON_SIZES]
            if ev:
                (w2, h2), why = ev[0], f"common size within padding evidence {bw}x{bh} px"
            elif pr:
                (w2, h2), why = pr[0], "common-size prior only; padding not visible"
            else:
                # a saturated run cannot be told from padding: crop nothing on that axis rather
                # than hide real picture (at worst a few repeated edge pixels stay visible)
                cw2, ch2 = (0 if flat_w else bw), (0 if flat_h else bh)
                (w2, h2) = (best[1] - cw2, best[2] - ch2)
                why = f"padding evidence {bw}x{bh} px"
                if flat_w or flat_h:
                    why += ("; flat edge fills the last macroblock, padding indistinguishable from picture, so "
                            + " and ".join(a for a, f in (("width", flat_w), ("height", flat_h)) if f)
                            + " left uncropped")
            if (w2, h2) != (best[1], best[2]):
                best = (best[0], w2, h2, rewrite_sps(best[3], size=(w2, h2)), best[4])
            how += f"; display size {w2}x{h2} INFERRED ({why})"
            rep.field("video.display_size", f"{w2}x{h2}", "inferred", why, hint="--size WxH")
        if size and best[0][0] == 0:
            if grid(*size) != grid(best[1], best[2]):
                raise SystemExit(f"--size {size[0]}x{size[1]} contradicts the decoder-verified coded size "
                                 f"{grid(best[1], best[2])[0] * 16}x{grid(best[1], best[2])[1] * 16}: "
                                 "the display size must fit the same 16-pixel grid")
            best = (best[0], size[0], size[1], rewrite_sps(best[3], size=size), best[4])
            how += f"; display size {size[0]}x{size[1]} given"
            rep.field("video.display_size", f"{size[0]}x{size[1]}", "given", "--size")
        rep.field("video.parameter_sets", "regenerated",
                  "verified" if best[0][0] == 0 else "guessed",
                  f"x264 settings SEI fed to {getattr(sps_pps_for, 'core', None) or 'libx264'}; "
                  f"FFmpeg decode check over the first {len(vid[:4])} access units: {best[0][0]} complaints")
        if best[0][0] and not force:
            raise SystemExit(f"REFUSING: best candidate still has {best[0][0]} decoder complaints; "
                             "output would be garbage (pass --force to write it anyway)")
        return best[3], best[4], how


def choose_hevc(vid, rep, force=False, size=None, x265=None):
    """HEVC parameter sets (hevc_search) plus the display size: given, in-band, or inferred from the
    padding exactly as for H.264 (E5), with the minimum coding block as the grid."""
    with tempfile.TemporaryDirectory() as tmp:
        vps, sps, pps, how = hevc_search.choose(vid, rep, RES, tmp, size, x265=x265)
        S = hevc.parse_sps(sps)
        mcb, cw, ch = S["min_cb"], S["coded_width"], S["coded_height"]
        if size:
            if (-(-size[0] // mcb) * mcb, -(-size[1] // mcb) * mcb) != (cw, ch):
                raise SystemExit(f"--size {size[0]}x{size[1]} contradicts the decoder-verified coded size "
                                 f"{cw}x{ch} (coding blocks of {mcb} pixels)")
            rep.field("video.display_size", f"{size[0]}x{size[1]}", "given", "--size")
            return vps, hevc.rewrite_sps(sps, size), pps, how + f"; display size {size[0]}x{size[1]} given"
        if "video.display_size" in rep.fields:      # in-band SPS carried its conformance window
            return vps, sps, pps, how
        body = b"".join(hevc.annexb(hevc_search.nals(vid[i])) for i in range(min(4, len(vid))))
        bw, bh, sat_w, sat_h = infer_crop(None, None, body, cw, ch, tmp, params=[vps, sps, pps],
                                          fmt="hevc", maxpad=mcb - 1)
        def crops(mw, mh):
            return [(cw - x, ch - y) for y in range(0, mh + 1, 2) for x in range(0, mw + 1, 2)]
        ev = [c for c in crops(bw, bh) if c in COMMON_SIZES]
        pr = [c for c in crops(mcb - 2, mcb - 2) if c in COMMON_SIZES]
        if ev:
            (w2, h2), why = ev[0], f"common size within padding evidence {bw}x{bh} px"
        elif pr and not (bw or bh):
            (w2, h2), why = pr[0], "common-size prior only; padding not visible"
        else:
            w2, h2 = cw - (0 if sat_w else bw), ch - (0 if sat_h else bh)
            why = f"padding evidence {bw}x{bh} px"
            if sat_w or sat_h:
                why += "; flat edge fills the last coding block, so " + " and ".join(
                    a for a, f in (("width", sat_w), ("height", sat_h)) if f) + " left uncropped"
        rep.field("video.display_size", f"{w2}x{h2}", "inferred", why, hint="--size WxH")
        return vps, hevc.rewrite_sps(sps, (w2, h2)), pps, how + f"; display size {w2}x{h2} INFERRED ({why})"


def main(src, outdir, force=False, fps=None, sample_rate=None, size=None, x265=None):
    want_fps, want_sr = fps, sample_rate
    rep = Report(src)
    os.makedirs(outdir, exist_ok=True)
    fh = open(src, "rb")
    raw = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
    buf = memoryview(raw)
    s, e = find_mdat(buf)
    if bytes(buf[s - 4:s]) != b"mdat":
        raise SystemExit("64-bit (largesize) mdat header: not supported by the spike muxer")
    vc = detect_video_codec(buf, s, e, [H264, hevc.HEVC])
    codec = vc.name if vc else None
    sri, ch_cfg, (tiled, nreg) = detect_asc(buf, s, e, vc or H264)
    tiles = [t for t in segment(buf, s, e, AacOracle(sri, ch_cfg, vc or H264)) if t[1] + t[2] <= e]
    is_slice = ((lambda x: hevc.nal_type(x) in hevc.VCL) if codec == "hevc" else (lambda x: x[0] & 31 in (1, 5)))
    # a unit with no picture slice is not a frame (e.g. parameter sets whose keyframe was cut off)
    V = [(o, n) for k, o, n in tiles if k == "V" and any(is_slice(x) for x in nals(bytes(buf[o:o + n])))]
    A = [(o, n) for k, o, n in tiles if k == "A"]
    vid = Units(buf, V)
    aud = Units(buf, A)
    unk = sum(n for k, o, n in tiles if k == "?")
    print(f"tiles: {len(vid)} {codec or 'video'} AUs, {len(aud)} audio frames, {unk} unknown bytes; "
          f"asc sri={sri} ({tiled}/{nreg} probe gaps tiled)")
    if vid:
        rep.field("video.codec", "H.265/HEVC" if codec == "hevc" else "H.264/AVC", "derived",
                  "NAL unit structure of the media data")

    if not vid and not aud:
        raise SystemExit("nothing recognizable: no H.264 access units and no AAC frames")
    vps = None
    if vid and codec == "hevc":
        vps, sps, pps, how = choose_hevc(vid, rep, force, size, x265)
        print("parameter sets:", how)
    elif vid:
        sps, pps, how = choose_parameter_sets(vid, rep, force, size)
        print("parameter sets:", how)
        open(os.path.join(outdir, "sps.bin"), "wb").write(sps)
        open(os.path.join(outdir, "pps.bin"), "wb").write(pps)

    # timing: video AUs per AAC frame => fps for each sample rate the bitstream can't separate
    if want_sr:
        if want_sr not in SR:
            raise SystemExit(f"--sample-rate must be one of {SR}")
        sri = SR.index(want_sr)
    sr_prov = None
    if want_sr:
        sr_prov = ("given", "--sample-rate")
    elif sri not in SR_TIES:
        sr_prov = ("derived", "AAC sampling-frequency family, unique")
    # the stream's own SPS may declare its frame rate (VUI timing). Regenerated SPS carry the
    # dummy encode's rate instead, so only in-band SPS count.
    vui = parse_sps(sps).get("fps") if vid and codec == "h264" and how.startswith("in-band") else None
    if want_fps:
        fps, note = want_fps, f"video {want_fps} fps (given)"
        rep.field("video.fps", fps, "given", "--fps")
    elif vui:
        fps = vui[0] / vui[1]
        note = f"video {fps:g} fps (SPS timing {vui[0]}/{vui[1]})"
        rep.field("video.fps", round(fps, 3), "derived", f"SPS VUI timing ({vui[0]}/{vui[1]}); variable-rate "
                  "streams declare a nominal rate", hint="--fps")
        if aud and not want_sr:
            si = min(SR_TIES.get(sri, [sri]), key=lambda i: abs(len(vid) / (len(aud) * 1024 / SR[i]) - fps))
            if si != sri or sri in SR_TIES:
                sri = si
                sr_prov = ("estimated", "A/V frame ratio against the SPS frame rate")
    elif vid and aud and want_sr:
        fps_est = len(vid) / (len(aud) * 1024 / SR[sri])
        fps = min(FPS, key=lambda x: abs(x - fps_est) / x)
        note = f"video {fps} fps (estimated {fps_est:.3f})"
        rep.field("video.fps", fps, "estimated", f"A/V frame ratio ({fps_est:.3f}), snapped to a standard rate",
                  hint="--fps")
    elif vid and aud:
        cands = []
        for si in SR_TIES.get(sri, [sri]):
            fps_est = len(vid) / (len(aud) * 1024 / SR[si])
            f = min(FPS, key=lambda x: abs(x - fps_est) / x)
            cands.append((abs(f - fps_est) / f, si, f, fps_est))
        _, sri, fps, fps_est = min(cands)
        note = f"video {fps} fps (estimated {fps_est:.3f})"
        rep.field("video.fps", fps, "estimated", f"A/V frame ratio ({fps_est:.3f}), snapped to a standard rate",
                  hint="--fps")
        if len(cands) > 1:
            sr_prov = ("estimated", f"A/V frame ratio chose between {[SR[c[1]] for c in cands]} Hz")
    elif vid:
        fps, note = 30, "video 30 fps GUESSED (no audio to time against; pass --fps)"
        rep.field("video.fps", 30, "guessed", "no audio to time against", hint="--fps")
    else:
        fps = None
        if want_sr:
            note = "audio-only"
        elif sri in SR_TIES:  # e.g. 44.1k vs 48k share SFB tables; nothing to time against
            tie = SR_TIES[sri]
            sri = min(tie, key=lambda i: SR[i] not in (44100, 22050, 11025))
            note = (f"audio-only: sample rate {SR[sri]} GUESSED (bitstream cannot separate "
                    f"{[SR[i] for i in tie]}; pass --sample-rate)")
            sr_prov = ("guessed", f"bitstream cannot separate {[SR[i] for i in tie]} Hz; no video to time against")
        else:
            note = "audio-only"
    # channels from the first syntax element: SCE (0) = mono, CPE (1) = stereo. Majority over many
    # frames: an encoder's first frame can lead with a FIL element (id 6).
    ids = [f[0] >> 5 for f in aud[:200] if f[0] >> 5 in (0, 1)]
    ch = 2 if ids and ids.count(1) > ids.count(0) else 1
    print(f"audio {SR[sri]} Hz, {ch} ch; {note}" if aud else note)
    if aud:
        rep.field("audio.codec", "AAC", "verified",
                  f"FFmpeg's AAC decoder: frames tile the gaps exactly ({tiled}/{nreg} probe gaps)" if nreg
                  else "FFmpeg's AAC decoder accepts the frames one after another")
        rep.field("audio.sample_rate", SR[sri], *sr_prov, hint="--sample-rate")
        rep.field("audio.channels", ch, "derived", f"first syntax element of {len(ids)} frames")
        rep.field("audio.start_delay", "1024 samples", "guessed",
                  "FFmpeg AAC encoder default; recorded only in the lost index")

    video = None
    if vid:
        fps_num, fps_den = (round(fps * 1001), 1001) if fps != int(fps) else (int(fps) * 1000, 1000)
        if fps != int(fps) and abs(fps_num / 1001 - fps) > 0.01:  # non-NTSC fractional rate, e.g. 12.5
            fps_num, fps_den = round(fps * 1000), 1000
        if vui and not want_fps:
            fps_num, fps_den = vui
        if codec == "hevc":
            spsd = hevc.parse_sps(sps)
            heads = [next(n for n in nals(au) if hevc.nal_type(n) in hevc.VCL)[:HEADER_BYTES] for au in vid]
            pres = hevc.presentation_order(heads, spsd, hevc.parse_pps(pps))
            sync = [i for i, h in enumerate(heads) if hevc.nal_type(h) in hevc.IRAP]
        else:
            spsd = parse_sps(sps)
            heads = [first_slice_header(au) for au in vid]  # one pass over the frames, headers only
            pres = presentation_order(heads, spsd)
            sync = [i for i, h in enumerate(heads) if h[0] & 31 == 5]
        rep.field("video.frame_order", "from POC", "derived", "picture order counts in slice headers")
        video = dict(codec=codec, vps=vps, sps=sps, pps=pps, w=spsd["width"], h=spsd["height"], fps_num=fps_num,
                     fps_den=fps_den, offsets=[o for o, _ in V], sizes=[n for _, n in V],
                     pres=pres, sync=sync)
    out = os.path.join(outdir, "recovered.mp4")
    last = max(o + n for o, n in V + A)
    mp4mux.write(out, raw, s - 8, last, video,
                 dict(asc=asc_bytes(sri, ch), ch=ch, sr=SR[sri], offsets=[o for o, _ in A],
                      sizes=[n for _, n in A]))
    print("wrote", out, f"({video['w']}x{video['h']}, {len(video['sync'])} keyframes)" if video else "(audio only)")
    rep.counts = dict(video_frames=len(vid), keyframes=len(video["sync"]) if video else 0,
                      audio_frames=len(aud), unknown_bytes=unk, mdat_bytes_after_last_frame=e - last)
    print(rep.render())
    rep.write_json(os.path.join(outdir, "report.json"), out)
    print("report:", os.path.join(outdir, "report.json"))
