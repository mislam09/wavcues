# wavcues

Read, write, convert, repair, and re-attach markers and regions stored inside RIFF/WAVE and RF64 files without decoding audio or touching unknown chunks.

## Quick start: re-attach lost markers

You processed a WAV file and the markers are gone:

```sh
wavcues copy original.wav processed.wav -o out.wav
```

`wavcues` reads the `cue ` and `LIST/adtl` chunks from `original.wav`, rescales sample positions and region lengths by `target_sample_rate / source_sample_rate`, streams `processed.wav`'s `data` and unknown chunks byte-for-byte into a temp file, and atomically moves it to `out.wav`.

Example on the bundled synthetic fixture `tests/fixtures/marked.wav`:

```text
$ wavcues list tests/fixtures/marked.wav
File: tests/fixtures/marked.wav
Format: RIFF  48000 Hz  1 ch  16-bit  144000 frames (3.000 s)
BEXT time_reference: 172800000 samples
Markers (3):
  [1] marker frame=24000 (0.500000s)  labl='Intro'  note='First marker note'
  [2] marker frame=60000 (1.250000s)  labl='Odd!'
  [3] region frame=72000 (1.500000s)  labl='Chorus Region'  ltxt(len=48000, purpose='rgn ', text='Chorus desc')
```

EDL export anchored to `bext.time_reference=172800000` (01:00:00:00 at 48 kHz) at 25 fps:

```text
$ wavcues export tests/fixtures/marked.wav --to edl --fps 25
TITLE: MARKED
FCM: NON-DROP FRAME

001  AX       V     C        01:00:00:12 01:00:00:13 01:00:00:12 01:00:00:13
|C:ResolveColorBlue |M:Intro |D:1
002  AX       V     C        01:00:01:06 01:00:01:07 01:00:01:06 01:00:01:07
|C:ResolveColorBlue |M:Odd! |D:1
003  AX       V     C        01:00:01:13 01:00:02:13 01:00:01:13 01:00:02:13
|C:ResolveColorBlue |M:Chorus Region |D:25
```

EDL frame rounding uses round-half-to-even on exact rational arithmetic (`Fraction(time_reference + frame, sample_rate) * fps`). For example, `24000 / 48000 * 25 = 12.5` rounds to frame `12`, and `72000 / 48000 * 25 = 37.5` rounds to frame `38` (`01:00:01:13`).

## Install

Requires Python 3.10 or newer. Zero runtime dependencies (standard library only).

From a local clone (tested locally):

```sh
git clone https://github.com/mislam09/wavcues.git
cd wavcues
uv pip install .
# or: python3 -m pip install .
```

Run without installing using the single-file zipapp artifact (`wavcues.pyz`, built via `python3 -m zipapp`):

```sh
python3 wavcues.pyz list marked.wav
```

After release, `uvx` can run it directly from GitHub (not yet smoke-tested against the published URL):

```sh
uvx --from git+https://github.com/mislam09/wavcues wavcues list marked.wav
```

## Usage

```text
wavcues list INPUT [--json]
wavcues export INPUT --to audacity|reaper-csv|csv|ffmetadata|edl [-o FILE] [--fps FPS] [--drop-frame]
wavcues import INPUT --from audacity|reaper-csv|csv|ffmetadata MARKERS (-o OUT | --in-place) [--replace | --merge] [--normalize-chunks]
wavcues copy SOURCE TARGET (-o OUT | --in-place) [--offset-ms MS | --offset-samples N] [--clamp] [--replace | --merge] [--normalize-chunks]
wavcues repair INPUT (-o OUT | --in-place) [--normalize-chunks]
```

Common workflows:

- Inspect markers as JSON (keeps `cue `, `labl`, `note`, and `ltxt` strictly separate):
  ```sh
  wavcues list recording.wav --json
  ```
- Copy markers from 48 kHz original to a 96 kHz processed render (frames and region lengths scale exactly 2x):
  ```sh
  wavcues copy orig_48k.wav proc_96k.wav -o out_96k.wav
  ```
- Shift markers by +500 ms (refuses out-of-bounds positions unless `--clamp` is passed):
  ```sh
  wavcues copy orig.wav proc.wav --offset-ms 500 -o shifted.wav
  ```
- Export to Audacity labels, REAPER region/marker CSV, lossless CSV, FFmpeg `ffmetadata`, or DaVinci Resolve marker EDL:
  ```sh
  wavcues export marked.wav --to audacity -o labels.txt
  wavcues export marked.wav --to reaper-csv -o markers.csv
  wavcues export marked.wav --to csv -o markers_full.csv
  wavcues export marked.wav --to ffmetadata -o chapters.ffmeta
  wavcues export marked.wav --to edl --fps 25 -o markers.edl
  ```
