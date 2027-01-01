"""New outputs must never replace another file, whatever the filesystem offers."""

import errno
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from test_contract import CLEAN, MARKED, run_cli
from wavcues import cli, publish

OTHER = b"other writer"
posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows always uses os.rename")


def unsupported(*args, **kwargs):
    raise OSError(errno.EPERM, "Operation not supported")


@pytest.fixture(params=["native", "link", "copy"])
def method(request, monkeypatch):
    """Limit the filesystem to one publishing method."""
    if request.param != "native":
        if os.name == "nt":
            pytest.skip("Windows always uses os.rename")
        monkeypatch.setattr(publish, "_native_rename", lambda src, dst: False)
    if request.param != "link":
        monkeypatch.setattr(os, "link", unsupported)
    if request.param != "copy":
        monkeypatch.setattr(publish, "_copy_exclusive", lambda *a: pytest.fail("weaker method used"))
    return request.param


def commands(out):
    return [
        ["repair", str(MARKED), "-o", str(out)],
        ["export", str(MARKED), "--to", "csv", "-o", str(out)],
    ]


def test_every_method_writes_the_same_file(tmp_path, method):
    for n, args in enumerate(commands(tmp_path / "out")):
        args[-1] += str(n)
        assert cli.main(args) == 0
        args[-1] += "-replaced"
        assert cli.main([*args, "--force"]) == 0
        new, replaced = tmp_path / f"out{n}", tmp_path / f"out{n}-replaced"
        assert new.read_bytes() == replaced.read_bytes()
        assert new.stat().st_mode == replaced.stat().st_mode
    assert len(list(tmp_path.iterdir())) == 4


def test_every_method_spares_a_concurrent_file(tmp_path, monkeypatch, method):
    out = tmp_path / "out"
    original = os.chmod

    def compete(path, mode, **kwargs):
        out.write_bytes(OTHER)
        return original(path, mode, **kwargs)

    monkeypatch.setattr(os, "chmod", compete)
    for args in commands(out):
        out.unlink(missing_ok=True)
        assert cli.main(args) == 4
        assert out.read_bytes() == OTHER
        assert list(tmp_path.iterdir()) == [out]


@posix_only
def test_file_created_just_before_the_fallback_is_spared(tmp_path, monkeypatch):
    out = tmp_path / "out"

    def link(src, dst):
        out.write_bytes(OTHER)
        unsupported()

    monkeypatch.setattr(publish, "_native_rename", lambda src, dst: False)
    monkeypatch.setattr(os, "link", link)
    assert cli.main(commands(out)[0]) == 4
    assert list(tmp_path.iterdir()) == [out] and out.read_bytes() == OTHER


@posix_only
@pytest.mark.parametrize("replaced", [False, True])
@pytest.mark.parametrize("failure,code", [(OSError(errno.ENOSPC, "No space"), 1), (KeyboardInterrupt(), 130)])
def test_failed_fallback_removes_only_its_own_file(tmp_path, monkeypatch, failure, code, replaced):
    out = tmp_path / "out"

    def copy(reader, writer):
        writer.write(reader.read(100))
        assert out.stat().st_size == 100
        if replaced:
            other = tmp_path / "other"
            other.write_bytes(OTHER)
            other.replace(out)
        raise failure

    monkeypatch.setattr(publish, "_native_rename", lambda src, dst: False)
    monkeypatch.setattr(os, "link", unsupported)
    monkeypatch.setattr(publish, "_pump", copy)
    assert cli.main(commands(out)[0]) == code
    assert [p.read_bytes() for p in tmp_path.iterdir()] == ([OTHER] if replaced else [])


