"""Command-line interface for wavcues."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from fractions import Fraction
from pathlib import Path

from . import __version__
from .errors import EXIT_ERROR, EXIT_OK, SafetyRefusalError, UsageError, WavCuesError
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
    deduplicate_and_sort_markers,
    ensure_safe_output_path,
    parse_wav,
    write_wav_streaming,
)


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


def _write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".wavcues-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
            fh.flush()
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _resolve_output_wav(
    args: argparse.Namespace, target_path: Path, input_paths: list[Path]
) -> Path:
    if args.output and args.in_place:
        raise UsageError("Cannot combine -o/--output and --in-place")
    if args.in_place:
        return target_path
    if not args.output:
        raise UsageError("Specify -o OUTPUT or --in-place")
    out_path = Path(args.output)
    ensure_safe_output_path(out_path, input_paths, in_place=False)
    return out_path


def _cmd_list(args: argparse.Namespace) -> int:
    doc = parse_wav(Path(args.input))
    if args.json:
        sys.stdout.write(json.dumps(doc.to_dict(), indent=2, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(_format_list_text(doc))
    return EXIT_OK


def _cmd_export(args: argparse.Namespace) -> int:
    inp = Path(args.input)
    doc = parse_wav(inp)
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
        ensure_safe_output_path(out_path, [inp], in_place=False)
        _write_text_atomic(out_path, out_text)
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
    text = markers_path.read_text(encoding="utf-8")

    fmt = args.from_fmt
    if fmt == "audacity":
        incoming = import_audacity(text, doc.sample_rate)
    elif fmt == "reaper-csv":
        incoming = import_reaper_csv(text, doc.sample_rate)
    elif fmt == "csv":
        incoming = import_csv(text)
    elif fmt == "ffmetadata":
        incoming = import_ffmetadata(text, doc.sample_rate)
    else:
        raise UsageError(f"Unsupported import format: {fmt}")

    markers = (doc.markers + incoming) if args.merge else incoming
    final_markers = deduplicate_and_sort_markers(markers)
    write_wav_streaming(
        doc,
        final_markers,
        out_path,
        normalize_chunks=args.normalize_chunks,
    )
    return EXIT_OK


def _cmd_copy(args: argparse.Namespace) -> int:
    src_path = Path(args.source)
    tgt_path = Path(args.target)
    out_path = _resolve_output_wav(args, tgt_path, [src_path, tgt_path])

    src_doc = parse_wav(src_path)
    tgt_doc = parse_wav(tgt_path)

    scale = Fraction(tgt_doc.sample_rate, src_doc.sample_rate)
    offset_samples = 0
    if args.offset_samples is not None:
        offset_samples = args.offset_samples
    elif args.offset_ms is not None:
        offset_samples = int(round(Fraction(str(args.offset_ms)) * tgt_doc.sample_rate / 1000))

    max_frame = tgt_doc.frame_count
    transformed: list[Marker] = []
    for m in src_doc.markers:
        new_frame = int(round(Fraction(m.frame) * scale)) + offset_samples
        new_ltxt: LtxtEntry | None = None
        if m.ltxt is not None:
            new_len = int(round(Fraction(m.ltxt.length) * scale))
            new_ltxt = LtxtEntry(
                length=new_len,
                purpose=m.ltxt.purpose,
                country=m.ltxt.country,
                language=m.ltxt.language,
                dialect=m.ltxt.dialect,
                codepage=m.ltxt.codepage,
                text=m.ltxt.text,
            )

        end_frame = new_frame + (new_ltxt.length if new_ltxt is not None else 0)
        if new_frame < 0 or new_frame > max_frame or end_frame > max_frame:
            if not args.clamp:
                raise SafetyRefusalError(
                    f"Marker {m.id} ({m.labl or ''}) shifted out of bounds: "
                    f"frame={new_frame}, end={end_frame}, target frame_count={max_frame}; "
                    f"pass --clamp to clamp within target bounds"
                )
            new_frame = max(0, min(new_frame, max_frame))
            if new_ltxt is not None:
                clamped_end = max(new_frame, min(end_frame, max_frame))
                new_ltxt.length = clamped_end - new_frame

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
            )
        )

    combined = (tgt_doc.markers + transformed) if args.merge else transformed
    final_markers = deduplicate_and_sort_markers(combined)
    write_wav_streaming(
        tgt_doc,
        final_markers,
        out_path,
        normalize_chunks=args.normalize_chunks,
    )
    return EXIT_OK


def _cmd_repair(args: argparse.Namespace) -> int:
    inp = Path(args.input)
    out_path = _resolve_output_wav(args, inp, [inp])
    doc = parse_wav(inp)
    final_markers = deduplicate_and_sort_markers(doc.markers)
    write_wav_streaming(
        doc,
        final_markers,
        out_path,
        normalize_chunks=args.normalize_chunks,
    )
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wavcues",
        description="Read, write, convert, repair, and re-attach WAV cue markers and regions.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List WAV markers, regions, and BEXT time reference")
    p_list.add_argument("input", help="Input WAV or RF64 file")
    p_list.add_argument("--json", action="store_true", help="Emit JSON output")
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
    p_exp.add_argument("--fps", help="Frame rate for Resolve EDL export (e.g. 25, 29.97, 24000/1001)")
    p_exp.add_argument("--drop-frame", action="store_true", help="Use SMPTE drop-frame timecode for EDL")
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
    p_imp.add_argument("--in-place", action="store_true", help="Atomically overwrite the input WAV")
    mode_imp = p_imp.add_mutually_exclusive_group()
    mode_imp.add_argument("--replace", action="store_true", help="Replace existing markers (default)")
    mode_imp.add_argument("--merge", action="store_true", help="Merge with existing markers")
    p_imp.add_argument("--normalize-chunks", action="store_true", help="Reorder chunks canonically")
    p_imp.set_defaults(func=_cmd_import)

    p_copy = sub.add_parser("copy", help="Copy and rescale markers from source WAV onto target WAV")
    p_copy.add_argument("source", help="Source WAV with markers")
    p_copy.add_argument("target", help="Target WAV to attach markers to")
    p_copy.add_argument("-o", "--output", help="Output WAV file path")
    p_copy.add_argument("--in-place", action="store_true", help="Atomically overwrite target WAV")
    off_grp = p_copy.add_mutually_exclusive_group()
    off_grp.add_argument("--offset-ms", type=float, help="Shift markers by offset in milliseconds")
    off_grp.add_argument("--offset-samples", type=int, help="Shift markers by offset in target samples")
    p_copy.add_argument("--clamp", action="store_true", help="Clamp out-of-bounds markers instead of failing")
    mode_copy = p_copy.add_mutually_exclusive_group()
    mode_copy.add_argument("--replace", action="store_true", help="Replace target markers (default)")
    mode_copy.add_argument("--merge", action="store_true", help="Merge with target markers")
    p_copy.add_argument("--normalize-chunks", action="store_true", help="Reorder chunks canonically")
    p_copy.set_defaults(func=_cmd_copy)

    p_rep = sub.add_parser("repair", help="Deterministically normalize cue/LIST-adtl framing and sizes")
    p_rep.add_argument("input", help="Input WAV or RF64 file")
    p_rep.add_argument("-o", "--output", help="Output WAV file path")
    p_rep.add_argument("--in-place", action="store_true", help="Atomically overwrite the input WAV")
    p_rep.add_argument("--normalize-chunks", action="store_true", help="Reorder chunks canonically")
    p_rep.set_defaults(func=_cmd_repair)

    return parser


def main(argv: list[str] | None = None) -> int:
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
        sys.stderr.write("wavcues: interrupted\n")
        return 130


if __name__ == "__main__":
    sys.exit(main())
