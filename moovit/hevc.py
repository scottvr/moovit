"""Minimal HEVC (H.265) syntax for recovery: NAL validation, the SPS/PPS fields needed for
geometry and picture order, an SPS geometry rewriter, POC-based presentation order, and a strict
decode check through libde265's dec265 (FFmpeg's HEVC decoder is silent on wrong geometry).

Syntax per ITU-T H.265: NAL header 7.3.1.2, profile_tier_level 7.3.3, SPS 7.3.2.2, PPS 7.3.2.3,
slice segment header 7.3.6.1, picture order count 8.3.1.
"""
import os
import re
import shutil
import struct
import subprocess
import tempfile

from .segment import Bits, Codec, unescape
from .h264 import BitW, escape

VPS, SPS, PPS, AUD, EOS, EOB, FD, SEI_PREFIX, SEI_SUFFIX = 32, 33, 34, 35, 36, 37, 38, 39, 40
VCL = set(range(0, 10)) | set(range(16, 22))
IRAP = set(range(16, 24))
IDR = {19, 20}
RASL_RADL = {6, 7, 8, 9}
SEI_TYPES = {0, 1, 4, 5, 6, 129, 132, 137, 144, 147}
OK_NAL = VCL | {VPS, SPS, PPS, AUD, EOS, EOB, FD, SEI_PREFIX, SEI_SUFFIX}
AU_STARTERS = {VPS, SPS, PPS, AUD, SEI_PREFIX}


def nal_type(nal):
    return (nal[0] >> 1) & 63


def nal_at(buf, pos, end, max_len=32 << 20):
    """(nal_type, nal_len, first_slice_flag or None) if a plausible length-prefixed HEVC NAL unit
    starts at pos, else None."""
    if pos + 7 > end:
        return None
    n = struct.unpack_from(">I", buf, pos)[0]
    if n < 3 or n > max_len or pos + 4 + n > end:
        return None
    h0, h1 = buf[pos + 4], buf[pos + 5]
    if h0 & 0x80:                                   # forbidden_zero_bit
        return None
    t = (h0 >> 1) & 63
    layer = ((h0 & 1) << 5) | (h1 >> 3)
    tid1 = h1 & 7
    if t not in OK_NAL or layer != 0 or tid1 == 0:
        return None
    if (t in IRAP or t in (VPS, SPS, EOS, EOB)) and tid1 != 1:
        return None
    if buf[pos + 4 + n - 1] == 0 and t != FD:       # rbsp_stop_one_bit => last byte non-zero
        return None
    first = None
    if t in VCL:
        try:
            bs = Bits(unescape(bytes(buf[pos + 6:pos + 6 + 8])))
            first = bs.u(1)
            if t in IRAP:
                bs.u(1)                             # no_output_of_prior_pics_flag
            if bs.ue() > 63:                        # slice_pic_parameter_set_id
                return None
        except ValueError:
            return None
    elif t in (SEI_PREFIX, SEI_SUFFIX):
        if buf[pos + 6] not in SEI_TYPES:
            return None
    return t, n, first


def starts_au(t, first):
    return t in AU_STARTERS or (t in VCL and first == 1)


HEVC = None  # set below, after nal_at


# ---------------------------------------------------------------- parameter sets

def _ptl(bs, w, max_sub):
    """profile_tier_level(1, max_sub): copy from bs to w (w may be None)."""
    def cp(n):
        v = bs.u(n)
        if w is not None:
            w.u(n, v)
        return v
    for n in (8, 32, 32, 16, 8):                   # general: space/tier/idc, compat, 48 constraint bits, level
        cp(n)
    pres = [(cp(1), cp(1)) for _ in range(max_sub)]
    if max_sub > 0:
        for _ in range(max_sub, 8):
            cp(2)
    for prof, lev in pres:
        if prof:
            for n in (8, 32, 32, 16):
                cp(n)
        if lev:
            cp(8)


