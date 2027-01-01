"""Streaming RIFF/WAVE and RF64 parser and atomic chunk-preserving writer.

PCM audio (`data`) and unknown chunks (`bext`, `iXML`, `smpl`, `LIST/INFO`,
custom chunks) are streamed directly between files in fixed-size blocks and
never decoded or loaded into RAM.
"""

from __future__ import annotations

import io
import os
import stat
import struct
import tempfile
from collections import defaultdict, deque
from dataclasses import replace
from pathlib import Path
from typing import BinaryIO

from .elsewhere import OtherMarkers, find_other_markers, may_hold_markers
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
from .publish import publish_temp

STREAM_BLOCK_SIZE = 4 * 1024 * 1024  # 4 MiB streaming buffer
RIFF_MAX_SIZE = 0xFFFFFFFF
MAX_CHUNKS = 100_000
MAX_ADTL_BYTES = 64 * 1024 * 1024
MAX_CUE_BYTES = 64 * 1024 * 1024
MAX_DS64_PADDING = 64 * 1024
_KNOWN_ADTL_SUBCHUNKS = {b"labl", b"note", b"ltxt", b"file"}
_TEXT_ADTL_SUBCHUNKS = {b"labl", b"note", b"ltxt"}
_MAX_SMPL_LOOPS = 100_000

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
        return raw[:-1]
    warnings.append(f"{label} missing NUL terminator")
    return raw


def _shown(raw: bytes, label: str, warnings: list[str]) -> bytes:
    """Text ends at its first NUL. Writers may pad fields to a fixed width after it."""
    text, _, rest = raw.partition(b"\x00")
    if rest.strip(b"\x00"):
        warnings.append(f"{label} has bytes after its NUL terminator that are not shown")
    return text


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
    fh: BinaryIO, pos: int, limit: int, sizes: dict[bytes, deque[int]],
) -> bool:
    """Check one strictly padded suffix without consuming RF64 table entries."""
    seen: dict[bytes, int] = defaultdict(int)
    for _ in range(MAX_CHUNKS):
        if pos == limit:
            return True
        if pos + 1 == limit:
            fh.seek(pos)
            return fh.read(1) == b"\x00"
        if pos + 8 > limit:
            return False
        fh.seek(pos)
        cid, size = struct.unpack("<4sI", fh.read(8))
        if not _is_valid_fourcc(cid):
            return False
        if size == RIFF_MAX_SIZE:
            if seen[cid] >= len(sizes.get(cid, ())):
                return False
            size = sizes[cid][seen[cid]]
            seen[cid] += 1
        pos += 8 + size
        if size & 1 and pos < limit:
            pos += 1
    raise MalformedFileError("Chunk lookahead exceeded the supported count")


def _pad_present(
    fh: BinaryIO, end: int, limit: int, sizes: dict[bytes, deque[int]],
) -> bool:
    if end == limit:
        return False
    fh.seek(end)
    if not _is_valid_fourcc(fh.read(4)):
        return True
    if not _chain_reaches_end(fh, end, limit, sizes):
        return True
    if _chain_reaches_end(fh, end + 1, limit, sizes):
        raise _AmbiguousPadError(f"Ambiguous pad byte at offset {end}")
    return False


class _AmbiguousPadError(MalformedFileError):
    """Both readings of a pad byte lead to a complete chunk chain."""


def _frame_adtl(payload: bytes) -> list[tuple[bytes, bytes, bytes]]:
    """Split a LIST/adtl payload into (ID, data, pad). An absent pad is b""."""
    items: list[tuple[bytes, bytes, bytes]] = []
    pos = 4
    stream = io.BytesIO(payload)
    total = len(payload)
    while pos < total:
        # Tolerate a single trailing NUL pad byte at end of LIST chunk.
        if total - pos == 1 and payload[pos] == 0:
            break
        if pos + 8 > total or len(items) >= MAX_CHUNKS:
            raise MalformedFileError(f"Invalid LIST/adtl subchunk count or header at {pos}")
        scid, scsize = struct.unpack_from("<4sI", payload, pos)
        if not _is_valid_fourcc(scid):
            raise MalformedFileError(f"Invalid adtl chunk ID at {pos}")
        start = pos + 8
        end = start + scsize
        if end > total:
            raise MalformedFileError(
                f"LIST/adtl subchunk {_name(scid)} at offset {pos} declares {scsize} bytes "
                f"exceeding LIST payload ({total} bytes)"
            )
        pos = end
        if scsize & 1 and _pad_present(stream, end, total, {}):
            pos += 1
        items.append((scid, payload[start:end], payload[end:pos]))
    return items


