# Changelog

## 0.1.0 - 2026-12-31

- Initial release.
- Streaming RIFF/WAVE and RF64 (`ds64`) parser and atomic writer preserving `data`, unknown chunks, and trailing bytes verbatim, with automatic RIFF-to-RF64 promotion above 4 GiB.
- Separate structured handling of `cue `, `labl`, `note`, and `ltxt` fields plus `bext.time_reference`, using `dwSampleOffset` for `data` cues without a playlist and preserving raw non-UTF-8 label bytes, `ltxt.wCodePage`, secondary/unknown/orphan `adtl` subchunks, and cue ID `0`.
- Subcommands: `list` (text and `--json`), `export` (`audacity`, `reaper-csv`, `csv`, `ffmetadata`, `edl` with `/1001` NTSC shorthand mapping), `import` (`audacity`, `reaper-csv` with `--csv-times`, lossless `csv`, `ffmetadata` header validation), `copy` (sample-rate rescaling, `--offset-ms`/`--offset-samples`, `--clamp`, `--replace`/`--merge`, `--normalize-chunks`), and `repair` (deterministic pad byte, NUL terminator, ID deduplication, frame sorting, and header size fixes).
- Safety defaults: refuse overwrite without `--in-place` (writes through symlinks, preserves mode) or `--force`, refuse zero-marker copy/import without `--allow-empty`, refuse out-of-bounds positions without `--clamp`, stderr write summary with `--quiet`, temp file cleanup on signals, and UTF-8-safe console output.
- Zero runtime dependencies; Python 3.10+ standard library only.
