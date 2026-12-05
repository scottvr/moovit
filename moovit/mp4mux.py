"""Write a fresh moov whose sample tables point at the samples where they already sit in the
broken file's mdat. Output = original bytes (up to the last whole sample) + patched mdat size + moov."""
import struct


CHUNK = 16 << 20

def box(t, *parts):
    body = b"".join(parts)
    return struct.pack(">I4s", 8 + len(body), t) + body


def full(t, ver, flags, *parts):
    return box(t, struct.pack(">I", (ver << 24) | flags), *parts)


MATRIX = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)


def runs(vals):
    out = []
    for v in vals:
        if out and out[-1][1] == v:
            out[-1][0] += 1
        else:
            out.append([1, v])
    return out


def stbl(stsd, sizes, offsets, durs, ctts=None, sync=None):
    t = [stsd]
    r = runs(durs)
    t.append(full(b"stts", 0, 0, struct.pack(">I", len(r)), *[struct.pack(">II", c, d) for c, d in r]))
    if ctts is not None:
        r = runs(ctts)
        t.append(full(b"ctts", 0, 0, struct.pack(">I", len(r)), *[struct.pack(">II", c, d) for c, d in r]))
    if sync is not None:
        t.append(full(b"stss", 0, 0, struct.pack(">I", len(sync)), *[struct.pack(">I", i + 1) for i in sync]))
    t.append(full(b"stsc", 0, 0, struct.pack(">IIII", 1, 1, 1, 1)))  # one sample per chunk
    t.append(full(b"stsz", 0, 0, struct.pack(">II", 0, len(sizes)), *[struct.pack(">I", s) for s in sizes]))
    big = offsets and max(offsets) > 0xFFFFFFFF
    t.append(full(b"co64" if big else b"stco", 0, 0, struct.pack(">I", len(offsets)),
                  *[struct.pack(">Q" if big else ">I", o) for o in offsets]))
    return box(b"stbl", *t)


def trak(tid, kind, timescale, duration, movie_dur, stbl_box, w=0, h=0, media_time=0):
    tkhd = full(b"tkhd", 0, 3, struct.pack(">IIIII", 0, 0, tid, 0, movie_dur), b"\0" * 8,
                struct.pack(">hhhH", 0, 0, 0x100 if kind == "soun" else 0, 0), MATRIX,
                struct.pack(">II", w << 16, h << 16))
    elst = box(b"edts", full(b"elst", 0, 0, struct.pack(">IIiI", 1, movie_dur, media_time, 0x10000)))
    mdhd = full(b"mdhd", 0, 0, struct.pack(">IIII", 0, 0, timescale, duration), struct.pack(">HH", 0x55C4, 0))
    hdlr = full(b"hdlr", 0, 0, struct.pack(">I4s", 0, kind.encode()), b"\0" * 12, b"moovit\0")
    xmhd = full(b"vmhd", 0, 1, b"\0" * 8) if kind == "vide" else full(b"smhd", 0, 0, b"\0" * 4)
    dinf = box(b"dinf", full(b"dref", 0, 0, struct.pack(">I", 1), full(b"url ", 0, 1)))
    minf = box(b"minf", xmhd, dinf, stbl_box)
    return box(b"trak", tkhd, elst, box(b"mdia", mdhd, hdlr, minf))


def avc1(sps, pps, w, h):
    avcc = box(b"avcC", bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1]), struct.pack(">H", len(sps)), sps,
               b"\x01", struct.pack(">H", len(pps)), pps)
    entry = box(b"avc1", b"\0" * 6, struct.pack(">H", 1), b"\0" * 16, struct.pack(">HH", w, h),
                struct.pack(">II", 0x480000, 0x480000), b"\0" * 4, struct.pack(">H", 1), b"\0" * 32,
                struct.pack(">Hh", 0x18, -1), avcc)
    return full(b"stsd", 0, 0, struct.pack(">I", 1), entry)


