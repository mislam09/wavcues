"""Structured data model for WAV markers, regions, BEXT metadata, and chunks.

Strictly keeps `cue `, `labl`, `note`, and `ltxt` fields separate so fields
never overwrite or merge into one another. Original raw bytes for text
subchunks are preserved whenever the text is not edited.
"""

from __future__ import annotations

import codecs
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .elsewhere import OtherMarkers

# Common RIFF/Windows codepage IDs used in `ltxt.wCodePage`.
_CODEPAGE_MAP: dict[int, str] = {
    932: "cp932",
    936: "gbk",
    949: "cp949",
    950: "big5",
    1250: "cp1250",
    1251: "cp1251",
    1252: "cp1252",
    1253: "cp1253",
    1254: "cp1254",
    1255: "cp1255",
    1256: "cp1256",
    1257: "cp1257",
    1258: "cp1258",
    10000: "mac_roman",
    20127: "ascii",
    28591: "latin_1",
    28592: "iso8859_2",
    28605: "iso8859_15",
    65001: "utf-8",
}


def resolve_codepage_codec(codepage: int) -> str | None:
    """Return a Python codec name for a numeric Windows/RIFF codepage, or None."""
    if codepage <= 0:
        return None
    name = _CODEPAGE_MAP.get(codepage, f"cp{codepage}")
    try:
        codecs.lookup(name)
        return name
    except LookupError:
        return None


def decode_display_bytes(
    raw: bytes,
    label: str,
    *,
    codepage: int = 0,
    label_encoding: str | None = None,
    warnings: list[str] | None = None,
) -> str:
    """Decode raw subchunk text bytes strictly without ever producing U+FFFD.

    Order:
    1. If `codepage > 0` (from `ltxt.wCodePage`) resolves to a known codec, try it strictly.
    2. Otherwise try UTF-8 strictly.
    3. If decoding fails and `label_encoding` was explicitly given, try it strictly.
    4. Otherwise return ASCII with backslash-escaped bytes and append a warning.
    """
    if not raw:
        return ""

    if codepage > 0:
        cp_codec = resolve_codepage_codec(codepage)
        if cp_codec is not None:
            try:
                return raw.decode(cp_codec, errors="strict")
            except UnicodeDecodeError:
                pass

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    if label_encoding is not None:
        try:
            return raw.decode(label_encoding)
        except UnicodeError:
            pass
    if warnings is not None:
        warnings.append(
            f"{label} contains non-UTF-8 bytes. Displaying escapes (try --label-encoding)"
        )
    return raw.decode("ascii", errors="backslashreplace")


@dataclass(frozen=True)
class AdtlSubchunk:
    """Preserved raw subchunk inside LIST/adtl (extra labl/ltxt, file, unknown, orphan)."""

    chunk_id: bytes
    cue_id: int | None
    payload: bytes
    pad: bytes = b"\x00"


@dataclass
class LtxtEntry:
    """RIFF LIST/adtl `ltxt` subchunk fields."""

    length: int
    purpose: str = "rgn "
    country: int = 0
    language: int = 0
    dialect: int = 0
    codepage: int = 0
    text: str = ""
    text_raw: bytes | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "length": self.length,
            "purpose": self.purpose,
            "country": self.country,
            "language": self.language,
            "dialect": self.dialect,
            "codepage": self.codepage,
            "text": self.text,
        }


@dataclass
class Marker:
    """A WAV cue point combined with strictly separate adtl subchunk fields."""

    id: int
    frame: int
    fcc_chunk: str = "data"
    chunk_start: int = 0
    block_start: int = 0
    sample_offset: int | None = None
    position: int | None = None
    labl: str | None = None
    note: str | None = None
    ltxt: LtxtEntry | None = None
    labl_raw: bytes | None = None
    note_raw: bytes | None = None
    extra_subchunks: list[AdtlSubchunk] = field(default_factory=list)

    def effective_sample_offset(self) -> int:
        return self.frame if self.sample_offset is None else self.sample_offset

    @property
    def is_region(self) -> bool:
        return self.ltxt is not None and self.ltxt.length > 0

    @property
    def length(self) -> int:
        return self.ltxt.length if self.ltxt is not None else 0

    def to_dict(self, sample_rate: int) -> dict[str, Any]:
        return {
            "id": self.id,
            "frame": self.frame,
            "position": self.frame if self.position is None else self.position,
            "time_seconds": round(self.frame / sample_rate, 9) if sample_rate > 0 else 0.0,
            "fcc_chunk": self.fcc_chunk,
            "chunk_start": self.chunk_start,
            "block_start": self.block_start,
            "sample_offset": self.effective_sample_offset(),
            "labl": self.labl,
            "note": self.note,
            "ltxt": self.ltxt.to_dict() if self.ltxt is not None else None,
        }


