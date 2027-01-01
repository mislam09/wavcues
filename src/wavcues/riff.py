"""Streaming RIFF/WAVE and RF64 parser and atomic chunk-preserving writer.

PCM audio (`data`) and unknown chunks (`bext`, `iXML`, `smpl`, `LIST/INFO`,
custom chunks) are streamed directly between files in fixed-size blocks and
never decoded or loaded into RAM.
"""

from __future__ import annotations

import os
import stat
import struct
import tempfile
from collections import defaultdict, deque
from pathlib import Path
from typing import BinaryIO

from .errors import MalformedFileError, SafetyRefusalError
from .model import (
    AdtlSubchunk,
    BextInfo,
    ChunkSpan,
    LtxtEntry,
    Marker,
    WavDocument,
    decode_display_bytes,
    resolve_codepage_codec,
)

STREAM_BLOCK_SIZE = 4 * 1024 * 1024  # 4 MiB streaming buffer
RIFF_MAX_SIZE = 0xFFFFFFFF
_KNOWN_ADTL_SUBCHUNKS = {b"labl", b"note", b"ltxt", b"file"}
_TEXT_ADTL_SUBCHUNKS = {b"labl", b"note", b"ltxt"}

# WAVE_FORMAT_EXTENSIBLE subformat GUIDs
_SUBFORMAT_PCM = bytes.fromhex("0100000000001000800000aa00389b71")
_SUBFORMAT_IEEE_FLOAT = bytes.fromhex("0300000000001000800000aa00389b71")

# Track active temporary files so signal handlers can remove partial writes.
ACTIVE_TEMP_FILES: set[Path] = set()


def cleanup_active_temp_files() -> None:
    """Remove any in-flight temp files (safe to call from signal handlers)."""
    for tmp_path in list(ACTIVE_TEMP_FILES):
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        ACTIVE_TEMP_FILES.discard(tmp_path)


def current_umask() -> int:
    um = os.umask(0)
    os.umask(um)
    return um


def _is_valid_fourcc(raw: bytes) -> bool:
    return len(raw) == 4 and all(0x20 <= b <= 0x7E for b in raw)


def _extract_raw_cstr(raw: bytes, label: str, warnings: list[str]) -> bytes:
    """Strip trailing NUL terminator(s) without decoding."""
    if not raw:
        return b""
    if raw.endswith(b"\x00"):
        return raw[:-1].rstrip(b"\x00")
    warnings.append(f"{label} missing NUL terminator")
    return raw.rstrip(b"\x00")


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


def _chain_reaches_end(
    fh: BinaryIO,
    start_pos: int,
    limit: int,
    form: bytes,
    ds64_data_size: int | None,
    ds64_map: dict[bytes, int],
) -> bool:
    """Return True if valid printable chunk headers chain cleanly from start_pos to limit."""
    pos = start_pos
    hops = 0
    while pos < limit and hops < 1024:
        if limit - pos == 1:
            fh.seek(pos)
            return fh.read(1) == b"\x00"
        if pos + 8 > limit:
            return False
        fh.seek(pos)
        hdr = fh.read(8)
        cid, csize = struct.unpack("<4sI", hdr)
        if not _is_valid_fourcc(cid):
            return False
        eff = csize
        if form == b"RF64" and csize == RIFF_MAX_SIZE:
            if cid == b"data" and ds64_data_size is not None:
                eff = ds64_data_size
            elif cid in ds64_map:
                eff = ds64_map[cid]
            else:
                return False
        nxt = pos + 8 + eff
        if nxt > limit:
            return False
        if eff & 1 and nxt < limit:
            nxt += 1
        pos = nxt
        hops += 1
    return pos == limit


def _is_all_zeros(fh: BinaryIO, offset: int, size: int) -> bool:
    fh.seek(offset)
    remaining = size
    while remaining > 0:
        buf = fh.read(min(remaining, 1024 * 1024))
        if not buf:
            return False
        if any(buf):
            return False
        remaining -= len(buf)
    return True