@posix_only
def test_signal_during_exclusive_creation_leaves_nothing(tmp_path, monkeypatch):
    out = tmp_path / "out"
    original = Path.open

    def open_and_interrupt(path, mode="r", *args, **kwargs):
        stream = original(path, mode, *args, **kwargs)
        if "x" in mode:
            # Like the CLI, where the main thread is the only one. A signal to the whole
            # process could go to a thread of the test runner that does not hold it.
            signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)
            time.sleep(0)  # a signal that is not held is raised before this returns
        return stream

    monkeypatch.setattr(publish, "_native_rename", lambda src, dst: False)
    monkeypatch.setattr(os, "link", unsupported)
    monkeypatch.setattr(Path, "open", open_and_interrupt)
    # Background shells start processes with SIGINT ignored.
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        assert cli.main(commands(out)[0]) == 130
    finally:
        signal.signal(signal.SIGINT, previous)
    assert not list(tmp_path.iterdir())
    assert not signal.pthread_sigmask(signal.SIG_BLOCK, []) & {signal.SIGINT, signal.SIGTERM}


@posix_only
def test_real_errors_do_not_fall_through(tmp_path, monkeypatch):
    def full(src, dst):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(publish, "_native_rename", lambda src, dst: False)
    monkeypatch.setattr(os, "link", full)
    monkeypatch.setattr(publish, "_copy_exclusive", lambda *a: pytest.fail("masked an I/O error"))
    assert cli.main(commands(tmp_path / "out")[0]) == 1
    assert not list(tmp_path.iterdir())


@pytest.fixture(scope="module")
def exfat(tmp_path_factory):
    if sys.platform != "darwin":
        pytest.skip("needs macOS hdiutil")
    root = tmp_path_factory.mktemp("exfat")
    image, mount = root / "card.dmg", root / "card"
    made = subprocess.run(["hdiutil", "create", "-quiet", "-size", "32m", "-fs", "ExFAT",
                           "-volname", "WAVCUES", str(image)])
    if made.returncode:
        pytest.skip("hdiutil cannot create an exFAT image here")
    if subprocess.run(["hdiutil", "attach", "-quiet", "-nobrowse", "-mountpoint", str(mount),
                       str(image)]).returncode:
        pytest.skip("hdiutil cannot mount an exFAT image here")
    try:
        yield mount
    finally:
        subprocess.run(["hdiutil", "detach", "-quiet", "-force", str(mount)], check=True)
        image.unlink()


def test_exfat_volume(exfat, tmp_path, monkeypatch):
    with pytest.raises(OSError):  # the reason the fallback exists
        (exfat / "probe").write_bytes(b"")
        os.link(exfat / "probe", exfat / "linked")
    (exfat / "probe").unlink()

    out, expected = exfat / "out.wav", tmp_path / "out.wav"
    run_cli("copy", str(MARKED), str(CLEAN), "-o", str(expected), check=True)
    run_cli("copy", str(MARKED), str(CLEAN), "-o", str(out), check=True)
    assert out.read_bytes() == expected.read_bytes()
    assert run_cli("copy", str(MARKED), str(CLEAN), "-o", str(out)).returncode == 4
    run_cli("export", str(out), "--to", "csv", "-o", str(exfat / "out.csv"), check=True)
    run_cli("repair", str(out), "--in-place", check=True)
    run_cli("copy", str(MARKED), str(CLEAN), "-o", str(out), "--force", check=True)

    raced = exfat / "raced.wav"
    original = os.chmod

    def compete(path, mode, **kwargs):
        raced.write_bytes(OTHER)
        return original(path, mode, **kwargs)

    monkeypatch.setattr(os, "chmod", compete)
    assert cli.main(["copy", str(MARKED), str(CLEAN), "-o", str(raced)]) == 4
    assert raced.read_bytes() == OTHER
    monkeypatch.undo()

    def fail(reader, writer):
        writer.write(reader.read(100))
        raise OSError(errno.ENOSPC, "No space")

    monkeypatch.setattr(publish, "_pump", fail)
    assert cli.main(["copy", str(MARKED), str(CLEAN), "-o", str(exfat / "full.wav")]) == 1
    # macOS keeps extended attributes for exFAT in ._ companions of existing files.
    names = {p.name for p in exfat.iterdir() if not p.name.startswith((".fseventsd", ".Spotlight", ".Trashes"))}
    assert {n.removeprefix("._") for n in names} == {"out.wav", "out.csv", "raced.wav"}