@dataclass
class BextInfo:
    """Subset of EBU Tech 3285 Broadcast Audio Extension (`bext`) chunk."""

    time_reference: int
    description: str = ""
    originator: str = ""
    origination_date: str = ""
    origination_time: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "time_reference": self.time_reference,
            "description": self.description,
            "originator": self.originator,
            "origination_date": self.origination_date,
            "origination_time": self.origination_time,
        }


@dataclass(frozen=True)
class ChunkSpan:
    """Metadata describing a top-level RIFF/RF64 chunk on disk."""

    chunk_id: bytes
    declared_size: int
    effective_size: int
    payload_offset: int
    list_type: bytes | None = None
    pad: bytes = b""

    @property
    def key(self) -> str:
        if self.list_type is not None:
            return f"LIST/{self.list_type.decode('ascii', errors='replace')}"
        return self.chunk_id.decode("ascii", errors="replace")

    @property
    def is_cue_or_adtl(self) -> bool:
        return self.chunk_id.lower() == b"cue " or (
            self.list_type is not None and self.list_type.lower() == b"adtl"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.chunk_id.decode("ascii", errors="replace"),
            "size": self.effective_size,
            "list_type": (
                self.list_type.decode("ascii", errors="replace")
                if self.list_type is not None
                else None
            ),
        }


def _frames(ends: list[int]) -> str:
    more = f" and {len(ends) - 10} more" if len(ends) > 10 else ""
    return f"frame {' or '.join(map(str, ends[:10]))}{more}"


@dataclass
class WavDocument:
    """Parsed structure of a RIFF/RF64 WAV file (without PCM audio in RAM)."""

    path: Path
    format: str  # "RIFF" or "RF64"
    file_size: int
    sample_rate: int
    channels: int
    bits_per_sample: int
    audio_format: int
    block_align: int
    frame_count: int
    data_size: int
    bext: BextInfo | None
    chunks: list[ChunkSpan] = field(default_factory=list)
    markers: list[Marker] = field(default_factory=list)
    orphan_subchunks: list[AdtlSubchunk] = field(default_factory=list)
    ds64_sample_count: int | None = None
    ds64_table: list[tuple[bytes, int]] = field(default_factory=list)
    have_plst: bool = False
    trailing_offset: int | None = None
    trailing_size: int = 0
    warnings: list[str] = field(default_factory=list)
    other_markers: list[OtherMarkers] = field(default_factory=list)
    # (cue ID, loop ends) of point markers that also start `smpl` loops.
    looped_markers: list[tuple[int, list[int]]] = field(default_factory=list)

    def unread(self, outcome: str) -> list[str]:
        """Say what happened to marker data wavcues does not read, for example "not copied"."""
        return [other.describe(outcome) for other in self.other_markers] + [
            f"Marker {cue_id} may be a region that ends at {_frames(ends)}, because REAPER "
            f"stores regions as sampler loops (smpl). The end was {outcome}"
            for cue_id, ends in self.looped_markers
        ]

    def kept(self, *, replaced: bool) -> list[str]:
        """Say what a target keeps although its cue markers changed."""
        out = [
            other.describe("kept and may not match the new cue markers")
            for other in self.other_markers
        ]
        if replaced:
            out += [
                f"Old marker {cue_id} was replaced, but the sampler loop (smpl) that starts there and "
                f"ends at {_frames(ends)} was kept. It may belong to an old region"
                for cue_id, ends in self.looped_markers
            ]
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": str(self.path),
            "format": self.format,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "bits_per_sample": self.bits_per_sample,
            "audio_format": self.audio_format,
            "frame_count": self.frame_count,
            "data_size": self.data_size,
            "bext": self.bext.to_dict() if self.bext is not None else None,
            "markers": [m.to_dict(self.sample_rate) for m in self.markers],
            "chunks": [c.to_dict() for c in self.chunks],
            "other_markers": [
                {"chunk": o.chunk_id, "where": o.where, "count": o.count} for o in self.other_markers
            ],
            "warnings": self.warnings + self.unread("not read by wavcues"),
        }