def _parse_cue_chunk(
    payload: bytes, warnings: list[str]
) -> list[tuple[int, int, str, int, int, int]]:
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
    entries: list[tuple[int, int, str, int, int, int]] = []
    for i in range(count):
        off = 4 + i * 24
        cue_id, position, fcc, chunk_start, block_start, sample_offset = struct.unpack_from(
            "<II4sIII", payload, off
        )
        entries.append(
            (
                cue_id,
                position,
                fcc.decode("ascii", errors="replace"),
                chunk_start,
                block_start,
                sample_offset,
            )
        )
    return entries


def _parse_adtl_subchunks(
    payload: bytes,
    warnings: list[str],
    label_encoding: str | None = None,
) -> list[tuple[bytes, int | None, bytes, str | None, LtxtEntry | None]]:
    """Parse all subchunks inside a LIST/adtl payload (including leading b'adtl').

    Returns a list of tuples:
      (subchunk_id, cue_id_or_None, raw_payload_bytes, decoded_text_or_None, ltxt_entry_or_None)
    Every subchunk is kept so secondary labl/note/ltxt, `file`, unknown subchunks,
    and orphan subchunks are never silently dropped.
    """
    items: list[tuple[bytes, int | None, bytes, str | None, LtxtEntry | None]] = []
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
            raw_text = _extract_raw_cstr(data[4:], f"labl[{cue_id}]", warnings)
            text = decode_display_bytes(
                raw_text, f"labl[{cue_id}]", label_encoding=label_encoding, warnings=warnings
            )
            items.append((scid, cue_id, data, text, None))
        elif scid == b"note" and len(data) >= 4:
            cue_id = struct.unpack_from("<I", data, 0)[0]
            raw_text = _extract_raw_cstr(data[4:], f"note[{cue_id}]", warnings)
            text = decode_display_bytes(
                raw_text, f"note[{cue_id}]", label_encoding=label_encoding, warnings=warnings
            )
            items.append((scid, cue_id, data, text, None))
        elif scid == b"ltxt" and len(data) >= 20:
            cue_id, length, purpose, country, language, dialect, codepage = struct.unpack_from(
                "<II4sHHHH", data, 0
            )
            raw_text = (
                _extract_raw_cstr(data[20:], f"ltxt[{cue_id}]", warnings)
                if len(data) > 20
                else b""
            )
            text = (
                decode_display_bytes(
                    raw_text,
                    f"ltxt[{cue_id}]",
                    codepage=codepage,
                    label_encoding=label_encoding,
                    warnings=warnings,
                )
                if raw_text
                else ""
            )
            entry = LtxtEntry(
                length=length,
                purpose=purpose.decode("ascii", errors="replace"),
                country=country,
                language=language,
                dialect=dialect,
                codepage=codepage,
                text=text,
                text_raw=raw_text if len(data) > 20 else None,
            )
            items.append((scid, cue_id, data, text, entry))
        else:
            cue_id = struct.unpack_from("<I", data, 0)[0] if len(data) >= 4 else None
            if scid in _TEXT_ADTL_SUBCHUNKS:
                warnings.append(f"LIST/adtl subchunk {scid!r} is too short ({len(data)} bytes)")
            items.append((scid, cue_id, data, None, None))

        if scsize & 1:
            if end < total and end + 4 <= total and payload[end : end + 4] in _KNOWN_ADTL_SUBCHUNKS:
                warnings.append(
                    f"LIST/adtl subchunk {scid!r} (odd size {scsize}) missing pad byte"
                )
                pos = end
            else:
                pos = end + 1
        else:
            pos = end

    return items


