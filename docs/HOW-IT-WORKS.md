# How moovit works

This explains, in plain terms, what is left in a broken MP4, how moovit uses it, and where the limits
are. None of the individual facts are secret: they come from the published H.264, HEVC, AAC and MP4
specifications and from how common encoders behave. They are collected here so anyone can judge what
recovery is possible, whichever tool they use. Test evidence for the claims is in
[FINDINGS.md](../FINDINGS.md); the exact procedures are specified in [METHODS.md](METHODS.md).

## 1. What a "broken MP4" is

An MP4 file is a series of boxes. Two matter here:

- **`mdat`**: the media data. Every compressed video frame and audio frame, packed one after another.
- **`moov`**: the index. Where each frame starts, how big it is, when to show it, and the codec
  settings needed to decode it.

Most recorders and many downloaders write the `moov` **last**, after all the media. If the recording
crashes, the battery dies or the download stops early, the `mdat` is mostly intact but the `moov` was
never written. Players refuse the file: the frames are there, but nothing says where they are or how to
decode them.

A file that is still being written looks the same: until the recorder finishes, the `mdat`'s size
field holds 0, which the MP4 standard reads as "runs to the end of the file". moovit treats a copy of
such a file like any other truncated one.

(Files written with `-movflags +faststart` put the `moov` first. Truncating those loses frames from the
end, not the index, and most players cope.)

## 2. What survives in the bytes

Even with no index, the `mdat` is far from random:

- **Video frames are length-prefixed.** In MP4, each H.264/HEVC frame is a sequence of units, each
  starting with a 4-byte length and a 1-byte header whose bits must follow strict rules. A wrong guess
  at a frame start almost never produces a believable length *and* header *and* a chain of further
  units that lands exactly on the next frame.
- **Audio frames have no sync marker** in MP4 (unlike `.aac` files, which use ADTS headers). But each
  AAC frame ends with an end marker, and a decoder given too few bytes runs out before reaching it.
  moovit takes the shortest run of bytes that FFmpeg's AAC decoder accepts as one whole frame. That
  this is always the real frame is an observation, not a rule of the AAC standard: it held for every
  frame in testing (several encoders, a one-hour file), but another encoder or decoder could behave
  differently. METHODS.md B3 gives the details.
- **Many encoders leave notes.** x264 writes its complete settings as a text string inside the
  first frame. x265 writes one too, but when FFmpeg puts x265 video into an MP4 the string goes into
  the index, and is lost with it. Some streams also carry the codec headers (H.264 SPS/PPS, HEVC
  VPS/SPS/PPS) inline.
- **Counters and checks are built into the codecs.** Frame numbers count up by exactly one per
  reference frame, picture order counts follow the group-of-pictures pattern, and a correctly
  configured decoder consumes each slice exactly to its last bit. These act like implicit checksums: a
  wrong setting usually shows up as decode errors. Not always: FFmpeg's decoder does not check every
  one of these rules (a picture height that is too small can decode without complaint), so moovit adds
  its own checks where the decoder is silent.

## 3. Finding the frames

moovit walks the `mdat` from the start. At each position it asks:

1. Does a video frame start here? (Length prefixes and unit headers chain to a believable end.)
2. Otherwise, does an audio frame start here? (The shortest length the AAC decoder accepts as one
   frame.)
3. Otherwise, is this padding? (Runs of zero bytes, or `free`/`skip`/`wide` boxes, which some
   cameras insert.)

Weak calls, such as a very small audio frame or one that starts with a zero byte, are only accepted if
something believable follows them. The audio configuration (AAC profile, sample-rate family, channel
count) is found by trying each candidate and keeping the one that makes the most audio frames fit
exactly between the video frames.

In testing, every frame of a one-hour file (236,734 packets, including tens of thousands of tiny
silent audio frames) was found at its exact byte offset.

## 4. Where the codec settings come from

To decode H.264, a player needs the SPS and PPS headers, normally stored in the lost `moov`. moovit
gets them from the best available source, in this order:

