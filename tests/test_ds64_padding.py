"""Pro Tools 2019 writes RF64 with a zeroed, uncounted reserve at the end of ds64."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from riff_walker import walk_riff
from test_round2 import _chunk, _fmt_pcm, run_cli

AUDIO = bytes(range(200)) * 10


def rf64(path: Path, padding: bytes, table: list[tuple[bytes, int]] | None = None) -> Path:
    table = table or []
    body = _fmt_pcm() + struct.pack("<4sI", b"data", 0xFFFFFFFF) + AUDIO
    for cid, size in table:
        body += struct.pack("<4sI", cid, 0xFFFFFFFF) + bytes(size)
    ds64_size = 28 + 12 * len(table) + len(padding)
    ds64 = struct.pack("<QQQI", 4 + 8 + ds64_size + len(body), len(AUDIO), 0, len(table))
    ds64 += b"".join(struct.pack("<4sQ", *entry) for entry in table) + padding
    path.write_bytes(struct.pack("<4sI4s", b"RF64", 0xFFFFFFFF, b"WAVE") + _chunk(b"ds64", ds64) + body)
    return path


@pytest.mark.parametrize("table", [[], [(b"MYCK", 10)]])
def test_zero_padding_is_accepted_and_normalized(tmp_path: Path, table: list[tuple[bytes, int]]) -> None:
    source = rf64(tmp_path / "padded.wav", bytes(64), table)
    listed = run_cli("list", str(source), "--json")
    assert listed.returncode == 0, listed.stderr
    info = json.loads(listed.stdout)
    assert (info["frame_count"], info["warnings"]) == (1000, [])

    labels = tmp_path / "labels.txt"
    labels.write_text("0.001\t0.001\thello\n")
    out = tmp_path / "out.wav"
    done = run_cli("import", str(source), "--from", "audacity", str(labels), "-o", str(out))
    assert done.returncode == 0, done.stderr
    before, after = walk_riff(source), walk_riff(out)
    assert after.chunks[0].effective_size == 28 + 12 * len(table)
    assert after.riff_size_64 == after.file_size - 8
    assert after.preserved_chunks() == before.preserved_chunks()


def test_other_ds64_extensions_stay_refused(tmp_path: Path) -> None:
    assert run_cli("list", str(rf64(tmp_path / "zero.wav", bytes(64)))).returncode == 0
    for name, padding in (("late.wav", bytes(63) + b"\1"), ("huge.wav", bytes(70_000))):
        refused = run_cli("list", str(rf64(tmp_path / name, padding)))
        assert refused.returncode == 3
        assert "ds64" in refused.stderr