def _attach_adtl(
    markers: list[Marker],
    adtl_payloads: list[bytes],
    warnings: list[str],
    label_encoding: str | None = None,
) -> list[AdtlSubchunk]:
    """Attach LIST/adtl subchunks to markers, preserving extras and orphans byte-for-byte."""
    by_id: dict[int, deque[Marker]] = defaultdict(deque)
    for m in markers:
        by_id[m.id].append(m)

    # Track per-marker primary slots using FIFO queues per cue ID so duplicate cue IDs
    # each claim their matching primary subchunk before extras are attached.
    lbl_queues: dict[int, deque[tuple[bytes, str]]] = defaultdict(deque)
    note_queues: dict[int, deque[tuple[bytes, str]]] = defaultdict(deque)
    ltxt_queues: dict[int, deque[LtxtEntry]] = defaultdict(deque)
    other_items: list[tuple[bytes, int | None, bytes]] = []

    for payload in adtl_payloads:
        for scid, cue_id, raw_data, text, ltxt_entry in _parse_adtl_subchunks(
            payload, warnings, label_encoding=label_encoding
        ):
            if scid == b"labl" and cue_id is not None and text is not None:
                lbl_queues[cue_id].append((_extract_raw_cstr(raw_data[4:], f"labl[{cue_id}]", []), text))
            elif scid == b"note" and cue_id is not None and text is not None:
                note_queues[cue_id].append((_extract_raw_cstr(raw_data[4:], f"note[{cue_id}]", []), text))
            elif scid == b"ltxt" and cue_id is not None and ltxt_entry is not None:
                ltxt_queues[cue_id].append(ltxt_entry)
            else:
                other_items.append((scid, cue_id, raw_data))

    for m in markers:
        if lbl_queues.get(m.id):
            raw_b, txt = lbl_queues[m.id].popleft()
            m.labl_raw = raw_b
            m.labl = txt
        if note_queues.get(m.id):
            raw_b, txt = note_queues[m.id].popleft()
            m.note_raw = raw_b
            m.note = txt
        if ltxt_queues.get(m.id):
            m.ltxt = ltxt_queues[m.id].popleft()

    orphans: list[AdtlSubchunk] = []

    # Attach leftover (secondary) labl/note/ltxt to owning marker if it exists; else orphan.
    for cue_id, q in lbl_queues.items():
        owner = by_id[cue_id][0] if by_id.get(cue_id) else None
        while q:
            raw_b, _txt = q.popleft()
            sc = AdtlSubchunk(b"labl", cue_id, struct.pack("<I", cue_id) + raw_b + b"\x00")
            if owner is not None:
                owner.extra_subchunks.append(sc)
            else:
                orphans.append(sc)

    for cue_id, q in note_queues.items():
        owner = by_id[cue_id][0] if by_id.get(cue_id) else None
        while q:
            raw_b, _txt = q.popleft()
            sc = AdtlSubchunk(b"note", cue_id, struct.pack("<I", cue_id) + raw_b + b"\x00")
            if owner is not None:
                owner.extra_subchunks.append(sc)
            else:
                orphans.append(sc)

    for cue_id, q in ltxt_queues.items():
        owner = by_id[cue_id][0] if by_id.get(cue_id) else None
        while q:
            le = q.popleft()
            purpose = _pack_fourcc(le.purpose, b"rgn ")
            hdr = struct.pack(
                "<II4sHHHH",
                cue_id,
                le.length & 0xFFFFFFFF,
                purpose,
                le.country & 0xFFFF,
                le.language & 0xFFFF,
                le.dialect & 0xFFFF,
                le.codepage & 0xFFFF,
            )
            txt_b = (le.text_raw + b"\x00") if le.text_raw is not None else b""
            sc = AdtlSubchunk(b"ltxt", cue_id, hdr + txt_b)
            if owner is not None:
                owner.extra_subchunks.append(sc)
            else:
                orphans.append(sc)

    # Attach `file` and unknown subchunks to matching marker when cue_id matches; else orphan.
    for scid, cue_id, raw_data in other_items:
        sc = AdtlSubchunk(scid, cue_id, raw_data)
        if cue_id is not None and by_id.get(cue_id):
            by_id[cue_id][0].extra_subchunks.append(sc)
        else:
            orphans.append(sc)

    if orphans:
        orphan_desc = sorted({(sc.chunk_id.decode("ascii", errors="replace"), sc.cue_id) for sc in orphans})
        warnings.append(f"Orphan or unattached LIST/adtl subchunks: {orphan_desc}")
    return orphans


