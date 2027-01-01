# wavcues

Read, write, convert, repair, and re-attach markers and regions stored inside RIFF/WAVE and RF64 files without decoding audio or touching unknown chunks.

## Quick start: re-attach lost markers

You processed a WAV file and the markers are gone:

```sh
wavcues copy original.wav processed.wav -o out.wav
```

`wavcues` reads the `cue ` and `LIST/adtl` chunks from `original.wav` (using `dwSampleOffset` for `data` cues when no `plst` chunk is present), rescales sample positions and region ends by `target_sample_rate / source_sample_rate`, streams `processed.wav`'s `data` and unknown chunks byte-for-byte into a temp file, and atomically moves it to `out.wav`. Every write command prints a one-line summary to stderr (`--quiet` suppresses it).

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

001  001      V     C        01:00:00:12 01:00:00:13 01:00:00:12 01:00:00:13
 |C:ResolveColorBlue |M:Intro |D:1

002  001      V     C        01:00:01:06 01:00:01:07 01:00:01:06 01:00:01:07
 |C:ResolveColorBlue |M:Odd! |D:1

003  001      V     C        01:00:01:13 01:00:02:13 01:00:01:13 01:00:02:13
 |C:ResolveColorBlue |M:Chorus Region |D:25
```

EDL frame rounding uses round-half-to-even on exact rational arithmetic (`Fraction(time_reference + frame, sample_rate) * fps`). Common NTSC shorthands (`23.976`, `23.98`, `29.97`, `47.952`, `59.94`, `119.88`) map to their exact `/1001` rates.

## Install

Requires Python 3.10 or newer. Zero runtime dependencies (standard library only).

On macOS/Linux from a local clone (tested in a clean `HOME` on macOS):

```sh
git clone https://github.com/mislam09/wavcues.git
cd wavcues
uv tool install .
# or: pipx install .
# or with a virtual environment:
# python3 -m venv .venv && . .venv/bin/activate && pip install .
```

Run without installing using the single-file zipapp artifact (`wavcues.pyz`, built via `python3 -m zipapp src -o wavcues.pyz -m "wavcues.cli:run"`):

```sh
python3 wavcues.pyz list marked.wav
```

After release, `uvx` can run it directly from GitHub (not yet smoke-tested against the published URL):

```sh
uvx --from git+https://github.com/mislam09/wavcues wavcues list marked.wav
```

## Usage

```text
wavcues list INPUT [--json] [--label-encoding ENC]
wavcues export INPUT --to audacity|reaper-csv|csv|ffmetadata|edl [-o FILE] [--force] [--fps FPS] [--drop-frame] [--label-encoding ENC]
wavcues import INPUT --from audacity|reaper-csv|csv|ffmetadata MARKERS (-o OUT | --in-place) [--force] [--allow-empty] [--clamp] [--csv-times seconds|samples] [--replace | --merge] [--normalize-chunks] [-q]
wavcues copy SOURCE TARGET (-o OUT | --in-place) [--force] [--allow-empty] [--offset-ms MS | --offset-samples N] [--clamp] [--label-encoding ENC] [--replace | --merge] [--normalize-chunks] [-q]
wavcues repair INPUT (-o OUT | --in-place) [--force] [--label-encoding ENC] [--normalize-chunks] [-q]
```

Common workflows:

- Inspect markers as JSON (keeps `cue `, `labl`, `note`, and `ltxt` strictly separate):
  ```sh
  wavcues list recording.wav --json
  ```
- Decode non-UTF-8 legacy labels explicitly (raw bytes are otherwise preserved untouched on `copy`/`repair` and displayed escaped without `U+FFFD`; `ltxt.wCodePage` is honoured automatically):
  ```sh
  wavcues list legacy.wav --label-encoding cp932
  ```
- Copy markers from 48 kHz original to a 96 kHz processed render (frames and region ends scale exactly 2x):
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
  wavcues export marked.wav --to edl --fps 29.97 -o markers.edl
  ```
- Import markers back into a WAV while preserving `data` and all non-cue/non-`LIST/adtl` chunks byte-for-byte:
  ```sh
  wavcues import clean.wav --from audacity labels.txt -o marked.wav
  wavcues import clean.wav --from reaper-csv samples.csv --csv-times samples -o marked.wav
  ```
- Repair deterministic framing issues:
  ```sh
  wavcues repair malformed.wav -o fixed.wav
  ```
  `repair` fixes missing odd-length pad bytes when the next chunk header chain reaches the container end cleanly, truncated `LIST/adtl` sizes that unambiguously end at a valid top-level chunk chain, missing NUL terminators, duplicate cue IDs (preserving cue ID `0`), unsorted frames, and declared `RIFF`/`RF64`/`LIST` sizes, while preserving raw label bytes, secondary `labl`/`note`/`ltxt`, `file`, unknown, and orphan `adtl` subchunks. Ambiguous or severely corrupted framing is refused with exit `3`.

## Safety and exit codes

