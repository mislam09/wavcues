"""Marker data that wavcues does not read or carry over is always reported."""

from __future__ import annotations

import json
import struct
import time
from pathlib import Path

import pytest

from riff_walker import walk_riff
from test_round2 import _chunk, _fmt_pcm, _riff, run_cli


def cue(*points: tuple[int, int], cid: bytes = b"cue ") -> bytes:
    body = b"".join(struct.pack("<II4sIII", i, f, b"data", 0, 0, f) for i, f in points)
    return _chunk(cid, struct.pack("<I", len(points)) + body)


def text(number: int, value: bytes, cid: bytes = b"labl") -> bytes:
    return _chunk(cid, struct.pack("<I", number) + value)


def adtl(*items: bytes, cid: bytes = b"LIST", kind: bytes = b"adtl") -> bytes:
    return _chunk(cid, kind + b"".join(items))


def smpl(*loops: tuple[int, int]) -> bytes:
    body = struct.pack("<9I", *[0] * 7, len(loops), 0)
    return _chunk(b"smpl", body + b"".join(struct.pack("<6I", 1, 0, a, b, 0, 0) for a, b in loops))


def wav(path: Path, *chunks: bytes) -> Path:
    path.write_bytes(_riff([_fmt_pcm(), _chunk(b"data", bytes(40_000)), *chunks]))
    return path


def info(path: Path) -> dict:
    done = run_cli("list", str(path), "--json")
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def sync_points(count: int) -> str:
    point = "<SYNC_POINT><SYNC_POINT_TYPE>RELATIVE</SYNC_POINT_TYPE><SYNC_POINT_LOW>480</SYNC_POINT_LOW></SYNC_POINT>"
    return (
        f"<BWFXML><SYNC_POINT_LIST><SYNC_POINT_COUNT>{count}</SYNC_POINT_COUNT>{point * count}"
        "</SYNC_POINT_LIST><NOTE>SYNC_POINT</NOTE></BWFXML>"
    )


def xmp(count: int, *, prefix: str = "xmpDM") -> bytes:
    nested = f"<{prefix}:cuePointParams><r:Seq><r:li>x</r:li></r:Seq></{prefix}:cuePointParams>"
    item = f"<r:li r:parseType='Resource'><{prefix}:startTime>5</{prefix}:startTime>{nested}</r:li>"
    return (
        "<?xpacket begin='' id='W5M0MpCehiHzreSzNTczkc9d'?><x:xmpmeta xmlns:x='adobe:ns:meta/'>"
        "<r:RDF xmlns:r='http://www.w3.org/1999/02/22-rdf-syntax-ns#' "
        f"xmlns:{prefix}='http://ns.adobe.com/xmp/1.0/DynamicMedia/'><r:Description><{prefix}:Tracks>"
        f"<r:Bag><r:li><{prefix}:markers><r:Seq>{item * count}</r:Seq></{prefix}:markers></r:li></r:Bag>"
        f"</{prefix}:Tracks></r:Description></r:RDF></x:xmpmeta>{' ' * 50}<?xpacket end='w'?>"
    ).encode()


def r64m(*flags: int) -> bytes:
    return b"".join(struct.pack("<7I", f, 100, 0, 0, 0, 0, 0) + b"name".ljust(292, b"\0") for f in flags)


def id3(frames: list[bytes], version: int = 3) -> bytes:
    body = b"".join(struct.pack(">4sIH", f, 5, 0) + b"ch\0\0\0" for f in frames) + bytes(20)
    return b"ID3" + bytes([version, 0, 0, 0, 0, len(body) >> 7, len(body) & 127]) + body


ELSEWHERE = {
    "ixml": (b"iXML", sync_points(2).encode(), 2, "SYNC_POINT_LIST"),
    "ixml-utf16": (b"iXML", ("\ufeff" + sync_points(3)).encode("utf-16-le"), 3, "SYNC_POINT_LIST"),
    "ixml-padded": (b"iXML", sync_points(1).encode() + bytes(100), 1, "SYNC_POINT_LIST"),
    "ixml-uppercase-id": (b"IXML", sync_points(1).encode(), 1, "SYNC_POINT_LIST"),
    "ixml-namespace": (
        b"iXML", sync_points(1).replace("<BWFXML>", "<BWFXML xmlns='urn:x'>").encode(), 1, "SYNC_POINT_LIST"
    ),
    "xmp": (b"_PMX", xmp(2), 2, "_PMX"),
    "xmp-other-prefix": (b"_PMX", xmp(1, prefix="dm"), 1, "_PMX"),
    "r64m": (b"r64m", r64m(1, 0x11, 0x10), 2, "r64m"),
    "id3": (b"id3 ", id3([b"TIT2", b"CHAP", b"CHAP"]), 2, "id3"),
}


