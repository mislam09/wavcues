"""Independent raw RIFF/RF64 chunk walker for contract tests.

Written separately from wavcues to verify byte-identical chunk preservation,
declared sizes, padding, and SHA-256 digests.
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


@dataclass(frozen=True)
class RawChunk:
    chunk_id: bytes
    declared_size: int
    effective_size: int
    payload_offset: int
    list_type: bytes | None
    sha256: str


@dataclass(frozen=True)
class RawContainer:
    form: bytes
    declared_riff_size: int
    file_size: int
    riff_size_64: int | None
    data_size_64: int | None
    sample_count: int | None
    chunks: list[RawChunk]

    def by_key(self) -> list[tuple[str, str]]:
        """Ordered (chunk_key, sha256) list for non-cue, non-adtl chunks."""
        out: list[tuple[str, str]] = []
        for c in self.chunks:
            if c.list_type is not None:
                key = f"LIST/{c.list_type.decode('ascii', errors='replace')}"
            else:
                key = c.chunk_id.decode("ascii", errors="replace")
            out.append((key, c.sha256))
        return out

    def preserved_chunks(self) -> list[tuple[str, str]]:
        """Return ordered (key, sha256) for chunks that must never change."""
        return [
            (k, h)
            for k, h in self.by_key()
            if k not in ("cue ", "LIST/adtl", "ds64")
        ]

    def data_sha256(self) -> str:
        for c in self.chunks:
            if c.chunk_id == b"data":
                return c.sha256
        raise AssertionError("No data chunk found")


def _sha256_range(fh, offset: int, size: int) -> str:
    h = hashlib.sha256()
    fh.seek(offset)
    remaining = size
    while remaining > 0:
        buf = fh.read(min(remaining, 1024 * 1024))
        if not buf:
            raise AssertionError(f"Unexpected EOF at offset {offset}, {remaining} bytes left")
        h.update(buf)
        remaining -= len(buf)
    return h.hexdigest()


def walk_riff(path: Path) -> RawContainer:
    file_size = path.stat().st_size
    with path.open("rb") as fh:
        header = fh.read(12)
        if len(header) != 12:
            raise AssertionError(f"File too short: {file_size} bytes")
        form, declared_riff_size, wave = struct.unpack("<4sI4s", header)
        if form not in (b"RIFF", b"RF64") or wave != b"WAVE":
            raise AssertionError(f"Not a RIFF/RF64 WAVE file: {form!r} {wave!r}")

        riff_size_64: int | None = None
        data_size_64: int | None = None
        sample_count: int | None = None
        ds64_table: dict[bytes, int] = {}
        chunks: list[RawChunk] = []

        pos = 12
        while pos < file_size:
            fh.seek(pos)
            chdr = fh.read(8)
            if len(chdr) < 8:
                raise AssertionError(f"Truncated chunk header at {pos}")
            cid, csize = struct.unpack("<4sI", chdr)
            payload_offset = pos + 8
            eff = csize
            if form == b"RF64" and csize == 0xFFFFFFFF:
                if cid == b"data" and data_size_64 is not None:
                    eff = data_size_64
                elif cid in ds64_table:
                    eff = ds64_table[cid]
                else:
                    raise AssertionError(f"0xFFFFFFFF size for {cid!r} without ds64 entry")

            if payload_offset + eff > file_size:
                raise AssertionError(
                    f"Chunk {cid!r} at {pos} size {eff} exceeds file size {file_size}"
                )

            if cid == b"ds64":
                fh.seek(payload_offset)
                ds = fh.read(eff)
                if len(ds) < 28:
                    raise AssertionError("ds64 chunk shorter than 28 bytes")
                riff_size_64, data_size_64, sample_count, tbl_len = struct.unpack_from(
                    "<QQQI", ds, 0
                )
                for i in range(tbl_len):
                    off = 28 + i * 12
                    tid, tsize = struct.unpack_from("<4sQ", ds, off)
                    ds64_table[tid] = tsize

            list_type: bytes | None = None
            if cid == b"LIST" and eff >= 4:
                fh.seek(payload_offset)
                list_type = fh.read(4)

            digest = _sha256_range(fh, payload_offset, eff)
            chunks.append(
                RawChunk(
                    chunk_id=cid,
                    declared_size=csize,
                    effective_size=eff,
                    payload_offset=payload_offset,
                    list_type=list_type,
                    sha256=digest,
                )
            )
            pos = payload_offset + eff + (eff & 1)

        return RawContainer(
            form=form,
            declared_riff_size=declared_riff_size,
            file_size=file_size,
            riff_size_64=riff_size_64,
            data_size_64=data_size_64,
            sample_count=sample_count,
            chunks=chunks,
        )


def walk_subchunks(payload: bytes) -> Iterator[tuple[bytes, int, bytes]]:
    """Walk subchunks inside a LIST payload (after its 4-byte list_type)."""
    pos = 4
    while pos < len(payload):
        if pos + 8 > len(payload):
            raise AssertionError(f"Truncated LIST subchunk header at {pos}")
        cid, csize = struct.unpack_from("<4sI", payload, pos)
        start = pos + 8
        end = start + csize
        if end > len(payload):
            raise AssertionError(f"LIST subchunk {cid!r} exceeds LIST payload")
        yield cid, csize, payload[start:end]
        pos = end + (csize & 1)
