"""Command-line interface for wavcues."""

from __future__ import annotations

import argparse
import codecs
import json
import math
import os
import signal
import stat
import sys
import tempfile
from fractions import Fraction
from pathlib import Path

from . import __version__
from .errors import (
    EXIT_ERROR,
    EXIT_OK,
    MalformedFileError,
    SafetyRefusalError,
    UsageError,
    WavCuesError,
)
from .formats import (
    export_audacity,
    export_csv,
    export_edl,
    export_ffmetadata,
    export_reaper_csv,
    import_audacity,
    import_csv,
    import_ffmetadata,
    import_reaper_csv,
    parse_fps,
)
from .model import LtxtEntry, Marker, WavDocument
from .riff import (
    ACTIVE_TEMP_FILES,
    cleanup_active_temp_files,
    current_umask,
    deduplicate_and_sort_markers,
    ensure_safe_output_path,
    parse_wav,
    publish_temp,
    write_wav_streaming,
)


def _validate_encoding(name: str | None) -> str | None:
    if name is None:
        return None
    try:
        codecs.lookup(name)
        return name
    except LookupError as exc:
        raise UsageError(f"Unknown --label-encoding codec: {name!r}") from exc


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
            except (ValueError, OSError):
                pass


def _install_signal_handlers() -> None:
    def _handle(signum: int, _frame: object) -> None:
        cleanup_active_temp_files()
        raise SystemExit(128 + signum)

    for sig_name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle)
            except (ValueError, OSError):
                pass


def _format_list_text(doc: WavDocument) -> str:
    lines = [
        f"File: {doc.path}",
        f"Format: {doc.format}  {doc.sample_rate} Hz  {doc.channels} ch  {doc.bits_per_sample}-bit  {doc.frame_count} frames ({doc.frame_count / doc.sample_rate:.3f} s)",
    ]
    if doc.bext is not None:
        lines.append(f"BEXT time_reference: {doc.bext.time_reference} samples")
    if not doc.markers:
        lines.append("Markers: none")
    else:
        lines.append(f"Markers ({len(doc.markers)}):")
        for m in doc.markers:
            t_s = m.frame / doc.sample_rate
            kind = "region" if m.is_region else "marker"
            extra: list[str] = []
            if m.labl is not None:
                extra.append(f"labl={m.labl!r}")
            if m.note is not None:
                extra.append(f"note={m.note!r}")
            if m.ltxt is not None:
                extra.append(
                    f"ltxt(len={m.ltxt.length}, purpose={m.ltxt.purpose!r}, text={m.ltxt.text!r})"
                )
            lines.append(
                f"  [{m.id}] {kind:6s} frame={m.frame} ({t_s:.6f}s)  " + "  ".join(extra)
            )
    if doc.warnings:
        lines.append("Warnings:")
        for w in doc.warnings:
            lines.append(f"  - {w}")
    return "\n".join(lines) + "\n"


def _write_text_atomic(path: Path, content: str, *, overwrite: bool) -> None:
    target_mode: int | None = None
    if overwrite and path.exists():
        try:
            target_mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            target_mode = None
    if target_mode is None:
        target_mode = 0o666 & ~current_umask()

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".wavcues-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    ACTIVE_TEMP_FILES.add(tmp_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
            fh.flush()
        os.chmod(tmp_path, target_mode)
        publish_temp(tmp_path, path, overwrite=overwrite)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        ACTIVE_TEMP_FILES.discard(tmp_path)


def _resolve_output_wav(
    args: argparse.Namespace, target_path: Path, input_paths: list[Path]
) -> Path:
    if args.output and args.in_place:
        raise UsageError("Cannot combine -o/--output and --in-place")
    if args.in_place:
        # Resolve symlinks so --in-place writes through to the real target file.
        return target_path.resolve()
    if not args.output:
        raise UsageError("Specify -o OUTPUT or --in-place")
    out_path = Path(args.output)
    ensure_safe_output_path(out_path, input_paths, in_place=False, force=args.force)
    return out_path


