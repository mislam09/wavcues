"""Synthetic RIFF and RF64 boundary cases built directly from little-endian bytes."""

import json
import locale
import os
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from riff_walker import walk_riff, walk_subchunks
from test_contract import CLEAN, MARKED, run_cli
from test_round2 import run_cli as run_again


def uint(n):
    return struct.pack("<I", n)


def chunk(key, body, delta=0, pad=b"\0"):
    return key + uint(len(body) + delta) + body + pad * (len(body) % 2)


def fmt(rate=48000):
    return chunk(b"fmt ", struct.pack("<HHIIHH", 1, 1, rate, rate, 1, 8))


def cue(*rows):
    return chunk(b"cue ", uint(len(rows)) + b"".join(
        struct.pack("<II4sIII", i, x, b"data", 0, 0, y) for i, x, y in rows
    ))


def adtl(*items, delta=0):
    return chunk(b"LIST", b"adtl" + b"".join(items), delta)


def label(i, text, key=b"labl"):
    return chunk(key, uint(i) + text + b"\0")


def region(length):
    return chunk(b"ltxt", uint(1) + uint(length) + b"rgn " + bytes(8))


def wav(path, *chunks, frames=144000, rate=48000, rf=False, tail=b""):
    body = fmt(rate) + chunk(b"data", bytes(frames)) + b"".join(chunks)
    if rf:
        ds = chunk(b"ds64", struct.pack("<QQQI", len(body) + 40, frames, frames, 0))
        data = b"RF64" + uint(0xFFFFFFFF) + b"WAVE" + ds + body
    else:
        data = b"RIFF" + uint(len(body) + 4) + b"WAVE" + body
    path.write_bytes(data + tail)
    return path


def markers(path):
    return json.loads(run_cli("list", str(path), "--json", check=True).stdout)["markers"]


def refused(tmp_path, *args, code=3):
    out = tmp_path / "refused.wav"
    result = run_cli(*map(str, args), "-o", str(out))
    assert result.returncode == code, result.stderr
    assert "Traceback" not in result.stderr
    assert not out.exists()


def test_playlist_positions_and_edit_refusal(tmp_path):
    points = cue((0, 0, 24000), (1, 200, 300), (2, 400, 0))
    playlist = chunk(b"plst", uint(1) + uint(0) + uint(100) + uint(1))
    source = wav(tmp_path / "p.wav", points, playlist)
    assert [(m["frame"], m["sample_offset"]) for m in markers(source)] == [
        (0, 24000), (200, 300), (400, 0)]
    refused(tmp_path, "repair", source)
    refused(tmp_path, "copy", source, CLEAN)
    refused(tmp_path, "copy", MARKED, source, "--merge")
    original = source.read_bytes()
    result = run_cli("repair", str(source), "--in-place")
    assert result.returncode == 3 and source.read_bytes() == original
    bare = wav(tmp_path / "bare.wav", points)
    assert [m["frame"] for m in markers(bare)] == [24000, 300, 0]
    run_cli("repair", str(bare), "--in-place", check=True)
    assert [m["frame"] for m in markers(bare)] == [0, 300, 24000]


def test_reserve_distinct_ids(tmp_path):
    source = wav(tmp_path / "dupe.wav", cue((1, 10, 10), (1, 20, 20), (2, 30, 30)))
    run_cli("repair", str(source), "--in-place", check=True)
    assert [m["id"] for m in markers(source)] == [1, 3, 2]


A, B = label(1, b"A"), label(2, b"B")
POINTS = cue((1, 20, 20), (2, 30, 30))


@pytest.mark.parametrize("bad", [
    adtl(A, B, delta=-1) + chunk(b"MYCK", b"0123456789"),
    adtl(A, chunk(b"labl", uint(2) + b"Hello\0", 1)),
    adtl(A) + label(1, b"Vendor", b"note") + chunk(b"JUNK", b"foo"),
    adtl(A) + B,
], ids=["short-list", "overrun", "top-note", "ambiguous-label"])
def test_no_partial_list_writes(tmp_path, bad):
    source = wav(tmp_path / "bad.wav", POINTS, bad)
    refused(tmp_path, "repair", source)
    refused(tmp_path, "copy", MARKED, source)
    orig = source.read_bytes()
    assert run_cli("repair", str(source), "--in-place").returncode == 3
    assert source.read_bytes() == orig


