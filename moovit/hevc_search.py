"""HEVC parameter sets for a stream that lost them.

Sources, in order:
  1. VPS/SPS/PPS carried in the stream itself;
  2. headers produced by x265 for each of its presets (identical header sets merged), with the
     picture geometry searched: height in coding-tree-block rows read from the keyframe's entry
     points (wavefront streams), exact coded size judged by libde265, which reports wrong widths and
     heights that FFmpeg's HEVC decoder decodes silently.
The winner must decode the first access units, P/B frames included, without a complaint.
"""
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor

from . import hevc

PRESET_GROUPS_ORDER = ["medium", "ultrafast", "superfast", "veryfast", "faster", "fast", "slow",
                       "slower", "veryslow", "placebo"]
# psnr and ssim give the same headers as no tune; grain (SAO off) and animation give new ones
TUNES = [None, "zerolatency", "fastdecode", "grain", "animation"]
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


def candidates(tmp):
    """Distinct x265 header sets, likeliest first, each with the presets/tunes that produce it."""
    seen = {}
    for preset in PRESET_GROUPS_ORDER:
        for tune in TUNES:
            h = x265_headers(preset, tune, tmp)
            if h is None:
                continue
            key = b"".join(h)
            if key in seen:
                seen[key][1].append(f"{preset}" + (f"/{tune}" if tune else ""))
            else:
                seen[key] = (h, [f"{preset}" + (f"/{tune}" if tune else "")])
    return list(seen.values())


def choose(vid, rep, res_list, tmp, size=None, log=print):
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

    log("generating x265 header candidates (presets x tunes)...")
    for (vps, sps, pps), names in candidates(tmp):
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
            c, f = hevc.dec265_check([vps, hevc.rewrite_sps(sps, wh), pps], [key_au], tmp)
            return c == 0 and f == 1

        def confirm(wh):
            c, f = hevc.dec265_check([vps, hevc.rewrite_sps(sps, wh), pps], vcl_first, tmp)
            return c == 0 and f == len(vcl_first)

        # stage 1, keyframe only: common sizes, then every width at every height in the row band.
        # stage 2: every keyframe hit must also decode the following frames (P/B) cleanly.
        found, rejected = [], 0
        stages = [[(w, h) for h in heights for w in common_w], [(w, h) for h in heights for w in sweep_w]]
        for stage in stages:
            with ThreadPoolExecutor(WORKERS) as ex:
                hits = [wh for wh, good in zip(stage, ex.map(clean, stage)) if good]
            for wh in hits:
                if confirm(wh):
                    found.append(wh)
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
        cw, ch = found[0]
        f = len(vcl_first)
        rep.field("video.encoder", "x265 (assumed)", "inferred",
                  "no settings string in the stream; x265 preset headers decode it")
        rep.field("video.parameter_sets", "x265 preset headers", "verified",
                  f"presets {', '.join(names)} (identical headers); libde265 clean over {f} frames")
        if rows:
            rep.field("video.ctb_rows", rows, "derived", "keyframe entry points (wavefront substreams)")
        rep.field("video.coded_size", f"{cw}x{ch}", "verified" if len(found) == 1 else "inferred",
                  f"libde265 check over {f} frames" + ("" if len(found) == 1 else f"; {len(found)} sizes consistent"),
                  hint="--size WxH")
        return vps, hevc.rewrite_sps(sps, (cw, ch)), pps, f"x265 preset headers ({', '.join(names)}), coded {cw}x{ch}"
    raise SystemExit("no x265 preset's headers decode this stream: needs a reference, a profile, "
                     "or the (unimplemented) general HEVC parameter search")