def _frame_unpadded_adtl(payload: bytes) -> list[tuple[bytes, bytes, bytes]] | None:
    """Frame a list from a writer that never pads, or return None.

    Every declared size must lead exactly to another standard ID and the last one
    exactly to the end of the list. A pad byte anywhere breaks that chain.
    """
    items: list[tuple[bytes, bytes, bytes]] = []
    pos = 4
    while pos < len(payload):
        if pos + 8 > len(payload) or len(items) >= MAX_CHUNKS:
            return None
        scid, scsize = struct.unpack_from("<4sI", payload, pos)
        end = pos + 8 + scsize
        if scid.lower() not in _KNOWN_ADTL_SUBCHUNKS or end > len(payload):
            return None
        items.append((scid, payload[pos + 8:end], b""))
        pos = end
    return items


def _parse_smpl_loops(payload: bytes) -> list[tuple[int, int]]:
    """Return (start, end) of each loop in a `smpl` chunk. Short chunks end the list."""
    if len(payload) < 36:
        return []
    count = min(struct.unpack_from("<I", payload, 28)[0], (len(payload) - 36) // 24)
    return [struct.unpack_from("<II", payload, 36 + i * 24 + 8) for i in range(count)]


def _trailing_marker_chunk(fh: BinaryIO, offset: int) -> bytes | None:
    """Return the ID if the bytes after the container start like a marker chunk."""
    fh.seek(offset)
    head = fh.read(13)
    for start in (0, 1) if head[:1] == b"\0" else (0,):
        cid, list_type = head[start : start + 4], head[start + 8 : start + 12]
        if cid.lower() == b"cue " or (cid.lower() == b"list" and list_type.lower() == b"adtl"):
            return cid
    return None


def _standard_adtl_id(scid: bytes, data: bytes) -> bytes:
    """Read other spellings of a known ID. Keep one whose content does not fit it."""
    known = scid.lower()
    fits = {
        b"labl": len(data) >= 4,
        b"note": len(data) >= 4,
        b"ltxt": len(data) >= 20 and data[8:12].isascii(),
        b"file": True,
    }
    return known if fits.get(known, False) else scid


def _read_cue_variant(payload: bytes) -> list[tuple[int, int, str, int, int, int]] | None:
    """Read a chunk such as `CUE `. Another program may use that ID for something else."""
    try:
        entries = _parse_cue_chunk(payload, [])
    except MalformedFileError:
        return None
    return entries if all(entry[2].isascii() for entry in entries) else None


def _is_readable_adtl(payload: bytes) -> bool:
    try:
        items = _parse_adtl_subchunks(payload, [])
    except MalformedFileError:
        return False
    return all(scid != b"ltxt" or data[8:12].isascii() for scid, _, data, *_ in items)


def _name(raw: bytes) -> str:
    return repr(raw.decode("latin-1"))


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
        raise MalformedFileError("Unexpected trailing bytes in cue chunk")
    if count > MAX_CHUNKS:
        raise MalformedFileError("Too many cue points")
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
) -> list[tuple[bytes, int | None, bytes, str | None, LtxtEntry | None, bytes]]:
    """Parse all subchunks inside a LIST/adtl payload (including leading b'adtl').

    Returns a list of tuples:
      (subchunk_id, cue_id_or_None, raw_payload_bytes, decoded_text_or_None, ltxt_entry_or_None, pad)
    Every subchunk is kept so secondary labl/note/ltxt, `file`, unknown subchunks,
    and orphan subchunks are never silently dropped.
    """
    items: list[tuple[bytes, int | None, bytes, str | None, LtxtEntry | None, bytes]] = []
    try:
        frames = _frame_adtl(payload)
    except _AmbiguousPadError:
        raise
    except MalformedFileError:
        unpadded = _frame_unpadded_adtl(payload)
        if unpadded is None:
            raise
        frames = unpadded
    for scid, data, pad in frames:
        scid = _standard_adtl_id(scid, data)
        if len(data) & 1 and not pad:
            warnings.append(f"LIST/adtl subchunk {_name(scid)} missing pad byte")
        pad = pad or b"\x00"

        if scid == b"labl" and len(data) >= 4:
            cue_id = struct.unpack_from("<I", data, 0)[0]
            raw_text = _extract_raw_cstr(data[4:], f"labl[{cue_id}]", warnings)
            text = decode_display_bytes(
                _shown(raw_text, f"labl[{cue_id}]", warnings),
                f"labl[{cue_id}]",
                label_encoding=label_encoding,
                warnings=warnings,
            )
            items.append((scid, cue_id, data, text, None, pad))
        elif scid == b"note" and len(data) >= 4:
            cue_id = struct.unpack_from("<I", data, 0)[0]
            raw_text = _extract_raw_cstr(data[4:], f"note[{cue_id}]", warnings)
            text = decode_display_bytes(
                _shown(raw_text, f"note[{cue_id}]", warnings),
                f"note[{cue_id}]",
                label_encoding=label_encoding,
                warnings=warnings,
            )
            items.append((scid, cue_id, data, text, None, pad))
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
                    _shown(raw_text, f"ltxt[{cue_id}]", warnings),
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
            items.append((scid, cue_id, data, text, entry, pad))
        else:
            cue_id = struct.unpack_from("<I", data, 0)[0] if scid == b"file" and len(data) >= 4 else None
            if scid in _TEXT_ADTL_SUBCHUNKS:
                raise MalformedFileError(f"LIST/adtl subchunk {_name(scid)} is too short ({len(data)} bytes)")
            items.append((scid, cue_id, data, None, None, pad))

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
    other_items: list[AdtlSubchunk] = []

    for payload in adtl_payloads:
        for scid, cue_id, raw_data, text, ltxt_entry, pad in _parse_adtl_subchunks(
            payload, warnings, label_encoding=label_encoding
        ):
            if scid == b"labl" and cue_id is not None and text is not None:
                lbl_queues[cue_id].append((_extract_raw_cstr(raw_data[4:], f"labl[{cue_id}]", []), text))
            elif scid == b"note" and cue_id is not None and text is not None:
                note_queues[cue_id].append((_extract_raw_cstr(raw_data[4:], f"note[{cue_id}]", []), text))
            elif scid == b"ltxt" and cue_id is not None and ltxt_entry is not None:
                ltxt_queues[cue_id].append(ltxt_entry)
            else:
                other_items.append(AdtlSubchunk(scid, cue_id, raw_data, pad))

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
                _uint(le.length),
                purpose,
                _uint(le.country, 16),
                _uint(le.language, 16),
                _uint(le.dialect, 16),
                _uint(le.codepage, 16),
            )
            txt_b = (le.text_raw + b"\x00") if le.text_raw is not None else b""
            sc = AdtlSubchunk(b"ltxt", cue_id, hdr + txt_b)
            if owner is not None:
                owner.extra_subchunks.append(sc)
            else:
                orphans.append(sc)

    # Attach `file` and unknown subchunks to matching marker when cue_id matches; else orphan.
    for sc in other_items:
        cue_id = sc.cue_id
        if cue_id is not None and by_id.get(cue_id):
            by_id[cue_id][0].extra_subchunks.append(sc)
        else:
            orphans.append(sc)

    if orphans:
        orphan_desc = sorted({
            (sc.chunk_id.decode("ascii"), str(sc.cue_id)) for sc in orphans
        })
        warnings.append(f"Orphan or unattached LIST/adtl subchunks: {orphan_desc}")
    return orphans


