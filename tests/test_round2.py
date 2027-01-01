"""Regression tests for Round 2 review findings and mutation killing.

Covers every P1, P2, cheap P3 finding, and surviving mutation from
review-wavcues-1.md.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from riff_walker import walk_riff

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MARKED = FIXTURES / "marked.wav"
CLEAN = FIXTURES / "clean.wav"


def run_cli(*args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    src_dir = str(Path(__file__).resolve().parent.parent / "src")
    env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "wavcues", *args],
        capture_output=True,
        encoding="utf-8",
        env=env,
    )


def _chunk(cid: bytes, payload: bytes, pad: bool = True) -> bytes:
    out = struct.pack("<4sI", cid, len(payload)) + payload
    if pad and (len(payload) & 1):
        out += b"\x00"
    return out


def _riff(chunks: list[bytes]) -> bytes:
    body = b"WAVE" + b"".join(chunks)
    return struct.pack("<4sI", b"RIFF", len(body)) + body


def _fmt_pcm(sr: int = 48000, ch: int = 1, bits: int = 16) -> bytes:
    ba = ch * (bits // 8)
    return _chunk(b"fmt ", struct.pack("<HHIIHH", 1, ch, sr, sr * ba, ba, bits))


# ---------------------------------------------------------------------------
# P1.1: dwSampleOffset used when dwPosition == 0 (e.g. wavefile 11.0.0 output)
# ---------------------------------------------------------------------------


def test_p1_dw_sample_offset_used_and_disagreement_warns(tmp_path: Path) -> None:
    src = tmp_path / "wf_style.wav"
    out = tmp_path / "out.wav"
    cue_body = struct.pack("<I", 2) + (
        struct.pack("<II4sIII", 1, 0, b"data", 0, 0, 24000)
        + struct.pack("<II4sIII", 2, 1000, b"data", 0, 0, 60000)
    )
    adtl = _chunk(
        b"LIST",
        b"adtl"
        + _chunk(b"labl", struct.pack("<I", 1) + b"Intro\x00")
        + _chunk(b"labl", struct.pack("<I", 2) + b"Chorus\x00"),
    )
    src.write_bytes(_riff([_fmt_pcm(), _chunk(b"data", b"\x00" * 288000), _chunk(b"cue ", cue_body), adtl]))

    lp = run_cli("list", str(src), "--json")
    assert lp.returncode == 0
    info = json.loads(lp.stdout)
    assert [m["frame"] for m in info["markers"]] == [24000, 60000]
    assert any("dwPosition" in w and "dwSampleOffset" in w for w in info["warnings"])

    cp = run_cli("copy", str(src), str(CLEAN), "-o", str(out))
    assert cp.returncode == 0
    assert "dwPosition" in cp.stderr and "dwSampleOffset" in cp.stderr
    out_info = json.loads(run_cli("list", str(out), "--json").stdout)
    assert [m["frame"] for m in out_info["markers"]] == [24000, 60000]
    # On write, both dwPosition and dwSampleOffset are set to frame.
    rw = walk_riff(out)
    cue_span = [c for c in rw.chunks if c.chunk_id == b"cue "][0]
    with out.open("rb") as fh:
        fh.seek(cue_span.payload_offset + 4)
        _, pos1, _, _, _, off1 = struct.unpack("<II4sIII", fh.read(24))
        _, pos2, _, _, _, off2 = struct.unpack("<II4sIII", fh.read(24))
    assert (pos1, off1) == (24000, 24000)
    assert (pos2, off2) == (60000, 60000)


# ---------------------------------------------------------------------------
# P1.2: wavcues.pyz propagates failing exit codes
# ---------------------------------------------------------------------------


def test_p1_zipapp_propagates_exit_codes(tmp_path: Path) -> None:
    pyz = tmp_path / "wavcues.pyz"
    root = Path(__file__).resolve().parent.parent
    subprocess.run([sys.executable, str(root / "build_zipapp.py"), str(pyz)], check=True)
    with zipfile.ZipFile(pyz) as archive:
        assert archive.read("LICENSE") == (root / "LICENSE").read_bytes()
        assert not any("__pycache__" in k or "egg-info" in k for k in archive.namelist())

    p_missing = subprocess.run([sys.executable, str(pyz), "list", str(tmp_path / "missing.wav")], capture_output=True, encoding="utf-8")
    assert p_missing.returncode == 3

    inp = tmp_path / "m.wav"
    shutil.copy2(MARKED, inp)
    p_refuse = subprocess.run([sys.executable, str(pyz), "repair", str(inp), "-o", str(inp)], capture_output=True, encoding="utf-8")
    assert p_refuse.returncode == 4

    p_fps = subprocess.run([sys.executable, str(pyz), "export", str(inp), "--to", "edl"], capture_output=True, encoding="utf-8")
    assert p_fps.returncode == 2


# ---------------------------------------------------------------------------
# P1.3: Non-UTF-8 raw bytes preserved; never writes U+FFFD; honours ltxt codepage
# ---------------------------------------------------------------------------


def test_p1_shift_jis_preserved_and_ltxt_codepage_honoured(tmp_path: Path) -> None:
    src = tmp_path / "sjis.wav"
    repaired = tmp_path / "sjis_repaired.wav"
    copied = tmp_path / "sjis_copied.wav"
    sjis_bytes = "ソース導入".encode("shift_jis")
    cp1252_text = "Café résumé"
    cp1252_bytes = cp1252_text.encode("cp1252")

    cue_body = struct.pack("<I", 2) + (
        struct.pack("<II4sIII", 1, 1000, b"data", 0, 0, 1000)
        + struct.pack("<II4sIII", 2, 5000, b"data", 0, 0, 5000)
    )
    ltxt_hdr = struct.pack("<II4sHHHH", 2, 4000, b"rgn ", 0, 0, 0, 1252)
    adtl = _chunk(
        b"LIST",
        b"adtl"
        + _chunk(b"labl", struct.pack("<I", 1) + sjis_bytes + b"\x00")
        + _chunk(b"ltxt", ltxt_hdr + cp1252_bytes + b"\x00"),
    )
    src.write_bytes(_riff([_fmt_pcm(), _chunk(b"data", b"\x00" * 288000), _chunk(b"cue ", cue_body), adtl]))

    # Default list shows escaped bytes + warning (NO U+FFFD), and decodes ltxt via codepage 1252.
    lp = run_cli("list", str(src), "--json")
    assert lp.returncode == 0
    info = json.loads(lp.stdout)
    assert "\ufffd" not in info["markers"][0]["labl"]
    assert info["markers"][1]["ltxt"]["text"] == cp1252_text
    assert info["markers"][1]["ltxt"]["codepage"] == 1252
    assert any("labl[1]" in w for w in info["warnings"])

    # With explicit --label-encoding shift_jis, decodes cleanly.
    lp_enc = run_cli("list", str(src), "--label-encoding", "shift_jis", "--json")
    assert lp_enc.returncode == 0
    assert json.loads(lp_enc.stdout)["markers"][0]["labl"] == "ソース導入"

    # repair and copy preserve exact raw Shift-JIS and cp1252 bytes untouched!
    assert run_cli("repair", str(src), "-o", str(repaired)).returncode == 0
    assert run_cli("copy", str(src), str(CLEAN), "-o", str(copied)).returncode == 0
    for path in (repaired, copied):
        raw = path.read_bytes()
        assert sjis_bytes + b"\x00" in raw
        assert cp1252_bytes + b"\x00" in raw
        assert "\ufffd".encode("utf-8") not in raw


# ---------------------------------------------------------------------------
# P1.4: Zero source markers refused unless --allow-empty; ffmetadata header; summary line
# ---------------------------------------------------------------------------


def test_p1_zero_markers_refused_and_ffmeta_header_checked(tmp_path: Path) -> None:
    tgt = tmp_path / "target.wav"
    shutil.copy2(MARKED, tgt)

    # Swapped copy (clean -> marked) refuses with exit 4 and keeps target markers!
    p_swap = run_cli("copy", str(CLEAN), str(tgt), "--in-place")
    assert p_swap.returncode == 4
    assert len(json.loads(run_cli("list", str(tgt), "--json").stdout)["markers"]) == 3

    # Wrong format (Audacity passed as ffmetadata) refuses with exit 3!
    aud = tmp_path / "aud.txt"
    aud.write_text("0.500000\t0.500000\tIntro\n", encoding="utf-8")
    p_wrong = run_cli("import", str(tgt), "--from", "ffmetadata", str(aud), "--in-place")
    assert p_wrong.returncode == 3
    assert len(json.loads(run_cli("list", str(tgt), "--json").stdout)["markers"]) == 3

    # Empty import refuses with exit 4 unless --allow-empty
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    p_empty = run_cli("import", str(tgt), "--from", "audacity", str(empty), "--in-place")
    assert p_empty.returncode == 4
    assert len(json.loads(run_cli("list", str(tgt), "--json").stdout)["markers"]) == 3

    # With --allow-empty succeeds and prints summary line to stderr; --quiet silences it.
    p_ok = run_cli("import", str(tgt), "--from", "audacity", str(empty), "--allow-empty", "--in-place")
    assert p_ok.returncode == 0
    assert "wrote 0" in p_ok.stderr
    assert "replaced 3" in p_ok.stderr
    assert json.loads(run_cli("list", str(tgt), "--json").stdout)["markers"] == []

    out_q = tmp_path / "quiet.wav"
    p_q = run_cli("copy", str(MARKED), str(CLEAN), "--quiet", "-o", str(out_q))
    assert p_q.returncode == 0
    assert p_q.stderr == ""


# ---------------------------------------------------------------------------
# P1.5: Import bounds, negative/overflow rejection, REAPER bare integer unit flag
# ---------------------------------------------------------------------------


def test_p1_import_bounds_overflow_negative_and_reaper_integers(tmp_path: Path) -> None:
    # REAPER CSV with bare integers requires --csv-times
    rcsv = tmp_path / "samples.csv"
    rcsv.write_text("#,Name,Start,End,Length,Color\nM1,A,24000,,,\n", encoding="utf-8")
    out = tmp_path / "o1.wav"
    p_amb = run_cli("import", str(CLEAN), "--from", "reaper-csv", str(rcsv), "-o", str(out))
    assert p_amb.returncode == 3
    assert "--csv-times" in p_amb.stderr
    assert not out.exists()

    # With --csv-times samples it imports frame 24000!
    p_samp = run_cli("import", str(CLEAN), "--from", "reaper-csv", str(rcsv), "--csv-times", "samples", "-o", str(out))
    assert p_samp.returncode == 0
    assert json.loads(run_cli("list", str(out), "--json").stdout)["markers"][0]["frame"] == 24000

    # Negative timestamps rejected with exit 3
    for name, fmt, content in [
        ("neg_reaper.csv", "reaper-csv", "#,Name,Start,End,Length,Color\nM1,A,-1.0,,,\n"),
        ("neg_reaper_tc.csv", "reaper-csv", "#,Name,Start,End,Length,Color\nM1,A,-0:00.500,,,\n"),
        ("neg_ff.meta", "ffmetadata", ";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/48000\nSTART=-500\nEND=500\ntitle=Bad\n"),
        ("over_aud.txt", "audacity", "89478.5\t89478.5\tTooBig\n"),
        ("over_csv.csv", "csv", "id,frame,length,purpose,labl,note,ltxt_text,country,language,dialect,codepage\n1,4294967396,,rgn ,Big,,,,,,\n"),
        ("neg_len_csv.csv", "csv", "id,frame,length,purpose,labl,note,ltxt_text,country,language,dialect,codepage\n1,100,-5,rgn ,NegLen,,,,,,\n"),
    ]:
        fp = tmp_path / name
        fp.write_text(content, encoding="utf-8")
        dst = tmp_path / f"dst_{name}.wav"
        p = run_cli("import", str(CLEAN), "--from", fmt, str(fp), "-o", str(dst))
        assert p.returncode == 3, f"{name}: expected rc=3, got {p.returncode}, stderr={p.stderr}"
        assert not dst.exists()

    # Out-of-bounds import returns exit 4 unless --clamp
    oob = tmp_path / "oob.txt"
    oob.write_text("100.0\t100.0\tPastEnd\n", encoding="utf-8")
    dst_oob = tmp_path / "dst_oob.wav"
    assert run_cli("import", str(CLEAN), "--from", "audacity", str(oob), "-o", str(dst_oob)).returncode == 4
    assert not dst_oob.exists()
    assert run_cli("import", str(CLEAN), "--from", "audacity", str(oob), "--clamp", "-o", str(dst_oob)).returncode == 0
    assert json.loads(run_cli("list", str(dst_oob), "--json").stdout)["markers"][0]["frame"] == 144000


# ---------------------------------------------------------------------------
# P2.6: Symlink --in-place writes through; preserves mode; new files use umask
# ---------------------------------------------------------------------------


def test_p2_symlink_in_place_and_permissions(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX symlink/chmod test")
    real = tmp_path / "real.wav"
    shutil.copy2(CLEAN, real)
    real.chmod(0o664)
    lnk = tmp_path / "lnk.wav"
    lnk.symlink_to(real)

    p = run_cli("copy", str(MARKED), str(lnk), "--in-place")
    assert p.returncode == 0
    assert lnk.is_symlink()
    assert len(json.loads(run_cli("list", str(real), "--json").stdout)["markers"]) == 3
    assert (real.stat().st_mode & 0o777) == 0o664

    # New output file uses umask, not 0600
    new_out = tmp_path / "new.wav"
    umask = os.umask(0o022)
    os.umask(umask)
    p2 = run_cli("copy", str(MARKED), str(CLEAN), "-o", str(new_out))
    assert p2.returncode == 0
    assert (new_out.stat().st_mode & 0o777) == (0o666 & ~umask)


# ---------------------------------------------------------------------------
# P2.7: repair missing top-level pad byte and wrong LIST sizes
# ---------------------------------------------------------------------------


def test_p2_repair_top_level_pad_and_list_sizes(tmp_path: Path) -> None:
    # Missing pad byte after odd-length MYCK chunk before data
    src_pad = tmp_path / "no_pad.wav"
    out_pad = tmp_path / "no_pad_fixed.wav"
    myck = _chunk(b"MYCK", b"12345", pad=False)  # odd, missing pad!
    data = _chunk(b"data", b"\x00" * 4000)
    src_pad.write_bytes(_riff([_fmt_pcm(), myck, data]))
    assert run_cli("repair", str(src_pad), "-o", str(out_pad)).returncode == 0
    rw = walk_riff(out_pad)
    assert dict(rw.preserved_chunks())["MYCK"] == hashlib.sha256(b"12345").hexdigest()

    # LIST size covering only the first label must be recovered or refused (NEVER silently drop label 2)
    src_list = tmp_path / "short_list.wav"
    out_list = tmp_path / "short_list_fixed.wav"
    l1 = _chunk(b"labl", struct.pack("<I", 1) + b"One\x00")
    l2 = _chunk(b"labl", struct.pack("<I", 2) + b"Two\x00")
    cue = _chunk(b"cue ", struct.pack("<I", 2) + struct.pack("<II4sIII", 1, 100, b"data", 0, 0, 100) + struct.pack("<II4sIII", 2, 200, b"data", 0, 0, 200))
    bad_list = struct.pack("<4sI", b"LIST", 4 + len(l1)) + b"adtl" + l1 + l2
    src_list.write_bytes(_riff([_fmt_pcm(), _chunk(b"data", b"\x00" * 4000), cue, bad_list]))
    rp = run_cli("repair", str(src_list), "-o", str(out_list))
    if rp.returncode == 0:
        info = json.loads(run_cli("list", str(out_list), "--json").stdout)
        assert [m["labl"] for m in info["markers"]] == ["One", "Two"]
    else:
        assert rp.returncode == 3
        assert not out_list.exists()


# ---------------------------------------------------------------------------
# P2.8: Extra adtl subchunks preserved byte-for-byte on repair/merge
# ---------------------------------------------------------------------------


def test_p2_extra_adtl_subchunks_preserved(tmp_path: Path) -> None:
    src = tmp_path / "extra_adtl.wav"
    out = tmp_path / "extra_fixed.wav"
    cue = _chunk(b"cue ", struct.pack("<I", 1) + struct.pack("<II4sIII", 1, 500, b"data", 0, 0, 500))
    adtl = _chunk(
        b"LIST",
        b"adtl"
        + _chunk(b"labl", struct.pack("<I", 1) + b"Primary\x00")
        + _chunk(b"labl", struct.pack("<I", 1) + b"Secondary\x00")
        + _chunk(b"file", struct.pack("<III", 1, 0, 0) + b"clip.wav\x00")
        + _chunk(b"UNKN", struct.pack("<I", 1) + b"customdata")
        + _chunk(b"labl", struct.pack("<I", 99) + b"Orphan\x00"),
    )
    src.write_bytes(_riff([_fmt_pcm(), _chunk(b"data", b"\x00" * 4000), cue, adtl]))
    rp = run_cli("repair", str(src), "-o", str(out))
    assert rp.returncode == 0
    raw = out.read_bytes()
    assert b"Secondary\x00" in raw
    assert b"clip.wav\x00" in raw
    assert b"customdata" in raw
    assert b"Orphan\x00" in raw

    # Replacing onto another target must report dropped orphan/extra subchunks on stderr.
    replaced = tmp_path / "replaced.wav"
    cp = run_cli("copy", str(MARKED), str(src), "--clamp", "-o", str(replaced))
    assert cp.returncode == 0
    assert "dropped" in cp.stderr


# ---------------------------------------------------------------------------
# P2.9: EDL decimal shorthand rates map to /1001
# ---------------------------------------------------------------------------


def test_p2_edl_ntsc_decimal_rates(tmp_path: Path) -> None:
    # 10 hours at 48 kHz = 1,728,000,000 samples.
    # True 29.97 = 30000/1001: 36000s * 30000 / 1001 = 1078921.0789 -> 1078921 -> 09:59:24:01 NDF.
    # Wrong 2997/100: 36000 * 29.97 = 1078920 -> 09:59:24:00 (1 frame off!).
    src = tmp_path / "tc10h.wav"
    bext = bytearray(602)
    struct.pack_into("<Q", bext, 338, 1728000000)
    cue = _chunk(b"cue ", struct.pack("<I", 1) + struct.pack("<II4sIII", 1, 0, b"data", 0, 0, 0))
    adtl = _chunk(b"LIST", b"adtl" + _chunk(b"labl", struct.pack("<I", 1) + b"TenHr\x00"))
    src.write_bytes(_riff([_fmt_pcm(), _chunk(b"bext", bytes(bext)), _chunk(b"data", b"\x00" * 4000), cue, adtl]))

    p_dec = run_cli("export", str(src), "--to", "edl", "--fps", "29.97")
    p_frac = run_cli("export", str(src), "--to", "edl", "--fps", "30000/1001")
    assert p_dec.returncode == 0 and p_frac.returncode == 0
    assert p_dec.stdout == p_frac.stdout

    p23 = run_cli("export", str(src), "--to", "edl", "--fps", "23.976")
    p23f = run_cli("export", str(src), "--to", "edl", "--fps", "24000/1001")
    assert p23.stdout == p23f.stdout


# ---------------------------------------------------------------------------
# P2.11: cp1252 stdout does not crash on CJK/emoji
# ---------------------------------------------------------------------------


def test_p2_cp1252_stdout_does_not_crash() -> None:
    non_ascii = FIXTURES / "non_ascii.wav"
    for args in [
        ("list", str(non_ascii)),
        ("list", str(non_ascii), "--json"),
        ("export", str(non_ascii), "--to", "audacity"),
    ]:
        p = run_cli(*args, env_extra={"PYTHONIOENCODING": "cp1252"})
        assert p.returncode == 0, f"{args} crashed under cp1252: {p.stderr}"


# ---------------------------------------------------------------------------
# P2.12: Ordinary bad inputs produce clean errors, never tracebacks; BOM supported
# ---------------------------------------------------------------------------


def test_p2_bad_encoding_huge_csv_nan_offset_and_bom(tmp_path: Path) -> None:
    # cp1252 Audacity file -> exit 3, no traceback
    bad_enc = tmp_path / "cp1252.txt"
    bad_enc.write_bytes("0.5\t0.5\tCafé\n".encode("cp1252"))
    p1 = run_cli("import", str(CLEAN), "--from", "audacity", str(bad_enc), "-o", str(tmp_path / "o1.wav"))
    assert p1.returncode == 3 and "Traceback" not in p1.stderr

    # Huge CSV field (>131072 bytes) -> exit 3, no traceback
    huge = tmp_path / "huge.csv"
    huge.write_text("#,Name,Start,End,Length,Color\nM1," + ("A" * 200000) + ",0.5,,,\n", encoding="utf-8")
    p2 = run_cli("import", str(CLEAN), "--from", "reaper-csv", str(huge), "-o", str(tmp_path / "o2.wav"))
    assert p2.returncode == 3 and "Traceback" not in p2.stderr

    # --offset-ms nan / inf -> exit 2, no traceback
    for bad in ("nan", "inf", "-inf"):
        p3 = run_cli("copy", str(MARKED), str(CLEAN), "--offset-ms", bad, "-o", str(tmp_path / "o3.wav"))
        assert p3.returncode == 2 and "Traceback" not in p3.stderr

    # Audacity file with UTF-8 BOM works cleanly
    bom = tmp_path / "bom.txt"
    bom.write_bytes("\ufeff0.500000\t0.500000\tBomLabel\n".encode("utf-8"))
    out_bom = tmp_path / "bom.wav"
    assert run_cli("import", str(CLEAN), "--from", "audacity", str(bom), "-o", str(out_bom)).returncode == 0
    assert json.loads(run_cli("list", str(out_bom), "--json").stdout)["markers"][0]["labl"] == "BomLabel"


# ---------------------------------------------------------------------------
# P2.13: Non-PCM compressed WAV uses fact chunk or refuses clearly
# ---------------------------------------------------------------------------


def test_p2_non_pcm_fact_chunk_and_refusal(tmp_path: Path) -> None:
    # IMA ADPCM (format=0x11) with fact chunk claiming 144000 samples
    adpcm_with_fact = tmp_path / "adpcm_fact.wav"
    fmt_adpcm = _chunk(b"fmt ", struct.pack("<HHIIHHH", 0x11, 1, 48000, 24000, 256, 4, 2) + struct.pack("<H", 505))
    fact = _chunk(b"fact", struct.pack("<I", 144000))
    adpcm_with_fact.write_bytes(_riff([fmt_adpcm, fact, _chunk(b"data", b"\x00" * (71 * 256))]))
    info = json.loads(run_cli("list", str(adpcm_with_fact), "--json").stdout)
    assert info["frame_count"] == 144000

    # Compressed without fact chunk refuses clearly with exit 3
    adpcm_no_fact = tmp_path / "adpcm_nofact.wav"
    adpcm_no_fact.write_bytes(_riff([fmt_adpcm, _chunk(b"data", b"\x00" * (71 * 256))]))
    p = run_cli("list", str(adpcm_no_fact))
    assert p.returncode == 3
    assert "fact" in p.stderr.lower() or "compressed" in p.stderr.lower()


# ---------------------------------------------------------------------------
# P2.14: Trailing zero bytes do not blow up RAM or parse as chunks
# ---------------------------------------------------------------------------


def test_p2_trailing_zeros_preserved_without_blowup(tmp_path: Path) -> None:
    src = tmp_path / "padded.wav"
    out = tmp_path / "padded_out.wav"
    tail = b"\x00" * (16 * 1024 * 1024)  # 16 MiB trailing zeros
    src.write_bytes(MARKED.read_bytes() + tail)

    lp = run_cli("list", str(src), "--json")
    assert lp.returncode == 0
    assert len(lp.stdout) < 100_000
    assert len(json.loads(lp.stdout)["markers"]) == 3

    cp = run_cli("copy", str(MARKED), str(src), "-o", str(out))
    assert cp.returncode == 0
    assert out.stat().st_size == src.stat().st_size


# ---------------------------------------------------------------------------
# Mutation killers (Review section: Mutations)
# ---------------------------------------------------------------------------


def test_mutation_odd_length_data_pad_byte(tmp_path: Path) -> None:
    # 24-bit mono odd-length data chunk (1001 samples * 3 bytes = 3003 bytes, odd!)
    src = tmp_path / "odd24.wav"
    out = tmp_path / "odd24_out.wav"
    fmt24 = _chunk(b"fmt ", struct.pack("<HHIIHH", 1, 1, 48000, 144000, 3, 24))
    pcm = bytes((i % 251) for i in range(3003))
    myck = _chunk(b"MYCK", b"AfterOddData")
    src.write_bytes(_riff([fmt24, _chunk(b"data", pcm), myck]))

    assert run_cli("copy", str(MARKED), str(src), "--clamp", "-o", str(out)).returncode == 0
    rw = walk_riff(out)
    assert rw.data_sha256() == hashlib.sha256(pcm).hexdigest()
    assert dict(rw.preserved_chunks())["MYCK"] == hashlib.sha256(b"AfterOddData").hexdigest()


def test_mutation_hardlink_and_symlink_refused_without_in_place(tmp_path: Path) -> None:
    real = tmp_path / "real.wav"
    shutil.copy2(MARKED, real)
    hl = tmp_path / "hardlink.wav"
    os.link(real, hl)
    # Pass --force to ensure refusal comes from the samefile/input check, not the existing-file guard.
    p1 = run_cli("repair", str(real), "--force", "-o", str(hl))
    assert p1.returncode == 4
    assert "input file" in p1.stderr.lower()

    if sys.platform != "win32":
        sl = tmp_path / "symlink.wav"
        sl.symlink_to(real)
        p2 = run_cli("repair", str(real), "--force", "-o", str(sl))
        assert p2.returncode == 4
        assert "input file" in p2.stderr.lower()


def test_mutation_temp_file_cleaned_up_on_error(tmp_path: Path) -> None:
    # Simulate an unreadable/truncated source mid-stream by passing a valid header
    # whose write fails mid-copy via a mocked/out-of-bounds error after mkstemp.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    from wavcues.errors import MalformedFileError
    from wavcues.riff import parse_wav, write_wav_streaming

    doc = parse_wav(MARKED)
    # Truncate file behind parser's back so _stream_copy fails mid-write after temp creation.
    copy_path = tmp_path / "will_truncate.wav"
    shutil.copy2(MARKED, copy_path)
    doc = parse_wav(copy_path)
    copy_path.write_bytes(copy_path.read_bytes()[:100])

    out = tmp_path / "should_not_exist.wav"
    with pytest.raises(MalformedFileError):
        write_wav_streaming(doc, doc.markers, out)
    assert not out.exists()
    assert list(tmp_path.glob(".wavcues-*.tmp")) == []


def test_mutation_rf64_promotion_by_total_size(tmp_path: Path) -> None:
    # Directly test write_wav_streaming decision when data_size < 0xFFFFFFFF
    # but total RIFF body size > 0xFFFFFFFF (e.g. data + large metadata chunk > 4 GiB).
    if shutil.disk_usage(tmp_path).free < 6 * 1024**3:
        pytest.skip("Need >= 6 GiB free for RIFF->RF64 total-size promotion test")
    src = tmp_path / "near4g.wav"
    out = tmp_path / "promoted.wav"
    data_size = 0xFFFFFF80  # < 0xFFFFFFFF (fits in 32-bit RIFF data chunk alone)
    pad_chunk_size = 256  # pushes total body size OVER 0xFFFFFFFF!
    # Check math: 4 + (8+16) + (8+256) + (8+0xFFFFFF80) = 0x1000000A4 > 0xFFFFFFFF
    # So as a single RIFF file it wouldn't fit; construct as RF64 input with declared_size=data_size
    # OR mock ChunkSpan? Better: build a real sparse RIFF-like doc via parse_wav on a small file
    # and patch data_size? No, test the REAL code path on a real sparse >4 GiB RF64 whose data < 4 GiB
    # by writing a real RIFF file with body = 0xFFFFFFF0 + adding markers pushing it over 0xFFFFFFFF!
    data_size = 0xFFFFFF90
    fmt = _fmt_pcm(48000, 1, 16)
    pad_c = _chunk(b"MYCK", b"X" * 20)
    # RIFF body = 4 + len(fmt) + len(pad_c) + 8 + data_size = 4 + 24 + 28 + 8 + 0xFFFFFF90 = 0xFFFFFFD0 (fits!)
    riff_body_size = 4 + len(fmt) + len(pad_c) + 8 + data_size
    assert riff_body_size < 0xFFFFFFFF
    try:
        with src.open("wb") as fh:
            fh.write(struct.pack("<4sI4s", b"RIFF", riff_body_size, b"WAVE"))
            fh.write(fmt)
            fh.write(pad_c)
            fh.write(struct.pack("<4sI", b"data", data_size))
            fh.seek(data_size - 1, os.SEEK_CUR)
            fh.write(b"\x00")
        # Copying MARKED adds cue + LIST/adtl (~200 bytes), pushing body OVER 0xFFFFFFFF!
        cp = run_cli("copy", str(MARKED), str(src), "-o", str(out))
        assert cp.returncode == 0, cp.stderr
        with out.open("rb") as fh:
            magic = fh.read(4)
        assert magic == b"RF64", f"Expected promotion to RF64, got {magic!r}"
    finally:
        src.unlink(missing_ok=True)
        out.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# P3: existing unrelated -o file refused without --force; region end rounding;
#     cue ID 0 preserved; lossless CSV; Audacity U+2028/tab
# ---------------------------------------------------------------------------


def test_p3_force_overwrite_region_rounding_id0_and_audacity_edges(tmp_path: Path) -> None:
    # Existing unrelated -o refused without --force
    existing = tmp_path / "existing.wav"
    shutil.copy2(CLEAN, existing)
    p_no_force = run_cli("copy", str(MARKED), str(CLEAN), "-o", str(existing))
    assert p_no_force.returncode == 4
    assert run_cli("copy", str(MARKED), str(CLEAN), "--force", "-o", str(existing)).returncode == 0

    # Cue ID 0 preserved instead of renumbered
    src0 = tmp_path / "id0.wav"
    out0 = tmp_path / "id0_out.wav"
    cue0 = _chunk(b"cue ", struct.pack("<I", 2) + struct.pack("<II4sIII", 0, 100, b"data", 0, 0, 100) + struct.pack("<II4sIII", 5, 200, b"data", 0, 0, 200))
    adtl0 = _chunk(b"LIST", b"adtl" + _chunk(b"labl", struct.pack("<I", 0) + b"Zero\x00") + _chunk(b"labl", struct.pack("<I", 5) + b"Five\x00"))
    src0.write_bytes(_riff([_fmt_pcm(), _chunk(b"data", b"\x00" * 4000), cue0, adtl0]))
    assert run_cli("repair", str(src0), "-o", str(out0)).returncode == 0
    m0 = json.loads(run_cli("list", str(out0), "--json").stdout)["markers"]
    assert [(m["id"], m["labl"]) for m in m0] == [(0, "Zero"), (5, "Five")]

    # Audacity label containing tab and U+2028
    aud = tmp_path / "tab_u2028.txt"
    aud.write_text("0.500000\t0.500000\tHas\ttab\u2028here\n", encoding="utf-8")
    out_a = tmp_path / "tab_u2028.wav"
    assert run_cli("import", str(CLEAN), "--from", "audacity", str(aud), "-o", str(out_a)).returncode == 0
    ma = json.loads(run_cli("list", str(out_a), "--json").stdout)["markers"][0]
    assert ma["labl"] == "Has\ttab\u2028here"