@pytest.mark.parametrize("case", ELSEWHERE)
def test_markers_elsewhere_are_counted_and_reported(tmp_path: Path, case: str) -> None:
    cid, payload, count, where = ELSEWHERE[case]
    source = wav(tmp_path / "source.wav", _chunk(cid, payload), cue((1, 10)))
    found = info(source)
    assert [(o["chunk"], o["count"]) for o in found["other_markers"]] == [(cid.decode(), count)]
    assert len(found["warnings"]) == 1
    assert where in found["warnings"][0] and "not read" in found["warnings"][0]
    shown = run_cli("list", str(source))
    assert where in shown.stderr and "not read" in shown.stderr

    plain = wav(tmp_path / "plain.wav", cue((7, 70)))
    out = str(tmp_path / "out.wav")
    copied = run_cli("copy", str(source), str(plain), "-o", out)
    assert copied.returncode == 0
    assert f"source: " in copied.stderr and where in copied.stderr and "not copied" in copied.stderr
    for mode in ("--replace", "--merge"):
        kept = run_cli("copy", str(plain), str(source), "-o", out, "--force", mode)
        assert kept.returncode == 0
        assert "target: " in kept.stderr and where in kept.stderr and "may not match" in kept.stderr
    labels = tmp_path / "labels.txt"
    labels.write_text("0.1\t0.1\tx\n")
    imported = run_cli("import", str(source), "--from", "audacity", str(labels), "-o", out, "--force")
    assert imported.returncode == 0
    assert where in imported.stderr and "may not match" in imported.stderr
    exported = run_cli("export", str(source), "--to", "csv")
    assert exported.returncode == 0
    assert where in exported.stderr and "not exported" in exported.stderr
    quiet = run_cli("copy", str(source), str(plain), "-o", out, "--force", "-q")
    assert (quiet.returncode, quiet.stderr) == (0, "")


DTD = '<!DOCTYPE BWFXML [<!ENTITY a "1">]>'
BARE = "<BWFXML><SYNC_POINT_LIST><SYNC_POINT id='1'><X>1</X></SYNC_POINT></SYNC_POINT_LIST>"
UNREADABLE = {
    "doctype": (b"iXML", (DTD + sync_points(1).replace("480", "&a;")).encode()),
    "xmp-doctype": (b"_PMX", b"<!DOCTYPE x>" + xmp(1).partition(b"?>")[2]),
    "ixml-truncated": (b"iXML", BARE.encode()),
    "ixml-nothing-familiar": (b"iXML", b"<BWFXML><NOTE>caf\xe9</NOTE></BWFXML>"),
    "ixml-second-document": (b"iXML", b"<BWFXML/>" + sync_points(1).encode()),
    "ixml-odd-encoding": (b"iXML", sync_points(1).encode("utf-32")),
    "xmp-truncated": (b"_PMX", b"<x><markers><li name='A'/></markers>"),
    "r64m-odd-size": (b"r64m", r64m(1)[:-1]),
    "id3-frame-size": (b"id3 ", id3([b"TIT2", b"CHAP"]).replace(b"TIT2\0\0", b"TIT2\xff\xff", 1)),
    "id3-v4-size": (b"id3 ", id3([b"TIT2", b"CHAP"], 4).replace(b"\0\x05", b"\0\x85", 1)),
    "id3-frame-name": (b"id3 ", id3([b"T\1T2", b"CHAP"])),
    "id3-after-padding": (b"id3 ", id3([b"TIT2", b"\0\0\0\0", b"CHAP"])),
    "id3-truncated": (b"ID3 ", id3([b"TIT2"])[:-3]),
    "id3-unknown": (b"id3 ", b"something else"),
}