def test_prefer_intact_odd_chunks_or_refuse(tmp_path):
    dual = (chunk(b"MYCK", b"a", pad=b"X") + chunk(b"ABCD", bytes(40))
            + chunk(b"JUNK", bytes(20)) + chunk(b"JUNK", bytes(2)) * 1024)
    source = wav(tmp_path / "dual.wav", dual)
    refused(tmp_path, "repair", source)
    collision = adtl(chunk(b"zzzz", b"x", pad=b"l"), chunk(b"ablX", b"abcdef"), A, B)
    source = wav(tmp_path / "collision.wav", POINTS, collision)
    run_cli("repair", str(source), "--in-place", check=True)
    assert [m["labl"] for m in markers(source)] == ["A", "B"]
    assert b"abcdef" in source.read_bytes()


def test_rf64_offset_overflow_before_write(tmp_path, monkeypatch):
    from wavcues import cli
    n = 2**32 + 2**20
    source = tmp_path / "large.wav"
    with source.open("wb") as f:
        f.write(b"RF64" + uint(0xFFFFFFFF) + b"WAVE")
        f.write(chunk(b"ds64", struct.pack("<QQQI", n + 72, n, n, 0)))
        f.write(fmt() + b"data" + uint(0xFFFFFFFF))
        f.truncate(80 + n)
    # Fail before copying gigabytes, even on a regression.
    monkeypatch.setattr(cli, "write_wav_streaming", lambda *a, **kw: pytest.fail("wrapped"))
    out = tmp_path / "out.wav"
    assert cli.main(["copy", str(MARKED), str(source), "--offset-samples", str(2**32),
                     "-o", str(out)]) == 3
    assert not out.exists()


@pytest.mark.parametrize("rf", [False, True])
@pytest.mark.parametrize("tail", [b"ABCD", b"\1\2\3\4", b"TAG"+bytes(125),
                                  cue((9, 100, 100)) + adtl(label(9, b"outside"))])
def test_opaque_tail(tmp_path, rf, tail):
    src = wav(tmp_path / "tail.wav", POINTS, rf=rf, tail=tail)
    assert len(markers(src)) == 2
    out = tmp_path / "out.wav"
    run_cli("copy", str(MARKED), str(src), "-o", str(out), check=True)
    run_cli("repair", str(src), "--in-place", check=True)
    for file in (src, out):
        data = file.read_bytes()
        size = struct.unpack_from("<Q" if rf else "<I", data, 20 if rf else 4)[0]
        assert data[8+size:] == tail


def test_zeros_after_long_chain(tmp_path):
    src = wav(tmp_path / "many.wav", chunk(b"JUNK", b"") * 1024, tail=bytes(80000))
    doc = json.loads(run_cli("list", str(src), "--json", check=True).stdout)
    assert len(doc["chunks"]) == 1026


@pytest.mark.parametrize("operation", ["repair", "export"])
def test_concurrent_creation(tmp_path, monkeypatch, operation):
    from wavcues import cli
    out = tmp_path / "race"
    original = os.chmod
    def compete(path, mode, **kwargs):
        if Path(path).name.startswith(".wavcues-"):
            out.write_bytes(b"other writer")
        return original(path, mode, **kwargs)
    monkeypatch.setattr(os, "chmod", compete)
    args = [operation, str(MARKED), "-o", str(out)]
    if operation == "export":
        args += ["--to", "csv"]
    assert cli.main(args) == 4
    assert out.read_bytes() == b"other writer"
    assert not list(tmp_path.glob(".wavcues-*.tmp"))


def test_merge_reserves_orphans_and_keeps_both_sets(tmp_path):
    target = wav(tmp_path / "target.wav", adtl(region(1000), label(7, b"old")))
    src = wav(tmp_path / "src.wav", cue((1, 143999, 143999)), adtl(label(8, b"new")))
    out = tmp_path / "out.wav"
    run_cli("copy", str(src), str(target), "--merge", "-o", str(out), check=True)
    assert markers(out)[0]["ltxt"] is None
    assert region(1000) in out.read_bytes()
    assert all(s in out.read_bytes() for s in (b"old", b"new"))
    csv = tmp_path / "points.csv"
    csv.write_text("frame\n143999\n", encoding="utf-8")
    run_cli("import", str(target), "--from", "csv", str(csv), "--merge", "--in-place", check=True)
    assert markers(target)[0]["ltxt"] is None


@pytest.mark.parametrize("rate,frames,expected", [(96000, 200, [44, 66]), (48000, 40, [20, 20])])
def test_all_region_lengths(tmp_path, rate, frames, expected):
    src = wav(tmp_path / "src.wav", POINTS, adtl(region(22), region(33)))
    dst = wav(tmp_path / "dst.wav", rate=rate, frames=frames)
    if frames == 40:
        refused(tmp_path, "copy", src, dst, code=4)
    run_cli("copy", str(src), str(dst), "--clamp", "--in-place", check=True)
    payload = dst.read_bytes().split(b"adtl", 1)[1]
    assert [struct.unpack_from("<I", v, 4)[0] for k, _, v in walk_subchunks(b"adtl"+payload)
            if k == b"ltxt"] == expected