def parse_wav(
    path: Path, *, label_encoding: str | None = None, repair: bool = False
) -> WavDocument:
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
    adtl_bytes = 0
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
    have_standard_adtl = False

    ds64_data_size: int | None = None
    ds64_sample_count: int | None = None
    ds64_riff_64: int | None = None
    ds64_table: list[tuple[bytes, int]] = []
    sizes: dict[bytes, deque[int]] = defaultdict(deque)

    trailing_offset: int | None = None
    trailing_size = 0
    other_markers: list[OtherMarkers] = []
    loops: list[tuple[int, int]] = []

    with path.open("rb") as fh:
        header = fh.read(12)
        form, declared_riff_size, wave = struct.unpack("<4sI4s", header)
        if form == b"BW64":
            raise MalformedFileError(
                f"Unsupported container BW64; only RIFF/WAVE and RF64 are supported: {path}"
            )
        if form not in (b"RIFF", b"RF64") or wave != b"WAVE":
            raise MalformedFileError(
                f"Not a RIFF/RF64 WAVE file ({_name(form)}/{_name(wave)}): {path}"
            )
        fmt_name = form.decode("ascii")

        # A complete declared container always wins, regardless of the suffix.
        parse_limit = file_size
        if form == b"RIFF":
            parse_limit = 8 + declared_riff_size
            if parse_limit > file_size:
                if not repair:
                    raise MalformedFileError("Declared RIFF size exceeds file size")
                warnings.append("Correcting oversized RIFF declaration")
                parse_limit = file_size

        pos = 12
        while pos < parse_limit:
            if len(chunks) >= MAX_CHUNKS:
                raise MalformedFileError("Too many RIFF chunks")
            if pos + 8 > parse_limit:
                raise MalformedFileError(
                    f"Truncated chunk header at offset {pos} (limit {parse_limit})"
                )
            fh.seek(pos)
            cid, declared_size = struct.unpack("<4sI", fh.read(8))
            # Chunks that hold marker data are recognized in any letter case.
            kind = cid.lower()
            payload_offset = pos + 8
            eff_size = declared_size

            if not _is_valid_fourcc(cid):
                raise MalformedFileError(f"Invalid chunk ID at offset {pos}")
            if form == b"RF64" and pos == 12 and cid != b"ds64":
                raise MalformedFileError("RF64 requires ds64 as its first chunk")
            # A top-level text chunk could also be a continuation of an undersized LIST.
            if cid in _KNOWN_ADTL_SUBCHUNKS and have_standard_adtl:
                raise MalformedFileError(
                    f"LIST/adtl declared size appears truncated: encountered {_name(cid)} at top level (offset {pos})"
                )

            if form == b"RF64" and declared_size == RIFF_MAX_SIZE:
                if not sizes[cid]:
                    raise MalformedFileError(f"RF64 chunk {_name(cid)} lacks a ds64 entry")
                eff_size = sizes[cid].popleft()

            end = payload_offset + eff_size
            if end > parse_limit:
                # Only repair a declaration cutting through a known payload. Never
                # extend a container ending at a complete chunk boundary.
                if repair and end <= file_size and payload_offset < parse_limit:
                    warnings.append("Correcting undersized container declaration")
                    parse_limit = file_size
                else:
                    raise MalformedFileError(
                        f"Chunk {_name(cid)} at offset {pos} declares {eff_size} bytes "
                        f"which exceeds container limit {parse_limit}"
                    )

            list_type: bytes | None = None
            is_marker_chunk = False
            if cid == b"ds64":
                if form != b"RF64" or pos != 12 or eff_size < 28:
                    raise MalformedFileError("Invalid ds64 location or length")
                ds64_riff_64, ds64_data_size, ds64_sample_count, table_len = struct.unpack(
                    "<QQQI", fh.read(28)
                )
                padding = eff_size - 28 - table_len * 12
                if table_len > MAX_CHUNKS or not 0 <= padding <= MAX_DS64_PADDING:
                    raise MalformedFileError("Unsupported ds64 table length or extension")
                sizes[b"data"].append(ds64_data_size)
                for _ in range(table_len):
                    tid, tsize = struct.unpack("<4sQ", fh.read(12))
                    ds64_table.append((tid, tsize))
                    sizes[tid].append(tsize)
                # Pro Tools reserves zeroed room for table entries it does not count.
                if any(fh.read(padding)):
                    raise MalformedFileError("Unsupported ds64 table length or extension")
                parse_limit = 8 + ds64_riff_64
                if parse_limit > file_size:
                    if not repair:
                        raise MalformedFileError("Declared RF64 size exceeds file size")
                    warnings.append("Correcting oversized RF64 declaration")
                    parse_limit = file_size
                if parse_limit < end:
                    raise MalformedFileError("RF64 size ends inside ds64")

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

            elif kind == b"plst":
                warnings.append(f"The {_name(cid)} chunk may be a playlist. It is not read")

            elif cid == b"data":
                if have_data:
                    raise MalformedFileError("Multiple data chunks are unsupported")
                data_size = eff_size
                have_data = True

            elif kind == b"bext":
                bext_bytes = fh.read(min(eff_size, 346))
                bext = _parse_bext(bext_bytes)

            elif kind == b"cue " and cid != b"cue ":
                entries = None
                if eff_size <= MAX_CUE_BYTES:
                    entries = _read_cue_variant(fh.read(eff_size))
                if entries is None or len(raw_cues) + len(entries) > MAX_CHUNKS:
                    warnings.append(f"The {_name(cid)} chunk could not be read as cue points")
                else:
                    raw_cues.extend(entries)
                    is_marker_chunk = True

            elif cid == b"cue ":
                is_marker_chunk = True
                if eff_size > MAX_CUE_BYTES:
                    raise MalformedFileError(f"`cue ` chunk unexpectedly large ({eff_size} bytes)")
                raw_cues.extend(_parse_cue_chunk(fh.read(eff_size), warnings))
                if len(raw_cues) > MAX_CHUNKS:
                    raise MalformedFileError("Too many cue points")

            elif kind == b"list":  # Zoom handheld recorders write `list`
                if eff_size < 4:
                    raise MalformedFileError(f"LIST chunk at offset {pos} shorter than 4 bytes")
                else:
                    list_type = fh.read(4)
                    if list_type == b"adtl":
                        is_marker_chunk = have_standard_adtl = True
                        adtl_bytes += eff_size
                        if adtl_bytes > MAX_ADTL_BYTES:
                            raise MalformedFileError(
                                f"LIST/adtl chunk unexpectedly large ({eff_size} bytes)"
                            )
                        fh.seek(payload_offset + 4)
                        adtl_payloads.append(list_type + fh.read(eff_size - 4))
                    elif list_type.lower() == b"adtl":
                        payload = b""
                        if adtl_bytes + eff_size <= MAX_ADTL_BYTES:
                            payload = list_type + fh.read(eff_size - 4)
                        if payload and _is_readable_adtl(payload):
                            is_marker_chunk = True
                            adtl_bytes += eff_size
                            adtl_payloads.append(payload)
                        else:
                            warnings.append(f"The {_name(list_type)} list could not be read as labels")

            elif kind == b"smpl":
                loops += _parse_smpl_loops(fh.read(min(eff_size, 36 + _MAX_SMPL_LOOPS * 24)))

            elif may_hold_markers(cid):
                found = find_other_markers(cid, eff_size, fh.read)
                if found is not None:
                    other_markers.append(found)

            elif kind in _TEXT_ADTL_SUBCHUNKS:
                warnings.append(f"The {_name(cid)} chunk outside LIST/adtl is not read")

            pad = b""
            if eff_size & 1:
                if _pad_present(fh, end, parse_limit, sizes):
                    fh.seek(end)
                    pad = fh.read(1)
                elif repair:
                    warnings.append(f"Restoring missing pad after {_name(cid)}")
                else:
                    raise MalformedFileError(f"Missing pad after {_name(cid)}")
            chunks.append(
                ChunkSpan(
                    cid, declared_size, eff_size, payload_offset, list_type, pad, is_marker_chunk
                )
            )
            pos = end + len(pad)

        if parse_limit < file_size:
            trailing_offset = parse_limit
            trailing_size = file_size - parse_limit
            warnings.append(f"{trailing_size} trailing byte(s) outside the container are not read")
            stray = _trailing_marker_chunk(fh, trailing_offset)
            if stray is not None:
                warnings.append(f"The {_name(stray)} chunk after the end of the container is not read")

    if any(q for cid, q in sizes.items() if cid != b"data"):
        raise MalformedFileError("Unused ds64 table entries")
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
        frame = position
        if fcc == "data" and not have_plst:
            frame = sample_offset
            if position and position != sample_offset:
                warnings.append(
                    f"cue[{cue_id}] dwPosition ({position}) disagrees with dwSampleOffset "
                    f"({sample_offset}). Using dwSampleOffset"
                )
        markers.append(
            Marker(
                id=cue_id,
                frame=frame,
                fcc_chunk=fcc,
                chunk_start=chunk_start,
                block_start=block_start,
                sample_offset=sample_offset,
                position=position,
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

    loop_ends: dict[int, list[int]] = defaultdict(list)
    for start, end in sorted(set(loops)):
        if end > start:
            loop_ends[start].append(end)
    looped = [
        (m.id, loop_ends[m.frame]) for m in markers if not m.is_region and m.frame in loop_ends
    ]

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
        other_markers=other_markers,
        looped_markers=looped,
    )


def deduplicate_and_sort_markers(
    markers: list[Marker], orphans: list[AdtlSubchunk] | None = None
) -> list[Marker]:
    """Reserve all original IDs before allocating replacements for collisions."""
    used = {sc.cue_id for sc in orphans or () if sc.cue_id is not None}
    reserved = used | {m.id for m in markers}
    next_id = 1
    out = []
    for marker in markers:
        if marker.id in used:
            while next_id in reserved:
                next_id += 1
            reserved.add(next_id)
            extras = [
                replace(sc, cue_id=next_id, payload=struct.pack("<I", next_id) + sc.payload[4:])
                if sc.cue_id == marker.id else sc
                for sc in marker.extra_subchunks
            ]
            marker = replace(marker, id=next_id, extra_subchunks=extras)
        used.add(marker.id)
        out.append(marker)
    return sorted(out, key=lambda marker: marker.frame)


def _uint(value: int, bits: int = 32) -> int:
    if not 0 <= value < (1 << bits):
        raise MalformedFileError(f"Value {value} does not fit an unsigned {bits}-bit field")
    return value


def _pack_fourcc(text: str, default: bytes = b"    ") -> bytes:
    if not text.isascii() or len(text) > 4:
        raise MalformedFileError(f"Invalid four-character code {text!r}")
    raw = text.encode("ascii")
    return raw.ljust(4, b" ") if raw else default


def _pack_subchunk(cid: bytes, payload: bytes, pad: bytes = b"\x00") -> bytes:
    out = struct.pack("<4sI", cid, len(payload)) + payload
    if len(payload) & 1:
        out += pad
    return out


def build_cue_payload(markers: list[Marker]) -> bytes:
    """Keep raw fields for untransformed cues."""
    parts = [struct.pack("<I", len(markers))]
    for m in markers:
        fcc = _pack_fourcc(m.fcc_chunk, b"data")
        position = m.frame if m.position is None else m.position
        parts.append(
            struct.pack(
                "<II4sIII",
                _uint(m.id),
                _uint(position),
                fcc,
                _uint(m.chunk_start),
                _uint(m.block_start),
                _uint(m.effective_sample_offset()),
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
        cid = _uint(m.id)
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
                _uint(m.ltxt.length),
                purpose,
                _uint(m.ltxt.country, 16),
                _uint(m.ltxt.language, 16),
                _uint(m.ltxt.dialect, 16),
                _uint(m.ltxt.codepage, 16),
            )
            if m.ltxt.text_raw is not None:
                text_bytes = m.ltxt.text_raw + b"\x00"
            elif m.ltxt.text:
                codec = resolve_codepage_codec(m.ltxt.codepage) if m.ltxt.codepage else "utf-8"
                if codec is None:
                    raise MalformedFileError(f"Unsupported ltxt codepage {m.ltxt.codepage}")
                try:
                    text_bytes = m.ltxt.text.encode(codec) + b"\x00"
                except UnicodeEncodeError as exc:
                    raise MalformedFileError(f"Region text cannot be encoded as {codec}") from exc
            else:
                text_bytes = b""
            subchunks.append(_pack_subchunk(b"ltxt", hdr + text_bytes))

        for extra in m.extra_subchunks:
            subchunks.append(_pack_subchunk(extra.chunk_id, extra.payload, extra.pad))

    if orphan_subchunks:
        for orphan in orphan_subchunks:
            subchunks.append(_pack_subchunk(orphan.chunk_id, orphan.payload, orphan.pad))

    if not subchunks:
        return None
    if len(subchunks) > MAX_CHUNKS or 4 + sum(map(len, subchunks)) > MAX_ADTL_BYTES:
        raise MalformedFileError("Combined adtl metadata exceeds supported limits")
    payload = b"adtl" + b"".join(subchunks)
    # Kept pad bytes can, by coincidence, make a new neighbor ambiguous.
    try:
        framed = [_pack_subchunk(*item) for item in _frame_adtl(payload)]
    except MalformedFileError as exc:
        raise MalformedFileError(f"Nothing written: the adtl list would be unreadable ({exc})") from exc
    if framed != subchunks:
        raise MalformedFileError("Nothing written: the adtl list would be read back differently")
    return payload


def _check_written(path: Path, plan: list[tuple]) -> None:
    """Refuse to publish a file that this parser cannot read back as planned.

    Non-zero pad bytes are preserved. Next to new chunk sizes, one can rarely make
    the chunk chain readable in two ways.
    """
    expected = [
        (item[1].chunk_id, item[1].effective_size) if item[0] == "copy"
        else (item[1], len(item[2]))
        for item in plan
    ]
    try:
        written = parse_wav(path)
    except MalformedFileError as exc:
        raise MalformedFileError(f"Nothing written: the output would be unreadable ({exc})") from exc
    if [
        (c.chunk_id, c.effective_size) for c in written.chunks if c.chunk_id != b"ds64"
    ] != expected:
        raise MalformedFileError("Nothing written: the output would be read back differently")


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
    if target_doc.have_plst:
        raise MalformedFileError("Playlist WAVs support list only")
    if len(markers) > MAX_CHUNKS:
        raise MalformedFileError("Too many output cue points")
    cue_payload = build_cue_payload(markers) if markers else None
    adtl_payload = build_adtl_payload(markers, orphan_subchunks=orphan_subchunks)

    preserved = [
        c for c in target_doc.chunks if not c.is_marker_chunk and c.chunk_id != b"ds64"
    ]

    plan: list[tuple] = []
    if normalize_chunks:
        fmt_chunks = [c for c in preserved if c.chunk_id == b"fmt "]
        bext_chunks = [c for c in preserved if c.chunk_id.lower() == b"bext"]
        data_chunks = [c for c in preserved if c.chunk_id == b"data"]
        other_chunks = [
            c for c in preserved
            if c.chunk_id not in (b"fmt ", b"data") and c.chunk_id.lower() != b"bext"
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
            if span.chunk_id != b"data" and span.declared_size == RIFF_MAX_SIZE:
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

    if len(plan) + int(use_rf64) > MAX_CHUNKS:
        raise MalformedFileError("Too many output chunks")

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
        with os.fdopen(fd, "wb") as dst, target_doc.path.open("rb") as src:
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
                    dst.write(struct.pack("<4sI", span.chunk_id, span.declared_size))
                    _stream_copy(src, dst, span.payload_offset, span.effective_size)
                    if span.effective_size & 1:
                        dst.write(span.pad or b"\x00")
                else:
                    _, cid, payload = item
                    dst.write(struct.pack("<4sI", cid, len(payload)))
                    dst.write(payload)
                    if len(payload) & 1:
                        dst.write(b"\x00")

            if target_doc.trailing_offset is not None and target_doc.trailing_size > 0:
                _stream_copy(src, dst, target_doc.trailing_offset, target_doc.trailing_size)

            dst.flush()

        _check_written(tmp_path, plan)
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
