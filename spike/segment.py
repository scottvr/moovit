"""Reference-free segmentation of a headless MP4 mdat into H.264 access units and raw AAC frames.

Spike code. Deterministic: no model, no reference file.

  video: AVCC (4-byte length-prefixed) NAL units, validated by header/slice-header sanity.
  audio: raw AAC frames (no ADTS), length found by asking libavcodec for the *shortest*
         prefix that decodes as exactly one clean frame.
"""
import struct, sys
import av

VCL = {1, 5}
OK_NAL = {1, 5, 6, 7, 8, 9, 12}


class Bits:
    def __init__(self, b):
        self.b, self.i = b, 0

    def u(self, n):
        v = 0
        for _ in range(n):
            byte = self.b[self.i >> 3] if (self.i >> 3) < len(self.b) else 0
            v = (v << 1) | ((byte >> (7 - (self.i & 7))) & 1)
            self.i += 1
        return v

    def ue(self):
        z = 0
        while self.u(1) == 0:
            z += 1
            if z > 31:
                raise ValueError("bad ue")
        return (1 << z) - 1 + self.u(z)


def unescape(b):
    return b.replace(b"\x00\x00\x03", b"\x00\x00")


def nal_at(buf, pos, end, max_len=8 << 20):
    """Return (nal_type, nal_len, first_mb) if a plausible AVCC NAL starts at pos, else None."""
    if pos + 5 > end:
        return None
    n = struct.unpack_from(">I", buf, pos)[0]
    if n < 2 or n > max_len or pos + 4 + n > end:
        return None
    h = buf[pos + 4]
    if h & 0x80:
        return None
    t, ref = h & 31, (h >> 5) & 3
    if t not in OK_NAL:
        return None
    if t == 5 and ref == 0:
        return None
    if t in (6, 9, 12) and ref != 0:
        return None
    if buf[pos + 4 + n - 1] == 0 and t != 12:  # rbsp_stop_one_bit => last byte non-zero
        return None
    first_mb = None
    if t in VCL:
        try:
            bs = Bits(unescape(bytes(buf[pos + 5:pos + 5 + 16])))
            first_mb = bs.ue()
            st = bs.ue()
            pps = bs.ue()
        except ValueError:
            return None
        if st > 9 or pps > 255 or (t == 5 and st % 5 != 2):
            return None
    elif t == 6:
        if buf[pos + 5] not in (0, 1, 4, 5, 6, 0x2F, 0x89):
            return None
    return t, n, first_mb


def au_start(buf, pos, end):
    r = nal_at(buf, pos, end)
    return r is not None and (r[0] not in VCL or r[2] == 0)


def take_au(buf, pos, end):
    """Consume one access unit starting at pos. Returns end offset."""
    seen_vcl = False
    while True:
        r = nal_at(buf, pos, end)
        if r is None:
            return pos
        t, n, fmb = r
        if seen_vcl and (t not in VCL or fmb == 0):
            return pos  # next AU begins
        if t in VCL:
            seen_vcl = True
        pos += 4 + n
        if not seen_vcl:
            continue


def asc_bytes(sri, ch, aot=2):
    return ((aot << 11) | (sri << 7) | (ch << 3)).to_bytes(2, "big")


class AacOracle:
    def __init__(self, sri=4, ch=2):
        self.c = av.CodecContext.create("aac", "r")
        self.c.extradata = asc_bytes(sri, ch)
        self.c.open()

    def clean(self, b):
        try:
            return len(self.c.decode(av.Packet(b))) == 1
        except Exception:
            return False

    def frame_len(self, buf, pos, limit, lo=4, hi=6144):
        """Shortest L in [lo, hi] with buf[pos:pos+L] a clean single frame (monotone => bisect)."""
        # Accepted lengths form a window [true, true+k): over-long prefixes decode as one frame
        # until the tail itself becomes a second frame. Step up in strides, then bisect down.
        hi = min(hi, limit - pos)
        # 1) cheapest, and covers narrow windows: does the frame end exactly at the next video AU?
        q = pos + lo
        while q < pos + hi and not au_start(buf, q, limit):
            q += 1
        if q < pos + hi and self.clean(bytes(buf[pos:q])) and not self.clean(bytes(buf[pos:q - 1])):
            return q - pos
        # 2) stride + bisect; 3) exhaustive if the window was narrower than the stride
        r = self._stride(buf, pos, lo, hi, 24)
        return r if r is not None else self._stride(buf, pos, lo, hi, 1)

    def _stride(self, buf, pos, lo, hi, step):
        L = lo
        while L <= hi and not self.clean(bytes(buf[pos:pos + L])):
            lo = L + 1
            L += step
        if L > hi:
            if hi >= lo and self.clean(bytes(buf[pos:pos + hi])):
                L = hi
            else:
                return None
        hi = L
        while lo < hi:
            mid = (lo + hi) // 2
            if self.clean(bytes(buf[pos:pos + mid])):
                hi = mid
            else:
                lo = mid + 1
        return lo


def audio_regions(buf, start, end, want=40):
    """Video-only walk: the non-video gaps between access units, before any audio config is known."""
    regs, pos, end = [], start, min(end, len(buf))
    while pos < end and len(regs) < want:
        if au_start(buf, pos, end):
            e = take_au(buf, pos, end)
            if e > pos:
                pos = e
                continue
        q = pos + 1
        while q < end and not au_start(buf, q, end):
            q += 1
        if q < end:
            regs.append((pos, q))
        pos = q
    return regs


def detect_asc(buf, start, end):
    """Pick the AudioSpecificConfig that exactly tiles the most audio gaps. Configs sharing SFB
    tables (44.1k/48k, ...) tie here; the A/V timing ratio has to break that tie."""
    regs = audio_regions(buf, start, end)
    best = None
    for sri in range(3, 12):
        for ch in (1, 2):
            o = AacOracle(sri, ch)
            tiled = 0
            for a, b in regs:
                p = a
                while p < b:
                    L = o.frame_len(buf, p, b)
                    if L is None:
                        break
                    p += L
                tiled += p == b
            if best is None or tiled > best[0]:
                best = (tiled, sri, ch)
    return best[1], best[2], (best[0], len(regs))


def find_mdat(buf):
    i = 0
    while i + 8 <= len(buf):
        sz, typ = struct.unpack_from(">I4s", buf, i)
        hdr = 8
        if sz == 1:
            sz = struct.unpack_from(">Q", buf, i + 8)[0]
            hdr = 16
        if typ == b"mdat":
            return i + hdr, min(len(buf), i + sz) if sz else len(buf)
        if sz < 8:
            break
        i += sz
    raise SystemExit("no mdat header found (raw-scan fallback not implemented in spike)")


def segment(buf, start, end, oracle):
    """Yield (kind, offset, size) tiles. kind in {'V','A','?'}."""
    end = min(end, len(buf))
    pos = start
    while pos < end:
        if au_start(buf, pos, end):
            e = take_au(buf, pos, end)
            if e > pos:
                yield "V", pos, e - pos
                pos = e
                continue
        L = oracle.frame_len(buf, pos, end)
        if L is not None:
            yield "A", pos, L
            pos += L
            continue
        # resync: skip to next plausible AU start
        q = pos + 1
        while q < end and not au_start(buf, q, end):
            q += 1
        yield "?", pos, q - pos
        pos = q


if __name__ == "__main__":
    buf = memoryview(open(sys.argv[1], "rb").read())
    s, e = find_mdat(buf)
    for k, o, n in segment(buf, s, e, AacOracle()):
        print(k, o, n)
