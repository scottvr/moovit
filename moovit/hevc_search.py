"""HEVC parameter sets for a stream that lost them.

Sources, in order:
  1. VPS/SPS/PPS carried in the stream itself;
  2. headers produced by x265 for each of its presets (identical header sets merged), with the
     picture geometry searched: height in coding-tree-block rows read from the keyframe's entry
     points (wavefront streams), exact coded size judged by libde265, which reports wrong widths and
     heights that FFmpeg's HEVC decoder decodes silently.
The winner must decode the first access units, P/B frames included, without a complaint.
"""
import hashlib
import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor

from . import hevc

PRESET_GROUPS_ORDER = ["medium", "ultrafast", "superfast", "veryfast", "faster", "fast", "slow",
                       "slower", "veryslow", "placebo"]
# psnr and ssim give the same headers as no tune; grain (SAO off) and animation give new ones
TUNES = [None, "zerolatency", "fastdecode", "grain", "animation"]
DEPTHS = [8, 10]         # bit depths; 10-bit candidates need a high-bit-depth libx265 build
REORDER_AUS = 240        # access units examined for picture reordering
MAX_CONFIRM_FAILS = 8   # keyframe-only hits that fail on later frames before a candidate is dropped
CONFIRM_AUS = 12
WORKERS = max(2, (os.cpu_count() or 2))


def nals(au):
    out, p = [], 0
    while p + 4 <= len(au):
        n = int.from_bytes(au[p:p + 4], "big")
        out.append(au[p + 4:p + 4 + n])
        p += 4 + n
    return out


def x265_headers(preset, tune, tmp, bitdepth=8):
    """VPS, SPS, PPS from a 2-frame x265 encode with this preset/tune (black box: only its output is
    used). The geometry is rewritten per candidate later."""
    out = os.path.join(tmp, f"x265_{preset}_{tune}_{bitdepth}.hevc")
    pix = "yuv420p" if bitdepth == 8 else "yuv420p10le"
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=s=1920x1080:r=30", "-frames:v", "2",
           "-pix_fmt", pix, "-c:v", "libx265", "-preset", preset]
    if tune:
        cmd += ["-tune", tune]
    cmd += ["-x265-params", "log-level=0", "-f", "hevc", out]
    if subprocess.run(cmd, capture_output=True).returncode:
        return None
    parts = [x for x in re.split(b"\x00\x00\x00\x01|\x00\x00\x01", open(out, "rb").read()) if x]
    ps = {hevc.nal_type(x): x for x in parts if hevc.nal_type(x) in (hevc.VPS, hevc.SPS, hevc.PPS)}
    if len(ps) != 3:
        return None
    return ps[hevc.VPS], ps[hevc.SPS], ps[hevc.PPS]


CACHE_DIR = os.environ.get("MOOVIT_CACHE", os.path.join(os.path.expanduser("~"), ".cache", "moovit"))


def x265_version(tmp):
    """The libx265 build FFmpeg uses, from the settings SEI of a 1-frame encode ("x265 (build N) - 4.1+…")."""
    out = os.path.join(tmp, "ver.hevc")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=s=64x64", "-frames:v", "1",
                    "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=0", "-f", "hevc", out],
                   capture_output=True)
    m = re.search(rb"x265 \(build \d+\) - [0-9A-Za-z.+-]+[0-9A-Za-z]", open(out, "rb").read()) if os.path.exists(out) else None
    return m.group(0).decode() if m else "unknown"


def candidates(tmp, log=print):
    """Distinct x265 header sets, likeliest first, each with the presets/tunes that produce it. Cached
    per libx265 build (generating them takes ~50 encodes)."""
    ver = x265_version(tmp)
    key = hashlib.sha256(json.dumps([ver, PRESET_GROUPS_ORDER, TUNES, DEPTHS]).encode()).hexdigest()[:16]
    path = os.path.join(CACHE_DIR, f"x265-headers-{key}.json")
    if ver != "unknown" and os.path.exists(path):
        try:
            d = json.load(open(path))
            return [(tuple(bytes.fromhex(x) for x in h), names) for h, names in d["sets"]], ver
        except (ValueError, KeyError):
            pass
    log(f"generating x265 header candidates for {ver} (presets x tunes; cached afterwards)...")
    seen = {}
    for depth in DEPTHS:
        for preset in PRESET_GROUPS_ORDER:
            for tune in TUNES:
                h = x265_headers(preset, tune, tmp, depth)
                if h is None or hevc.parse_sps(h[1])["bit_depth_luma"] != depth:
                    continue                    # e.g. an 8-bit-only libx265 build
                name = preset + (f"/{tune}" if tune else "") + ("" if depth == 8 else f"@{depth}bit")
                key = b"".join(h)
                if key in seen:
                    seen[key][1].append(name)
                else:
                    seen[key] = (h, [name])
    sets = list(seen.values())
    if ver != "unknown":
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            json.dump({"x265": ver, "sets": [([x.hex() for x in h], names) for h, names in sets]},
                      open(path, "w"), indent=1)
        except OSError:
            pass
    return sets, ver