def _try_extend_truncated_list(
    fh: BinaryIO,
    payload_offset: int,
    declared_size: int,
    parse_limit: int,
    form: bytes,
    ds64_data_size: int | None,
    ds64_map: dict[bytes, int],
) -> int | None:
    """When a LIST/adtl size appears truncated mid-list, find an unambiguous new size.

    Returns the recovered payload size iff walking valid adtl subchunks lands at a
    valid top-level chunk header whose chain ends cleanly at parse_limit.
    """
    pos = payload_offset + declared_size
    if pos < parse_limit and (declared_size & 1):
        # Also allow missing pad after declared end.
        pass
    cur = pos
    if cur + 4 <= parse_limit:
        fh.seek(cur)
        if fh.read(4) not in _KNOWN_ADTL_SUBCHUNKS:
            if cur + 1 + 4 <= parse_limit:
                fh.seek(cur + 1)
                if fh.read(4) in _KNOWN_ADTL_SUBCHUNKS:
                    cur += 1
                else:
                    return None
            else:
                return None
    while cur < parse_limit:
        if cur + 8 > parse_limit:
            return None
        fh.seek(cur)
        scid, scsize = struct.unpack("<4sI", fh.read(8))
        if scid not in _KNOWN_ADTL_SUBCHUNKS:
            break
        nxt = cur + 8 + scsize
        if nxt > parse_limit:
            return None
        if scsize & 1 and nxt < parse_limit:
            fh.seek(nxt)
            peek = fh.read(4)
            if peek not in _KNOWN_ADTL_SUBCHUNKS:
                nxt += 1
        cur = nxt
        if cur == parse_limit or _chain_reaches_end(fh, cur, parse_limit, form, ds64_data_size, ds64_map):
            return cur - payload_offset
    return None