- Import markers back into a WAV while preserving `data` and all non-cue/non-`LIST/adtl` chunks byte-for-byte:
  ```sh
  wavcues import clean.wav --from audacity labels.txt -o marked.wav
  ```
- Repair deterministic framing issues (missing odd-length pad bytes, missing NUL terminators, duplicate cue IDs, unsorted cue frames, wrong `RIFF`/`RF64`/`LIST` declared sizes):
  ```sh
  wavcues repair malformed.wav -o fixed.wav
  ```

## Safety and exit codes

- Never overwrites an input file unless `--in-place` is passed explicitly.
- Writes to a temporary file in the destination directory and atomically replaces the target on completion; removes the temp file on any error.
- Copies `data` and unknown chunks (`bext`, `iXML`, `smpl`, `LIST/INFO`, custom chunks) byte-for-byte in original order unless `--normalize-chunks` is passed.
- Streams in 4 MiB blocks. Verified locally on a sparse 4 GiB+ RF64 file (`4,294,971,700` bytes output, 1.25 s, 28.1 MiB peak RSS).

Exit codes:

| Code | Meaning |
| --- | --- |
| `0` | Success |
| `1` | Unexpected I/O or runtime error |
| `2` | Invalid command-line usage or missing required option (for example `--fps` on EDL export) |
| `3` | Malformed, truncated, empty, or non-WAV/RF64 input file (or malformed marker import file) |
| `4` | Safety refusal: refused to overwrite input without `--in-place`, or markers shifted out of bounds without `--clamp` |

## Supported platforms and versions

- Python 3.10+ (tested locally on Python 3.13.18 and Python 3.15.3 on macOS arm64; CI runs macOS, Linux, and Windows).
- RIFF/WAVE and RF64 (including `ds64` 64-bit size updates and automatic RIFF-to-RF64 promotion above 4 GiB).

## What wavcues does not do

- Does not decode, encode, resample, or modify PCM audio samples.
- Does not synthesize or alter `smpl` loop points; it preserves the `smpl` chunk verbatim.
- Does not support importing DaVinci Resolve marker EDL files (export only).
- Does not support non-WAV containers (FLAC, MP3, M4A, AIFF, CAF).
- Has not been tested against real Sound Devices 722, Zoom, WaveLab, Pro Tools, Cubase, Reaper, Audacity, or DaVinci Resolve installations; do not assume untested vendor quirks are handled.

## Verified tool behavior (2026-12-31)

Tested on this repository's synthetic fixture `tests/fixtures/marked.wav` (48 kHz mono 16-bit PCM with 2 markers, 1 `ltxt` region with description text, `bext`, `LIST/INFO`, `smpl`, and odd-length `MYCK` chunk):

- `ffmpeg` 9.1 / `ffprobe` 9.1: `ffprobe` reads 3 chapters but drops `tags.title` on chapters 2 and 3 after chapter 1's `note`. `ffmpeg -c copy` to WAV and encoding to FLAC both output 0 chapters.
- `wavinfo` 4.0.2: reads all 3 markers (`frame`, `label`, `note`, `length`) and `bext.time_reference` accurately, and confirms `wavcues copy` and `wavcues repair` outputs. Decodes UTF-8 `labl`/`note` bytes as Latin-1/cp1252 (`Café` becomes `CafÃ©`).
- `wavefile` 11.0.0 (Node 22.23.5): throws `TypeError: Cannot read properties of undefined (reading 'start')` on `marked.wav` and `reordered.wav`; overwrites `labl` with `note` on `non_ascii.wav`; reports empty `cues: []` on `rf64_small.wav`. After `wavcues repair malformed.wav -o fixed.wav`, `wavefile` reads all 3 repaired cue points cleanly with unique IDs and sorted frames.
- `wavcues` 0.1.0: preserves `data` and all non-cue/non-`LIST/adtl` chunks byte-for-byte (verified by SHA-256 via `tests/riff_walker.py`), keeps `labl`/`note`/`ltxt` strictly separate, handles RF64 >4 GiB in streaming mode, repairs framing/padding/ID/order issues, and round-trips Audacity labels, REAPER CSV, lossless CSV, and `ffmetadata`.

Note on DAW/app testing: format writers follow the official format specifications cited in `src/wavcues/formats.py`, and `ffmetadata` output was verified directly with `ffmpeg` 9.1 / `ffprobe` 9.1. Audacity, REAPER, and DaVinci Resolve GUI applications were not run locally.

## License

MIT. Copyright (c) 2026 Mohammad Islam.
