# Changelog

## 0.1.1 - 2027-01-01

- Create new outputs on filesystems without hard links, such as exFAT cards and drives. Version 0.1.0 failed there with exit 1 unless `--force` was given. A file that appears at the output path in the meantime is still never overwritten.
- Read a finished WAV back before giving it its final name. Refuse with exit 3 if a preserved pad byte would make it ambiguous. In rare cases 0.1.0 wrote such a file and then could not open it.
- End displayed and exported text at its first NUL, so labels padded to a fixed width no longer carry NULs into exports. Copy and repair still keep the original bytes.
- Read and repair `LIST/adtl` chunks from writers that never pad odd entries.
- Warn on export when undecodable labels are written as escapes.
- Keep `\r\n` line ends intact when CSV exports go to standard output on Windows.
- Document what `--in-place` and `--force` do not keep, and that streamed WAVs with unknown sizes are refused.
- Run the test suite before building a release.

## 0.1.0

- Read and write RIFF/WAVE and RF64 with streamed audio, opaque trailing bytes and ordered ds64 size entries. Promote RIFF when the output requires RF64.
- List and copy cues with separate labels, notes and region descriptions. Preserve legacy bytes, reserve orphan IDs on merge and rescale all associated region endpoints. Playlist files support inspection only.
- Import and export Audacity labels, REAPER CSV, primary marker fields in wavcues CSV and FFmpeg metadata. Export Resolve marker EDL with exact NTSC rate shorthands.
- Repair unambiguous padding, text terminators, duplicate IDs, unsorted frames and container sizes. Refuse ambiguous LIST boundaries, unsupported structures and unrepresentable timestamps.
- Publish new outputs without clobbering concurrent writes. Require explicit replacement, empty input or clipping flags. Resolve in-place symlinks and preserve POSIX modes.
- Run on Python 3.10+ with the standard library.
