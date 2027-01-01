"""Move a finished temporary file to its final name without clobbering anything.

A new output tries three methods, strongest first:

1. A native rename that fails if the name is taken: ``renamex_np(RENAME_EXCL)``
   on macOS, ``renameat2(RENAME_NOREPLACE)`` on Linux, ``os.rename`` on Windows.
2. A hard link, which also creates a name only when it is free. This covers
   systems and filesystems without the native call, such as NFS.
3. Exclusive creation (``O_CREAT | O_EXCL``) followed by a copy. This covers
   filesystems with neither, such as exFAT on macOS.

Methods 1 and 2 are atomic. Method 3 is not: the name is claimed first and then
filled, so a reader can see a growing file and a killed process can leave a
partial one. Errors and handled signals remove it. Reserving the name and then
renaming over it would be shorter, but could destroy a file that another
program put there in between, so it is not used.
"""

from __future__ import annotations

import errno
import os
import signal
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from .errors import SafetyRefusalError

COPY_BLOCK_SIZE = 4 * 1024 * 1024

# Reported when a filesystem, kernel or sandbox lacks an operation. Some of these
# also have real causes. Then the next method fails too and reports the problem.
_UNSUPPORTED = {
    getattr(errno, name)
    for name in ("ENOSYS", "EINVAL", "ENOTSUP", "EOPNOTSUPP", "EPERM", "EACCES")
    if hasattr(errno, name)  # not every platform defines all of them
}

_RENAME_EXCL = 0x4  # macOS <sys/stdio.h>
_RENAME_NOREPLACE = 0x1  # Linux <linux/fs.h>
_AT_FDCWD = -100  # Linux <fcntl.h>


def _native_rename(src: Path, dst: Path) -> bool:
    """Rename without replacing. Return False when the call is unavailable here."""
    if os.name == "nt":
        os.rename(src, dst)  # raises FileExistsError when dst exists
        return True
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        src_b, dst_b = ctypes.c_char_p(os.fsencode(src)), ctypes.c_char_p(os.fsencode(dst))
        if sys.platform == "darwin":
            result = libc.renamex_np(src_b, dst_b, ctypes.c_uint(_RENAME_EXCL))
        else:
            cwd = ctypes.c_int(_AT_FDCWD)
            result = libc.renameat2(cwd, src_b, cwd, dst_b, ctypes.c_uint(_RENAME_NOREPLACE))
    except (ImportError, AttributeError, OSError):
        return False  # no ctypes, or a C library without the function
    if result == 0:
        return True
    code = ctypes.get_errno()
    if code in _UNSUPPORTED:
        return False
    raise OSError(code, os.strerror(code), str(src), None, str(dst))


def _hard_link(src: Path, dst: Path) -> bool:
    try:
        os.link(src, dst)
    except OSError as exc:
        if exc.errno in _UNSUPPORTED:
            return False
        raise
    return True


def _pump(reader: BinaryIO, writer: BinaryIO) -> None:
    while block := memoryview(reader.read(COPY_BLOCK_SIZE)):
        while block:
            block = block[writer.write(block):]


@contextmanager
def _signals_held() -> Iterator[Callable[[], None]]:
    """Delay termination signals until the yielded function is called.

    This is for the CLI, which has a single thread. The mask covers only the calling
    thread, so in a program with more threads another one could still take the signal.
    """
    if not hasattr(signal, "pthread_sigmask"):
        yield lambda: None
        return
    held = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, held)

    def release() -> None:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)

    try:
        yield release
    finally:
        release()


def _copy_exclusive(src: Path, dst: Path) -> None:
    """Create dst only if the name is free, then fill it through that descriptor."""
    created: os.stat_result | None = None
    try:
        # Unbuffered, so that closing the file has nothing left to write. A signal
        # during creation must wait until this function can remove the new file.
        with (
            src.open("rb") as reader,
            _signals_held() as release,
            dst.open("xb", buffering=0) as writer,
        ):
            try:
                release()
                _pump(reader, writer)
                created = os.fstat(writer.fileno())
            except BaseException:
                # Look now: on exFAT the inode number changes with the first byte.
                _remove_own(dst, os.fstat(writer.fileno()))
                raise
    except BaseException:
        if created is not None:  # closing failed
            _remove_own(dst, created)
        raise


def _remove_own(path: Path, created: os.stat_result) -> None:
    """Remove our partial file, but not one that has since taken its name."""
    try:
        if os.path.samestat(created, os.lstat(path)):
            path.unlink()
    except OSError:
        pass


def publish_temp(tmp_path: Path, path: Path, *, overwrite: bool) -> None:
    """Publish a completed file, replacing an existing one only with overwrite."""
    if overwrite:
        os.replace(tmp_path, path)
        return
    try:
        if _native_rename(tmp_path, path):
            return
        if not _hard_link(tmp_path, path):
            _copy_exclusive(tmp_path, path)
    except FileExistsError as exc:
        raise SafetyRefusalError(f"Output already exists: {path}") from exc
    tmp_path.unlink()
