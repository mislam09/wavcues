"""Count markers kept outside `cue ` and LIST/adtl, so that they are never missed silently.

Nothing here turns these into cue markers. The chunks are untrusted: XML with a
DOCTYPE is not parsed, so no entity is ever expanded, and sizes are limited.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Callable
from xml.parsers import expat

MAX_CHECKED_BYTES = 16 * 1024 * 1024
MAX_XML_DEPTH = 1000
_XMP_DM = "http://ns.adobe.com/xmp/1.0/DynamicMedia/ "
_RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns# "
_RDF_LISTS = {_RDF + "Seq", _RDF + "Bag", _RDF + "Alt"}
_R64M_ENTRY = 320


@dataclass(frozen=True)
class OtherMarkers:
    """Markers in a place wavcues does not read. A count of None means unknown."""

    where: str
    chunk_id: str
    count: int | None

    def describe(self) -> tuple[str, bool]:
        """Return a noun phrase and whether it is singular."""
        if self.count is None:
            return f"possible markers in {self.where} (could not be checked)", False
        return f"{self.count} marker{'' if self.count == 1 else 's'} in {self.where}", self.count == 1


class _Refused(Exception):
    pass


def _walk_xml(raw: bytes, start: Callable[[list[str]], None], text: Callable[[str], None]) -> None:
    """Feed namespace-expanded element paths to `start`. Raise _Refused if unreadable."""
    data = raw.lstrip(b" \t\r\n").rstrip(b"\0")
    if b"\0" in data and len(data) & 1:  # UTF-16LE ends in a NUL of its own
        data += b"\0"
    path: list[str] = []
    parser = expat.ParserCreate(namespace_separator=" ")

    def on_start(name: str, _attributes: object) -> None:
        if len(path) >= MAX_XML_DEPTH:
            raise _Refused
        path.append(name)
        start(path)

    def on_doctype(*_args: object) -> None:
        raise _Refused

    parser.StartDoctypeDeclHandler = on_doctype
    parser.StartElementHandler = on_start
    parser.EndElementHandler = lambda _name: path.pop()
    parser.CharacterDataHandler = text
    try:
        parser.Parse(data, True)
    except expat.ExpatError as exc:
        # Padding after a complete document does not change what was counted.
        if exc.code != expat.errors.codes[expat.errors.XML_ERROR_JUNK_AFTER_DOC_ELEMENT]:
            raise _Refused from exc
    except (LookupError, ValueError) as exc:
        raise _Refused from exc


def _count_ixml(raw: bytes) -> int | None:
    plain = raw.replace(b"\0", b"")
    if b"SYNC_POINT" not in plain:
        return 0
    filled: list[bool] = []
    inside = False

    def start(path: list[str]) -> None:
        nonlocal inside
        if path[-2:] == ["SYNC_POINT_LIST", "SYNC_POINT"]:
            filled.append(False)
            inside = True
        elif "SYNC_POINT" not in path[-3:]:
            inside = False

    def text(value: str) -> None:
        if inside and value.strip():
            filled[-1] = True

    try:
        _walk_xml(raw, start, text)
    except _Refused:
        return None if b"<SYNC_POINT>" in plain or b"SYNC_POINT_LOW" in plain else 0
    return sum(filled)


def _count_xmp(raw: bytes) -> int | None:
    plain = raw.replace(b"\0", b"")
    if b"markers" not in plain:
        return 0
    count = 0

    def start(path: list[str]) -> None:
        nonlocal count
        if (
            path[-1] == _RDF + "li"
            and len(path) >= 3
            and path[-2] in _RDF_LISTS
            and path[-3] == _XMP_DM + "markers"
        ):
            count += 1

    try:
        _walk_xml(raw, start, lambda _value: None)
    except _Refused:
        return None if b"startTime" in plain else 0
    return count


def _count_r64m(raw: bytes) -> int | None:
    # EBU Tech 3306-2009, A.4: 320-byte entries. Bit 0 of the flags marks a valid one.
    if len(raw) % _R64M_ENTRY:
        return None
    return sum(raw[pos] & 1 for pos in range(0, len(raw), _R64M_ENTRY))


def _syncsafe(raw: bytes) -> int:
    return raw[0] << 21 | raw[1] << 14 | raw[2] << 7 | raw[3]


def _count_id3(raw: bytes) -> int | None:
    """Count CHAP frames in an ID3v2.3 or ID3v2.4 tag."""
    if len(raw) < 10 or raw[:3] != b"ID3" or raw[3] not in (3, 4) or b"CHAP" not in raw:
        return 0
    version, flags = raw[3], raw[5]
    body = raw[10 : 10 + _syncsafe(raw[6:10])]
    if version == 3 and flags & 0x80:
        body = body.replace(b"\xff\x00", b"\xff")
    size_of = _syncsafe if version == 4 else lambda b: struct.unpack(">I", b)[0]
    pos = 0
    if flags & 0x40 and len(body) >= 4:
        pos = size_of(body[:4]) + (4 if version == 3 else 0)
    count = 0
    while pos + 10 <= len(body) and body[pos]:
        count += body[pos : pos + 4] == b"CHAP"
        pos += 10 + size_of(body[pos + 4 : pos + 8])
    return count


# Keyed by lowercase chunk ID.
_PLACES: dict[bytes, tuple[str, Callable[[bytes], int | None]]] = {
    b"ixml": ("the iXML SYNC_POINT_LIST", _count_ixml),
    b"_pmx": ("Adobe XMP (_PMX)", _count_xmp),
    b"r64m": ("the RF64 marker chunk (r64m)", _count_r64m),
    b"id3 ": ("ID3 chapters (id3)", _count_id3),
}


def may_hold_markers(chunk_id: bytes) -> bool:
    return chunk_id.lower() in _PLACES


def find_other_markers(chunk_id: bytes, size: int, read: Callable[[int], bytes]) -> OtherMarkers | None:
    """Check one chunk. `read` returns the next bytes of its payload."""
    where, count_in = _PLACES[chunk_id.lower()]
    count = count_in(read(size)) if size <= MAX_CHECKED_BYTES else None
    return None if count == 0 else OtherMarkers(where, chunk_id.decode("ascii"), count)
