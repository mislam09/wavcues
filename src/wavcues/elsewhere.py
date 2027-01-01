"""Count markers kept outside `cue ` and LIST/adtl, so that they are never missed silently.

Nothing here turns these into cue markers. The chunks are untrusted: XML with a
DOCTYPE is not parsed, so no entity is ever expanded, and sizes are limited.
"""

from __future__ import annotations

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

    def describe(self, outcome: str) -> str:
        """Say what happened to them, for example "not copied"."""
        if self.count is None:
            return f"The {self.chunk_id.strip()} chunk could not be read and may hold markers"
        if self.count == 1:
            return f"1 marker in {self.where} was {outcome}"
        return f"{self.count} markers in {self.where} were {outcome}"


class _Unreadable(Exception):
    """The chunk has content that could not be checked from start to end."""


def _xml_bytes(raw: bytes) -> tuple[bytes, str | None]:
    """Drop the padding around a document. Return UTF-16 as UTF-8 with that encoding."""
    utf16 = None
    if raw[:2] == b"\xff\xfe" or (raw[:1] != b"\0" and raw[1:2] == b"\0"):
        utf16 = "utf-16-le"
    elif raw[:2] == b"\xfe\xff" or (raw[:1] == b"\0" and raw[1:2] != b"\0"):
        utf16 = "utf-16-be"
    if utf16 is None:
        return raw.strip(b" \t\r\n\0"), None
    text = raw[: len(raw) & ~1].decode(utf16)
    return text.strip("\ufeff \t\r\n\0").encode("utf-8"), "utf-8"


def _walk_xml(
    raw: bytes,
    start: Callable[[list[str], dict[str, str]], None],
    text: Callable[[list[str], str], None],
) -> None:
    """Report elements by namespace-expanded path. Raise _Unreadable on any problem."""
    path: list[str] = []

    def on_start(name: str, attributes: dict[str, str]) -> None:
        if len(path) >= MAX_XML_DEPTH:
            raise _Unreadable
        path.append(name)
        start(path, attributes)

    def on_doctype(*_args: object) -> None:
        raise _Unreadable

    try:
        data, encoding = _xml_bytes(raw)
        parser = expat.ParserCreate(encoding, namespace_separator=" ")
        parser.StartDoctypeDeclHandler = on_doctype
        parser.StartElementHandler = on_start
        parser.EndElementHandler = lambda _name: path.pop()
        parser.CharacterDataHandler = lambda value: text(path, value)
        parser.Parse(data, True)
    except (expat.ExpatError, LookupError, ValueError) as exc:
        raise _Unreadable from exc


def _count_ixml(raw: bytes) -> int:
    filled: list[bool] = []
    depth = 0  # of the sync point being read, 0 outside one

    def start(path: list[str], attributes: dict[str, str]) -> None:
        nonlocal depth
        if [name.rpartition(" ")[2] for name in path[-2:]] == ["SYNC_POINT_LIST", "SYNC_POINT"]:
            filled.append(bool(attributes))
            depth = len(path)
        elif len(path) <= depth:
            depth = 0

    def text(path: list[str], value: str) -> None:
        if depth and len(path) >= depth and value.strip():
            filled[-1] = True

    _walk_xml(raw, start, text)
    return sum(filled)


def _count_xmp(raw: bytes) -> int:
    count = 0

    def start(path: list[str], _attributes: dict[str, str]) -> None:
        nonlocal count
        if (
            path[-1] == _RDF + "li"
            and len(path) >= 3
            and path[-2] in _RDF_LISTS
            and path[-3] == _XMP_DM + "markers"
        ):
            count += 1

    _walk_xml(raw, start, lambda _path, _value: None)
    return count


def _count_r64m(raw: bytes) -> int:
    # EBU Tech 3306-2009, A.4: 320-byte entries. Bit 0 of the flags marks a valid one.
    if len(raw) % _R64M_ENTRY:
        raise _Unreadable
    return sum(raw[pos] & 1 for pos in range(0, len(raw), _R64M_ENTRY))


def _syncsafe(raw: bytes) -> int:
    if max(raw) > 127:
        raise _Unreadable
    return raw[0] << 21 | raw[1] << 14 | raw[2] << 7 | raw[3]


def _count_id3(raw: bytes) -> int:
    """Count CHAP frames in an ID3v2 tag. Every frame must lead exactly to the next."""
    if len(raw) < 10 or raw[:3] != b"ID3" or raw[3] not in (2, 3, 4):
        raise _Unreadable
    version, flags = raw[3], raw[5]
    body = raw[10 : 10 + _syncsafe(raw[6:10])]
    if len(body) < _syncsafe(raw[6:10]):
        raise _Unreadable
    if version == 2:  # has no chapter frames
        return 0
    if version == 3 and flags & 0x80:
        body = body.replace(b"\xff\x00", b"\xff")
    size_of = _syncsafe if version == 4 else lambda b: int.from_bytes(b, "big")
    pos = 0
    if flags & 0x40:
        if len(body) < 4:
            raise _Unreadable
        pos = size_of(body[:4]) + (4 if version == 3 else 0)
    count = 0
    while pos < len(body) and body[pos]:
        frame = body[pos : pos + 4]
        if pos + 10 > len(body) or not (frame.isalnum() and frame.upper() == frame):
            raise _Unreadable
        count += frame == b"CHAP"
        pos += 10 + size_of(body[pos + 4 : pos + 8])
    if pos > len(body) or body[pos:].strip(b"\0"):
        raise _Unreadable
    return count


# Keyed by lowercase chunk ID.
_PLACES: dict[bytes, tuple[str, Callable[[bytes], int]]] = {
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
    count: int | None = None
    if size <= MAX_CHECKED_BYTES:
        raw = read(size)
        try:
            count = count_in(raw) if raw.strip(b" \t\r\n\0") else 0
        except _Unreadable:
            pass
    return None if count == 0 else OtherMarkers(where, chunk_id.decode("ascii"), count)
