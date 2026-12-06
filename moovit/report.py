"""Recovery report: every recovered value with how it was obtained.

Tags, strongest first:
  given      supplied by the user
  verified   passed the decoder check: among the candidates moovit generated, by one decoder,
             over the first few units (not a comparison with the original; METHODS.md F2)
  derived    read deterministically off the bitstream
  estimated  measured, but noisy
  inferred   heuristic plus a prior
  guessed    a default with no evidence
"""
import datetime
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys

from . import __version__

TAGS = ("given", "verified", "derived", "estimated", "inferred", "guessed")
WEAK = ("estimated", "inferred", "guessed")


def sha256(path, bufsize=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(bufsize):
            h.update(chunk)
    return h.hexdigest()


def _tool_version(cmd):
    exe = shutil.which(cmd[0])
    if not exe:
        return None
    r = subprocess.run(cmd, capture_output=True, text=True)
    out = (r.stdout or r.stderr).strip().splitlines()
    return out[0] if out else None


class Report:
    def __init__(self, src, argv=None):
        self.fields = {}
        self.counts = {}
        self.notes = []
        self.src = src
        self.argv = list(argv if argv is not None else sys.argv)

    def field(self, name, value, tag, source, hint=None):
        """Record one recovered value. hint: the option that would supply it, for weak tags."""
        assert tag in TAGS, tag
        self.fields[name] = dict(value=value, tag=tag, source=source, **({"hint": hint} if hint else {}))

    def note(self, msg):
        self.notes.append(msg)

    def to_dict(self, out=None):
        return dict(
            tool=dict(name="moovit", version=__version__, python=platform.python_version(),
                      ffmpeg=_tool_version(["ffmpeg", "-version"])),
            run=dict(time=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                     argv=self.argv),
            input=dict(path=os.path.abspath(self.src), sha256=sha256(self.src)),
            output=dict(path=os.path.abspath(out), sha256=sha256(out)) if out else None,
            counts=self.counts,
            fields=dict(self.ordered()),
            notes=self.notes,
        )

    def write_json(self, path, out=None):
        with open(path, "w") as f:
            json.dump(self.to_dict(out), f, indent=2)
            f.write("\n")

    def ordered(self):
        """Video fields first, then audio, each in the order they were recorded."""
        items = list(self.fields.items())
        return sorted(items, key=lambda kv: (not kv[0].startswith("video."), items.index(kv)))

    def render(self):
        items = self.ordered()
        if not items:
            return "recovery report: (nothing recovered)"
        wk = max(len(k) for k, _ in items)
        wv = max(len(str(f["value"])) for _, f in items)
        wt = max(len(f["tag"]) for _, f in items)
        lines = ["recovery report:"]
        for k, f in items:
            mark = "  <- check" if f["tag"] in WEAK else ""
            lines.append(f"  {k:<{wk}}  {str(f['value']):<{wv}}  {f['tag']:<{wt}}  {f['source']}{mark}")
            if f["tag"] in WEAK and f.get("hint"):
                lines.append(f"  {'':<{wk}}  {'':<{wv}}  {'':<{wt}}  if wrong: {f['hint']}")
        for n in self.notes:
            lines.append(f"  note: {n}")
        return "\n".join(lines)