def test_opaque_metadata_survives_id_collision(tmp_path):
    opaque = chunk(b"XX01", uint(1)+b"opaque")
    src = wav(tmp_path / "src.wav", POINTS, adtl(opaque))
    out = tmp_path / "out.wav"
    run_cli("copy", str(src), str(MARKED), "--merge", "-o", str(out), check=True)
    assert opaque in out.read_bytes()


@pytest.mark.parametrize("kind,rows", [
    ("csv", "frame,sample_offset\n15,22"),
    ("csv", "frame,length,ltxt_text,codepage\n10,20,日,1252"),
    ("csv", "frame,length,country\n10,20,65536"),
    ("reaper-csv", "#,Name,Start\nM4294967297,more,0.5\nM1,one,0.75"),
])
def test_invalid_metadata(tmp_path, kind, rows):
    data = tmp_path / "invalid.csv"
    data.write_text(rows, encoding="utf-8")
    refused(tmp_path, "import", CLEAN, "--from", kind, data)


def test_csv_legacy_and_newlines(tmp_path):
    path = wav(tmp_path / "mixed.wav", POINTS,
               adtl(label(1, "Café".encode()), label(1, b"\x93v\x94", b"note"), label(2, b"A\rB")))
    csv = tmp_path / "x.csv"
    run_cli("export", str(path), "--to", "csv", "--label-encoding", "cp1252", "-o", str(csv), check=True)
    run_cli("import", str(path), "--from", "csv", str(csv), "--in-place", check=True)
    one, two = markers(path)
    assert (one["labl"], one["note"], two["labl"]) == ("Café", "“v”", "A\rB")


def test_repeated_rf64_sizes_and_raw_pads(tmp_path):
    def sentinel(key, b):
        return chunk(key, b, 0xffffffff - len(b), pad=b"Z")
    body = fmt() + sentinel(b"data", bytes(201)) + sentinel(b"XTRA", b"ab") + sentinel(b"XTRA", b"123456")
    ds = struct.pack("<QQQI4sQ4sQ", len(body)+64, 201, 201, 2, b"XTRA", 2, b"XTRA", 6)
    raw = b"RF64"+uint(0xffffffff)+b"WAVE"+chunk(b"ds64", ds)+body
    src = tmp_path / "ds.wav"
    src.write_bytes(raw)
    run_cli("repair", str(src), "--in-place", check=True)
    assert src.read_bytes() == raw


@pytest.mark.parametrize("helper", [run_cli, run_again])
def test_utf8_in_parent(helper, monkeypatch):
    monkeypatch.setattr(subprocess, "_text_encoding", lambda: "cp1252", raising=False)
    monkeypatch.setattr(locale, "getpreferredencoding", lambda *a: "cp1252")
    result = helper("list", str(MARKED.with_name("non_ascii.wav")), "--json")
    assert "導入" in result.stdout


def test_unknown_orphans_and_invalid_options(tmp_path):
    items = chunk(b"zzzz", b"ab") + chunk(b"zzzz", uint(1))
    src = wav(tmp_path / "mixed.wav", adtl(items))
    run_cli("repair", str(src), "--in-place", check=True)
    assert items in src.read_bytes()
    for args in [("list", str(MARKED), "--label-encoding", "rot_13"),
                 ("export", str(MARKED), "--to", "edl", "--fps", "1e310")]:
        result = run_cli(*args)
        assert result.returncode == 2 and "Traceback" not in result.stderr


def test_opaque_adtl_pad_and_raw_terminators(tmp_path):
    opaque = chunk(b"ZZZZ", b"abc", pad=b"X")
    raw_label = label(1, b"raw\x80\0\0")
    raw_description = chunk(b"ltxt", uint(1) + uint(1) + b"rgn " + bytes(8) + b"\0")
    src = wav(tmp_path / "raw.wav", POINTS, adtl(opaque, raw_label, raw_description))
    run_cli("repair", str(src), "--in-place", check=True)
    for item in (opaque, raw_label, raw_description):
        assert item in src.read_bytes()


def test_cannot_write_more_points_than_reader_accepts(tmp_path):
    from wavcues import cli, riff
    from unittest.mock import patch
    out = tmp_path / "too-many.wav"
    src = wav(tmp_path / "small.wav", POINTS)
    with patch.object(riff, "MAX_CHUNKS", 3):
        assert cli.main(["copy", str(src), str(src), "--merge", "-o", str(out)]) == 3
    assert not out.exists()