def parse_sps(nal):
    """Fields of an HEVC SPS NAL unit (with its 2-byte header) up to the coding-block sizes."""
    bs = Bits(unescape(nal[2:]))
    s = {}
    bs.u(4)
    s["max_sub_layers_minus1"] = bs.u(3)
    s["temporal_id_nesting"] = bs.u(1)
    _ptl(bs, None, s["max_sub_layers_minus1"])
    bs.ue()
    s["chroma_format_idc"] = bs.ue()
    s["sep_colour"] = bs.u(1) if s["chroma_format_idc"] == 3 else 0
    s["coded_width"], s["coded_height"] = bs.ue(), bs.ue()
    cl = cr = ct = cb = 0
    if bs.u(1):
        cl, cr, ct, cb = bs.ue(), bs.ue(), bs.ue(), bs.ue()
    sub_w = 2 if s["chroma_format_idc"] in (1, 2) else 1
    sub_h = 2 if s["chroma_format_idc"] == 1 else 1
    s["width"] = s["coded_width"] - sub_w * (cl + cr)
    s["height"] = s["coded_height"] - sub_h * (ct + cb)
    s["bit_depth_luma"] = bs.ue() + 8
    s["bit_depth_chroma"] = bs.ue() + 8
    s["log2_poc"] = bs.ue() + 4
    ordering = bs.u(1)
    for _ in range(0 if ordering else s["max_sub_layers_minus1"], s["max_sub_layers_minus1"] + 1):
        s["max_dec_pic_buffering"] = bs.ue() + 1
        s["max_num_reorder"] = bs.ue()
        bs.ue()
    s["min_cb"] = 1 << (bs.ue() + 3)
    s["ctb"] = s["min_cb"] << bs.ue()
    bs.ue(); bs.ue(); bs.ue(); bs.ue()              # transform block sizes, hierarchy depths
    s["scaling_list"] = bs.u(1)
    if s["scaling_list"] and bs.u(1):
        return s                                    # explicit scaling lists: stop here (sao unknown)
    s["amp"] = bs.u(1)
    s["sao"] = bs.u(1)
    return s