def pixels(vps, sps, pps, aus, tmp):
    """Hash of the decoded pictures (FFmpeg) for these access units under these headers."""
    path = os.path.join(tmp, "px.hevc")
    open(path, "wb").write(hevc.annexb([vps, sps, pps]) + b"".join(hevc.annexb(a) for a in aus))
    r = subprocess.run(["ffmpeg", "-v", "error", "-f", "hevc", "-i", path, "-f", "rawvideo", "-"], capture_output=True)
    return hashlib.sha256(r.stdout).hexdigest() if r.stdout else None


def choose(vid, rep, res_list, tmp, size=None, log=print, x265=None):
    """Returns (vps, sps, pps, description) or raises SystemExit."""
    first = [nals(vid[i]) for i in range(min(len(vid), CONFIRM_AUS))]
    inband = {hevc.nal_type(n): n for au in first[:8] for n in au
              if hevc.nal_type(n) in (hevc.VPS, hevc.SPS, hevc.PPS)}
    vcl_first = [[n for n in au if hevc.nal_type(n) in hevc.VCL] for au in first]

    if len(inband) == 3:
        c, f = hevc.dec265_check([inband[hevc.VPS], inband[hevc.SPS], inband[hevc.PPS]], vcl_first, tmp)
        if c == 0 and f == len(first):
            rep.field("video.parameter_sets", "in-band", "derived",
                      f"VPS/SPS/PPS carried in the stream; libde265 decode check clean ({f} frames)")
            s = hevc.parse_sps(inband[hevc.SPS])
            rep.field("video.display_size", f"{s['width']}x{s['height']}", "derived", "SPS conformance window")
            return inband[hevc.VPS], inband[hevc.SPS], inband[hevc.PPS], "in-band VPS/SPS/PPS"

    irap = next((i for i, au in enumerate(vcl_first) if au and hevc.nal_type(au[0]) in hevc.IRAP), None)
    if irap is None:
        raise SystemExit("no HEVC keyframe among the first access units")
    key_au = vcl_first[irap]

    cands, ver = candidates(tmp, log)
    if x265:
        want = x265.strip().lower()
        hit = [c for c in cands if want in c[1]]
        if not hit:
            raise SystemExit(f"--x265 {x265}: not among the generated candidates "
                             f"({', '.join(n for _, ns in cands for n in ns)})")
        cands = hit + [c for c in cands if c is not hit[0]]
    # bit depth does not change slice-header syntax, so each 8-bit candidate is searched together with
    # its 10-bit sibling (same preset/tune): at every size both depths are tried
    deep = {n.split("@")[0]: (h, ns) for h, ns in cands for n in ns if "@" in n}
    first8 = [c for c in cands if "@" not in c[1][0]]
    first8 += [c for c in cands if "@" in c[1][0] and not any(n.split("@")[0] in o[1]
                                                                for o in first8 for n in c[1])]
    for (vps, sps, pps), names in first8:
        variants = [((vps, sps, pps), names)]
        sib = next((deep[n] for n in names if n in deep), None)
        if sib and sib[0] != (vps, sps, pps):
            variants.append(sib)
        S, P = hevc.parse_sps(sps), hevc.parse_pps(pps)
        mcb, ctb = S["min_cb"], S["ctb"]
        try:
            hc = hevc.idr_header_check(key_au[0], S, P)
        except (ValueError, IndexError):
            hc = None
        if P["wpp"] or P["tiles"]:
            if hc is None:
                log(f"  x265 {names[0]}: keyframe header does not parse consistently; skipped")
                continue
        rows = hc[0] + 1 if hc and P["wpp"] and not P["tiles"] else None
        if rows:
            heights = [(rows - 1) * ctb + k * mcb for k in range(ctb // mcb, 0, -1)]
        else:
            heights = sorted({-(-h // mcb) * mcb for _, h in res_list}, reverse=True)
        common_w = sorted({-(-w // mcb) * mcb for w, _ in res_list})
        sweep_w = [w for w in range(64, 8192 + 1, mcb) if w not in common_w]

        def clean(wh):
            """index of the first variant (bit depth) whose keyframe decodes cleanly, or None"""
            for i, ((v, s_, p_), _) in enumerate(variants):
                c, f = hevc.dec265_check([v, hevc.rewrite_sps(s_, wh), p_], [key_au], tmp)
                if c == 0 and f == 1:
                    return i
            return None

        def confirm(wh, i):
            (v, s_, p_), _ = variants[i]
            c, f = hevc.dec265_check([v, hevc.rewrite_sps(s_, wh), p_], vcl_first, tmp)
            return c == 0 and f == len(vcl_first)

        # stage 1, keyframe only: common sizes, then every width at every height in the row band.
        # stage 2: every keyframe hit must also decode the following frames (P/B) cleanly.
        found, rejected = [], 0
        stages = [[(w, h) for h in heights for w in common_w], [(w, h) for h in heights for w in sweep_w]]
        for stage in stages:
            with ThreadPoolExecutor(WORKERS) as ex:
                hits = [(wh, i) for wh, i in zip(stage, ex.map(clean, stage)) if i is not None]
            for wh, i in hits:
                if confirm(wh, i):
                    found.append((wh, i))
                else:
                    rejected += 1
                    if rejected >= MAX_CONFIRM_FAILS and not found:
                        break       # a wrong candidate: its keyframe hits are coincidences
            if found or rejected >= MAX_CONFIRM_FAILS:
                break
        if not found:
            log(f"  x265 {names[0]}: no geometry decodes cleanly" +
                (f" ({rejected} keyframe-only matches failed on later frames)" if rejected else ""))
            continue
        if len(found) > 1:
            log(f"  {len(found)} sizes decode cleanly: {found[:6]}")
        (cw, ch), vi = found[0]
        found = [wh for wh, _ in found]
        (vps, sps, pps), names = variants[vi]
        depth = hevc.parse_sps(sps)["bit_depth_luma"]
        f = len(vcl_first)
        # A clean decode verifies syntax, not the picture: header sets that differ only in
        # reconstruction fields (deblocking offsets, chroma QP offsets, intra smoothing) all decode
        # without complaint. Test every candidate at this size and compare the pixels they produce.
        clean = []
        for (v2, s2, p2), n2 in cands:
            if hevc.parse_sps(s2)["bit_depth_luma"] != depth:
                continue
            s2g = hevc.rewrite_sps(s2, (cw, ch))
            c, fr = hevc.dec265_check([v2, s2g, p2], vcl_first, tmp)
            if c == 0 and fr == f:
                clean.append(((v2, s2g, p2), n2, pixels(v2, s2g, p2, vcl_first, tmp)))
        # structural check over a longer stretch: the stream's own picture reordering must fit
        # within each candidate's sps_max_num_reorder_pics (zerolatency headers declare 0)
        heads = [next((x for x in nals(vid[i]) if hevc.nal_type(x) in hevc.VCL), b"")[:64]
                 for i in range(min(len(vid), REORDER_AUS))]
        excluded = []
        for h, n2, px in list(clean):
            try:
                need = hevc.observed_reorder(hevc.presentation_order(
                    heads, hevc.parse_sps(h[1]), hevc.parse_pps(h[2])))
            except (ValueError, IndexError):
                continue
            allowed = hevc.parse_sps(h[1]).get("max_num_reorder", 99)
            if need > allowed and len(clean) > 1:
                clean.remove((h, n2, px))
                excluded.append(f"{n2[0]} (stream reorders {need} pictures; its SPS allows {allowed})")
        if excluded:
            log("  excluded: " + "; ".join(excluded))
        groups = {}
        for h, n2, px in clean:
            groups.setdefault(px, []).append((h, n2))
        (vps, sps2, pps), names = clean[0][0], clean[0][1]
        rep.field("video.encoder", f"x265 ({ver}, assumed)", "inferred",
                  "no settings string in the stream; x265 preset headers decode it")
        if x265:
            rep.field("video.x265_preset", x265, "given", "--x265")
            tag = "given"
        elif len(groups) == 1:
            tag = "verified"
        else:
            tag = "inferred"
            alts = [n2[0] for px, members in groups.items() for _, n2 in members[:1]]
            log(f"  {len(clean)} header sets decode cleanly and give {len(groups)} different pictures: "
                f"{', '.join(alts)}. Using {names[0]} (most common); pass --x265 to choose.")
        others = sorted({n for _, ns, _ in clean[1:] for n in ns[:1]})
        rep.field("video.parameter_sets", "x265 preset headers", tag,
                  f"presets {', '.join(names)} (identical headers); libde265 clean over {f} frames" +
                  (f"; {len(excluded)} excluded by picture reordering" if excluded else "") +
                  ("" if len(groups) == 1 else
                   f"; {len(groups)} different pictures among clean candidates ({', '.join(others)})"),
                  hint=None if len(groups) == 1 else "--x265 PRESET[/TUNE]")
        rep.field("video.bit_depth", depth, "verified" if len(variants) > 1 else "derived",
                  "only this bit depth's headers decode the stream" if len(variants) > 1
                  else "headers of the only bit depth available")
        if rows:
            rep.field("video.ctb_rows", rows, "derived", "keyframe entry points (wavefront substreams)")
        rep.field("video.coded_size", f"{cw}x{ch}", "verified" if len(found) == 1 else "inferred",
                  f"libde265 check over {f} frames" + ("" if len(found) == 1 else f"; {len(found)} sizes consistent"),
                  hint="--size WxH")
        return vps, sps2, pps, f"x265 preset headers ({', '.join(names)}), coded {cw}x{ch}"
    raise SystemExit("no x265 preset's headers decode this stream: needs a reference, a profile, "
                     "or the (unimplemented) general HEVC parameter search")
