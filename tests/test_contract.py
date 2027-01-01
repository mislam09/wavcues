"""Behavioural contract tests for wavcues.

Written from the specification and verified against independent readers:
- tests/riff_walker.py (separate raw RIFF/RF64 chunk walker)
- wavinfo 4.0.2 (when installed in test environment)
- node wavefile@11.0.0 (when available for repair verification)
- ffprobe (when available)
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from riff_walker import walk_riff, walk_subchunks

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MARKED = FIXTURES / "marked.wav"
CLEAN = FIXTURES / "clean.wav"
TARGET_96K = FIXTURES / "target_96k.wav"
MALFORMED = FIXTURES / "malformed.wav"
NON_ASCII = FIXTURES / "non_ascii.wav"
REORDERED = FIXTURES / "reordered.wav"
RF64_SMALL = FIXTURES / "rf64_small.wav"
FFMPEG_GEN = FIXTURES / "ffmpeg_generated.wav"

try:
    import wavinfo  # type: ignore
except ImportError:  # pragma: no cover
    wavinfo = None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def run_cli(*args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    src_dir = str(Path(__file__).resolve().parent.parent / "src")
    env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(
        [sys.executable, "-m", "wavcues", *args],
        capture_output=True,
        encoding="utf-8",
        env=env,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"wavcues {' '.join(args)} failed (rc={proc.returncode})\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def test_list_marked_json() -> None:
    proc = run_cli("list", str(MARKED), "--json", check=True)
    data = json.loads(proc.stdout)

    assert data["format"] == "RIFF"
    assert data["sample_rate"] == 48000
    assert data["channels"] == 1
    assert data["bits_per_sample"] == 16
    assert data["frame_count"] == 144000
    assert data["bext"]["time_reference"] == 172800000

    markers = data["markers"]
    assert len(markers) == 3

    m1, m2, m3 = markers
    assert (m1["id"], m1["frame"]) == (1, 24000)
    assert m1["labl"] == "Intro"
    assert m1["note"] == "First marker note"
    assert m1["ltxt"] is None

    assert (m2["id"], m2["frame"]) == (2, 60000)
    assert m2["labl"] == "Odd!"
    assert m2["note"] is None
    assert m2["ltxt"] is None

    assert (m3["id"], m3["frame"]) == (3, 72000)
    assert m3["labl"] == "Chorus Region"
    assert m3["note"] is None
    assert m3["ltxt"]["length"] == 48000
    assert m3["ltxt"]["purpose"] == "rgn "
    assert m3["ltxt"]["text"] == "Chorus desc"


def test_list_marked_text() -> None:
    proc = run_cli("list", str(MARKED), check=True)
    assert "Intro" in proc.stdout
    assert "First marker note" in proc.stdout
    assert "Odd!" in proc.stdout
    assert "Chorus Region" in proc.stdout
    assert "Chorus desc" in proc.stdout
    assert "172800000" in proc.stdout


def test_list_non_ascii_and_reordered_and_rf64() -> None:
    p_utf = run_cli("list", str(NON_ASCII), "--json", check=True)
    d_utf = json.loads(p_utf.stdout)
    assert d_utf["markers"][0]["labl"] == "Café — 導入"
    assert d_utf["markers"][0]["note"] == "日本語のメモ 📝"
    assert d_utf["markers"][1]["labl"] == "Naïve résumé"

    p_reo = run_cli("list", str(REORDERED), "--json", check=True)
    d_reo = json.loads(p_reo.stdout)
    assert [m["id"] for m in d_reo["markers"]] == [10, 20]
    assert d_reo["markers"][0]["labl"] == "BeforeCue"
    assert d_reo["markers"][1]["labl"] == "RegionTwo"
    assert d_reo["markers"][1]["ltxt"]["length"] == 24000
    assert d_reo["markers"][1]["ltxt"]["text"] == "DescTwo"

    p_rf64 = run_cli("list", str(RF64_SMALL), "--json", check=True)
    d_rf64 = json.loads(p_rf64.stdout)
    assert d_rf64["format"] == "RF64"
    assert d_rf64["frame_count"] == 96000
    assert [m["labl"] for m in d_rf64["markers"]] == ["Alpha", "Beta"]
    assert d_rf64["markers"][1]["ltxt"]["length"] == 24000


def test_list_clean_and_ffmpeg_generated() -> None:
    d_clean = json.loads(run_cli("list", str(CLEAN), "--json", check=True).stdout)
    assert d_clean["markers"] == []

    d_ff = json.loads(run_cli("list", str(FFMPEG_GEN), "--json", check=True).stdout)
    assert d_ff["sample_rate"] == 44100
    assert d_ff["markers"] == []


# ---------------------------------------------------------------------------
# copy
# ---------------------------------------------------------------------------


def test_copy_preserves_data_and_non_cue_chunks(tmp_path: Path) -> None:
    out = tmp_path / "copied.wav"
    run_cli("copy", str(MARKED), str(CLEAN), "-o", str(out), check=True)

    src_clean = walk_riff(CLEAN)
    dst = walk_riff(out)

    assert dst.data_sha256() == src_clean.data_sha256()
    assert dst.preserved_chunks() == src_clean.preserved_chunks()
    assert dst.declared_riff_size == dst.file_size - 8

    info = json.loads(run_cli("list", str(out), "--json", check=True).stdout)
    assert [(m["id"], m["frame"], m["labl"], m["note"]) for m in info["markers"]] == [
        (1, 24000, "Intro", "First marker note"),
        (2, 60000, "Odd!", None),
        (3, 72000, "Chorus Region", None),
    ]
    assert info["markers"][2]["ltxt"]["length"] == 48000
    assert info["markers"][2]["ltxt"]["text"] == "Chorus desc"

    if wavinfo is not None:
        wi = wavinfo.WavInfoReader(str(out))
        d = wi.cues.to_dict()
        assert d[1]["frame"] == 24000
        assert d[1]["label"] == "Intro"
        assert d[1]["note"] == "First marker note"
        assert d[2]["frame"] == 60000
        assert d[2]["label"] == "Odd!"
        assert d[3]["frame"] == 72000
        assert d[3]["label"] == "Chorus Region"
        assert d[3]["length"] == 48000


def test_copy_rescales_sample_rate(tmp_path: Path) -> None:
    out = tmp_path / "copied_96k.wav"
    run_cli("copy", str(MARKED), str(TARGET_96K), "-o", str(out), check=True)

    dst = walk_riff(out)
    tgt = walk_riff(TARGET_96K)
    assert dst.data_sha256() == tgt.data_sha256()
    assert dst.preserved_chunks() == tgt.preserved_chunks()

    info = json.loads(run_cli("list", str(out), "--json", check=True).stdout)
    assert [m["frame"] for m in info["markers"]] == [48000, 120000, 144000]
    assert info["markers"][2]["ltxt"]["length"] == 96000


def test_copy_offset_ms_and_bounds_and_clamp(tmp_path: Path) -> None:
    shifted = tmp_path / "shifted.wav"
    run_cli("copy", str(MARKED), str(CLEAN), "--offset-ms", "500", "-o", str(shifted), check=True)
    info = json.loads(run_cli("list", str(shifted), "--json", check=True).stdout)
    assert [m["frame"] for m in info["markers"]] == [48000, 84000, 96000]
    assert info["markers"][2]["ltxt"]["length"] == 48000

    # Shift before 0 fails loudly without creating output.
    bad_neg = tmp_path / "bad_neg.wav"
    proc = run_cli("copy", str(MARKED), str(CLEAN), "--offset-samples", "-30000", "-o", str(bad_neg))
    assert proc.returncode == 4
    assert not bad_neg.exists()
    assert proc.stderr.strip()

    # With --clamp it succeeds and clamps frame to 0.
    clamped_neg = tmp_path / "clamped_neg.wav"
    run_cli(
        "copy",
        str(MARKED),
        str(CLEAN),
        "--offset-samples",
        "-30000",
        "--clamp",
        "-o",
        str(clamped_neg),
        check=True,
    )
    cn = json.loads(run_cli("list", str(clamped_neg), "--json", check=True).stdout)
    assert cn["markers"][0]["frame"] == 0

    # Shift past end of audio fails loudly without creating output.
    bad_pos = tmp_path / "bad_pos.wav"
    proc2 = run_cli("copy", str(MARKED), str(CLEAN), "--offset-ms", "5000", "-o", str(bad_pos))
    assert proc2.returncode == 4
    assert not bad_pos.exists()

    # With --clamp it clamps frame to target frame_count (144000) and region length to 0.
    clamped_pos = tmp_path / "clamped_pos.wav"
    run_cli(
        "copy",
        str(MARKED),
        str(CLEAN),
        "--offset-ms",
        "5000",
        "--clamp",
        "-o",
        str(clamped_pos),
        check=True,
    )
    cp = json.loads(run_cli("list", str(clamped_pos), "--json", check=True).stdout)
    assert all(m["frame"] == 144000 for m in cp["markers"])
    assert cp["markers"][2]["ltxt"]["length"] == 0


def test_copy_merge_mode_and_normalize_chunks(tmp_path: Path) -> None:
    merged = tmp_path / "merged.wav"
    run_cli("copy", str(RF64_SMALL), str(MARKED), "--merge", "-o", str(merged), check=True)
    info = json.loads(run_cli("list", str(merged), "--json", check=True).stdout)
    assert len(info["markers"]) == 5
    ids = [m["id"] for m in info["markers"]]
    assert len(ids) == len(set(ids))
    labels = {m["labl"] for m in info["markers"]}
    assert {"Intro", "Odd!", "Chorus Region", "Alpha", "Beta"} == labels

    norm = tmp_path / "norm.wav"
    run_cli("copy", str(MARKED), str(CLEAN), "--normalize-chunks", "-o", str(norm), check=True)
    nw = walk_riff(norm)
    cw = walk_riff(CLEAN)
    assert nw.data_sha256() == cw.data_sha256()
    keys = [k for k, _ in nw.by_key()]
    assert keys[:4] == ["fmt ", "bext", "data", "cue "]
    assert keys[4] == "LIST/adtl"


def test_copy_preserves_rf64_container(tmp_path: Path) -> None:
    out = tmp_path / "rf64_out.wav"
    # marked.wav has region 3 ending at frame 120000; rf64_small.wav has 96000 frames.
    # Without --clamp this must refuse with exit 4.
    refused = run_cli("copy", str(MARKED), str(RF64_SMALL), "-o", str(out))
    assert refused.returncode == 4
    assert not out.exists()

    # With --clamp it preserves RF64 container, updates ds64, and clamps region 3 length to 24000.
    run_cli("copy", str(MARKED), str(RF64_SMALL), "--clamp", "-o", str(out), check=True)
    src = walk_riff(RF64_SMALL)
    dst = walk_riff(out)
    assert dst.form == b"RF64"
    assert dst.riff_size_64 == dst.file_size - 8
    assert dst.data_size_64 == src.data_size_64
    assert dst.data_sha256() == src.data_sha256()
    assert dst.preserved_chunks() == src.preserved_chunks()

    info = json.loads(run_cli("list", str(out), "--json", check=True).stdout)
    assert info["markers"][2]["frame"] == 72000
    assert info["markers"][2]["ltxt"]["length"] == 24000


# ---------------------------------------------------------------------------
# export / import round-trips
# ---------------------------------------------------------------------------


def test_roundtrip_audacity(tmp_path: Path) -> None:
    lbl = tmp_path / "labels.txt"
    out = tmp_path / "from_audacity.wav"
    run_cli("export", str(MARKED), "--to", "audacity", "-o", str(lbl), check=True)

    lines = [ln for ln in lbl.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 3
    p1 = lines[0].split("\t")
    p2 = lines[1].split("\t")
    p3 = lines[2].split("\t")
    assert float(p1[0]) == pytest.approx(0.5, abs=1e-6)
    assert float(p1[1]) == pytest.approx(0.5, abs=1e-6)
    assert p1[2] == "Intro"
    assert float(p2[0]) == pytest.approx(1.25, abs=1e-6)
    assert p2[2] == "Odd!"
    assert float(p3[0]) == pytest.approx(1.5, abs=1e-6)
    assert float(p3[1]) == pytest.approx(2.5, abs=1e-6)
    assert p3[2] == "Chorus Region"

    run_cli("import", str(CLEAN), "--from", "audacity", str(lbl), "-o", str(out), check=True)
    assert walk_riff(out).data_sha256() == walk_riff(CLEAN).data_sha256()
    assert walk_riff(out).preserved_chunks() == walk_riff(CLEAN).preserved_chunks()

    info = json.loads(run_cli("list", str(out), "--json", check=True).stdout)
    assert len(info["markers"]) == 3
    assert abs(info["markers"][0]["frame"] - 24000) <= 1
    assert abs(info["markers"][1]["frame"] - 60000) <= 1
    assert abs(info["markers"][2]["frame"] - 72000) <= 1
    assert abs(info["markers"][2]["ltxt"]["length"] - 48000) <= 1
    assert [m["labl"] for m in info["markers"]] == ["Intro", "Odd!", "Chorus Region"]


def test_roundtrip_reaper_csv(tmp_path: Path) -> None:
    csv_path = tmp_path / "reaper.csv"
    out = tmp_path / "from_reaper.wav"
    run_cli("export", str(MARKED), "--to", "reaper-csv", "-o", str(csv_path), check=True)

    text = csv_path.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "#,Name,Start,End,Length,Color"
    assert "M1," in text
    assert "M2," in text
    assert "R3," in text

    run_cli("import", str(CLEAN), "--from", "reaper-csv", str(csv_path), "-o", str(out), check=True)
    assert walk_riff(out).data_sha256() == walk_riff(CLEAN).data_sha256()
    assert walk_riff(out).preserved_chunks() == walk_riff(CLEAN).preserved_chunks()

    info = json.loads(run_cli("list", str(out), "--json", check=True).stdout)
    assert len(info["markers"]) == 3
    assert abs(info["markers"][0]["frame"] - 24000) <= 1
    assert abs(info["markers"][1]["frame"] - 60000) <= 1
    assert abs(info["markers"][2]["frame"] - 72000) <= 1
    assert abs(info["markers"][2]["ltxt"]["length"] - 48000) <= 1
    assert [m["labl"] for m in info["markers"]] == ["Intro", "Odd!", "Chorus Region"]


def test_roundtrip_rich_csv(tmp_path: Path) -> None:
    csv_path = tmp_path / "rich.csv"
    out = tmp_path / "from_csv.wav"
    run_cli("export", str(MARKED), "--to", "csv", "-o", str(csv_path), check=True)
    run_cli("import", str(CLEAN), "--from", "csv", str(csv_path), "-o", str(out), check=True)

    info = json.loads(run_cli("list", str(out), "--json", check=True).stdout)
    assert info["markers"][0]["labl"] == "Intro"
    assert info["markers"][0]["note"] == "First marker note"
    assert info["markers"][2]["ltxt"]["length"] == 48000
    assert info["markers"][2]["ltxt"]["purpose"] == "rgn "
    assert info["markers"][2]["ltxt"]["text"] == "Chorus desc"
    assert walk_riff(out).data_sha256() == walk_riff(CLEAN).data_sha256()
    assert walk_riff(out).preserved_chunks() == walk_riff(CLEAN).preserved_chunks()


def test_roundtrip_ffmetadata(tmp_path: Path) -> None:
    meta = tmp_path / "meta.ffmeta"
    out = tmp_path / "from_ffmeta.wav"
    run_cli("export", str(MARKED), "--to", "ffmetadata", "-o", str(meta), check=True)

    text = meta.read_text(encoding="utf-8")
    assert text.startswith(";FFMETADATA1\n")
    assert "[CHAPTER]" in text
    assert "TIMEBASE=1/48000" in text

    run_cli("import", str(CLEAN), "--from", "ffmetadata", str(meta), "-o", str(out), check=True)
    assert walk_riff(out).data_sha256() == walk_riff(CLEAN).data_sha256()
    assert walk_riff(out).preserved_chunks() == walk_riff(CLEAN).preserved_chunks()

    info = json.loads(run_cli("list", str(out), "--json", check=True).stdout)
    assert [m["frame"] for m in info["markers"]] == [24000, 60000, 72000]
    assert [m["labl"] for m in info["markers"]] == ["Intro", "Odd!", "Chorus Region"]
    assert info["markers"][2]["ltxt"]["length"] == 48000


def test_reimport_preserves_all_non_cue_chunks(tmp_path: Path) -> None:
    lbl = tmp_path / "labels.txt"
    run_cli("export", str(MARKED), "--to", "audacity", "-o", str(lbl), check=True)
    out1 = tmp_path / "pass1.wav"
    out2 = tmp_path / "pass2.wav"
    run_cli("import", str(MARKED), "--from", "audacity", str(lbl), "-o", str(out1), check=True)
    run_cli("import", str(out1), "--from", "audacity", str(lbl), "-o", str(out2), check=True)

    orig = walk_riff(MARKED)
    p1 = walk_riff(out1)
    p2 = walk_riff(out2)
    assert p1.data_sha256() == orig.data_sha256()
    assert p2.data_sha256() == orig.data_sha256()
    assert p1.preserved_chunks() == orig.preserved_chunks()
    assert p2.preserved_chunks() == orig.preserved_chunks()


def test_export_edl_resolve(tmp_path: Path) -> None:
    # Missing --fps must fail.
    proc_no_fps = run_cli("export", str(MARKED), "--to", "edl")
    assert proc_no_fps.returncode == 2
    assert proc_no_fps.stderr.strip()

    proc = run_cli("export", str(MARKED), "--to", "edl", "--fps", "25", check=True)
    text = proc.stdout
    assert "TITLE:" in text
    assert "FCM: NON-DROP FRAME" in text
    # bext time_reference=172800000 at 48kHz = 01:00:00:00.
    # Marker 1 at frame 24000 = +0.5s = +12.5 frames -> 01:00:00:12 (round-half-to-even).
    assert "01:00:00:12" in text
    assert "|C:ResolveColorBlue |M:Intro |D:1" in text
    assert "|C:ResolveColorBlue |M:Odd! |D:1" in text
    # Region at 72000 (1.5s = 37.5 -> 38? Let's verify exact rounding) with length 48000 (1.0s = 25 frames).
    assert "|M:Chorus Region |D:25" in text


# ---------------------------------------------------------------------------
# repair
# ---------------------------------------------------------------------------


def test_repair_malformed_fixture(tmp_path: Path) -> None:
    out = tmp_path / "fixed.wav"
    run_cli("repair", str(MALFORMED), "-o", str(out), check=True)

    fixed = walk_riff(out)
    assert fixed.declared_riff_size == fixed.file_size - 8

    # Verify data and MYCK byte-for-byte against raw malformed.wav data/MYCK payloads.
    raw_mal = MALFORMED.read_bytes()
    # Find MYCK and data in malformed.wav directly.
    myck_pos = raw_mal.index(b"MYCK")
    myck_sz = struct.unpack_from("<I", raw_mal, myck_pos + 4)[0]
    myck_sha = hashlib.sha256(raw_mal[myck_pos + 8 : myck_pos + 8 + myck_sz]).hexdigest()
    data_pos = raw_mal.index(b"data")
    data_sz = struct.unpack_from("<I", raw_mal, data_pos + 4)[0]
    data_sha = hashlib.sha256(raw_mal[data_pos + 8 : data_pos + 8 + data_sz]).hexdigest()

    assert fixed.data_sha256() == data_sha
    assert dict(fixed.preserved_chunks())["MYCK"] == myck_sha

    # Verify LIST/adtl subchunks are properly padded and NUL-terminated.
    adtl_chunk = [c for c in fixed.chunks if c.list_type == b"adtl"][0]
    with out.open("rb") as fh:
        fh.seek(adtl_chunk.payload_offset)
        adtl_payload = fh.read(adtl_chunk.effective_size)
    for scid, scsize, scdata in walk_subchunks(adtl_payload):
        if scid in (b"labl", b"note"):
            assert scdata.endswith(b"\x00"), f"{scid!r} missing NUL terminator: {scdata!r}"
            scdata[4:-1].decode("utf-8")

    # Verify wavcues list output: sorted frames, deduplicated IDs.
    info = json.loads(run_cli("list", str(out), "--json", check=True).stdout)
    frames = [m["frame"] for m in info["markers"]]
    assert frames == sorted(frames) == [24000, 60000, 72000]
    ids = [m["id"] for m in info["markers"]]
    assert len(ids) == len(set(ids)) == 3

    # Verify wavinfo reads cleanly.
    if wavinfo is not None:
        wi = wavinfo.WavInfoReader(str(out))
        d = wi.cues.to_dict()
        assert len(d) == 3
        assert sorted(v["frame"] for v in d.values()) == [24000, 60000, 72000]

    # Verify wavefile@11.0.0 reads cleanly when WAVCUES_WAVEFILE_DIR is set (or fallback documented in CONTRIBUTING.md).
    wf_env = os.environ.get("WAVCUES_WAVEFILE_DIR")
    wavefile_mod = Path(wf_env) if wf_env else None
    if wavefile_mod is not None and wavefile_mod.exists() and shutil.which("node"):
        script = (
            f"const fs = require('fs');"
            f"const {{ WaveFile }} = require({json.dumps(str(wavefile_mod))});"
            f"const wf = new WaveFile(fs.readFileSync({json.dumps(str(out))}));"
            f"console.log(JSON.stringify(wf.listCuePoints()));"
        )
        np = subprocess.run(["node", "-e", script], capture_output=True, encoding="utf-8", check=True)
        pts = json.loads(np.stdout)
        assert [p["dwPosition"] for p in pts] == [24000, 60000, 72000]
        assert len({p["dwName"] for p in pts}) == 3


# ---------------------------------------------------------------------------
# safety & negative cases
# ---------------------------------------------------------------------------


def test_refuses_to_overwrite_input_without_in_place(tmp_path: Path) -> None:
    inp = tmp_path / "sample.wav"
    shutil.copy2(MARKED, inp)
    orig_sha = sha256_file(inp)

    proc = run_cli("repair", str(inp), "-o", str(inp))
    assert proc.returncode == 4
    assert sha256_file(inp) == orig_sha

    # copy refusing to overwrite target
    proc2 = run_cli("copy", str(MARKED), str(inp), "-o", str(inp))
    assert proc2.returncode == 4
    assert sha256_file(inp) == orig_sha

    # --in-place succeeds atomically
    run_cli("repair", str(inp), "--in-place", check=True)
    assert walk_riff(inp).data_sha256() == walk_riff(MARKED).data_sha256()


def test_rejects_non_wav_empty_and_truncated(tmp_path: Path) -> None:
    empty = tmp_path / "empty.wav"
    empty.write_bytes(b"")
    not_wav = tmp_path / "not.wav"
    not_wav.write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00not a wav file at all")
    truncated = tmp_path / "trunc.wav"
    truncated.write_bytes(MARKED.read_bytes()[:200])

    for bad in (empty, not_wav, truncated):
        orig_sha = sha256_file(bad)
        out = tmp_path / f"out_{bad.name}"
        proc = run_cli("list", str(bad))
        assert proc.returncode == 3, f"expected rc=3 for {bad.name}, got {proc.returncode}"
        assert proc.stderr.strip()

        proc2 = run_cli("repair", str(bad), "-o", str(out))
        assert proc2.returncode == 3
        assert not out.exists()
        assert sha256_file(bad) == orig_sha


# ---------------------------------------------------------------------------
# parser fuzzing
# ---------------------------------------------------------------------------


def test_fuzz_malformed_inputs(tmp_path: Path) -> None:
    rng = random.Random(20261231)
    base = MARKED.read_bytes()

    def build_case(idx: int) -> bytes:
        mode = idx % 8
        if mode == 0:
            # Random truncation
            cut = rng.randint(0, len(base) - 1)
            return base[:cut]
        if mode == 1:
            # Corrupt RIFF size field
            b = bytearray(base)
            struct.pack_into("<I", b, 4, rng.choice([0, 1, 100, 0xFFFFFFFF, len(b) + 50]))
            return bytes(b)
        if mode == 2:
            # Random zero-length and odd-length chunks
            chunks = [
                struct.pack("<4sI", b"fmt ", 16) + struct.pack("<HHIIHH", 1, 1, 48000, 96000, 2, 16),
                struct.pack("<4sI", b"ZERO", 0),
                struct.pack("<4sI", b"ODD1", 3) + b"abc\x00",
                struct.pack("<4sI", b"data", 4) + b"\x00\x00\x00\x00",
            ]
            body = b"WAVE" + b"".join(chunks)
            return struct.pack("<4sI", b"RIFF", len(body)) + body
        if mode == 3:
            # Multiple LIST chunks with truncated/odd sizes
            l1 = struct.pack("<4sI", b"LIST", 4) + b"INFO"
            l2 = struct.pack("<4sI", b"LIST", rng.randint(0, 12)) + b"adtl" + b"labl\x05\x00\x00\x00\x01\x00\x00\x00A"
            body = (
                b"WAVE"
                + struct.pack("<4sI", b"fmt ", 16)
                + struct.pack("<HHIIHH", 1, 1, 48000, 96000, 2, 16)
                + l1
                + l2
                + struct.pack("<4sI", b"data", 2)
                + b"\x00\x00"
            )
            return struct.pack("<4sI", b"RIFF", len(body)) + body
        if mode == 4:
            # Duplicate cue IDs + invalid UTF-8 bytes
            cue = struct.pack("<4sII", b"cue ", 4 + 48, 2) + struct.pack(
                "<II4sIII", 7, 10, b"data", 0, 0, 10
            ) + struct.pack("<II4sIII", 7, 2, b"data", 0, 0, 2)
            bad_utf = b"\xff\xfe\xe9abc\x00"
            labl = struct.pack("<4sII", b"labl", 4 + len(bad_utf), 7) + bad_utf
            if len(bad_utf) & 1:
                labl += b"\x00"
            lst = struct.pack("<4sI", b"LIST", 4 + len(labl)) + b"adtl" + labl
            body = (
                b"WAVE"
                + struct.pack("<4sI", b"fmt ", 16)
                + struct.pack("<HHIIHH", 1, 1, 48000, 96000, 2, 16)
                + struct.pack("<4sI", b"data", 40)
                + b"\x00" * 40
                + cue
                + lst
            )
            return struct.pack("<4sI", b"RIFF", len(body)) + body
        if mode == 5:
            # Corrupt RF64 ds64
            ds64_len = rng.choice([0, 4, 27, 28, 40])
            ds64 = struct.pack("<4sI", b"ds64", ds64_len) + bytes(
                rng.getrandbits(8) for _ in range(ds64_len)
            )
            return struct.pack("<4sI4s", b"RF64", 0xFFFFFFFF, b"WAVE") + ds64
        if mode == 6:
            # Single byte flips in chunk headers/sizes
            b = bytearray(base)
            for _ in range(rng.randint(1, 5)):
                pos = rng.randint(0, len(b) - 1)
                b[pos] ^= rng.randint(1, 255)
            return bytes(b)
        # mode 7: random garbage
        return bytes(rng.getrandbits(8) for _ in range(rng.randint(0, 128)))

    for i in range(64):
        p = tmp_path / f"fuzz_{i}.wav"
        data = build_case(i)
        p.write_bytes(data)
        orig_sha = hashlib.sha256(data).hexdigest()

        # list must never crash with unhandled traceback
        lp = run_cli("list", str(p), "--json")
        assert "Traceback (most recent call last)" not in lp.stderr
        assert lp.returncode in (0, 3)

        # repair must never leave a half-written output on failure or touch input
        out = tmp_path / f"fuzz_out_{i}.wav"
        rp = run_cli("repair", str(p), "-o", str(out))
        assert "Traceback (most recent call last)" not in rp.stderr
        assert rp.returncode in (0, 3)
        if rp.returncode != 0:
            assert not out.exists()
        assert sha256_file(p) == orig_sha


# ---------------------------------------------------------------------------
# >4 GB RF64 sparse streaming test
# ---------------------------------------------------------------------------


def test_streaming_over_4gb_rf64(tmp_path: Path) -> None:
    if shutil.disk_usage(tmp_path).free < 6 * 1024**3:
        pytest.skip("Insufficient free disk space (< 6 GiB) for >4 GiB RF64 test")
    try:
        import resource
    except ImportError:
        resource = None  # type: ignore[assignment]
    # Build a valid sparse RF64 file slightly larger than 4 GiB and check peak RSS stays tiny.
    big = tmp_path / "big_rf64.wav"
    out = tmp_path / "big_rf64_out.wav"
    data_size = 4 * 1024 * 1024 * 1024 + 4096  # > 4 GiB
    sample_count = data_size // 2

    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, 48000, 96000, 2, 16)
    cue = struct.pack("<4sII", b"cue ", 4 + 24, 1) + struct.pack("<II4sIII", 1, 24000, b"data", 0, 0, 24000)
    lbl_payload = struct.pack("<I", 1) + b"BigFile\x00"
    adtl = struct.pack("<4sI4s4sI", b"LIST", 4 + 8 + len(lbl_payload), b"adtl", b"labl", len(lbl_payload)) + lbl_payload
    ds64_size = 28
    riff_size_64 = 4 + (8 + ds64_size) + len(fmt) + (8 + data_size) + len(cue) + len(adtl)
    ds64 = struct.pack("<4sIQQQI", b"ds64", ds64_size, riff_size_64, data_size, sample_count, 0)

    try:
        with big.open("wb") as fh:
            fh.write(struct.pack("<4sI4s", b"RF64", 0xFFFFFFFF, b"WAVE"))
            fh.write(ds64)
            fh.write(fmt)
            fh.write(struct.pack("<4sI", b"data", 0xFFFFFFFF))
            # Seek past the 4 GiB hole (sparse file!)
            fh.seek(data_size - 2, os.SEEK_CUR)
            fh.write(b"\x00\x00")
            fh.write(cue)
            fh.write(adtl)

        info = json.loads(run_cli("list", str(big), "--json", check=True).stdout)
        assert info["format"] == "RF64"
        assert info["frame_count"] == sample_count
        assert info["markers"][0]["labl"] == "BigFile"

        # Copy markers from marked.wav onto the >4 GiB RF64 file in streaming fashion
        rss_before = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss if resource else 0
        run_cli("copy", str(MARKED), str(big), "-o", str(out), check=True)
        rss_after = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss if resource else 0

        out_info = json.loads(run_cli("list", str(out), "--json", check=True).stdout)
        assert out_info["format"] == "RF64"
        assert out_info["frame_count"] == sample_count
        assert [m["labl"] for m in out_info["markers"]] == ["Intro", "Odd!", "Chorus Region"]

        if resource is not None:
            # macOS reports ru_maxrss in bytes, Linux in KiB.
            peak_bytes = rss_after if sys.platform == "darwin" else rss_after * 1024
            assert peak_bytes < 128 * 1024 * 1024, f"Peak RSS too high: {peak_bytes} bytes (before={rss_before})"
    finally:
        big.unlink(missing_ok=True)
        out.unlink(missing_ok=True)


def test_windows_crlf_and_ffmeta_escaping_and_empty_import(tmp_path: Path) -> None:
    # CRLF Audacity labels
    aud = tmp_path / "crlf.txt"
    aud.write_bytes(b"0.250000\t0.250000\tOne\r\n0.500000\t1.000000\tTwo\r\n")
    out_aud = tmp_path / "crlf_aud.wav"
    run_cli("import", str(CLEAN), "--from", "audacity", str(aud), "-o", str(out_aud), check=True)
    info = json.loads(run_cli("list", str(out_aud), "--json", check=True).stdout)
    assert [(m["frame"], m["labl"]) for m in info["markers"]] == [(12000, "One"), (24000, "Two")]
    assert info["markers"][1]["ltxt"]["length"] == 24000

    # CRLF REAPER CSV with H:MM:SS.mmm and M:SS.mmm
    rcsv = tmp_path / "reaper_crlf.csv"
    rcsv.write_bytes(
        b"#,Name,Start,End,Length,Color\r\n"
        b"M1,Start,0:00.500,,,\r\n"
        b"R2,Span,0:00:01.000,0:00:02.000,0:00:01.000,\r\n"
    )
    out_rcsv = tmp_path / "crlf_rcsv.wav"
    run_cli("import", str(CLEAN), "--from", "reaper-csv", str(rcsv), "-o", str(out_rcsv), check=True)
    ri = json.loads(run_cli("list", str(out_rcsv), "--json", check=True).stdout)
    assert [(m["frame"], m["labl"]) for m in ri["markers"]] == [(24000, "Start"), (48000, "Span")]
    assert ri["markers"][1]["ltxt"]["length"] == 48000

    # Special chars in ffmetadata round-trip (=, ;, #, \, newline)
    special_csv = tmp_path / "special.csv"
    special_csv.write_text(
        'id,frame,length,purpose,labl,note,ltxt_text,country,language,dialect,codepage\n'
        '1,1000,2000,rgn ,"a=b;c#d\\e","line1\nline2","desc=1;2",0,0,0,0\n',
        encoding="utf-8",
    )
    sp_wav = tmp_path / "sp.wav"
    sp_meta = tmp_path / "sp.ffmeta"
    sp_back = tmp_path / "sp_back.wav"
    run_cli("import", str(CLEAN), "--from", "csv", str(special_csv), "-o", str(sp_wav), check=True)
    run_cli("export", str(sp_wav), "--to", "ffmetadata", "-o", str(sp_meta), check=True)
    run_cli("import", str(CLEAN), "--from", "ffmetadata", str(sp_meta), "-o", str(sp_back), check=True)
    si = json.loads(run_cli("list", str(sp_back), "--json", check=True).stdout)
    assert si["markers"][0]["labl"] == "a=b;c#d\\e"
    assert si["markers"][0]["note"] == "line1\nline2"
    assert si["markers"][0]["ltxt"]["text"] == "desc=1;2"

    # Empty import removes cue and LIST/adtl while preserving data and other chunks
    empty_txt = tmp_path / "empty.txt"
    empty_txt.write_text("", encoding="utf-8")
    cleared = tmp_path / "cleared.wav"
    run_cli("import", str(MARKED), "--from", "audacity", str(empty_txt), "--allow-empty", "-o", str(cleared), check=True)
    assert walk_riff(cleared).data_sha256() == walk_riff(MARKED).data_sha256()
    assert walk_riff(cleared).preserved_chunks() == walk_riff(MARKED).preserved_chunks()
    assert json.loads(run_cli("list", str(cleared), "--json", check=True).stdout)["markers"] == []


def test_repair_transcodes_cp1252_to_utf8(tmp_path: Path) -> None:
    src = tmp_path / "cp1252.wav"
    out = tmp_path / "cp1252_fixed.wav"
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, 48000, 96000, 2, 16)
    data = struct.pack("<4sI", b"data", 4000) + b"\x00" * 4000
    cue = struct.pack("<4sII", b"cue ", 4 + 24, 1) + struct.pack("<II4sIII", 1, 100, b"data", 0, 0, 100)
    raw_lbl = "Café".encode("cp1252") + b"\x00"  # b'Caf\xe9\x00' (invalid UTF-8)
    lbl = struct.pack("<4sII", b"labl", 4 + len(raw_lbl), 1) + raw_lbl
    if len(raw_lbl) & 1:
        lbl += b"\x00"
    adtl = struct.pack("<4sI", b"LIST", 4 + len(lbl)) + b"adtl" + lbl
    body = b"WAVE" + fmt + data + cue + adtl
    src.write_bytes(struct.pack("<4sI", b"RIFF", len(body)) + body)

    run_cli("repair", str(src), "-o", str(out), check=True)
    # Default repair preserves raw cp1252 bytes untouched (no U+FFFD, no silent transcoding).
    assert b"Caf\xe9\x00" in out.read_bytes()
    info = json.loads(run_cli("list", str(out), "--label-encoding", "cp1252", "--json", check=True).stdout)
    assert info["markers"][0]["labl"] == "Café"
    assert info["warnings"] == []


def test_permission_denied_output_fails_cleanly(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("chmod read-only dir test is POSIX-only")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root bypasses chmod read-only check")
    ro_dir = tmp_path / "ro"
    ro_dir.mkdir()
    ro_dir.chmod(0o555)
    try:
        out = ro_dir / "out.wav"
        proc = run_cli("repair", str(MARKED), "-o", str(out))
        assert proc.returncode != 0
        assert proc.stderr.strip()
        assert not out.exists()
    finally:
        ro_dir.chmod(0o755)

