"""Command-line interface for wavcues."""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import shlex
import signal
import stat
import struct
import subprocess
import sys
import tempfile
from dataclasses import replace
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
from .model import Marker, WavDocument
from .publish import publish_temp
from .riff import (
    ACTIVE_TEMP_FILES,
    cleanup_active_temp_files,
    current_umask,
    deduplicate_and_sort_markers,
    ensure_safe_output_path,
    parse_wav,
    write_wav_streaming,
)


def _validate_encoding(name: str | None) -> str | None:
    if name is None:
        return None
    try:
        b"x".decode(name, errors="ignore")
        return name
    except (LookupError, UnicodeError, ValueError) as exc:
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


# Framing details that a copy, import or export neither loses nor passes on.
_FRAMING_WARNINGS = ("missing NUL terminator", "missing pad byte", "trailing byte(s)")


def _emit_warnings(warnings: list[str], quiet: bool = False, *, prefix: str = "") -> None:
    if not quiet:
        for w in warnings:
            sys.stderr.write(f"wavcues: warning: {prefix}{w}\n")


def _marker_warnings(doc: WavDocument) -> list[str]:
    return [w for w in doc.warnings if not any(key in w for key in _FRAMING_WARNINGS)]


def _shorten(warnings: list[str]) -> list[str]:
    """Keep the first warning of each kind and count the others."""
    kinds: dict[str, list[str]] = {}
    for w in warnings:
        kinds.setdefault(re.sub(r"\d+", "#", w), []).append(w)
    return [
        group[0] + (f" (and {len(group) - 1} more like this, see `wavcues list`)" if group[1:] else "")
        for group in kinds.values()
    ]


def _shell_quote(path: Path) -> str:
    return subprocess.list2cmdline([str(path)]) if os.name == "nt" else shlex.quote(str(path))


def _open_wav(path: Path, label_encoding: str | None = None) -> WavDocument:
    """Parse a WAV. If only `repair` can read it, say so in the error."""
    try:
        return parse_wav(path, label_encoding=label_encoding)
    except MalformedFileError as exc:
        try:
            parse_wav(path, repair=True)
        except (WavCuesError, ValueError, OverflowError, struct.error, OSError):
            raise exc from None
        fixed = path.with_name(f"{path.stem}-repaired{path.suffix}")
        raise MalformedFileError(
            f"{exc}. This can be repaired: "
            f"wavcues repair {_shell_quote(path)} -o {_shell_quote(fixed)}"
        ) from exc


def _emit_summary(
    out_path: Path, written: int, replaced: int, dropped: int, quiet: bool
) -> None:
    if quiet:
        return
    sys.stderr.write(
        f"wavcues: wrote {written} marker(s) (replaced {replaced}, dropped {dropped}) to {out_path}\n"
    )


def _transform_markers(
    markers: list[Marker], max_frame: int, clamp: bool, *,
    scale: Fraction = Fraction(1), offset: int = 0, copying: bool = False,
) -> list[Marker]:
    """Transform every region by its absolute endpoints, including secondary ltxt."""
    def transform(frame: int) -> int:
        return round(frame * scale) + offset

    def bounded(frame: int, cue_id: int) -> int:
        if frame > 0xFFFFFFFF:
            raise MalformedFileError(f"Marker {cue_id} exceeds the 32-bit RIFF limit")
        if 0 <= frame <= max_frame:
            return frame
        if not clamp:
            raise SafetyRefusalError(
                f"Marker {cue_id} out of bounds at {frame} (target has {max_frame} frames). "
                "Pass --clamp to clip to the audio"
            )
        return min(max(frame, 0), max_frame)

    out = []
    for m in markers:
        start = bounded(transform(m.frame), m.id)

        def length_after_transform(length: int) -> int:
            return bounded(transform(m.frame + length), m.id) - start

        region = m.ltxt
        if region is not None:
            region = replace(region, length=length_after_transform(region.length))
        extras = []
        for sc in m.extra_subchunks:
            if sc.chunk_id == b"ltxt":
                length = struct.unpack_from("<I", sc.payload, 4)[0]
                new_length = struct.pack("<I", length_after_transform(length))
                sc = replace(sc, payload=sc.payload[:4] + new_length + sc.payload[8:])
            extras.append(sc)
        if copying:
            if m.fcc_chunk != "data" or m.block_start or m.chunk_start:
                raise MalformedFileError("Cannot rescale a non-linear cue address")
            m = replace(m, position=None)
        out.append(replace(m, frame=start, sample_offset=start, ltxt=region, extra_subchunks=extras))
    return out


_KEPT = "kept and may not match the new cue markers"


def _require_linear(doc: WavDocument) -> None:
    if doc.have_plst:
        raise MalformedFileError("Playlist WAVs support list only")


