# Related work

Tools, research and standards that address the same problem: recovering MP4/MOV video whose index
(`moov`) is missing or damaged. Descriptions of other tools come from their own documentation and are
labelled as such; none of them have been tested by this project yet. The planned benchmark
([ROADMAP.md](../ROADMAP.md), track B) is where they will be measured on equal terms.

Last reviewed: 2026-12-05.

## Open-source tools

| tool | reference file | what its documentation describes |
|---|---|---|
| [untrunc](https://github.com/anthwlock/untrunc) (anthwlock; forks of ponchio's original) | required | Rebuilds the index of a truncated file using codec configuration and muxing patterns from a healthy file from the same source. GPL-2.0. |
| [recover_mp4](https://github.com/bookkojot/mp4fixer) and related (Dmitry Vasilyev's 2011 utility and successors) | required | Extracts elementary audio/video streams using configuration from a healthy file. |
| [ntrnghia/recover-mp4](https://github.com/ntrnghia/recover-mp4) | optional | Built for Windows Snipping Tool recordings. Reads the Microsoft H.264 encoder's settings SEI to construct SPS/PPS, finds AAC boundaries by scoring candidate frame headers and partitioning gaps by dynamic programming, and re-encodes audio segments that fail to decode. |
| [basinski](https://github.com/zetlen/basinski) | optional | Repairs head-truncated files whose `moov` survived by regrowing the lost prefix. Without a reference, `divine` synthesizes candidate parameter sets with libx264 over a grid, decodes a keyframe under each, and scores the result with image statistics (edge distribution, macroblock seams, chroma, temporal coherence), optionally re-ranked by a small image classifier. Salvages AAC by wrapping gaps in synthetic ADTS headers. GPL-3.0. |
| [mp4inspect](https://github.com/repairmyvideo/mp4inspect) | n/a | Diagnosis only: box tree, what is missing, a walk of the NAL chain, and which recovery options remain. Never writes to the file. MIT. |

## Commercial tools and services

| product | documented approach |
|---|---|
| Treasured / Repair Kits (Panoramic Video; recovery service run by Aero Quartet) | Searches raw media for candidate frame boundaries, parses candidates to reject false positives, rebuilds sample indexes and writes a new container. |
| [Cinesalve](https://github.com/LucideLarp/cinesalve) (macOS, paid) | Reports exact recovery without a reference for GoPro (the camera's own codec configuration and sample sizes are in the file) and for iPhone/iPad (iOS writes a recovery index into the recording periodically). Uses a reference clip for other cameras; uses the system decoder to find compressed-audio frame boundaries. Publishes per-device results against truncated originals. |
| Grau GmbH Video Repair Tool | Device support added from healthy samples submitted by users. |
| Wondershare Repairit | Advanced repair requires a healthy sample file. |
| CleverFiles Clever Online Video Repair | Claims repair without reference files. Online service. |
| Stellar Repair for Video; Tenorshare 4DDiG File Repair; Remo Repair MOV; EaseUS Fixo; FixMP4; VidRepair; Yodot MOV Repair | Not yet reviewed. |

## Research

- **E. Altinisik and H. T. Sencar, "Automatic Generation of H.264 Parameter Sets to Recover Video
  File Fragments,"** IEEE Transactions on Information Forensics and Security, 2021
  ([arXiv:2104.14522](https://arxiv.org/abs/2104.14522)). Blind SPS/PPS generation for forensic
  fragment carving. From ~100K videos they identify 10 "core" header fields that vary in practice and
  must be right, build a prevalence-ranked dictionary of them, classify CABAC vs CAVLC from byte
  statistics, and use FFmpeg's error messages to prune the search (with the width set to one
  macroblock, a "left block unavailable" error means only the width is wrong). Average 11.3 decoding
  trials per video. Scope: one I frame of video; container, audio, frame order and timing are not
  addressed. Also found: a given phone model almost always uses one fixed SPS/PPS pair (31 models,
  21 distinct pairs).
  - **Patent application:** the same method is the subject of US 2023/0319280 A1 (application
    18/131,002, filed 2023-04-05, priority to a provisional of 2022-04-05; assignee Hamad bin Khalifa
    University). Prosecution history: final rejections mailed 2025-02-19 and 2025-11-17; after further
    examination, a notice of allowance was mailed 2026-08-10. The claims as allowed have not yet been
    reviewed here and may be narrower than the published application's. moovit does not implement
    the dictionary, entropy-mode classifier or dictionary-update method described there.
- **Defraser** (Netherlands Forensic Institute): fragment carving that decodes video fragments using a
  library of headers from previously seen videos. Described in E. Casey and R. Zoun, "Design tradeoffs
  for developing fragmented video carving tools," Digital Investigation 11 (2014).
- **G.-H. Na et al., "Frame-based recovery of corrupted video files using video codec specifications,"**
  IEEE Transactions on Image Processing 23(2), 2014. Locating frame data by start codes and NAL
  headers.
- **VISION** dataset (Shullani et al., EURASIP Journal on Information Security, 2017): native videos
  from 35 smartphones, published for source-camera identification. A possible source of real device
  headers for the device-settings work; licence terms apply.

## Forensic practice

- **SWGDE, "Fundamentals of H.264 Coded Video for Examiners"** v1.0, 2020
  ([PDF](https://www.swgde.org/wp-content/uploads/2023/11/2020-09-17-SWGDE-Fundamentals-of-H.264-Coded-Video-for-Examiners_v1.0.pdf)):
  byte-level H.264 structure (AVCC and Annex B) for examiners, including damaged and unstructured data.
- Forensic video suites that touch this problem: Amped FIVE and DVRConv (Amped Software), DVR Examiner
  (Magnet Forensics), Axon Investigate, Klennet Carver.
- Communities: SWGDE (best-practice documents), DFRWS (research conference).

## Where moovit differs

Several of the ideas above are shared: walking length-prefixed NAL chains, using a decoder as the
judge, synthesizing parameter sets, deriving frame rate from audio. What moovit adds, as far as this
review found:

- **The encoder as an executable specification.** Instead of searching a grid, moovit drives x264 with
  the settings string the original x264 left in the stream and takes the headers it produces, then
  checks only the few fields known to differ between x264 versions. (basinski also synthesizes
  candidates with libx264, but over a grid rather than from the stream's own settings.)
- **Deterministic field recovery** where the bitstream allows it: `frame_num` width read from the first
  reference frame after an IDR; exact picture height from the decoder's concealment counts.
- **AAC boundaries from the decoder alone**, with no assumptions about frame headers or sizes, and the
  AAC configuration detected rather than assumed.
- **Per-field provenance** in the recovery report: which values were given, verified, derived,
  estimated, inferred or guessed.
