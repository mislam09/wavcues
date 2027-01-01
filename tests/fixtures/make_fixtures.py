"""Generate deterministic synthetic WAV fixtures for wavcues contract tests.

Every fixture here is constructed independently of wavcues (raw struct packing
and ffmpeg) so tests verify the specification rather than echoing wavcues' own
writer.
"""

from __future__ import annotations

import math
import struct
import subprocess
import tempfile
from pathlib import Path

FIXTURES_DIR = Path(__file__).resolve().parent


def _chunk(cid: bytes, payload: bytes, pad: bool = True) -> bytes:
    assert len(cid) == 4
    out = struct.pack("<4sI", cid, len(payload)) + payload
    if pad and (len(payload) & 1):
        out += b"\x00"
    return out


def _riff(chunks: list[bytes]) -> bytes:
    body = b"WAVE" + b"".join(chunks)
    return struct.pack("<4sI", b"RIFF", len(body)) + body


def _rf64(chunks: list[bytes], data_size: int, sample_count: int) -> bytes:
    # Build body with placeholder ds64 first to calculate exact riff_size_64.
    placeholder_ds64 = _chunk(b"ds64", struct.pack("<QQQI", 0, data_size, sample_count, 0))
    body_len = 4 + len(placeholder_ds64) + sum(len(c) for c in chunks)
    ds64 = _chunk(b"ds64", struct.pack("<QQQI", body_len, data_size, sample_count, 0))
    return struct.pack("<4sI", b"RF64", 0xFFFFFFFF) + b"WAVE" + ds64 + b"".join(chunks)