- Never overwrites an input file (including hard links and symlinks) unless `--in-place` is passed explicitly.
- `--in-place` resolves symlinks and writes through to the real file, preserving its existing permission mode.
- Refuses to overwrite an existing unrelated `-o` file unless `--force` is passed. New files inherit the process umask.
- Refuses to copy or import `0` markers unless `--allow-empty` is passed.
- Refuses out-of-bounds marker positions on both `copy` and `import` unless `--clamp` is passed; negative or over-32-bit timestamps exit `3`.
- Writes to a temporary file in the destination directory and atomically replaces the target; cleans up temp files on error, `SIGINT`, `SIGTERM`, and `SIGHUP`.
- Stops parsing at the declared container size when trailing zeros or stray bytes follow a valid RIFF/RF64 chain, and preserves those trailing bytes verbatim.
- Streams in 4 MiB blocks. Verified locally on a sparse 4 GiB+ RF64 file (`4,294,971,700` bytes output, 1.25 s, 28.1 MiB peak RSS).

Exit codes:

| Code | Meaning |
| --- | --- |
| `0` | Success |
| `1` | Unexpected I/O or runtime error |
| `2` | Invalid command-line usage or missing required option (for example `--fps` on EDL export or non-finite `--offset-ms`) |
| `3` | Malformed, truncated, empty, negative/over-32-bit timestamp, ambiguous REAPER CSV integer, missing `;FFMETADATA1` header, or unsupported container/compressed format |
| `4` | Safety refusal: overwrite refused without `--in-place`/`--force`, zero source markers without `--allow-empty`, or out-of-bounds markers without `--clamp` |

## Supported platforms and versions

- Python 3.10+ (tested on macOS arm64 Python 3.13.18 and Linux aarch64 Python 3.10; CI runs macOS, Linux, and Windows).
- RIFF/WAVE and RF64 (including `ds64` 64-bit size updates and automatic RIFF-to-RF64 promotion above 4 GiB).
- PCM, IEEE Float, `WAVE_FORMAT_EXTENSIBLE` (PCM/float), and compressed WAVs that include a `fact` chunk.

## What wavcues does not do

- Does not decode, encode, resample, or modify PCM audio samples.
- Does not synthesize or alter `smpl` loop points; it preserves the `smpl` chunk verbatim.
- Does not support importing DaVinci Resolve marker EDL files (export only).
- Does not support `BW64` containers or non-WAV containers (FLAC, MP3, M4A, AIFF, CAF), or compressed WAVs lacking a `fact` chunk.
- Has not been tested against real Sound Devices 722, Zoom, WaveLab, Pro Tools, Cubase, REAPER, Audacity, or DaVinci Resolve installations; do not assume untested vendor quirks are handled.

## Format basis

- Audacity label tracks: based on the [Audacity Manual](https://manual.audacityteam.org/man/importing_and_exporting_labels.html).
- FFmpeg `ffmetadata`: based on the [FFmpeg Formats documentation](https://ffmpeg.org/ffmpeg-formats.html#Metadata-1).
- REAPER Region/Marker Manager CSV: based on REAPER's exported 6-column CSV convention (`#,Name,Start,End,Length,Color`). The REAPER user guide does not specify the column schema.
- DaVinci Resolve marker EDL: based on published CMX 3600 marker EDL samples (reel `001`, leading space before `|C:`, blank line between events), such as the `shellshape/chapterize` README.

## Verified tool behavior (2026-12-31)

Tested on this repository's synthetic fixture `tests/fixtures/marked.wav` (48 kHz mono 16-bit PCM with 2 markers, 1 `ltxt` region with description text, `bext`, `LIST/INFO`, `smpl`, and odd-length `MYCK` chunk):

- `ffmpeg` 9.1 / `ffprobe` 9.1: `ffprobe` reads 3 chapters but drops `tags.title` on chapters 2 and 3 after chapter 1's `note`. `ffmpeg -c copy` to WAV and encoding to FLAC both output 0 chapters. `ffmetadata` output from `wavcues` is read cleanly by `ffmpeg` 9.1 / `ffprobe` 9.1.
- `wavinfo` 4.0.2: reads all 3 markers (`frame`, `label`, `note`, `length`) and `bext.time_reference` accurately, and confirms `wavcues copy` and `wavcues repair` outputs. Uses Latin-1/cp1252 by default (`info_encoding="utf-8"` decodes UTF-8 labels cleanly).
- `wavefile` 11.0.0 (Node 22.23.5): throws `TypeError: Cannot read properties of undefined (reading 'start')` on `marked.wav` and `reordered.wav`; overwrites `labl` with `note` on `non_ascii.wav`; reports empty `cues: []` on `rf64_small.wav`. Writes cue positions into `dwSampleOffset` with `dwPosition=0`, which `wavcues` reads accurately. After `wavcues repair malformed.wav -o fixed.wav`, `wavefile` reads all 3 repaired cue points cleanly with unique IDs and sorted frames.
- `wavcues` 0.1.0: preserves `data` and all non-cue/non-`LIST/adtl` chunks byte-for-byte (verified by SHA-256 via `tests/riff_walker.py`), keeps `labl`/`note`/`ltxt` strictly separate, preserves raw non-UTF-8 label bytes untouched, handles RF64 >4 GiB in streaming mode, repairs deterministic framing issues, and round-trips Audacity labels, REAPER CSV, lossless CSV, and `ffmetadata`.

Note on DAW/app testing: Audacity, REAPER, and DaVinci Resolve GUI applications were not run locally.

## License

MIT. Copyright (c) 2026 Mohammad Islam.
