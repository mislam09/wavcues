"""Streaming RIFF/WAVE and RF64 parser and atomic chunk-preserving writer.

PCM audio (`data`) and unknown chunks (`bext`, `iXML`, `smpl`, `LIST/INFO`,
custom chunks) are streamed directly between files in fixed-size blocks and
never decoded or loaded into RAM.
"""

from __future__ import annotations

import os
import struct
import tempfile
from collections import defaultdict, deque
from pathlib import Path
from typing import BinaryIO

from .errors import MalformedFileError, SafetyRefusalError
from .model import BextInfo, ChunkSpan, LtxtEntry, Marker, WavDocument

STREAM_BLOCK_SIZE = 4 * 1024 * 1024  # 4 MiB streaming buffer
RIFF_MAX_SIZE = 0xFFFFFFFF
_KNOWN_ADTL_SUBCHUNKS = {b"labl", b"note", b"ltxt", b"file"}


def _decode_cstr(raw: bytes, label: str, warnings: list[str]) -> str:
    """Decode a RIFF string subchunk payload (after its fixed header)."""
    if not raw:
        return ""
    if raw.endswith(b"\x00"):
        trimmed = raw[:-1]
    else:
        warnings.append(f"{label} missing NUL terminator")
        trimmed = raw
    # Strip any trailing extra NULs from fixed-width padding.
    trimmed = trimmed.rstrip(b"\x00")
    try:
        return trimmed.decode("utf-8")
    except UnicodeDecodeError:
        warnings.append(f"{label} contains non-UTF-8 bytes; decoded as cp1252")
        return trimmed.decode("cp1252", errors="replace")


