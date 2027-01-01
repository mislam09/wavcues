"""Zoom handheld recorders store marker names in a chunk called `list`, not `LIST`."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from riff_walker import walk_riff
from test_round2 import _chunk, _fmt_pcm, _riff, run_cli

INFO = b"INFO" + _chunk(b"ISFT", b"zoom")


def wav(path: Path, names: list[str], list_id: bytes = b"list", extra: list[bytes] | None = None) -> Path:
    chunks = [_fmt_pcm(), _chunk(b"data", bytes(2000))]
    if names:
        cues = [
            struct.pack("<II4sIII", i, i * 100, b"data", 0, 0, i * 100) for i in range(1, len(names) + 1)
        ]
        chunks.append(_chunk(b"cue ", struct.pack("<I", len(cues)) + b"".join(cues)))
        labels = [_chunk(b"labl", struct.pack("<I", i) + n.encode() + b"\0") for i, n in enumerate(names, 1)]
        chunks.append(_chunk(list_id, b"adtl" + b"".join(labels)))
    path.write_bytes(_riff(chunks + (extra or [])))
    return path


def names(path: Path) -> list[str]:
    done = run_cli("list", str(path), "--json")
    assert done.returncode == 0, done.stderr
    return [m["labl"] for m in json.loads(done.stdout)["markers"]]


def lists(path: Path) -> list[tuple[bytes, bytes]]:
    data = path.read_bytes()
    chunks = [c for c in walk_riff(path).chunks if c.chunk_id.upper() == b"LIST"]
    return [(c.chunk_id, data[c.payload_offset : c.payload_offset + 4]) for c in chunks]


@pytest.mark.parametrize("list_id", [b"list", b"LIST", b"List"])
def test_names_are_read_and_copied(tmp_path: Path, list_id: bytes) -> None:
    source = wav(tmp_path / "zoom.wav", ["01", "door"], list_id)
    assert names(source) == ["01", "door"]
    out = tmp_path / "out.wav"
    done = run_cli("copy", str(source), str(wav(tmp_path / "processed.wav", [])), "-o", str(out))
    assert done.returncode == 0, done.stderr
    assert names(out) == ["01", "door"]
    assert lists(out) == [(b"LIST", b"adtl")]


@pytest.mark.parametrize("flag,expected", [("--replace", ["new"]), ("--merge", ["old", "new"])])
def test_old_names_in_the_target_are_replaced_or_merged(tmp_path: Path, flag: str, expected: list[str]) -> None:
    target = wav(tmp_path / "target.wav", ["old"], extra=[_chunk(b"list", INFO)])
    out = tmp_path / "out.wav"
    done = run_cli("copy", str(wav(tmp_path / "source.wav", ["new"])), str(target), "-o", str(out), flag)
    assert done.returncode == 0, done.stderr
    assert sorted(names(out)) == sorted(expected)
    # One name chunk only, and the unrelated `list` chunk keeps its own spelling.
    assert sorted(lists(out)) == [(b"LIST", b"adtl"), (b"list", b"INFO")]