def _cmd_list(args: argparse.Namespace) -> int:
    enc = _validate_encoding(args.label_encoding)
    doc = _open_wav(Path(args.input), enc)
    if args.json:
        sys.stdout.write(json.dumps(doc.to_dict(), indent=2, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(_format_list_text(doc))
    _emit_warnings(doc.warnings + doc.unread("not read by wavcues"))
    return EXIT_OK


def _cmd_export(args: argparse.Namespace) -> int:
    enc = _validate_encoding(args.label_encoding)
    inp = Path(args.input)
    doc = _open_wav(inp, enc)
    _require_linear(doc)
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
        # The text already has its line ends. Windows would turn \r\n into \r\r\n.
        if isinstance(sys.stdout, io.TextIOWrapper):
            sys.stdout.reconfigure(newline="")
        sys.stdout.write(out_text)
    _emit_warnings(_shorten(_marker_warnings(doc)) + doc.unread("not exported"))
    return EXIT_OK


def _cmd_import(args: argparse.Namespace) -> int:
    inp = Path(args.input)
    markers_path = Path(args.markers)
    out_path = _resolve_output_wav(args, inp, [inp, markers_path])
    doc = _open_wav(inp)
    _require_linear(doc)
    if not markers_path.exists():
        raise UsageError(f"Markers file not found: {markers_path}")
    try:
        with markers_path.open(encoding="utf-8", newline="") as stream:
            text = stream.read()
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

    incoming = _transform_markers(incoming, doc.frame_count, args.clamp)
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

    final_markers = deduplicate_and_sort_markers(combined, orphans)
    write_wav_streaming(
        doc,
        final_markers,
        out_path,
        orphan_subchunks=orphans,
        normalize_chunks=args.normalize_chunks,
        overwrite=args.in_place or args.force,
    )
    _emit_warnings(
        _shorten(_marker_warnings(doc)) + doc.unread(_KEPT, loops=not args.merge), args.quiet
    )
    _emit_summary(out_path, len(final_markers), replaced, dropped, args.quiet)
    return EXIT_OK


def _cmd_copy(args: argparse.Namespace) -> int:
    enc = _validate_encoding(args.label_encoding)
    src_path = Path(args.source)
    tgt_path = Path(args.target)
    out_path = _resolve_output_wav(args, tgt_path, [src_path, tgt_path])

    if args.offset_ms is not None and not math.isfinite(args.offset_ms):
        raise UsageError(f"--offset-ms must be a finite number, got {args.offset_ms!r}")

    src_doc = _open_wav(src_path, enc)
    tgt_doc = _open_wav(tgt_path, enc)
    source_warnings = _shorten(_marker_warnings(src_doc)) + src_doc.unread("not copied")

    _require_linear(src_doc)
    _require_linear(tgt_doc)
    if not src_doc.markers and not args.allow_empty:
        _emit_warnings(source_warnings, args.quiet, prefix="source: ")
        raise SafetyRefusalError(
            f"Source file {src_path} contains 0 markers; pass --allow-empty to proceed"
        )

    scale = Fraction(tgt_doc.sample_rate, src_doc.sample_rate)
    offset_samples = 0
    if args.offset_samples is not None:
        offset_samples = args.offset_samples
    elif args.offset_ms is not None:
        offset_samples = int(round(Fraction(str(args.offset_ms)) * tgt_doc.sample_rate / 1000))

    transformed = _transform_markers(
        src_doc.markers, tgt_doc.frame_count, args.clamp,
        scale=scale, offset=offset_samples, copying=True,
    )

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

    final_markers = deduplicate_and_sort_markers(combined, orphans)
    write_wav_streaming(
        tgt_doc,
        final_markers,
        out_path,
        orphan_subchunks=orphans,
        normalize_chunks=args.normalize_chunks,
        overwrite=args.in_place or args.force,
    )
    _emit_warnings(source_warnings, args.quiet, prefix="source: ")
    _emit_warnings(
        _shorten(_marker_warnings(tgt_doc)) + tgt_doc.unread(_KEPT, loops=not args.merge),
        args.quiet,
        prefix="target: ",
    )
    _emit_summary(out_path, len(final_markers), replaced, dropped, args.quiet)
    return EXIT_OK


def _cmd_repair(args: argparse.Namespace) -> int:
    enc = _validate_encoding(args.label_encoding)
    inp = Path(args.input)
    out_path = _resolve_output_wav(args, inp, [inp])
    doc = parse_wav(inp, label_encoding=enc, repair=True)
    final_markers = deduplicate_and_sort_markers(doc.markers, doc.orphan_subchunks)
    write_wav_streaming(
        doc,
        final_markers,
        out_path,
        orphan_subchunks=doc.orphan_subchunks,
        normalize_chunks=args.normalize_chunks,
        overwrite=args.in_place or args.force,
    )
    _emit_warnings(_shorten(doc.warnings), args.quiet)
    _emit_summary(out_path, len(final_markers), 0, 0, args.quiet)
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wavcues",
        description=(
            "Read, write, convert, repair, and re-attach WAV cue markers and regions. "
            "Repair restores unambiguous pads, text terminators, cue order, IDs "
            "and container sizes. Ambiguous LIST boundaries are refused. "
            "Playlist files support list only."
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

    p_rep = sub.add_parser("repair", help="Repair unambiguous padding, cue metadata and container sizes")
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
    except (ValueError, OverflowError, struct.error) as exc:
        sys.stderr.write(f"wavcues: malformed input: {exc}\n")
        return MalformedFileError.exit_code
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
