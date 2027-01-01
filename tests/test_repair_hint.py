"""A file that only `repair` can read is refused with the command that fixes it."""

from __future__ import annotations

import os
import shlex
import struct
import subprocess
from pathlib import Path

import pytest

from test_round2 import _chunk, _fmt_pcm, _riff, run_cli


def oversized(audio: bytes = bytes(200)) -> bytes:
    good = _riff([_fmt_pcm(), _chunk(b"data", audio)])
    return good[:4] + struct.pack("<I", len(good)) + good[8:]


DAMAGED = {
    "oversized": oversized(),
    "undersized": (lambda b: b[:4] + struct.pack("<I", len(b) - 12) + b[8:])(
        _riff([_fmt_pcm(), _chunk(b"data", bytes(200)), _chunk(b"TEST", bytes(20))])
    ),
    "unpadded": _riff([_fmt_pcm(), _chunk(b"data", bytes(201), pad=False)]),
}


@pytest.mark.parametrize("damage", DAMAGED)
def test_the_suggested_command_works(tmp_path: Path, damage: str) -> None:
    source = tmp_path / "take 1.wav"
    source.write_bytes(DAMAGED[damage])
    refused = run_cli("list", str(source))
    assert refused.returncode == 3
    assert "This can be repaired: wavcues repair " in refused.stderr
    fixed = tmp_path / "take 1-repaired.wav"
    suggested = refused.stderr.split("repaired: wavcues ", 1)[1].strip()
    if os.name == "nt":
        assert suggested == subprocess.list2cmdline(["repair", str(source), "-o", str(fixed)])
        command = ["repair", str(source), "-o", str(fixed)]
    else:
        command = shlex.split(suggested)
    assert run_cli(*command).returncode == 0
    assert run_cli("list", str(fixed)).returncode == 0


def test_every_reading_command_suggests_it_and_only_when_it_helps(tmp_path: Path) -> None:
    bad, good = tmp_path / "bad.wav", tmp_path / "good.wav"
    bad.write_bytes(oversized())
    good.write_bytes(_riff([_fmt_pcm(), _chunk(b"data", bytes(200))]))
    labels = tmp_path / "labels.txt"
    labels.write_text("0\t0\tx\n")
    out = str(tmp_path / "out.wav")
    for args in (
        ["export", str(bad), "--to", "csv"],
        ["import", str(bad), "--from", "audacity", str(labels), "-o", out],
        ["copy", str(bad), str(good), "-o", out],
        ["copy", str(good), str(bad), "-o", out],
    ):
        refused = run_cli(*args)
        assert refused.returncode == 3
        assert "wavcues repair" in refused.stderr
    bad.write_bytes(oversized()[:60])  # the audio itself is cut off
    refused = run_cli("list", str(bad))
    assert refused.returncode == 3
    assert "repair" not in refused.stderr
