"""padtest.py HEALTHY.mp4 [SEED]: insert zero runs and free boxes between packets, cut at 60%,
and check every packet is still found at its shifted offset."""
import random, struct, subprocess, sys
from moovit.segment import find_mdat, segment, AacOracle, detect_asc

src = sys.argv[1]
random.seed(int(sys.argv[2]) if len(sys.argv) > 2 else 7)
full = open(src, "rb").read()
out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "packet=stream_index,size,pos", "-of", "csv=p=0", src],
                     capture_output=True, text=True).stdout.split()
pk = sorted((int(p), int(sz), "V" if si == "0" else "A") for si, sz, p in (l.split(",")[:3] for l in out))
inserts = {}
for i in random.sample(range(5, len(pk) // 2), 12):
    kind = random.choice(["zeros", "free", "zeros_small"])
    inserts[pk[i][0]] = (b"\0" * random.choice([16, 512, 4096]) if kind == "zeros" else
                         b"\0" * random.randint(1, 7) if kind == "zeros_small" else
                         struct.pack(">I4s", 264, b"free") + b"\0" * 256)
buf, truth, shift, last = bytearray(), {}, 0, 0
for p, sz, k in pk:
    if p in inserts:
        buf += full[last:p] + inserts[p]
        shift += len(inserts[p])
        last = p
    truth[p + shift] = (k, sz)
buf += full[last:]
s, e = find_mdat(full)
cut = s + int((e - s) * 0.6) + shift
buf = memoryview(bytes(buf[:cut]))
sri, ch, _ = detect_asc(buf, s, cut)
got = {o: (k, n) for k, o, n in segment(buf, s, cut, AacOracle(sri, ch))}
exp = {p: v for p, v in truth.items() if p + v[1] <= cut}
hit = sum(got.get(p) == v for p, v in exp.items())
print(f"{src}: {len(inserts)} paddings ({sorted(len(x) for x in inserts.values())} bytes); exact {hit}/{len(exp)}")
