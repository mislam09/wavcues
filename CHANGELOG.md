# Changelog

## 0.1.0 - 2026-12-31

- Initial release.
- Streaming RIFF/WAVE and RF64 (`ds64`) parser and atomic writer preserving `data` and unknown chunks byte-for-byte.
- Separate structured handling of `cue `, `labl`, `note`, and `ltxt` fields plus `bext.time_reference`.
- Subcommands: `list` (text and `--json`), `export` (`audacity`, `reaper-csv`, `csv`, `ffmetadata`, `edl`), `import` (`audacity`, `reaper-csv`, `csv`, `ffmetadata`), `copy` (with sample-rate rescaling, `--offset-ms`/`--offset-samples`, `--clamp`, `--replace`/`--merge`, `--normalize-chunks`), and `repair` (deterministic pad byte, NUL/UTF-8, ID deduplication, frame sorting, and header size fixes).
- Zero runtime dependencies; Python 3.10+ standard library only.
