# Changelog

## 0.1.0

- Read and write RIFF/WAVE and RF64 with streamed audio, opaque trailing bytes and ordered ds64 size entries. Promote RIFF when the output requires RF64.
- List and copy cues with separate labels, notes and region descriptions. Preserve legacy bytes, reserve orphan IDs on merge and rescale all associated region endpoints. Playlist files support inspection only.
- Import and export Audacity labels, REAPER CSV, primary marker fields in wavcues CSV and FFmpeg metadata. Export Resolve marker EDL with exact NTSC rate shorthands.
- Repair unambiguous padding, text terminators, duplicate IDs, unsorted frames and container sizes. Refuse ambiguous LIST boundaries, unsupported structures and unrepresentable timestamps.
- Publish new outputs without clobbering concurrent writes. Require explicit replacement, empty input or clipping flags. Resolve in-place symlinks and preserve POSIX modes.
- Run on Python 3.10+ with the standard library.