def _emit_warnings(warnings: list[str], quiet: bool) -> None:
    if quiet:
        return
    for w in warnings:
        if "dwPosition" in w or "non-UTF-8" in w or "Orphan" in w or "truncated" in w:
            sys.stderr.write(f"wavcues: warning: {w}\n")


def _emit_summary(
    out_path: Path, written: int, replaced: int, dropped: int, quiet: bool
) -> None:
    if quiet:
        return
    sys.stderr.write(
        f"wavcues: wrote {written} marker(s) (replaced {replaced}, dropped {dropped}) to {out_path}\n"
    )


def _apply_bounds(
    markers: list[Marker], max_frame: int, clamp: bool
) -> list[Marker]:
    out: list[Marker] = []
    for m in markers:
        new_frame = m.frame
        new_ltxt = m.ltxt
        end_frame = new_frame + (new_ltxt.length if new_ltxt is not None else 0)
        if new_frame < 0 or new_frame > max_frame or end_frame > max_frame:
            if not clamp:
                raise SafetyRefusalError(
                    f"Marker {m.id} ({m.labl or ''}) out of bounds: "
                    f"frame={new_frame}, end={end_frame}, target frame_count={max_frame}; "
                    f"pass --clamp to clamp within target bounds"
                )
            new_frame = max(0, min(new_frame, max_frame))
            if new_ltxt is not None:
                clamped_end = max(new_frame, min(end_frame, max_frame))
                new_ltxt = LtxtEntry(
                    length=clamped_end - new_frame,
                    purpose=new_ltxt.purpose,
                    country=new_ltxt.country,
                    language=new_ltxt.language,
                    dialect=new_ltxt.dialect,
                    codepage=new_ltxt.codepage,
                    text=new_ltxt.text,
                    text_raw=new_ltxt.text_raw,
                )
        out.append(
            Marker(
                id=m.id,
                frame=new_frame,
                fcc_chunk=m.fcc_chunk,
                chunk_start=m.chunk_start,
                block_start=m.block_start,
                sample_offset=new_frame,
                labl=m.labl,
                note=m.note,
                ltxt=new_ltxt,
                labl_raw=m.labl_raw,
                note_raw=m.note_raw,
                extra_subchunks=list(m.extra_subchunks),
            )
        )
    return out


