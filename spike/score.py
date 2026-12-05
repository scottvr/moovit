"""score.py HEALTHY.mp4 [CUT_FRACTION]: truncate+strip moov, segment blind, compare to ffprobe truth."""
import subprocess, sys, time
sys.path.insert(0, __file__.rsplit("/", 1)[0])
from segment import find_mdat, segment, AacOracle, detect_asc

src = sys.argv[1]
cut = float(sys.argv[2]) if len(sys.argv) > 2 else 0.7
full = open(src, "rb").read()
out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "packet=stream_index,pos,size",
                      "-of", "csv=p=0", src], capture_output=True, text=True).stdout.split()
truth = {}
for line in out:
    si, size, pos = line.split(",")[:3]
    truth[int(pos)] = ("V" if si == "0" else "A", int(size))
s, e = find_mdat(full)
cut_at = s + int((e - s) * cut)
buf = memoryview(full[:cut_at])          # simulated crash: no moov, cut mid-mdat
t = time.time()
sri, ch, k = detect_asc(buf, s, cut_at); print("asc", sri, ch, k)
tiles = list(segment(buf, s, cut_at, AacOracle(sri, ch)))
dt = time.time() - t
exp = {p: v for p, v in truth.items() if p + v[1] <= cut_at}
got = {o: (k, n) for k, o, n in tiles if o + n <= cut_at}
hit = sum(1 for p, v in exp.items() if got.get(p) == v)
fp = sum(1 for p, v in got.items() if exp.get(p) != v)
unk = sum(n for k, o, n in tiles if k == "?")
print(f"{src}: cut {cut_at} bytes, {len(exp)} true packets, exact={hit} ({hit/len(exp):.4%}), "
      f"wrong/extra={fp}, unknown bytes={unk}, {dt:.1f}s")
for p, v in sorted(exp.items()):
    if got.get(p) != v:
        print("  first miss at", p, "truth", v, "got", got.get(p)); break
