"""Minimal H.264 syntax: SPS fields needed for POC, PPS parse/rewrite, slice-header POC lsb."""
from .segment import Bits, unescape

HIGH = {100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135}


class BitW:
    def __init__(self):
        self.bits = []

    def u(self, n, v):
        self.bits += [(v >> (n - 1 - i)) & 1 for i in range(n)]

    def ue(self, v):
        v += 1
        n = v.bit_length()
        self.u(n - 1, 0)
        self.u(n, v)

    def se(self, v):
        self.ue(2 * v - 1 if v > 0 else -2 * v)

    def rbsp(self):
        self.bits.append(1)
        while len(self.bits) % 8:
            self.bits.append(0)
        return bytes(int("".join(map(str, self.bits[i:i + 8])), 2) for i in range(0, len(self.bits), 8))


def escape(rbsp):
    out, zeros = bytearray(), 0
    for b in rbsp:
        if zeros >= 2 and b <= 3:
            out.append(3)
            zeros = 0
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


def se(bs):
    k = bs.ue()
    return (k + 1) // 2 if k & 1 else -(k // 2)


def parse_sps(nal):
    bs = Bits(unescape(nal[1:]))
    s = {"profile": bs.u(8)}
    bs.u(16)
    bs.ue()
    s["sep_colour"] = 0
    if s["profile"] in HIGH:
        cf = bs.ue()
        if cf == 3:
            s["sep_colour"] = bs.u(1)
        bs.ue(); bs.ue(); bs.u(1)
        if bs.u(1):
            raise NotImplementedError("SPS scaling matrices")
    s["log2_fn"] = bs.ue() + 4
    s["poc_type"] = bs.ue()
    if s["poc_type"] == 0:
        s["log2_poc"] = bs.ue() + 4
    elif s["poc_type"] == 1:
        raise NotImplementedError("poc_type 1")
    bs.ue(); bs.u(1)
    wmb, hmu = bs.ue() + 1, bs.ue() + 1
    s["frame_mbs_only"] = bs.u(1)
    if not s["frame_mbs_only"]:
        bs.u(1)
    bs.u(1)
    cl = cr = ct = cb = 0
    if bs.u(1):
        cl, cr, ct, cb = bs.ue(), bs.ue(), bs.ue(), bs.ue()
    hmb = hmu * (2 - s["frame_mbs_only"])
    s["width"] = wmb * 16 - 2 * (cl + cr)
    s["height"] = hmb * 16 - 2 * (2 - s["frame_mbs_only"]) * (ct + cb)
    try:
        s.update(_vui_timing(bs))
    except (IndexError, ValueError):
        pass  # truncated or unusual VUI: timing simply unknown
    return s


def _vui_timing(bs):
    """VUI (H.264 Annex E.1.1) up to timing_info. Returns {"fps": (time_scale, 2*num_units)} when
    the encoder declared a frame rate; frame-coded streams tick twice per frame."""
    if not bs.u(1):                      # vui_parameters_present_flag
        return {}
    if bs.u(1) and bs.u(8) == 255:       # aspect_ratio_info_present, aspect_ratio_idc == Extended_SAR
        bs.u(16); bs.u(16)
    if bs.u(1):                          # overscan_info_present
        bs.u(1)
    if bs.u(1):                          # video_signal_type_present
        bs.u(3); bs.u(1)
        if bs.u(1):                      # colour_description_present
            bs.u(8); bs.u(8); bs.u(8)
    if bs.u(1):                          # chroma_loc_info_present
        bs.ue(); bs.ue()
    if not bs.u(1):                      # timing_info_present
        return {}
    nu, ts = bs.u(32), bs.u(32)
    return {"fps": (ts, 2 * nu)} if nu and ts else {}


def _stop_bit(r):
    total = len(r) * 8
    while total and not (r[(total - 1) >> 3] >> (7 - ((total - 1) & 7))) & 1:
        total -= 1
    return total - 1