def rewrite_sps(nal, size):
    """Re-serialize an HEVC SPS with a new display size (w, h): coded size rounded up to the minimum
    coding block, the remainder as a bottom/right conformance window. Every other bit is copied."""
    r = unescape(nal[2:])
    bs, w = Bits(r), BitW()
    w.u(4, bs.u(4))
    max_sub = bs.u(3); w.u(3, max_sub)
    w.u(1, bs.u(1))
    _ptl(bs, w, max_sub)
    w.ue(bs.ue())
    cf = bs.ue(); w.ue(cf)
    if cf == 3:
        w.u(1, bs.u(1))
    bs.ue(); bs.ue()
    if bs.u(1):
        bs.ue(); bs.ue(); bs.ue(); bs.ue()
    # the min CB size comes later in the SPS: parse it from the original first
    mcb = parse_sps(nal)["min_cb"]
    dw, dh = size
    cw, ch = -(-dw // mcb) * mcb, -(-dh // mcb) * mcb
    sub_w = 2 if cf in (1, 2) else 1
    sub_h = 2 if cf == 1 else 1
    w.ue(cw); w.ue(ch)
    if (cw - dw) or (ch - dh):
        w.u(1, 1)
        w.ue(0); w.ue((cw - dw) // sub_w); w.ue(0); w.ue((ch - dh) // sub_h)
    else:
        w.u(1, 0)
    # copy the rest bit for bit, up to (not including) the rbsp stop bit
    total = len(r) * 8
    while total and not (r[(total - 1) >> 3] >> (7 - ((total - 1) & 7))) & 1:
        total -= 1
    total -= 1
    while bs.i < total:
        w.u(1, bs.u(1))
    return nal[:2] + escape(w.rbsp())


def parse_pps(nal):
    bs = Bits(unescape(nal[2:]))
    bs.ue(); bs.ue()
    p = {"dependent_slices": bs.u(1), "output_flag_present": bs.u(1), "extra_bits": bs.u(3)}
    bs.u(1); bs.u(1)                                # sign_data_hiding, cabac_init_present
    bs.ue(); bs.ue()                                # num_ref_idx_l0/l1_default_active_minus1
    p["init_qp"] = 26 + _se(bs)
    bs.u(1); bs.u(1)                                # constrained_intra_pred, transform_skip_enabled
    if bs.u(1):                                     # cu_qp_delta_enabled
        bs.ue()
    _se(bs); _se(bs)                                # cb/cr qp offsets
    p["slice_chroma_qp_offsets"] = bs.u(1)
    bs.u(1); bs.u(1); bs.u(1)                       # weighted_pred, weighted_bipred, transquant_bypass
    p["tiles"], p["wpp"] = bs.u(1), bs.u(1)
    if p["tiles"]:
        cols, rows = bs.ue(), bs.ue()
        if not bs.u(1):                             # uniform_spacing
            for _ in range(cols + rows):
                bs.ue()
        bs.u(1)
    p["loop_filter_across_slices"] = bs.u(1)
    p["deblock_override"] = p["deblock_disabled"] = 0
    if bs.u(1):                                     # deblocking_filter_control_present
        p["deblock_override"] = bs.u(1)
        p["deblock_disabled"] = bs.u(1)
        if not p["deblock_disabled"]:
            _se(bs); _se(bs)
    p["header_ext"] = None
    if not bs.u(1):                                 # pps_scaling_list_data_present (else: stop)
        bs.u(1)                                     # lists_modification_present
        bs.ue()                                     # log2_parallel_merge_level_minus2
        p["header_ext"] = bs.u(1)                   # slice_segment_header_extension_present
    return p


def _se(bs):
    k = bs.ue()
    return (k + 1) // 2 if k & 1 else -(k // 2)


def idr_entry_points(nal, sps, pps):
    """num_entry_point_offsets from the first slice segment of an IDR picture, or None if the stream
    uses neither wavefronts nor tiles or the header does not parse consistently. With wavefronts and
    one slice per picture this is the picture height in coding-tree-block rows, minus one."""
    r = idr_header_check(nal, sps, pps)
    return r[0] if r else None


def idr_header_check(nal, sps, pps):
    """Parse an IDR slice segment header under candidate SPS/PPS through the entry points and the
    byte alignment. Returns (num_entry_points, offsets) if the parse is self-consistent: entry-point
    offsets fit inside the NAL unit and byte_alignment() reads 1 followed by zeros. Wrong parameter
    sets almost never satisfy both, so this rejects them without decoding."""
    if not (pps["wpp"] or pps["tiles"]):
        return None
    bs = Bits(unescape(nal[2:2 + 4096]))
    bs.u(1)                                         # first_slice_segment_in_pic_flag
    bs.u(1)                                         # no_output_of_prior_pics_flag (IRAP)
    bs.ue()
    bs.u(pps["extra_bits"])
    if bs.ue() != 2:                                # slice_type must be I
        return None
    if pps["output_flag_present"]:
        bs.u(1)
    if sps["sep_colour"]:
        bs.u(2)
    if nal_type(nal) not in IDR:                    # CRA/BLA: POC lsb and short-term RPS follow
        return None
    sao_l = sao_c = 0
    if sps.get("sao"):
        sao_l = bs.u(1)
        if sps["chroma_format_idc"]:
            sao_c = bs.u(1)
    _se(bs)                                         # slice_qp_delta
    if pps["slice_chroma_qp_offsets"]:
        _se(bs); _se(bs)
    disabled = pps["deblock_disabled"]
    if pps["deblock_override"] and bs.u(1):
        disabled = bs.u(1)
        if not disabled:
            _se(bs); _se(bs)
    if pps["loop_filter_across_slices"] and (sao_l or sao_c or not disabled):
        bs.u(1)
    n = bs.ue()
    offsets = []
    if n:
        if n > 1024:
            return None
        ln = bs.ue() + 1
        if ln > 32:
            return None
        offsets = [bs.u(ln) + 1 for _ in range(n)]
        if sum(offsets) >= len(nal):
            return None
    if pps.get("header_ext"):
        for _ in range(bs.ue()):
            bs.u(8)
    if bs.u(1) != 1:                                # alignment_bit_equal_to_one
        return None
    while bs.i % 8:
        if bs.u(1):                                 # alignment_bit_equal_to_zero
            return None
    return n, offsets


# ---------------------------------------------------------------- picture order

def slice_poc_lsb(nal, sps, pps):
    """pic_order_cnt_lsb from the first slice segment of a picture (None for IDR)."""
    t = nal_type(nal)
    if t in IDR:
        return None
    bs = Bits(unescape(nal[2:48]))
    bs.u(1)                                         # first_slice_segment_in_pic_flag (1 here)
    if t in IRAP:
        bs.u(1)
    bs.ue()                                         # slice_pic_parameter_set_id
    bs.u(pps["extra_bits"])
    bs.ue()                                         # slice_type
    if pps["output_flag_present"]:
        bs.u(1)
    if sps["sep_colour"]:
        bs.u(2)
    return bs.u(sps["log2_poc"])


def presentation_order(first_slices, sps, pps):
    """Decode index -> presentation index, per H.265 8.3.1. first_slices: the first slice NAL unit
    (at least its first ~48 bytes) of each picture, in decode order."""
    maxl = 1 << sps["log2_poc"]
    keys, period, prev_lsb, prev_msb = [], -1, 0, 0
    for i, nal in enumerate(first_slices):
        t, tid = nal_type(nal), (nal[1] & 7) - 1
        lsb = slice_poc_lsb(nal, sps, pps)
        if t in IDR or (t in IRAP and t != 21) or (t == 21 and i == 0):
            period += 1                              # IRAP with NoRaslOutputFlag: POC msb restarts
            msb = 0
            lsb = lsb or 0
        else:
            if lsb < prev_lsb and prev_lsb - lsb >= maxl // 2:
                msb = prev_msb + maxl
            elif lsb > prev_lsb and lsb - prev_lsb > maxl // 2:
                msb = prev_msb - maxl
            else:
                msb = prev_msb
        sub_layer_non_ref = t <= 14 and t % 2 == 0
        if tid == 0 and t not in RASL_RADL and not sub_layer_non_ref:
            prev_lsb, prev_msb = lsb, msb
        keys.append((period, msb + lsb))
    order = sorted(range(len(keys)), key=lambda i: keys[i])
    pres = [0] * len(keys)
    for p, i in enumerate(order):
        pres[i] = p
    return pres


def observed_reorder(pres):
    """The largest number of pictures that precede a picture in decode order and follow it in output
    order: a lower bound for sps_max_num_reorder_pics (H.265 7.4.3.2.1)."""
    best = 0
    for i, p in enumerate(pres):
        best = max(best, sum(1 for q in pres[:i] if q > p))
    return best


# ---------------------------------------------------------------- strict decode check

DEC265 = shutil.which("dec265")


def annexb(nals_):
    return b"".join(b"\x00\x00\x00\x01" + n for n in nals_)


def dec265_check(param_nals, aus_nals, tmp):
    """Decode parameter sets + access units with libde265. Returns (complaints, frames_decoded).
    libde265 checks substream ends and CTB bounds that FFmpeg's decoder does not."""
    if not DEC265:
        raise SystemExit("HEVC recovery needs libde265's dec265 on PATH (e.g. `port install libde265`)")
    fd, path = tempfile.mkstemp(suffix=".hevc", dir=tmp)   # unique: checks may run in parallel
    with os.fdopen(fd, "wb") as f:
        f.write(annexb(param_nals) + b"".join(annexb(a) for a in aus_nals))
    r = subprocess.run([DEC265, "-q", path], capture_output=True, text=True)
    os.unlink(path)
    out = (r.stdout + r.stderr).splitlines()
    m = [re.search(r"nFrames decoded: (\d+)", l) for l in out]
    frames = next((int(x.group(1)) for x in m if x), 0)
    complaints = sum(1 for l in out if "WARNING" in l or "error" in l.lower()) + (r.returncode != 0)
    return complaints, frames


HEVC = Codec("hevc", nal_at, starts_au, VCL)