@pytest.mark.parametrize("case", UNREADABLE)
def test_an_unreadable_chunk_may_hold_markers(tmp_path: Path, case: str) -> None:
    cid, payload = UNREADABLE[case]
    source = wav(tmp_path / "s.wav", _chunk(cid, payload), cue((1, 10)))
    found = info(source)
    assert [(o["chunk"], o["count"]) for o in found["other_markers"]] == [(cid.decode(), None)]
    expected = f"The {cid.decode().strip()} chunk could not be read and may hold markers"
    assert found["warnings"] == [expected]
    for command in (["copy", str(source), str(source)], ["repair", str(source)]):
        done = run_cli(*command, "-o", str(tmp_path / "o.wav"), "--force")
        assert done.returncode == 0
        assert (expected in done.stderr) == (command[0] == "copy")


def test_nested_sync_point_content_counts(tmp_path: Path) -> None:
    body = b"<B><SYNC_POINT_LIST><SYNC_POINT><A><B><C>480</C></B></A></SYNC_POINT></SYNC_POINT_LIST></B>"
    found = info(wav(tmp_path / "s.wav", _chunk(b"iXML", body)))
    assert [o["count"] for o in found["other_markers"]] == [1]


def test_ordinary_metadata_gives_no_warning(tmp_path: Path) -> None:
    ordinary = [
        _chunk(b"iXML", sync_points(0).encode()),
        _chunk(b"iXML", b"<BWFXML><SYNC_POINT_LIST><SYNC_POINT> </SYNC_POINT></SYNC_POINT_LIST></BWFXML>"),
        _chunk(b"iXML", bytes(500)),
        _chunk(b"iXML", b"<?xml version='1.0' encoding='ISO-8859-1'?><BWFXML>caf\xe9</BWFXML> \0 \0"),
        _chunk(b"_PMX", xmp(0)),
        _chunk(b"r64m", r64m(0, 0x10)),
        _chunk(b"id3 ", id3([b"TIT2"]) + b"CHAP"),
        smpl((0, 5000), (300, 900)),
        adtl(_chunk(b"ISFT", b"app\0"), kind=b"INFO"),
    ]
    region = text(2, struct.pack("<I4s4H", 600, b"rgn ", 0, 0, 0, 0), b"ltxt")
    source = wav(tmp_path / "s.wav", *ordinary, cue((1, 10), (2, 300)), adtl(text(1, b"a\0"), region))
    found = info(source)
    assert (found["warnings"], found["other_markers"]) == ([], [])
    done = run_cli("copy", str(source), str(source), "-o", str(tmp_path / "o.wav"))
    assert done.returncode == 0
    assert "warning" not in done.stderr


def test_refusing_an_empty_source_mentions_markers_elsewhere(tmp_path: Path) -> None:
    source = wav(tmp_path / "s.wav", _chunk(b"iXML", sync_points(1).encode()))
    done = run_cli("copy", str(source), str(wav(tmp_path / "t.wav")), "-o", str(tmp_path / "o.wav"))
    assert done.returncode == 4
    assert "SYNC_POINT_LIST" in done.stderr


@pytest.mark.parametrize("bomb", ["entities", "depth", "size"])
def test_hostile_xml_is_not_expanded(tmp_path: Path, bomb: str) -> None:
    if bomb == "entities":
        entities = '<!ENTITY a0 "aaaaaaaaaa">' + "".join(
            f'<!ENTITY a{i} "{f"&a{i - 1};" * 10}">' for i in range(1, 12)
        )
        body = f"<!DOCTYPE BWFXML [{entities}]>" + sync_points(1).replace("480", "&a11;")
    elif bomb == "depth":
        body = "<a>" * 200_000 + "<SYNC_POINT>"
    else:
        body = sync_points(1) + " " * (17 * 1024 * 1024)
    source = wav(tmp_path / "s.wav", _chunk(b"iXML", body.encode()))
    started = time.monotonic()
    found = info(source)
    assert time.monotonic() - started < 10
    assert [o["count"] for o in found["other_markers"]] == [None]
    assert "could not be read" in found["warnings"][0]


def test_region_saved_as_a_sampler_loop(tmp_path: Path) -> None:
    # The layout REAPER writes: a cue, an empty label and a loop with the same start.
    source = wav(tmp_path / "s.wav", cue((1, 800)), smpl((800, 1200)), adtl(text(1, b"\0")))
    found = info(source)
    assert found["markers"][0]["ltxt"] is None
    assert len(found["warnings"]) == 1 and "1200" in found["warnings"][0]
    plain = wav(tmp_path / "t.wav", cue((1, 5)))
    out = str(tmp_path / "o.wav")
    done = run_cli("copy", str(source), str(plain), "-o", out)
    assert done.returncode == 0
    assert "1200" in done.stderr and "not copied" in done.stderr
    assert "1200" in run_cli("copy", str(plain), str(source), "-o", out, "--force").stderr
    assert "1200" not in run_cli("copy", str(plain), str(source), "-o", out, "--force", "--merge").stderr