1. **In the stream itself**, if the encoder or muxer put them there.
2. **From the encoder's own notes.** x264 records its full settings in the first frame. moovit feeds
   those settings to an x264 encoder and takes the headers it produces. Resolution is not in those notes;
   it is found by decoding the first keyframe at candidate sizes and checking which width makes the
   decoded blocks fill whole rows.
3. **From a short search.** Headers have only a handful of fields that vary between encoder versions
   (for example the bit widths of two counters). Old x264 builds chose differently from new ones, so
   moovit reads one width straight off the bitstream and tries the few possible values of the other,
   keeping the combination that decodes cleanly.

**HEVC** (H.265) works the same way with one difference: FFmpeg-made x265 files carry no settings
notes in the stream. Instead, moovit asks x265 itself what headers each of its presets and tunes
produces (at 8 and 10 bits), discards those whose rules contradict the first keyframe, reads the
picture height in block rows straight from that keyframe, and finds the exact size by decoding with
libde265, a decoder that reports the errors FFmpeg's HEVC decoder stays silent about. Finally every
candidate that decodes cleanly at that size is compared by the pictures it produces (see the next
section for why).

Planned sources (see [ROADMAP.md](../ROADMAP.md)): a healthy reference file (like untrunc), a shared
database of known device settings, and a decoder-checked search ranked by a learned model for
encoders that leave no notes.

Then the frames are put in display order (from the picture order counts in each frame) and a new
`moov` is written. The original bytes are left in place.

## 5. What cannot be recovered, and why

Some information existed **only** in the lost index. No tool can recover it from the media, and the
report says so instead of hiding it:

- **Variable frame rate.** Screen recorders and phones often vary the time between frames. Those
  per-frame times lived in the index. moovit recovers such files at a constant rate.
- **Frame rate without audio.** With audio, the ratio of video to audio frames gives the frame rate.
  Streams that carry their own SPS often declare a nominal rate in it. Otherwise video-only files
  have nothing to time against; the rate is a guess unless you supply `--fps`.
- **30 vs 29.97 fps on short clips.** They differ by one frame every 33 seconds, too little to tell
  apart in a short clip.
- **44.1 vs 48 kHz audio without video.** Both use identical AAC tables. With video, the A/V ratio
  separates them; audio-only files need `--sample-rate`.
- **Audio start delay.** Encoders prepend a short delay to the audio (1024 samples for FFmpeg's encoder,
  other values for others). It is recorded only in the index; moovit assumes FFmpeg's value.
- **Display crop.** Video is coded in 16-pixel blocks, so a 1080-line picture is coded as 1088 lines
  and cropped. x264 fills the extra lines by repeating the last real one, which is sometimes visible
  and sometimes not. When the repeated block ends inside the last block row, moovit crops there. When
  a flat edge (a black background, say) fills the whole last block row, the true edge cannot be seen,
  and moovit crops nothing rather than cut off real picture. Either way the size is labelled
  inferred, and `--size` sets it.
- **Some encoder settings that only change the picture.** A decoder checks the *syntax* of every
  frame, but some header settings (for example how strongly the deblocking filter smooths block edges)
  change only the resulting pixels, never the syntax. x265's `animation` tune differs from its default
  in exactly such a setting: both decode cleanly, and only one gives the original picture. moovit
  compares the pictures every clean candidate produces; when they differ, the headers are reported as
  `inferred` with the alternatives listed, and `--x265` picks one. Telling them apart without being
  told needs a judgement of which picture looks like the original, which is future work.
- **Frames cut off at the end.** The last partial frame of a truncated file is gone.

A tool that claims to recover these exactly without outside information is guessing.

## 6. Reading the recovery report

Every recovered value is tagged with how it was obtained:

| tag | meaning | example |
|---|---|---|
| `given` | you supplied it | `--fps 60` |
| `verified` | it passed the decoder check, among the candidates moovit tried | resolution |
| `derived` | read directly off the bitstream | counter widths, channel count |
| `estimated` | measured, but noisy | fps from the A/V frame ratio |
| `inferred` | heuristic plus a prior | display crop |
| `guessed` | default, no evidence | fps of a video-only file |