def _fmt_pcm(sample_rate: int = 48000, channels: int = 1, bits: int = 16) -> bytes:
    block_align = channels * (bits // 8)
    byte_rate = sample_rate * block_align
    payload = struct.pack("<HHIIHH", 1, channels, sample_rate, byte_rate, block_align, bits)
    return _chunk(b"fmt ", payload)


def _pcm_data(frames: int, sample_rate: int, freq: float = 440.0, amp: int = 4000) -> bytes:
    samples = []
    for i in range(frames):
        val = int(amp * math.sin(2.0 * math.pi * freq * i / sample_rate))
        samples.append(val)
    return struct.pack(f"<{frames}h", *samples)


def _bext(
    description: str = "Synthetic test recording",
    originator: str = "wavcues-fixture-gen",
    date: str = "2026-01-01",
    time_str: str = "01:00:00",
    time_reference: int = 172800000,
) -> bytes:
    buf = bytearray(602)
    buf[0 : len(description)] = description.encode("ascii")[:256]
    buf[256 : 256 + len(originator)] = originator.encode("ascii")[:32]
    buf[320 : 320 + len(date)] = date.encode("ascii")[:10]
    buf[330 : 330 + len(time_str)] = time_str.encode("ascii")[:8]
    struct.pack_into("<Q", buf, 338, time_reference)
    struct.pack_into("<H", buf, 346, 1)  # BWF version 1
    return _chunk(b"bext", bytes(buf))


def _smpl(sample_rate: int = 48000) -> bytes:
    sample_period = round(1_000_000_000 / sample_rate)
    payload = struct.pack("<9I", 0, 0, sample_period, 60, 0, 0, 0, 0, 0)
    return _chunk(b"smpl", payload)


def _info_chunk(entries: list[tuple[bytes, str]]) -> bytes:
    sub = b"".join(_chunk(k, v.encode("ascii") + b"\x00") for k, v in entries)
    return _chunk(b"LIST", b"INFO" + sub)


def _cue_chunk(points: list[tuple[int, int]]) -> bytes:
    body = struct.pack("<I", len(points))
    for cue_id, frame in points:
        body += struct.pack("<II4sIII", cue_id, frame, b"data", 0, 0, frame)
    return _chunk(b"cue ", body)


def _labl(cue_id: int, text: str, nul: bool = True, pad: bool = True, enc: str = "utf-8") -> bytes:
    raw = text.encode(enc) + (b"\x00" if nul else b"")
    return _chunk(b"labl", struct.pack("<I", cue_id) + raw, pad=pad)


def _note(cue_id: int, text: str, nul: bool = True, pad: bool = True, enc: str = "utf-8") -> bytes:
    raw = text.encode(enc) + (b"\x00" if nul else b"")
    return _chunk(b"note", struct.pack("<I", cue_id) + raw, pad=pad)


def _ltxt(
    cue_id: int,
    length: int,
    purpose: bytes = b"rgn ",
    text: str = "",
    country: int = 0,
    language: int = 0,
    dialect: int = 0,
    codepage: int = 0,
    nul: bool = True,
) -> bytes:
    hdr = struct.pack("<II4sHHHH", cue_id, length, purpose, country, language, dialect, codepage)
    raw = text.encode("utf-8") + (b"\x00" if nul else b"")
    return _chunk(b"ltxt", hdr + raw)


def generate_all(out_dir: Path = FIXTURES_DIR) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. marked.wav: 48 kHz mono 16-bit, 3.0s (144000 frames)
    pcm_marked = _pcm_data(144000, 48000, freq=440.0)
    adtl_marked = _chunk(
        b"LIST",
        b"adtl"
        + _labl(1, "Intro")
        + _note(1, "First marker note")
        + _labl(2, "Odd!")  # 4 + 5 = 9 bytes (odd payload + pad byte)
        + _labl(3, "Chorus Region")
        + _ltxt(3, 48000, b"rgn ", "Chorus desc"),
    )
    marked_chunks = [
        _fmt_pcm(48000),
        _bext(time_reference=172800000),
        _info_chunk([(b"INAM", "Marked Session"), (b"IART", "Field Recordist")]),
        _smpl(48000),
        _chunk(b"MYCK", b"CustomPayload"),  # 13 bytes (odd) + pad
        _chunk(b"data", pcm_marked),
        _cue_chunk([(1, 24000), (2, 60000), (3, 72000)]),
        adtl_marked,
    ]
    (out_dir / "marked.wav").write_bytes(_riff(marked_chunks))

    # 2. clean.wav: 48 kHz mono 16-bit, 3.0s, distinct audio & non-cue chunks, no cues
    pcm_clean = _pcm_data(144000, 48000, freq=660.0)
    clean_chunks = [
        _fmt_pcm(48000),
        _bext(description="Processed clean WAV", time_reference=172800000),
        _info_chunk([(b"INAM", "Clean Session"), (b"ISFT", "TestProcessor 1.0")]),
        _smpl(48000),
        _chunk(b"MYCK", b"CleanCustomChunk!"),  # 17 bytes (odd) + pad
        _chunk(b"data", pcm_clean),
    ]
    (out_dir / "clean.wav").write_bytes(_riff(clean_chunks))

    # 3. target_96k.wav: 96 kHz mono 16-bit, 3.0s (288000 frames), no cues
    pcm_96k = _pcm_data(288000, 96000, freq=523.25)
    (out_dir / "target_96k.wav").write_bytes(
        _riff([_fmt_pcm(96000), _bext(description="96k target", time_reference=0), _chunk(b"data", pcm_96k)])
    )

    # 4. malformed.wav: missing pad byte after odd labl, missing NUL terminator,
    #    duplicate cue IDs, unsorted frames, wrong RIFF and LIST declared sizes.
    pcm_mal = _pcm_data(144000, 48000, freq=330.0)
    # Build broken LIST/adtl payload:
    # - labl ID 1: b"Odd!\x00" (4+5=9 bytes, odd) with NO pad byte before next subchunk
    # - labl ID 1: b"UnTerm" (NO NUL terminator, 4+6=10 bytes)
    # - labl ID 3: b"End\x00"
    broken_subchunks = (
        _labl(1, "Odd!", nul=True, pad=False)
        + _labl(1, "UnTerm", nul=False, pad=True)
        + _labl(3, "End", nul=True, pad=True)
    )
    # Deliberately declare wrong LIST size (off by +1 to simulate missing pad accounting)
    broken_list_payload = b"adtl" + broken_subchunks
    broken_list = struct.pack("<4sI", b"LIST", len(broken_list_payload) + 1) + broken_list_payload
    if len(broken_list_payload) & 1:
        broken_list += b"\x00"
    mal_chunks = [
        _fmt_pcm(48000),
        _chunk(b"MYCK", b"KeepMeExact!"),
        _chunk(b"data", pcm_mal),
        _cue_chunk([(1, 60000), (1, 24000), (3, 72000)]),
        broken_list,
    ]
    raw_mal = _riff(mal_chunks)
    # Corrupt declared RIFF size by subtracting 4 bytes.
    bad_riff_size = struct.unpack_from("<I", raw_mal, 4)[0] - 4
    raw_mal = raw_mal[:4] + struct.pack("<I", bad_riff_size) + raw_mal[8:]
    (out_dir / "malformed.wav").write_bytes(raw_mal)

    # 5. non_ascii.wav: UTF-8 labels & notes
    pcm_utf = _pcm_data(96000, 48000, freq=261.63)
    adtl_utf = _chunk(
        b"LIST",
        b"adtl"
        + _labl(1, "Café — 導入")
        + _note(1, "日本語のメモ 📝")
        + _labl(2, "Naïve résumé"),
    )
    (out_dir / "non_ascii.wav").write_bytes(
        _riff(
            [
                _fmt_pcm(48000),
                _chunk(b"data", pcm_utf),
                _cue_chunk([(1, 12000), (2, 48000)]),
                adtl_utf,
            ]
        )
    )

    # 6. reordered.wav: multiple LIST chunks (INFO + adtl + second INFO) and adtl BEFORE cue
    pcm_reo = _pcm_data(96000, 48000, freq=392.0)
    adtl_reo = _chunk(
        b"LIST",
        b"adtl"
        + _labl(10, "BeforeCue")
        + _labl(20, "RegionTwo")
        + _ltxt(20, 24000, b"rgn ", "DescTwo"),
    )
    (out_dir / "reordered.wav").write_bytes(
        _riff(
            [
                _fmt_pcm(48000),
                _info_chunk([(b"INAM", "First Info")]),
                adtl_reo,
                _cue_chunk([(10, 10000), (20, 40000)]),
                _info_chunk([(b"ICMT", "Second Info")]),
                _chunk(b"data", pcm_reo),
            ]
        )
    )

    # 7. rf64_small.wav: RF64 header + ds64 + bext + MYCK + data + cue + LIST/adtl
    pcm_rf64 = _pcm_data(96000, 48000, freq=293.66)
    rf64_data = _chunk(b"data", pcm_rf64)
    # Mark data chunk's 32-bit size as 0xFFFFFFFF so RF64 ds64 lookup is exercised!
    rf64_data_ff = struct.pack("<4sI", b"data", 0xFFFFFFFF) + pcm_rf64
    rf64_chunks = [
        _fmt_pcm(48000),
        _bext(description="RF64 recording", time_reference=172800000),
        _chunk(b"MYCK", b"RF64Custom"),
        rf64_data_ff,
        _cue_chunk([(1, 24000), (2, 48000)]),
        _chunk(b"LIST", b"adtl" + _labl(1, "Alpha") + _labl(2, "Beta") + _ltxt(2, 24000, b"rgn ", "Span")),
    ]
    (out_dir / "rf64_small.wav").write_bytes(_rf64(rf64_chunks, len(pcm_rf64), 96000))

    # 8. ffmpeg_generated.wav: created directly by ffmpeg with chapter metadata
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as tf:
        tf.write(
            ";FFMETADATA1\n"
            "title=FFmpeg Fixture\n"
            "[CHAPTER]\n"
            "TIMEBASE=1/1000\n"
            "START=500\n"
            "END=1500\n"
            "title=FFCh1\n"
        )
        meta_path = Path(tf.name)
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=2",
                "-i",
                str(meta_path),
                "-map_metadata",
                "1",
                "-c:a",
                "pcm_s16le",
                str(out_dir / "ffmpeg_generated.wav"),
            ],
            check=True,
        )
    finally:
        meta_path.unlink(missing_ok=True)


if __name__ == "__main__":
    generate_all()
    print(f"Generated fixtures in {FIXTURES_DIR}")