@pytest.mark.parametrize("loops", [[(800, 1200), (800, 800)], [(800, 1200), (800, 1300), (800, 900)]])
def test_every_loop_at_a_marker_is_reported(tmp_path: Path, loops: list[tuple[int, int]]) -> None:
    source = wav(tmp_path / "s.wav", cue((1, 800), (2, 800)), smpl(*loops))
    warnings = info(source)["warnings"]
    ends = " or ".join(str(end) for _, end in sorted(loops) if end > 800)
    assert len(warnings) == 2
    assert all(f"ends at frame {ends}," in w for w in warnings)
    done = run_cli("copy", str(source), str(source), "-o", str(tmp_path / "o.wav"))
    assert done.stderr.count("source: ") == 1 and "1 more like this" in done.stderr
    assert "Old marker 1 was replaced, but the sampler loop" in done.stderr


def test_a_copy_refused_for_bounds_still_mentions_unread_markers(tmp_path: Path) -> None:
    source = wav(tmp_path / "s.wav", _chunk(b"_PMX", xmp(1)), cue((1, 999_999)))
    done = run_cli("copy", str(source), str(wav(tmp_path / "t.wav")), "-o", str(tmp_path / "o.wav"))
    assert done.returncode == 4
    assert "out of bounds" in done.stderr
    assert "source: 1 marker in Adobe XMP (_PMX) was not copied" in done.stderr


@pytest.mark.parametrize("change", [bytes.upper, bytes.title])
def test_marker_chunks_are_read_in_any_letter_case(tmp_path: Path, change) -> None:
    bext = bytearray(602)
    struct.pack_into("<Q", bext, 338, 48_000)
    region = text(1, struct.pack("<I4s4H", 50, b"rgn ", 0, 0, 0, 0), change(b"ltxt"))
    items = [text(1, b"name\0", change(b"labl")), text(1, b"more\0", change(b"note")), region]
    source = wav(
        tmp_path / "s.wav",
        _chunk(change(b"bext"), bytes(bext)),
        cue((1, 100), cid=change(b"cue ")),
        adtl(*items, cid=change(b"list"), kind=change(b"adtl")),
    )
    found = info(source)
    assert found["bext"]["time_reference"] == 48_000
    [marker] = found["markers"]
    assert (marker["labl"], marker["note"], marker["ltxt"]["length"]) == ("name", "more", 50)
    assert found["warnings"] == []

    out = tmp_path / "o.wav"
    for extra in ([], ["--normalize-chunks", "--force"]):
        assert run_cli("repair", str(source), "-o", str(out), *extra).returncode == 0
        chunks = walk_riff(out).chunks
        ids = [c.chunk_id for c in chunks]
        # Marker chunks get the standard spelling once. Everything else is kept as it was.
        assert sorted(ids) == sorted([b"fmt ", b"data", change(b"bext"), b"cue ", b"LIST"])
        assert info(out)["markers"] == found["markers"]


VENDOR = {
    "file": ([_chunk(b"FILE", b"vendor data"), _chunk(b"File", b"x")], []),
    "text": ([_chunk(i, b"vendor") for i in (b"Labl", b"NOTE", b"Ltxt")], ["'Labl'", "'NOTE'", "'Ltxt'"]),
    "cue": ([_chunk(b"CUE ", b"vendor"), _chunk(b"Cue ", b"")], ["'CUE '", "'Cue '"]),
    "cue-type": ([_chunk(b"CUE ", struct.pack("<3I4s3I", 1, 1, 1, b"\xff" * 4, 0, 0, 0))], ["'CUE '"]),
    "adtl": ([adtl(b"vendor data", kind=b"ADTL")], ["'ADTL'"]),
    "adtl-purpose": ([adtl(text(1, b"\xff" * 16, b"ltxt"), kind=b"Adtl")], ["'Adtl'"]),
    "playlist": ([_chunk(b"PLST", struct.pack("<4I", 1, 1, 10, 1))], ["'PLST'"]),
}


