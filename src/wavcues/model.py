"""Structured data model for WAV markers, regions, BEXT metadata, and chunks.

Strictly keeps `cue `, `labl`, `note`, and `ltxt` fields separate so fields
never overwrite or merge into one another.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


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
    labl: str | None = None
    note: str | None = None
    ltxt: LtxtEntry | None = None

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

    @property
    def key(self) -> str:
        if self.list_type is not None:
            return f"LIST/{self.list_type.decode('ascii', errors='replace')}"
        return self.chunk_id.decode("ascii", errors="replace")

    @property
    def is_cue_or_adtl(self) -> bool:
        return self.chunk_id == b"cue " or (
            self.chunk_id == b"LIST" and self.list_type == b"adtl"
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
    ds64_sample_count: int | None = None
    ds64_table: list[tuple[bytes, int]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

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
            "warnings": list(self.warnings),
        }