def rewrite_sps(nal, log2_fn=None, poc_type=None, log2_poc=None, size=None):
    """Re-serialize an SPS, optionally changing the frame_num / POC field widths and the picture
    size (pixels; MB grid + bottom/right crop). Every other field, VUI included, is copied bit for
    bit. Progressive (frame_mbs_only) streams only when changing size."""
    r = unescape(nal[1:])
    bs, w = Bits(r), BitW()
    profile = bs.u(8)
    w.u(8, profile); w.u(16, bs.u(16)); w.ue(bs.ue())
    if profile in HIGH:
        cf = bs.ue(); w.ue(cf)
        if cf == 3:
            w.u(1, bs.u(1))
        w.ue(bs.ue()); w.ue(bs.ue()); w.u(1, bs.u(1))
        if bs.u(1):
            raise NotImplementedError("SPS scaling matrices")
        w.u(1, 0)
    fn = bs.ue() + 4
    w.ue((log2_fn or fn) - 4)
    old = bs.ue()
    old_lp = bs.ue() + 4 if old == 0 else None
    if old == 1:
        raise NotImplementedError("poc_type 1")
    pt, lp = (old, old_lp) if poc_type is None else (poc_type, log2_poc)
    w.ue(pt)
    if pt == 0:
        w.ue(lp - 4)
    w.ue(bs.ue()); w.u(1, bs.u(1))           # max_num_ref_frames, gaps_allowed
    wmb, hmu = bs.ue() + 1, bs.ue() + 1
    fmo = bs.u(1)
    mbaff = 0 if fmo else bs.u(1)
    d8 = bs.u(1)
    crop = [bs.ue() for _ in range(4)] if bs.u(1) else None
    if size:
        if not fmo:
            raise NotImplementedError("resize of interlaced SPS")
        pw, ph = size
        wmb, hmu = (pw + 15) // 16, (ph + 15) // 16
        crop = [0, (wmb * 16 - pw) // 2, 0, (hmu * 16 - ph) // 2]
        crop = crop if any(crop) else None
    w.ue(wmb - 1); w.ue(hmu - 1); w.u(1, fmo)
    if not fmo:
        w.u(1, mbaff)
    w.u(1, d8)
    w.u(1, 1 if crop else 0)
    if crop:
        for c in crop:
            w.ue(c)
    stop = _stop_bit(r)
    while bs.i < stop:
        w.u(1, bs.u(1))
    return nal[:1] + escape(w.rbsp())


def frame_num_bits(slices, sep_colour=0):
    """Width of frame_num, read straight off the bitstream: the first reference picture after the
    first IDR has frame_num == 1, so the field is 0...01 and its length is the run of zeros + 1."""
    seen_idr = False
    for nal in slices:
        t, ref = nal[0] & 31, nal[0] >> 5
        if t == 5:
            seen_idr = True
            continue
        if seen_idr and t == 1 and ref:
            bs = Bits(unescape(nal[1:40]))
            bs.ue(); bs.ue(); bs.ue()
            if sep_colour:
                bs.u(2)
            z = 0
            while bs.u(1) == 0:
                z += 1
                if z > 16:
                    return None
            return z + 1
    return None


def rewrite_pps_qp(nal, init_qp):
    """Re-serialize a PPS with a different pic_init_qp (x264 sets it from crf/qp)."""
    r = unescape(nal[1:])
    bs = Bits(r)
    total = len(r) * 8
    while total and not (r[(total - 1) >> 3] >> (7 - ((total - 1) & 7))) & 1:
        total -= 1
    total -= 1  # position of rbsp_stop_one_bit
    w = BitW()
    for _ in range(2):
        w.ue(bs.ue())
    w.u(2, bs.u(2))
    if bs.ue() != 0:
        raise NotImplementedError("slice groups")
    w.ue(0)
    w.ue(bs.ue()); w.ue(bs.ue())
    w.u(3, bs.u(3))
    se(bs)
    w.se(init_qp - 26)
    w.se(se(bs)); w.se(se(bs))
    w.u(3, bs.u(3))
    if bs.i < total:
        t8, sm = bs.u(1), bs.u(1)
        if sm:
            raise NotImplementedError("PPS scaling matrices")
        w.u(1, t8); w.u(1, 0); w.se(se(bs))
    return nal[:1] + escape(w.rbsp())


def slice_poc_info(nal, sps):
    """(is_idr, poc_lsb or None) from the first slice NAL of an AU."""
    bs = Bits(unescape(nal[1:40]))
    bs.ue(); bs.ue(); bs.ue()
    if sps["sep_colour"]:
        bs.u(2)
    bs.u(sps["log2_fn"])
    if not sps["frame_mbs_only"] and bs.u(1):
        bs.u(1)
    idr = (nal[0] & 31) == 5
    if idr:
        bs.ue()
    return idr, (bs.u(sps["log2_poc"]) if sps["poc_type"] == 0 else None)


def presentation_order(aus_first_slice, sps):
    """Map decode index -> presentation index using POC (type 0) or decode order (type 2)."""
    keys, period, prev_lsb, msb = [], -1, 0, 0
    maxl = 1 << sps.get("log2_poc", 4)
    for i, nal in enumerate(aus_first_slice):
        idr, lsb = slice_poc_info(nal, sps)
        if lsb is None:
            keys.append((0, i))
            continue
        if idr:
            period, prev_lsb, msb = period + 1, 0, 0
        pic_msb = msb
        if lsb < prev_lsb and prev_lsb - lsb >= maxl // 2:
            pic_msb = msb + maxl
        elif lsb > prev_lsb and lsb - prev_lsb > maxl // 2:
            pic_msb = msb - maxl
        if nal[0] >> 5:  # only reference pictures update prevPicOrderCntMsb/Lsb (8.2.1.1)
            msb, prev_lsb = pic_msb, lsb
        keys.append((period, pic_msb + lsb))
    order = sorted(range(len(keys)), key=lambda i: keys[i])
    pres = [0] * len(keys)
    for p, i in enumerate(order):
        pres[i] = p
    return pres