def _decode_fixed_ascii(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()


def _parse_bext(payload: bytes) -> BextInfo | None:
    # EBU Tech 3285: time_reference (u64 LE) starts at offset 338 (8 bytes).
    if len(payload) < 346:
        return None
    time_ref = struct.unpack_from("<Q", payload, 338)[0]
    return BextInfo(
        time_reference=time_ref,
        description=_decode_fixed_ascii(payload[0:256]),
        originator=_decode_fixed_ascii(payload[256:288]),
        origination_date=_decode_fixed_ascii(payload[320:330]),
        origination_time=_decode_fixed_ascii(payload[330:338]),
    )


def _parse_cue_chunk(payload: bytes, warnings: list[str]) -> list[Marker]:
    if len(payload) < 4:
        raise MalformedFileError("Truncated `cue ` chunk (shorter than 4 bytes)")
    count = struct.unpack_from("<I", payload, 0)[0]
    expected = 4 + count * 24
    if expected > len(payload):
        raise MalformedFileError(
            f"`cue ` chunk declares {count} points ({expected} bytes) but chunk is {len(payload)} bytes"
        )
    if expected < len(payload):
        warnings.append(f"`cue ` chunk has {len(payload) - expected} trailing bytes")
    markers: list[Marker] = []
    for i in range(count):
        off = 4 + i * 24
        cue_id, position, fcc, chunk_start, block_start, sample_offset = struct.unpack_from(
            "<II4sIII", payload, off
        )
        markers.append(
            Marker(
                id=cue_id,
                frame=position,
                fcc_chunk=fcc.decode("ascii", errors="replace"),
                chunk_start=chunk_start,
                block_start=block_start,
                sample_offset=sample_offset,
            )
        )
    return markers


def _parse_adtl_subchunks(
    payload: bytes, warnings: list[str]
) -> tuple[
    dict[int, deque[str]],
    dict[int, deque[str]],
    dict[int, deque[LtxtEntry]],
]:
    """Parse subchunks inside a LIST/adtl payload (including the leading b'adtl')."""
    labels: dict[int, deque[str]] = defaultdict(deque)
    notes: dict[int, deque[str]] = defaultdict(deque)
    ltxts: dict[int, deque[LtxtEntry]] = defaultdict(deque)

    pos = 4
    total = len(payload)
    while pos < total:
        # Tolerate a single trailing NUL pad byte at end of LIST chunk.
        if total - pos == 1 and payload[pos] == 0:
            break
        if pos + 8 > total:
            warnings.append(f"Truncated LIST/adtl subchunk header at offset {pos}")
            break
        scid, scsize = struct.unpack_from("<4sI", payload, pos)
        start = pos + 8
        end = start + scsize
        if end > total:
            warnings.append(
                f"LIST/adtl subchunk {scid!r} at offset {pos} declares {scsize} bytes "
                f"exceeding LIST payload ({total} bytes)"
            )
            break
        data = payload[start:end]

        if scid == b"labl" and len(data) >= 4:
            cue_id = struct.unpack_from("<I", data, 0)[0]
            labels[cue_id].append(_decode_cstr(data[4:], f"labl[{cue_id}]", warnings))
        elif scid == b"note" and len(data) >= 4:
            cue_id = struct.unpack_from("<I", data, 0)[0]
            notes[cue_id].append(_decode_cstr(data[4:], f"note[{cue_id}]", warnings))
        elif scid == b"ltxt" and len(data) >= 20:
            cue_id, length, purpose, country, language, dialect, codepage = struct.unpack_from(
                "<II4sHHHH", data, 0
            )
            text = _decode_cstr(data[20:], f"ltxt[{cue_id}]", warnings) if len(data) > 20 else ""
            ltxts[cue_id].append(
                LtxtEntry(
                    length=length,
                    purpose=purpose.decode("ascii", errors="replace"),
                    country=country,
                    language=language,
                    dialect=dialect,
                    codepage=codepage,
                    text=text,
                )
            )
        elif scid in (b"labl", b"note", b"ltxt"):
            warnings.append(f"LIST/adtl subchunk {scid!r} is too short ({len(data)} bytes)")

        if scsize & 1:
            # Handle writers that forgot the odd-length pad byte before the next subchunk.
            if end < total and end + 4 <= total and payload[end : end + 4] in _KNOWN_ADTL_SUBCHUNKS:
                warnings.append(
                    f"LIST/adtl subchunk {scid!r} (odd size {scsize}) missing pad byte"
                )
                pos = end
            else:
                pos = end + 1
        else:
            pos = end

    return labels, notes, ltxts


def _attach_adtl(
    markers: list[Marker],
    adtl_payloads: list[bytes],
    warnings: list[str],
) -> None:
    """Attach LIST/adtl labl, note, and ltxt subchunks to cue entries.

    Uses per-ID FIFO queues so duplicate cue IDs each receive their matching
    subchunk in file order rather than overwriting one another.
    """
    all_labels: dict[int, deque[str]] = defaultdict(deque)
    all_notes: dict[int, deque[str]] = defaultdict(deque)
    all_ltxts: dict[int, deque[LtxtEntry]] = defaultdict(deque)

    for payload in adtl_payloads:
        lbls, nts, ltxs = _parse_adtl_subchunks(payload, warnings)
        for k, q in lbls.items():
            all_labels[k].extend(q)
        for k, q in nts.items():
            all_notes[k].extend(q)
        for k, q in ltxs.items():
            all_ltxts[k].extend(q)

    for m in markers:
        if all_labels.get(m.id):
            m.labl = all_labels[m.id].popleft()
        if all_notes.get(m.id):
            m.note = all_notes[m.id].popleft()
        if all_ltxts.get(m.id):
            m.ltxt = all_ltxts[m.id].popleft()

    leftover_ids = (
        {k for k, q in all_labels.items() if q}
        | {k for k, q in all_notes.items() if q}
        | {k for k, q in all_ltxts.items() if q}
    )
    if leftover_ids:
        warnings.append(
            f"Orphan LIST/adtl subchunks without matching cue ID: {sorted(leftover_ids)}"
        )


def parse_wav(path: Path) -> WavDocument:
    """Parse a RIFF/WAVE or RF64 file in streaming fashion (no PCM loaded)."""
    if not path.exists():
        raise MalformedFileError(f"File not found: {path}")
    file_size = path.stat().st_size
    if file_size < 12:
        raise MalformedFileError(
            f"File is too short to be a WAV ({file_size} bytes): {path}"
        )

    warnings: list[str] = []
    chunks: list[ChunkSpan] = []
    adtl_payloads: list[bytes] = []
    markers: list[Marker] = []
    bext: BextInfo | None = None

    sample_rate = 0
    channels = 0
    bits_per_sample = 0
    audio_format = 0
    block_align = 0
    data_size = 0
    have_fmt = False
    have_data = False

    ds64_data_size: int | None = None
    ds64_sample_count: int | None = None
    ds64_table: list[tuple[bytes, int]] = []
    ds64_map: dict[bytes, int] = {}

    with path.open("rb") as fh:
        header = fh.read(12)
        form, declared_riff_size, wave = struct.unpack("<4sI4s", header)
        if form not in (b"RIFF", b"RF64") or wave != b"WAVE":
            raise MalformedFileError(
                f"Not a RIFF/RF64 WAVE file ({form!r}/{wave!r}): {path}"
            )
        fmt_name = form.decode("ascii")
        if form == b"RIFF" and declared_riff_size != file_size - 8:
            warnings.append(
                f"RIFF declared size {declared_riff_size} does not match file size - 8 ({file_size - 8})"
            )

        pos = 12
        while pos < file_size:
            if file_size - pos == 1:
                fh.seek(pos)
                if fh.read(1) == b"\x00":
                    warnings.append("Extra trailing pad byte at EOF")
                    break
            if pos + 8 > file_size:
                raise MalformedFileError(
                    f"Truncated chunk header at offset {pos} (file size {file_size})"
                )
            fh.seek(pos)
            cid, declared_size = struct.unpack("<4sI", fh.read(8))
            payload_offset = pos + 8
            eff_size = declared_size

            if form == b"RF64" and declared_size == RIFF_MAX_SIZE:
                if cid == b"data" and ds64_data_size is not None:
                    eff_size = ds64_data_size
                elif cid in ds64_map:
                    eff_size = ds64_map[cid]
                else:
                    raise MalformedFileError(
                        f"RF64 chunk {cid!r} uses 0xFFFFFFFF size without a ds64 entry"
                    )

            if payload_offset + eff_size > file_size:
                raise MalformedFileError(
                    f"Chunk {cid!r} at offset {pos} declares {eff_size} bytes "
                    f"which exceeds file size {file_size}"
                )

            list_type: bytes | None = None
            if cid == b"ds64":
                if eff_size < 28:
                    raise MalformedFileError(
                        f"RF64 `ds64` chunk too short ({eff_size} bytes; need >= 28)"
                    )
                ds = fh.read(eff_size)
                riff_64, ds64_data_size, ds64_sample_count, table_len = struct.unpack_from(
                    "<QQQI", ds, 0
                )
                if riff_64 != file_size - 8:
                    warnings.append(
                        f"ds64 riffSize {riff_64} does not match file size - 8 ({file_size - 8})"
                    )
                if 28 + table_len * 12 > eff_size:
                    raise MalformedFileError(
                        f"ds64 table length {table_len} exceeds chunk size {eff_size}"
                    )
                for i in range(table_len):
                    tid, tsize = struct.unpack_from("<4sQ", ds, 28 + i * 12)
                    ds64_table.append((tid, tsize))
                    ds64_map[tid] = tsize

            elif cid == b"fmt ":
                if eff_size < 16:
                    raise MalformedFileError(
                        f"`fmt ` chunk too short ({eff_size} bytes; need >= 16)"
                    )
                fmt_bytes = fh.read(16)
                audio_format, channels, sample_rate, _byte_rate, block_align, bits_per_sample = (
                    struct.unpack("<HHIIHH", fmt_bytes)
                )
                if sample_rate == 0 or block_align == 0:
                    raise MalformedFileError(
                        f"Invalid `fmt ` parameters: sample_rate={sample_rate}, block_align={block_align}"
                    )
                have_fmt = True

            elif cid == b"data":
                data_size = eff_size
                have_data = True

            elif cid == b"bext":
                # Only read fixed BEXT header fields; full chunk streams untouched.
                bext_bytes = fh.read(min(eff_size, 346))
                bext = _parse_bext(bext_bytes)

            elif cid == b"cue ":
                if eff_size > 64 * 1024 * 1024:
                    raise MalformedFileError(f"`cue ` chunk unexpectedly large ({eff_size} bytes)")
                markers.extend(_parse_cue_chunk(fh.read(eff_size), warnings))

            elif cid == b"LIST":
                if eff_size < 4:
                    warnings.append(f"LIST chunk at offset {pos} shorter than 4 bytes")
                else:
                    list_type = fh.read(4)
                    if list_type == b"adtl":
                        if eff_size > 64 * 1024 * 1024:
                            raise MalformedFileError(
                                f"LIST/adtl chunk unexpectedly large ({eff_size} bytes)"
                            )
                        adtl_payloads.append(list_type + fh.read(eff_size - 4))

            chunks.append(
                ChunkSpan(
                    chunk_id=cid,
                    declared_size=declared_size,
                    effective_size=eff_size,
                    payload_offset=payload_offset,
                    list_type=list_type,
                )
            )

            next_pos = payload_offset + eff_size
            if eff_size & 1:
                if next_pos < file_size:
                    next_pos += 1
                else:
                    warnings.append(f"Chunk {cid!r} (odd size {eff_size}) missing trailing pad byte")
            pos = next_pos

    if form == b"RF64" and ds64_data_size is None:
        raise MalformedFileError(f"RF64 file missing required `ds64` chunk: {path}")
    if not have_fmt:
        raise MalformedFileError(f"WAV file missing `fmt ` chunk: {path}")
    if not have_data:
        raise MalformedFileError(f"WAV file missing `data` chunk: {path}")

    if adtl_payloads:
        _attach_adtl(markers, adtl_payloads, warnings)

    # Check for duplicate IDs and unsorted frames for informational warnings.
    ids = [m.id for m in markers]
    if len(ids) != len(set(ids)):
        warnings.append("Duplicate cue IDs present")
    frames = [m.frame for m in markers]
    if frames != sorted(frames):
        warnings.append("Cue points are not sorted by frame")

    frame_count = data_size // block_align
    return WavDocument(
        path=path,
        format=fmt_name,
        file_size=file_size,
        sample_rate=sample_rate,
        channels=channels,
        bits_per_sample=bits_per_sample,
        audio_format=audio_format,
        block_align=block_align,
        frame_count=frame_count,
        data_size=data_size,
        bext=bext,
        chunks=chunks,
        markers=markers,
        ds64_sample_count=ds64_sample_count,
        ds64_table=ds64_table,
        warnings=warnings,
    )


def deduplicate_and_sort_markers(markers: list[Marker]) -> list[Marker]:
    """Deterministically deduplicate cue IDs and stably sort cue points by frame."""
    used: set[int] = set()
    next_id = 1
    out: list[Marker] = []
    for m in markers:
        cid = m.id
        if cid <= 0 or cid in used:
            while next_id in used:
                next_id += 1
            cid = next_id
        used.add(cid)
        out.append(
            Marker(
                id=cid,
                frame=m.frame,
                fcc_chunk=m.fcc_chunk,
                chunk_start=m.chunk_start,
                block_start=m.block_start,
                sample_offset=m.frame if m.sample_offset is None else m.sample_offset,
                labl=m.labl,
                note=m.note,
                ltxt=(
                    LtxtEntry(
                        length=m.ltxt.length,
                        purpose=m.ltxt.purpose,
                        country=m.ltxt.country,
                        language=m.ltxt.language,
                        dialect=m.ltxt.dialect,
                        codepage=m.ltxt.codepage,
                        text=m.ltxt.text,
                    )
                    if m.ltxt is not None
                    else None
                ),
            )
        )
    out.sort(key=lambda item: item.frame)
    return out


def _pack_fourcc(text: str, default: bytes = b"    ") -> bytes:
    raw = text.encode("ascii", errors="replace")[:4]
    return raw.ljust(4, b" ") if raw else default


def _pack_subchunk(cid: bytes, payload: bytes) -> bytes:
    out = struct.pack("<4sI", cid, len(payload)) + payload
    if len(payload) & 1:
        out += b"\x00"
    return out


def build_cue_payload(markers: list[Marker]) -> bytes:
    """Serialize `cue ` chunk payload from markers."""
    parts = [struct.pack("<I", len(markers))]
    for m in markers:
        fcc = _pack_fourcc(m.fcc_chunk, b"data")
        sample_offset = m.effective_sample_offset()
        parts.append(
            struct.pack(
                "<II4sIII",
                m.id & 0xFFFFFFFF,
                m.frame & 0xFFFFFFFF,
                fcc,
                m.chunk_start & 0xFFFFFFFF,
                m.block_start & 0xFFFFFFFF,
                sample_offset & 0xFFFFFFFF,
            )
        )
    return b"".join(parts)


def build_adtl_payload(markers: list[Marker]) -> bytes | None:
    """Serialize `LIST/adtl` chunk payload with NUL-terminated UTF-8 strings.

    Returns None when no marker carries `labl`, `note`, or `ltxt`.
    """
    subchunks: list[bytes] = []
    for m in markers:
        cid = m.id & 0xFFFFFFFF
        if m.labl is not None:
            raw = m.labl.encode("utf-8") + b"\x00"
            subchunks.append(_pack_subchunk(b"labl", struct.pack("<I", cid) + raw))
        if m.note is not None:
            raw = m.note.encode("utf-8") + b"\x00"
            subchunks.append(_pack_subchunk(b"note", struct.pack("<I", cid) + raw))
        if m.ltxt is not None:
            purpose = _pack_fourcc(m.ltxt.purpose, b"rgn ")
            hdr = struct.pack(
                "<II4sHHHH",
                cid,
                m.ltxt.length & 0xFFFFFFFF,
                purpose,
                m.ltxt.country & 0xFFFF,
                m.ltxt.language & 0xFFFF,
                m.ltxt.dialect & 0xFFFF,
                m.ltxt.codepage & 0xFFFF,
            )
            text_bytes = (m.ltxt.text.encode("utf-8") + b"\x00") if m.ltxt.text else b""
            subchunks.append(_pack_subchunk(b"ltxt", hdr + text_bytes))
    if not subchunks:
        return None
    return b"adtl" + b"".join(subchunks)


def _chunk_disk_size(payload_len: int) -> int:
    return 8 + payload_len + (payload_len & 1)


def _stream_copy(src: BinaryIO, dst: BinaryIO, offset: int, size: int) -> None:
    src.seek(offset)
    remaining = size
    while remaining > 0:
        to_read = min(remaining, STREAM_BLOCK_SIZE)
        buf = src.read(to_read)
        if not buf:
            raise MalformedFileError(
                f"Unexpected EOF while streaming chunk at offset {offset} ({remaining} bytes left)"
            )
        dst.write(buf)
        remaining -= len(buf)


def ensure_safe_output_path(
    out_path: Path, input_paths: list[Path], in_place: bool
) -> None:
    """Refuse to overwrite any input file unless --in-place is explicitly set."""
    if in_place:
        return
    out_resolved = out_path.resolve()
    for inp in input_paths:
        try:
            if out_resolved == inp.resolve():
                raise SafetyRefusalError(
                    f"Refusing to overwrite input file {inp}; pass a different -o path or --in-place"
                )
            if out_path.exists() and inp.exists() and os.path.samefile(out_path, inp):
                raise SafetyRefusalError(
                    f"Refusing to overwrite input file {inp}; pass a different -o path or --in-place"
                )
        except OSError:
            pass


def write_wav_streaming(
    target_doc: WavDocument,
    markers: list[Marker],
    out_path: Path,
    *,
    normalize_chunks: bool = False,
) -> None:
    """Atomically write a new WAV/RF64 file preserving target's data & unknown chunks.

    Writes to a temp file in `out_path.parent` and atomically replaces `out_path`.
    On failure, deletes the temp file so no half-written output is ever left behind.
    """
    cue_payload = build_cue_payload(markers) if markers else None
    adtl_payload = build_adtl_payload(markers) if markers else None

    preserved = [
        c for c in target_doc.chunks if not c.is_cue_or_adtl and c.chunk_id != b"ds64"
    ]

    # Build ordered write plan entries: ("copy", ChunkSpan) | ("bytes", chunk_id, payload)
    plan: list[tuple] = []
    if normalize_chunks:
        fmt_chunks = [c for c in preserved if c.chunk_id == b"fmt "]
        bext_chunks = [c for c in preserved if c.chunk_id == b"bext"]
        data_chunks = [c for c in preserved if c.chunk_id == b"data"]
        other_chunks = [
            c for c in preserved if c.chunk_id not in (b"fmt ", b"bext", b"data")
        ]
        for c in fmt_chunks:
            plan.append(("copy", c))
        for c in bext_chunks:
            plan.append(("copy", c))
        for c in data_chunks:
            plan.append(("copy", c))
        if cue_payload is not None:
            plan.append(("bytes", b"cue ", cue_payload))
        if adtl_payload is not None:
            plan.append(("bytes", b"LIST", adtl_payload))
        for c in other_chunks:
            plan.append(("copy", c))
    else:
        for c in preserved:
            plan.append(("copy", c))
        if cue_payload is not None:
            plan.append(("bytes", b"cue ", cue_payload))
        if adtl_payload is not None:
            plan.append(("bytes", b"LIST", adtl_payload))

    # Determine whether output must be RF64.
    body_without_ds64 = 4  # b"WAVE"
    large_extra_entries: list[tuple[bytes, int]] = []
    for item in plan:
        if item[0] == "copy":
            span: ChunkSpan = item[1]
            body_without_ds64 += _chunk_disk_size(span.effective_size)
            if span.chunk_id != b"data" and span.effective_size >= RIFF_MAX_SIZE:
                large_extra_entries.append((span.chunk_id, span.effective_size))
        else:
            _, cid, payload = item
            body_without_ds64 += _chunk_disk_size(len(payload))

    use_rf64 = (
        target_doc.format == "RF64"
        or target_doc.data_size >= RIFF_MAX_SIZE
        or body_without_ds64 > RIFF_MAX_SIZE
        or bool(large_extra_entries)
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(out_path.parent),
        prefix=".wavcues-",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with target_doc.path.open("rb") as src, os.fdopen(fd, "wb") as dst:
            if use_rf64:
                ds64_payload_len = 28 + len(large_extra_entries) * 12
                riff_size_64 = body_without_ds64 + _chunk_disk_size(ds64_payload_len)
                sample_count = (
                    target_doc.ds64_sample_count
                    if target_doc.ds64_sample_count is not None
                    else target_doc.frame_count
                )
                ds64_parts = [
                    struct.pack(
                        "<QQQI",
                        riff_size_64,
                        target_doc.data_size,
                        sample_count,
                        len(large_extra_entries),
                    )
                ]
                for tid, tsize in large_extra_entries:
                    ds64_parts.append(struct.pack("<4sQ", tid, tsize))
                ds64_payload = b"".join(ds64_parts)
                dst.write(struct.pack("<4sI4s", b"RF64", RIFF_MAX_SIZE, b"WAVE"))
                dst.write(struct.pack("<4sI", b"ds64", len(ds64_payload)))
                dst.write(ds64_payload)
                if len(ds64_payload) & 1:
                    dst.write(b"\x00")
            else:
                dst.write(struct.pack("<4sI4s", b"RIFF", body_without_ds64, b"WAVE"))

            for item in plan:
                if item[0] == "copy":
                    span = item[1]
                    header_size = (
                        RIFF_MAX_SIZE
                        if use_rf64 and (
                            span.chunk_id == b"data"
                            and (
                                target_doc.format == "RF64"
                                and span.declared_size == RIFF_MAX_SIZE
                                or span.effective_size >= RIFF_MAX_SIZE
                            )
                            or (span.chunk_id != b"data" and span.effective_size >= RIFF_MAX_SIZE)
                        )
                        else span.effective_size
                    )
                    dst.write(struct.pack("<4sI", span.chunk_id, header_size))
                    _stream_copy(src, dst, span.payload_offset, span.effective_size)
                    if span.effective_size & 1:
                        dst.write(b"\x00")
                else:
                    _, cid, payload = item
                    dst.write(struct.pack("<4sI", cid, len(payload)))
                    dst.write(payload)
                    if len(payload) & 1:
                        dst.write(b"\x00")
            dst.flush()

        os.replace(tmp_path, out_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