def hvc1(vps, sps, pps, w, h):
    """HEVC sample entry with an hvcC (ISO/IEC 14496-15 8.3.3), all parameter sets in the box."""
    from .segment import unescape
    r = unescape(sps[2:])
    ptl = r[1:13]                                   # general profile/tier/level: 12 bytes
    from .hevc import parse_sps
    s = parse_sps(sps)
    arrays = b"".join(bytes([0x80 | t]) + struct.pack(">HH", 1, len(n)) + n
                      for t, n in ((32, vps), (33, sps), (34, pps)))
    hvcc = box(b"hvcC", bytes([1]) + ptl + struct.pack(">H", 0xF000) + bytes([
        0xFC, 0xFC | s["chroma_format_idc"], 0xF8 | (s["bit_depth_luma"] - 8), 0xF8 | (s["bit_depth_chroma"] - 8)])
        + struct.pack(">H", 0)
        + bytes([((s["max_sub_layers_minus1"] + 1) << 3) | (s["temporal_id_nesting"] << 2) | 3, 3]) + arrays)
    entry = box(b"hvc1", b"\0" * 6, struct.pack(">H", 1), b"\0" * 16, struct.pack(">HH", w, h),
                struct.pack(">II", 0x480000, 0x480000), b"\0" * 4, struct.pack(">H", 1), b"\0" * 32,
                struct.pack(">Hh", 0x18, -1), hvcc)
    return full(b"stsd", 0, 0, struct.pack(">I", 1), entry)


def desc(tag, payload):
    return bytes([tag, 0x80, 0x80, 0x80, len(payload)]) + payload


def mp4a(asc, ch, sr):
    dcd = desc(4, bytes([0x40, 0x15]) + b"\0\0\0" + struct.pack(">II", 0, 0) + desc(5, asc))
    esds = full(b"esds", 0, 0, desc(3, struct.pack(">HB", 1, 0) + dcd + desc(6, b"\x02")))
    entry = box(b"mp4a", b"\0" * 6, struct.pack(">H", 1), b"\0" * 8, struct.pack(">HHHH", ch, 16, 0, 0),
                struct.pack(">I", min(sr, 65535) << 16), esds)
    return full(b"stsd", 0, 0, struct.pack(">I", 1), entry)


def write(path, src_bytes, mdat_hdr_off, end, video, audio):
    """video: dict(sps, pps, w, h, fps_num, fps_den, offsets, sizes, pres, sync) or None
       audio: dict(asc, ch, sr, offsets, sizes) or None"""
    traks, movie_ts, mdur = [], 1000, 0
    if video and video["sizes"]:
        v = video
        n = len(v["sizes"])
        delay = max(i - p for i, p in enumerate(v["pres"]))
        ctts = [(p - i + delay) * v["fps_den"] for i, p in enumerate(v["pres"])]
        vdur = n * v["fps_den"]
        mdur = vdur * movie_ts // v["fps_num"]
        entry = (hvc1(v["vps"], v["sps"], v["pps"], v["w"], v["h"]) if v.get("codec") == "hevc"
                 else avc1(v["sps"], v["pps"], v["w"], v["h"]))
        st = stbl(entry, v["sizes"], v["offsets"],
                  [v["fps_den"]] * n, ctts, v["sync"])
        traks.append(trak(1, "vide", v["fps_num"], vdur + delay * v["fps_den"], mdur, st, v["w"], v["h"],
                          media_time=delay * v["fps_den"]))
    if audio and audio["sizes"]:
        a = audio
        adur = len(a["sizes"]) * 1024
        st = stbl(mp4a(a["asc"], a["ch"], a["sr"]), a["sizes"], a["offsets"], [1024] * len(a["sizes"]))
        prime = a.get("priming", 1024)  # AAC encoder delay; ffmpeg-aac 1024, fdk 2048 (unknowable blind)
        traks.append(trak(len(traks) + 1, "soun", a["sr"], adur, (adur - prime) * movie_ts // a["sr"], st,
                          media_time=prime))
        mdur = max(mdur, adur * movie_ts // a["sr"])
    mvhd = full(b"mvhd", 0, 0, struct.pack(">IIII", 0, 0, movie_ts, mdur), struct.pack(">IH", 0x10000, 0x100),
                b"\0" * 10, MATRIX, b"\0" * 24, struct.pack(">I", len(traks) + 1))
    moov = box(b"moov", mvhd, *traks)
    with open(path, "wb") as f:
        for i in range(0, end, CHUNK):  # chunked: src may be a multi-GB mapped file
            f.write(src_bytes[i:min(i + CHUNK, end)])
        # neutralize any stale moov ahead of the mdat (faststart files, interrupted rewrites):
        # players read the first moov they find, and the old one points at samples that are gone
        i = 0
        while i + 8 <= mdat_hdr_off:
            sz, typ = struct.unpack_from(">I4s", src_bytes, i)
            if sz < 8:
                break
            if typ == b"moov":
                f.seek(i + 4)
                f.write(b"free")
            i += sz
        f.seek(mdat_hdr_off)
        if end - mdat_hdr_off > 0xFFFFFFFF:
            raise NotImplementedError("needs 64-bit mdat header rewrite")
        f.write(struct.pack(">I", end - mdat_hdr_off))
        f.seek(end)
        f.write(moov)