def parse_wav(path: Path, *, label_encoding: str | None = None) -> WavDocument:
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
    raw_cues: list[tuple[int, int, str, int, int, int]] = []
    bext: BextInfo | None = None

    sample_rate = 0
    channels = 0
    bits_per_sample = 0
    audio_format = 0
    block_align = 0
    subformat_guid: bytes | None = None
    fact_samples: int | None = None
    data_size = 0
    have_fmt = False
    have_data = False
    have_plst = False

    ds64_data_size: int | None = None
    ds64_sample_count: int | None = None
    ds64_riff_64: int | None = None
    ds64_table: list[tuple[bytes, int]] = []
    ds64_map: dict[bytes, int] = {}

    trailing_offset: int | None = None
    trailing_size = 0

    with path.open("rb") as fh:
        header = fh.read(12)
        form, declared_riff_size, wave = struct.unpack("<4sI4s", header)
        if form == b"BW64":
            raise MalformedFileError(
                f"Unsupported container BW64; only RIFF/WAVE and RF64 are supported: {path}"
            )
        if form not in (b"RIFF", b"RF64") or wave != b"WAVE":
            raise MalformedFileError(
                f"Not a RIFF/RF64 WAVE file ({form!r}/{wave!r}): {path}"
            )
        fmt_name = form.decode("ascii")

        parse_limit = file_size
        if form == b"RIFF":
            declared_end = 8 + declared_riff_size
            if declared_end < file_size:
                fh.seek(declared_end)
                peek = fh.read(4)
                extra_len = file_size - declared_end
                riff_chain_ok = _chain_reaches_end(fh, 12, declared_end, form, None, {})
                if riff_chain_ok and _is_all_zeros(fh, declared_end, min(extra_len, 4096)) and _is_all_zeros(
                    fh, declared_end, extra_len
                ):
                    parse_limit = declared_end
                    trailing_offset = declared_end
                    trailing_size = extra_len
                    warnings.append(
                        f"Ignoring and preserving {extra_len} trailing zero byte(s) after declared RIFF size"
                    )
                elif riff_chain_ok and (peek.startswith(b"TAG") or not _is_valid_fourcc(peek)):
                    parse_limit = declared_end
                    trailing_offset = declared_end
                    trailing_size = extra_len
                    warnings.append(
                        f"Ignoring and preserving {extra_len} trailing byte(s) after declared RIFF size"
                    )
                else:
                    warnings.append(
                        f"RIFF declared size {declared_riff_size} does not match file size - 8 ({file_size - 8})"
                    )
            elif declared_end > file_size:
                warnings.append(
                    f"RIFF declared size {declared_riff_size} exceeds file size - 8 ({file_size - 8})"
                )

        pos = 12
        while pos < parse_limit:
            if parse_limit - pos == 1:
                fh.seek(pos)
                if fh.read(1) == b"\x00":
                    warnings.append("Extra trailing pad byte at end of container")
                    break
            if pos + 8 > parse_limit:
                raise MalformedFileError(
                    f"Truncated chunk header at offset {pos} (limit {parse_limit})"
                )
            fh.seek(pos)
            cid, declared_size = struct.unpack("<4sI", fh.read(8))
            payload_offset = pos + 8
            eff_size = declared_size

            # Detect a truncated LIST/adtl chunk whose next subchunk spilled to top level.
            if cid in _TEXT_ADTL_SUBCHUNKS and any(c.list_type == b"adtl" for c in chunks):
                raise MalformedFileError(
                    f"LIST/adtl declared size appears truncated: encountered {cid!r} at top level (offset {pos})"
                )

            if form == b"RF64" and declared_size == RIFF_MAX_SIZE:
                if cid == b"data" and ds64_data_size is not None:
                    eff_size = ds64_data_size
                elif cid in ds64_map:
                    eff_size = ds64_map[cid]
                else:
                    raise MalformedFileError(
                        f"RF64 chunk {cid!r} uses 0xFFFFFFFF size without a ds64 entry"
                    )

            if payload_offset + eff_size > parse_limit:
                raise MalformedFileError(
                    f"Chunk {cid!r} at offset {pos} declares {eff_size} bytes "
                    f"which exceeds container limit {parse_limit}"
                )

            list_type: bytes | None = None
            if cid == b"ds64":
                if eff_size < 28:
                    raise MalformedFileError(
                        f"RF64 `ds64` chunk too short ({eff_size} bytes; need >= 28)"
                    )
                ds = fh.read(eff_size)
                ds64_riff_64, ds64_data_size, ds64_sample_count, table_len = struct.unpack_from(
                    "<QQQI", ds, 0
                )
                if 28 + table_len * 12 > eff_size:
                    raise MalformedFileError(
                        f"ds64 table length {table_len} exceeds chunk size {eff_size}"
                    )
                for i in range(table_len):
                    tid, tsize = struct.unpack_from("<4sQ", ds, 28 + i * 12)
                    ds64_table.append((tid, tsize))
                    ds64_map[tid] = tsize
                declared_end = 8 + ds64_riff_64
                if declared_end < file_size:
                    extra_len = file_size - declared_end
                    if _is_all_zeros(fh, declared_end, extra_len):
                        parse_limit = declared_end
                        trailing_offset = declared_end
                        trailing_size = extra_len
                        warnings.append(
                            f"Ignoring and preserving {extra_len} trailing zero byte(s) after ds64 riffSize"
                        )
                    else:
                        warnings.append(
                            f"ds64 riffSize {ds64_riff_64} does not match file size - 8 ({file_size - 8})"
                        )
                elif declared_end > file_size:
                    warnings.append(
                        f"ds64 riffSize {ds64_riff_64} exceeds file size - 8 ({file_size - 8})"
                    )

            elif cid == b"fmt ":
                if eff_size < 16:
                    raise MalformedFileError(
                        f"`fmt ` chunk too short ({eff_size} bytes; need >= 16)"
                    )
                fmt_bytes = fh.read(min(eff_size, 40))
                audio_format, channels, sample_rate, _byte_rate, block_align, bits_per_sample = (
                    struct.unpack_from("<HHIIHH", fmt_bytes, 0)
                )
                if audio_format == 0xFFFE and len(fmt_bytes) >= 40:
                    subformat_guid = fmt_bytes[24:40]
                if sample_rate == 0 or block_align == 0:
                    raise MalformedFileError(
                        f"Invalid `fmt ` parameters: sample_rate={sample_rate}, block_align={block_align}"
                    )
                have_fmt = True

            elif cid == b"fact":
                if eff_size >= 4:
                    fact_samples = struct.unpack("<I", fh.read(4))[0]

            elif cid == b"plst":
                have_plst = True

            elif cid == b"data":
                data_size = eff_size
                have_data = True

            elif cid == b"bext":
                bext_bytes = fh.read(min(eff_size, 346))
                bext = _parse_bext(bext_bytes)

            elif cid == b"cue ":
                if eff_size > 64 * 1024 * 1024:
                    raise MalformedFileError(f"`cue ` chunk unexpectedly large ({eff_size} bytes)")
                raw_cues.extend(_parse_cue_chunk(fh.read(eff_size), warnings))

            elif cid == b"LIST":
                if eff_size < 4:
                    warnings.append(f"LIST chunk at offset {pos} shorter than 4 bytes")
                else:
                    list_type = fh.read(4)
                    if list_type == b"adtl":
                        # Check if declared LIST/adtl size stops early before more adtl subchunks.
                        cand_end = payload_offset + eff_size
                        if cand_end < parse_limit:
                            fh.seek(cand_end)
                            peek = fh.read(4)
                            if peek in _TEXT_ADTL_SUBCHUNKS:
                                recovered = _try_extend_truncated_list(
                                    fh,
                                    payload_offset,
                                    eff_size,
                                    parse_limit,
                                    form,
                                    ds64_data_size,
                                    ds64_map,
                                )
                                if recovered is None:
                                    raise MalformedFileError(
                                        f"LIST/adtl chunk at offset {pos} has truncated size ({eff_size}) "
                                        f"that cannot be unambiguously recovered"
                                    )
                                warnings.append(
                                    f"Recovered truncated LIST/adtl size from {eff_size} to {recovered} bytes"
                                )
                                eff_size = recovered
                        if eff_size > 64 * 1024 * 1024:
                            raise MalformedFileError(
                                f"LIST/adtl chunk unexpectedly large ({eff_size} bytes)"
                            )
                        fh.seek(payload_offset + 4)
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
                if next_pos < parse_limit:
                    # Detect missing pad byte after an odd-length top-level chunk if and only if
                    # skipping no pad byte yields a valid header chain to parse_limit while skipping
                    # 1 byte does not.
                    no_pad_ok = _chain_reaches_end(
                        fh, next_pos, parse_limit, form, ds64_data_size, ds64_map
                    )
                    with_pad_ok = _chain_reaches_end(
                        fh, next_pos + 1, parse_limit, form, ds64_data_size, ds64_map
                    )
                    if no_pad_ok and not with_pad_ok:
                        warnings.append(
                            f"Chunk {cid!r} (odd size {eff_size}) missing pad byte before next chunk"
                        )
                    else:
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

    # Determine frame_count safely for PCM/float/EXTENSIBLE vs compressed formats.
    is_uncompressed = audio_format in (1, 3) or (
        audio_format == 0xFFFE and subformat_guid in (_SUBFORMAT_PCM, _SUBFORMAT_IEEE_FLOAT)
    )
    if is_uncompressed:
        frame_count = data_size // block_align
    elif fact_samples is not None:
        frame_count = fact_samples
    else:
        raise MalformedFileError(
            f"Compressed WAV format 0x{audio_format:04x} has no `fact` chunk; cannot compute frame count"
        )

    # Resolve cue point positions: use dwSampleOffset for `data` cues when no `plst` chunk exists.
    markers: list[Marker] = []
    for cue_id, position, fcc, chunk_start, block_start, sample_offset in raw_cues:
        if fcc == "data" and not have_plst:
            if position != 0 and sample_offset != 0 and position != sample_offset:
                warnings.append(
                    f"cue[{cue_id}] dwPosition ({position}) disagrees with dwSampleOffset "
                    f"({sample_offset}); using dwSampleOffset"
                )
                frame = sample_offset
            elif sample_offset != 0:
                frame = sample_offset
            else:
                frame = position
        else:
            frame = position
        markers.append(
            Marker(
                id=cue_id,
                frame=frame,
                fcc_chunk=fcc,
                chunk_start=chunk_start,
                block_start=block_start,
                sample_offset=frame,
            )
        )

    orphan_subchunks: list[AdtlSubchunk] = []
    if adtl_payloads:
        orphan_subchunks = _attach_adtl(
            markers, adtl_payloads, warnings, label_encoding=label_encoding
        )

    ids = [m.id for m in markers]
    if len(ids) != len(set(ids)):
        warnings.append("Duplicate cue IDs present")
    frames = [m.frame for m in markers]
    if frames != sorted(frames):
        warnings.append("Cue points are not sorted by frame")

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
        orphan_subchunks=orphan_subchunks,
        ds64_sample_count=ds64_sample_count,
        ds64_table=ds64_table,
        have_plst=have_plst,
        trailing_offset=trailing_offset,
        trailing_size=trailing_size,
        warnings=warnings,
    )