@pytest.mark.parametrize("case", VENDOR)
def test_similar_chunks_of_other_programs_are_kept_and_never_refused(tmp_path: Path, case: str) -> None:
    extra, reported = VENDOR[case]
    source = wav(tmp_path / "s.wav", cue((1, 100)), adtl(text(1, b"a\0")), *extra)
    warnings = info(source)["warnings"]
    assert len(warnings) == len(reported)
    assert all(name in warning for name, warning in zip(reported, warnings))
    out = tmp_path / "o.wav"
    for args in (["copy", str(source), str(source)], ["repair", str(source), "--normalize-chunks"]):
        done = run_cli(*args, "-o", str(out), "--force")
        assert done.returncode == 0, done.stderr
        assert all(chunk in out.read_bytes() for chunk in extra)
        assert [m["labl"] for m in info(out)["markers"]] == ["a"]


def test_short_label_entries_in_another_case_are_kept(tmp_path: Path) -> None:
    odd = [_chunk(b"LABL", b"ab"), _chunk(b"LTXT", bytes(10))]
    source = wav(tmp_path / "s.wav", cue((1, 100)), adtl(*odd, text(1, b"a\0", b"Labl")))
    found = info(source)
    assert found["markers"][0]["labl"] == "a"
    assert len(found["warnings"]) == 1 and "Orphan" in found["warnings"][0]
    out = tmp_path / "o.wav"
    assert run_cli("repair", str(source), "-o", str(out)).returncode == 0
    assert all(chunk in out.read_bytes() for chunk in odd)


def test_messages_show_plain_chunk_names(tmp_path: Path) -> None:
    source = wav(tmp_path / "s.wav", text(1, b"lost\0"))
    assert "The 'labl' chunk outside LIST/adtl is not read" in run_cli("list", str(source)).stderr
    source.write_bytes(source.read_bytes().replace(b"RIFF", b"RIFX", 1))
    assert "('RIFX'/'WAVE')" in run_cli("list", str(source)).stderr


def test_marker_chunks_in_the_wrong_place_are_reported(tmp_path: Path) -> None:
    source = wav(tmp_path / "s.wav", text(1, b"lost\0"), cue((1, 100)))
    source.write_bytes(source.read_bytes() + cue((2, 200)))
    warnings = "\n".join(info(source)["warnings"])
    assert "'labl' chunk outside LIST/adtl" in warnings
    assert "'cue ' chunk after the end" in warnings


def test_copy_import_and_repair_report_marker_problems_briefly(tmp_path: Path) -> None:
    labels = [text(1, b"\xff%d\0" % i) for i in range(30)]
    source = wav(tmp_path / "s.wav", cue((1, 300), (1, 200), (1, 100)), adtl(*labels, text(9, b"x\0")))
    out = str(tmp_path / "o.wav")
    text_file = tmp_path / "l.txt"
    text_file.write_text("0.1\t0.1\tx\n")
    for args in (
        ["copy", str(source), str(wav(tmp_path / "t.wav")), "-o", out],
        ["import", str(source), "--from", "audacity", str(text_file), "-o", out, "--force"],
        ["repair", str(source), "-o", out, "--force"],
    ):
        done = run_cli(*args)
        assert done.returncode == 0
        lines = [line for line in done.stderr.splitlines() if "warning" in line]
        assert sum("Duplicate cue IDs" in line for line in lines) == 1
        assert sum("not sorted" in line for line in lines) == 1
        assert sum("non-UTF-8" in line and "29 more" in line for line in lines) == 1
        assert len(lines) == 4


def test_repair_says_what_it_fixed_and_copy_skips_harmless_framing(tmp_path: Path) -> None:
    source = wav(tmp_path / "s.wav", cue((1, 300)), adtl(text(1, b"name")))
    out = str(tmp_path / "o.wav")
    assert "missing NUL terminator" in run_cli("repair", str(source), "-o", out).stderr
    assert "warning" not in run_cli("copy", str(source), str(source), "-o", out, "--force").stderr


def test_list_warnings_go_to_stderr(tmp_path: Path) -> None:
    source = wav(tmp_path / "s.wav", cue((1, 300), (1, 200)))
    for extra in ([], ["--json"]):
        done = run_cli("list", str(source), *extra)
        assert "wavcues: warning: Duplicate cue IDs present" in done.stderr
    assert "Duplicate" not in run_cli("list", str(source)).stdout