`verified` is the strongest tag moovit assigns on its own (only `given` ranks higher), but it has limits: only
the candidates moovit generated were tried, one decoder did the checking (and decoders do not check
everything), and only the first few frames were decoded. For HEVC headers it also means every
candidate that decodes cleanly gives the same picture; a clean decode alone only shows the syntax is
right. METHODS.md F2 lists what each verified field covers.

This is different from comparing the result with the original file, frame by frame. That needs the
original, so it happens only in testing; FINDINGS.md reports those results.

If a recovery looks wrong (wrong speed, audio drift, black bars, smeared or blocky picture), the `estimated`, `inferred` and
`guessed` values are where to look, and the matching command-line option is how to correct them.

moovit prints this report after every recovery and writes it to `report.json` next to the output,
together with SHA-256 hashes of the input and output and the versions of the tools used, so a result
can be checked and reproduced.

## 7. What different encoders and devices leave behind

What can be recovered blind depends on what the encoder left in the stream. Entries marked
**tested** have been recovered in testing and compared with the original; the rest are what is
expected and still needs checking with real files.
Contributions of `moovit scan` output from healthy clips are welcome.

### Software encoders

| encoder | leaves behind | status |
|---|---|---|
| x264 (any front end: FFmpeg, HandBrake, OBS, x264 CLI) | full settings string in the first frame | **tested**, builds from 2012 to 2024; a 2010 build recovers and decodes cleanly, not yet compared with its original |
| x265 via FFmpeg into MP4 (FFmpeg, HandBrake) | nothing: the settings string goes into the `moov` and is lost with it. Its preset and tune defaults still reproduce the headers. | **tested** (x265 4.1 and 4.2, 8- and 10-bit); recovered by preset search |
| x265 CLI raw output | full settings string in the first frame | expected |
| Microsoft Media Foundation H.264 encoder (Windows Snipping Tool, Game Bar, Clipchamp, …) | settings SEI with resolution, entropy mode and reference count (CAVLC variant) | reported by [ntrnghia/recover-mp4](https://github.com/ntrnghia/recover-mp4) |
| AV1 encoders (libaom, SVT-AV1, rav1e) | codec configuration repeated in the stream at keyframes | expected |
| VP9 (libvpx) | frame size in every frame header | expected |
| Xvid, DivX, FFmpeg `mpeg4` (MPEG-4 Part 2) | version string (`XviD…`, `DivX…`, `Lavc…`) | expected; mostly in AVI files |
| OpenH264 (WebRTC, Firefox) | unknown | to check |
| commercial broadcast encoders (MainConcept, Elemental, …) | unknown | to check |

### Hardware encoders and devices

Hardware encoders (phones, cameras, GPU encoders such as NVENC and VideoToolbox) generally write no
settings string. Other landmarks may exist:

| landmark | where it is expected | status |
|---|---|---|
| H.264/HEVC headers repeated before every keyframe | IP cameras, dashcams, security recorders (built for streaming) | handled when present; which consumer devices do this is to check |
| codec configuration and per-sample sizes written ahead of the media | GoPro (H.264 and HEVC modes) | reported by [Cinesalve](https://github.com/LucideLarp/cinesalve) |
| a complete recovery index written into the recording every few seconds | iPhone, iPad (iOS) | reported by Cinesalve; to check with our own clips |
| per-sample sizes written ahead of the media | BlackVue dashcams | reported by Cinesalve |
| telemetry tracks interleaved with the video (GPMF) | GoPro | expected; extra landmarks for the frame walker |
| flight/telemetry data track | DJI drones | expected; format to check |
| vendor boxes before the `mdat` (`uuid`, XMP, profile boxes) | some cameras | to check per vendor |
| fixed settings per recording mode | all hardware encoders | the basis of the planned device-settings database |

The last row matters most. A hardware encoder has a small number of recording modes, and its headers
are a fixed function of the mode. Even with no landmark, a decoder-checked search over the few fields
that vary is small, and one healthy clip per device mode settles it for everyone with that device.