def deduplicate_and_sort_markers(markers: list[Marker]) -> list[Marker]:
    """Deterministically deduplicate cue IDs (preserving ID 0) and stably sort by frame."""
    used: set[int] = set()
    next_id = 1
    out: list[Marker] = []
    for m in markers:
        old_id = m.id
        cid = m.id
        if cid in used or cid < 0:
            while next_id in used:
                next_id += 1
            cid = next_id
        used.add(cid)

        new_extras: list[AdtlSubchunk] = []
        for sc in m.extra_subchunks:
            if cid != old_id and sc.cue_id == old_id and len(sc.payload) >= 4:
                new_payload = struct.pack("<I", cid & 0xFFFFFFFF) + sc.payload[4:]
                new_extras.append(AdtlSubchunk(sc.chunk_id, cid, new_payload))
            else:
                new_extras.append(sc)

        new_ltxt = None
        if m.ltxt is not None:
            new_ltxt = LtxtEntry(
                length=m.ltxt.length,
                purpose=m.ltxt.purpose,
                country=m.ltxt.country,
                language=m.ltxt.language,
                dialect=m.ltxt.dialect,
                codepage=m.ltxt.codepage,
                text=m.ltxt.text,
                text_raw=m.ltxt.text_raw,
            )

        out.append(
            Marker(
                id=cid,
                frame=m.frame,
                fcc_chunk=m.fcc_chunk,
                chunk_start=m.chunk_start,
                block_start=m.block_start,
                sample_offset=m.frame,
                labl=m.labl,
                note=m.note,
                ltxt=new_ltxt,
                labl_raw=m.labl_raw,
                note_raw=m.note_raw,
                extra_subchunks=new_extras,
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
    """Serialize `cue ` chunk payload, always setting both dwPosition and dwSampleOffset."""
    parts = [struct.pack("<I", len(markers))]
    for m in markers:
        fcc = _pack_fourcc(m.fcc_chunk, b"data")
        frame_u32 = m.frame & 0xFFFFFFFF
        parts.append(
            struct.pack(
                "<II4sIII",
                m.id & 0xFFFFFFFF,
                frame_u32,
                fcc,
                m.chunk_start & 0xFFFFFFFF,
                m.block_start & 0xFFFFFFFF,
                frame_u32,
            )
        )
    return b"".join(parts)


def build_adtl_payload(
    markers: list[Marker],
    orphan_subchunks: list[AdtlSubchunk] | None = None,
) -> bytes | None:
    """Serialize `LIST/adtl` chunk payload preserving raw bytes and extra/orphan subchunks."""
    subchunks: list[bytes] = []
    for m in markers:
        cid = m.id & 0xFFFFFFFF
        if m.labl_raw is not None:
            subchunks.append(_pack_subchunk(b"labl", struct.pack("<I", cid) + m.labl_raw + b"\x00"))
        elif m.labl is not None:
            subchunks.append(
                _pack_subchunk(b"labl", struct.pack("<I", cid) + m.labl.encode("utf-8") + b"\x00")
            )

        if m.note_raw is not None:
            subchunks.append(_pack_subchunk(b"note", struct.pack("<I", cid) + m.note_raw + b"\x00"))
        elif m.note is not None:
            subchunks.append(
                _pack_subchunk(b"note", struct.pack("<I", cid) + m.note.encode("utf-8") + b"\x00")
            )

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
            if m.ltxt.text_raw is not None:
                text_bytes = (m.ltxt.text_raw + b"\x00") if m.ltxt.text_raw else b""
            elif m.ltxt.text:
                cp_codec = resolve_codepage_codec(m.ltxt.codepage)
                if cp_codec is not None:
                    try:
                        text_bytes = m.ltxt.text.encode(cp_codec) + b"\x00"
                    except UnicodeEncodeError:
                        text_bytes = m.ltxt.text.encode("utf-8") + b"\x00"
                else:
                    text_bytes = m.ltxt.text.encode("utf-8") + b"\x00"
            else:
                text_bytes = b""
            subchunks.append(_pack_subchunk(b"ltxt", hdr + text_bytes))

        for extra in m.extra_subchunks:
            subchunks.append(_pack_subchunk(extra.chunk_id, extra.payload))

    if orphan_subchunks:
        for orphan in orphan_subchunks:
            subchunks.append(_pack_subchunk(orphan.chunk_id, orphan.payload))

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
    out_path: Path,
    input_paths: list[Path],
    in_place: bool,
    force: bool = False,
) -> None:
    """Refuse to overwrite input without --in-place, or unrelated existing -o without --force."""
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
    if out_path.exists() and not force:
        raise SafetyRefusalError(
            f"Refusing to overwrite existing output file {out_path}; pass --force to replace it"
        )


def publish_temp(tmp_path: Path, path: Path, *, overwrite: bool) -> None:
    """Publish the completed inode without a check-then-replace race."""
    if overwrite:
        os.replace(tmp_path, path)
        return
    try:
        # Same-directory hard links create an entry only when the name is free.
        # A filesystem without hard links must fail closed.
        os.link(tmp_path, path)
    except FileExistsError as exc:
        raise SafetyRefusalError(f"Output already exists: {path}") from exc
    tmp_path.unlink()


def write_wav_streaming(
    target_doc: WavDocument,
    markers: list[Marker],
    out_path: Path,
    *,
    orphan_subchunks: list[AdtlSubchunk] | None = None,
    normalize_chunks: bool = False,
    overwrite: bool = False,
) -> None:
    """Atomically write a new WAV/RF64 file preserving target's data & unknown chunks.

    Preserves existing file mode when overwriting, or applies process umask for new files.
    """
    cue_payload = build_cue_payload(markers) if markers else None
    adtl_payload = build_adtl_payload(markers, orphan_subchunks=orphan_subchunks)

    preserved = [
        c for c in target_doc.chunks if not c.is_cue_or_adtl and c.chunk_id != b"ds64"
    ]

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

    target_mode: int | None = None
    if overwrite and out_path.exists():
        try:
            target_mode = stat.S_IMODE(out_path.stat().st_mode)
        except OSError:
            target_mode = None
    if target_mode is None:
        target_mode = 0o666 & ~current_umask()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(out_path.parent),
        prefix=".wavcues-",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    ACTIVE_TEMP_FILES.add(tmp_path)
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
                        if use_rf64
                        and (
                            span.chunk_id == b"data"
                            and (
                                (target_doc.format == "RF64" and span.declared_size == RIFF_MAX_SIZE)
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

            if target_doc.trailing_offset is not None and target_doc.trailing_size > 0:
                _stream_copy(src, dst, target_doc.trailing_offset, target_doc.trailing_size)

            dst.flush()

        os.chmod(tmp_path, target_mode)
        publish_temp(tmp_path, out_path, overwrite=overwrite)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        ACTIVE_TEMP_FILES.discard(tmp_path)