def _cmd_list(args: argparse.Namespace) -> int:
    enc = _validate_encoding(args.label_encoding)
    doc = parse_wav(Path(args.input), label_encoding=enc)
    if args.json:
        sys.stdout.write(json.dumps(doc.to_dict(), indent=2, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(_format_list_text(doc))
    return EXIT_OK


def _cmd_export(args: argparse.Namespace) -> int:
    enc = _validate_encoding(args.label_encoding)
    inp = Path(args.input)
    doc = parse_wav(inp, label_encoding=enc)
    fmt = args.to
    if fmt == "audacity":
        out_text = export_audacity(doc)
    elif fmt == "reaper-csv":
        out_text = export_reaper_csv(doc)
    elif fmt == "csv":
        out_text = export_csv(doc)
    elif fmt == "ffmetadata":
        out_text = export_ffmetadata(doc)
    elif fmt == "edl":
        if not args.fps:
            raise UsageError("--fps is required when exporting to edl")
        fps = parse_fps(args.fps)
        out_text = export_edl(doc, fps=fps, drop_frame=args.drop_frame)
    else:
        raise UsageError(f"Unsupported export format: {fmt}")

    if args.output:
        out_path = Path(args.output)
        ensure_safe_output_path(out_path, [inp], in_place=False, force=args.force)
        _write_text_atomic(out_path, out_text, overwrite=args.force)
    else:
        sys.stdout.write(out_text)
    return EXIT_OK


def _cmd_import(args: argparse.Namespace) -> int:
    inp = Path(args.input)
    markers_path = Path(args.markers)
    out_path = _resolve_output_wav(args, inp, [inp, markers_path])
    doc = parse_wav(inp)
    if not markers_path.exists():
        raise UsageError(f"Markers file not found: {markers_path}")
    try:
        text = markers_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise MalformedFileError(
            f"Markers file {markers_path} is not valid UTF-8: {exc}"
        ) from exc

    fmt = args.from_fmt
    if fmt == "audacity":
        incoming = import_audacity(text, doc.sample_rate)
    elif fmt == "reaper-csv":
        incoming = import_reaper_csv(text, doc.sample_rate, csv_times=args.csv_times)
    elif fmt == "csv":
        incoming = import_csv(text)
    elif fmt == "ffmetadata":
        incoming = import_ffmetadata(text, doc.sample_rate)
    else:
        raise UsageError(f"Unsupported import format: {fmt}")

    if not incoming and not args.allow_empty:
        raise SafetyRefusalError(
            f"Import source {markers_path} contains 0 markers; pass --allow-empty to clear markers"
        )

    incoming = _apply_bounds(incoming, doc.frame_count, clamp=args.clamp)
    if args.merge:
        replaced = 0
        dropped = 0
        orphans = doc.orphan_subchunks
        combined = doc.markers + incoming
    else:
        replaced = len(doc.markers)
        dropped = len(doc.orphan_subchunks) + sum(len(m.extra_subchunks) for m in doc.markers)
        orphans = []
        combined = incoming

    final_markers = deduplicate_and_sort_markers(combined)
    write_wav_streaming(
        doc,
        final_markers,
        out_path,
        orphan_subchunks=orphans,
        normalize_chunks=args.normalize_chunks,
        overwrite=args.in_place or args.force,
    )
    _emit_warnings(doc.warnings, args.quiet)
    _emit_summary(out_path, len(final_markers), replaced, dropped, args.quiet)
    return EXIT_OK


def _cmd_copy(args: argparse.Namespace) -> int:
    enc = _validate_encoding(args.label_encoding)
    src_path = Path(args.source)
    tgt_path = Path(args.target)
    out_path = _resolve_output_wav(args, tgt_path, [src_path, tgt_path])

    if args.offset_ms is not None and not math.isfinite(args.offset_ms):
        raise UsageError(f"--offset-ms must be a finite number, got {args.offset_ms!r}")

    src_doc = parse_wav(src_path, label_encoding=enc)
    tgt_doc = parse_wav(tgt_path, label_encoding=enc)

    if not src_doc.markers and not args.allow_empty:
        raise SafetyRefusalError(
            f"Source file {src_path} contains 0 markers; pass --allow-empty to proceed"
        )

    scale = Fraction(tgt_doc.sample_rate, src_doc.sample_rate)
    offset_samples = 0
    if args.offset_samples is not None:
        offset_samples = args.offset_samples
    elif args.offset_ms is not None:
        offset_samples = int(round(Fraction(str(args.offset_ms)) * tgt_doc.sample_rate / 1000))

    transformed: list[Marker] = []
    for m in src_doc.markers:
        new_frame = int(round(Fraction(m.frame) * scale)) + offset_samples
        new_ltxt: LtxtEntry | None = None
        if m.ltxt is not None:
            # Round region end directly so resamples do not overshoot EOF by 1 sample.
            new_end = int(round(Fraction(m.frame + m.ltxt.length) * scale)) + offset_samples
            new_len = max(0, new_end - new_frame)
            new_ltxt = LtxtEntry(
                length=new_len,
                purpose=m.ltxt.purpose,
                country=m.ltxt.country,
                language=m.ltxt.language,
                dialect=m.ltxt.dialect,
                codepage=m.ltxt.codepage,
                text=m.ltxt.text,
                text_raw=m.ltxt.text_raw,
            )
        transformed.append(
            Marker(
                id=m.id,
                frame=new_frame,
                fcc_chunk="data",
                chunk_start=0,
                block_start=0,
                sample_offset=new_frame,
                labl=m.labl,
                note=m.note,
                ltxt=new_ltxt,
                labl_raw=m.labl_raw,
                note_raw=m.note_raw,
                extra_subchunks=list(m.extra_subchunks),
            )
        )

    transformed = _apply_bounds(transformed, tgt_doc.frame_count, clamp=args.clamp)

    if args.merge:
        replaced = 0
        dropped = 0
        orphans = tgt_doc.orphan_subchunks + src_doc.orphan_subchunks
        combined = tgt_doc.markers + transformed
    else:
        replaced = len(tgt_doc.markers)
        dropped = len(tgt_doc.orphan_subchunks) + sum(
            len(m.extra_subchunks) for m in tgt_doc.markers
        )
        orphans = list(src_doc.orphan_subchunks)
        combined = transformed

    final_markers = deduplicate_and_sort_markers(combined)
    write_wav_streaming(
        tgt_doc,
        final_markers,
        out_path,
        orphan_subchunks=orphans,
        normalize_chunks=args.normalize_chunks,
        overwrite=args.in_place or args.force,
    )
    _emit_warnings(src_doc.warnings + tgt_doc.warnings, args.quiet)
    _emit_summary(out_path, len(final_markers), replaced, dropped, args.quiet)
    return EXIT_OK


def _cmd_repair(args: argparse.Namespace) -> int:
    enc = _validate_encoding(args.label_encoding)
    inp = Path(args.input)
    out_path = _resolve_output_wav(args, inp, [inp])
    doc = parse_wav(inp, label_encoding=enc, repair=True)
    final_markers = deduplicate_and_sort_markers(doc.markers)
    write_wav_streaming(
        doc,
        final_markers,
        out_path,
        orphan_subchunks=doc.orphan_subchunks,
        normalize_chunks=args.normalize_chunks,
        overwrite=args.in_place or args.force,
    )
    _emit_warnings(doc.warnings, args.quiet)
    _emit_summary(out_path, len(final_markers), 0, 0, args.quiet)
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wavcues",
        description=(
            "Read, write, convert, repair, and re-attach WAV cue markers and regions. "
            "repair fixes deterministic framing issues (odd-length pad bytes when the next "
            "chunk chain validates to EOF, truncated LIST/adtl sizes when unambiguously "
            "recoverable, missing NUL terminators, duplicate cue IDs, unsorted frames, and "
            "RIFF/RF64/LIST declared sizes) while preserving raw text bytes unless "
            "--label-encoding is passed."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List WAV markers, regions, and BEXT time reference")
    p_list.add_argument("input", help="Input WAV or RF64 file")
    p_list.add_argument("--json", action="store_true", help="Emit JSON output")
    p_list.add_argument("--label-encoding", help="Explicit fallback encoding for non-UTF-8 labels")
    p_list.set_defaults(func=_cmd_list)

    p_exp = sub.add_parser("export", help="Export markers to another format")
    p_exp.add_argument("input", help="Input WAV or RF64 file")
    p_exp.add_argument(
        "--to",
        required=True,
        choices=["audacity", "reaper-csv", "csv", "ffmetadata", "edl"],
        help="Target format",
    )
    p_exp.add_argument("-o", "--output", help="Output file path (default: stdout)")
    p_exp.add_argument("--force", action="store_true", help="Overwrite an existing -o file")
    p_exp.add_argument(
        "--fps",
        help="Frame rate for Resolve EDL export (e.g. 25, 23.976, 29.97, 59.94, 24000/1001)",
    )
    p_exp.add_argument("--drop-frame", action="store_true", help="Use SMPTE drop-frame timecode for EDL")
    p_exp.add_argument("--label-encoding", help="Explicit fallback encoding for non-UTF-8 labels")
    p_exp.set_defaults(func=_cmd_export)

    p_imp = sub.add_parser("import", help="Import markers from a text/CSV/ffmetadata file into a WAV")
    p_imp.add_argument("input", help="Input WAV or RF64 file")
    p_imp.add_argument(
        "--from",
        dest="from_fmt",
        required=True,
        choices=["audacity", "reaper-csv", "csv", "ffmetadata"],
        help="Source marker format",
    )
    p_imp.add_argument("markers", help="Marker file to import")
    p_imp.add_argument("-o", "--output", help="Output WAV file path")
    p_imp.add_argument("--in-place", action="store_true", help="Atomically overwrite the input WAV (writes through symlinks)")
    p_imp.add_argument("--force", action="store_true", help="Overwrite an existing -o file")
    p_imp.add_argument("--allow-empty", action="store_true", help="Allow importing 0 markers (clears existing markers on replace)")
    p_imp.add_argument("--clamp", action="store_true", help="Clamp out-of-bounds markers instead of failing")
    p_imp.add_argument(
        "--csv-times",
        choices=["seconds", "samples"],
        help="Unit for bare integer timestamps in REAPER CSV imports",
    )
    p_imp.add_argument("-q", "--quiet", action="store_true", help="Suppress stderr summary and warnings")
    mode_imp = p_imp.add_mutually_exclusive_group()
    mode_imp.add_argument("--replace", action="store_true", help="Replace existing markers (default)")
    mode_imp.add_argument("--merge", action="store_true", help="Merge with existing markers")
    p_imp.add_argument("--normalize-chunks", action="store_true", help="Reorder chunks canonically")
    p_imp.set_defaults(func=_cmd_import)

    p_copy = sub.add_parser("copy", help="Copy and rescale markers from source WAV onto target WAV")
    p_copy.add_argument("source", help="Source WAV with markers")
    p_copy.add_argument("target", help="Target WAV to attach markers to")
    p_copy.add_argument("-o", "--output", help="Output WAV file path")
    p_copy.add_argument("--in-place", action="store_true", help="Atomically overwrite target WAV (writes through symlinks)")
    p_copy.add_argument("--force", action="store_true", help="Overwrite an existing -o file")
    p_copy.add_argument("--allow-empty", action="store_true", help="Allow copying 0 markers from source")
    off_grp = p_copy.add_mutually_exclusive_group()
    off_grp.add_argument("--offset-ms", type=float, help="Shift markers by offset in milliseconds")
    off_grp.add_argument("--offset-samples", type=int, help="Shift markers by offset in target samples")
    p_copy.add_argument("--clamp", action="store_true", help="Clamp out-of-bounds markers instead of failing")
    p_copy.add_argument("--label-encoding", help="Explicit fallback encoding for non-UTF-8 labels")
    p_copy.add_argument("-q", "--quiet", action="store_true", help="Suppress stderr summary and warnings")
    mode_copy = p_copy.add_mutually_exclusive_group()
    mode_copy.add_argument("--replace", action="store_true", help="Replace target markers (default)")
    mode_copy.add_argument("--merge", action="store_true", help="Merge with target markers")
    p_copy.add_argument("--normalize-chunks", action="store_true", help="Reorder chunks canonically")
    p_copy.set_defaults(func=_cmd_copy)

    p_rep = sub.add_parser("repair", help="Deterministically normalize cue/LIST-adtl framing and sizes")
    p_rep.add_argument("input", help="Input WAV or RF64 file")
    p_rep.add_argument("-o", "--output", help="Output WAV file path")
    p_rep.add_argument("--in-place", action="store_true", help="Atomically overwrite the input WAV (writes through symlinks)")
    p_rep.add_argument("--force", action="store_true", help="Overwrite an existing -o file")
    p_rep.add_argument("--label-encoding", help="Explicit fallback encoding for non-UTF-8 labels")
    p_rep.add_argument("-q", "--quiet", action="store_true", help="Suppress stderr summary and warnings")
    p_rep.add_argument("--normalize-chunks", action="store_true", help="Reorder chunks canonically")
    p_rep.set_defaults(func=_cmd_repair)

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    _install_signal_handlers()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        return int(args.func(args))
    except WavCuesError as exc:
        sys.stderr.write(f"wavcues: error: {exc}\n")
        return exc.exit_code
    except PermissionError as exc:
        sys.stderr.write(f"wavcues: permission error: {exc}\n")
        return EXIT_ERROR
    except OSError as exc:
        sys.stderr.write(f"wavcues: I/O error: {exc}\n")
        return EXIT_ERROR
    except KeyboardInterrupt:
        cleanup_active_temp_files()
        sys.stderr.write("wavcues: interrupted\n")
        return 130


def run() -> None:
    """Entry point wrapper for zipapp (-m wavcues.cli:run) that propagates exit codes."""
    sys.exit(main())


if __name__ == "__main__":
    run()
