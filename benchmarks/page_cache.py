"""How much of a directory's files the operating system's page cache holds, and dropping them.

A server that reads through the page cache is not cold after a restart alone: its files
stay cached. `evict_page_cache` drops a tree's files from the cache, which needs no
privilege, and `page_residency` counts what is still cached, without reading anything
into the cache itself, so a run can record that its cold start was cold.
"""

from __future__ import annotations

import ctypes
import functools
import mmap
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

#: The operating system's page size, the unit the page cache counts in.
PAGE_SIZE = mmap.PAGESIZE

#: Maps each byte of a ``mincore`` vector to its low bit, the only one with a meaning.
_RESIDENT_BIT = bytes(value & 1 for value in range(256))


@dataclass(frozen=True)
class CacheResidency:
    """How much of a directory tree's files the page cache holds.

    Attributes:
        files: The regular files in the tree.
        pages: The pages those files span.
        cached_pages: The pages of them that are in the page cache.
    """

    files: int
    pages: int
    cached_pages: int


def regular_files(root: Path) -> list[Path]:
    """List every regular file under a directory, following no symbolic link.

    Parameters:
        root: The directory.

    Returns:
        The files, sorted. Sockets, links and other special files are left out.
    """
    found = []
    for directory, _, names in os.walk(root):
        for name in names:
            path = Path(directory) / name
            if stat.S_ISREG(path.lstat().st_mode):
                found.append(path)
    return sorted(found)


@functools.cache
def _libc() -> Any:
    """Return the C library, with the three memory-mapping calls declared.

    Returns:
        The library, whose ``mmap``, ``munmap`` and ``mincore`` take and return what
        the C declarations say.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_long,
    ]
    libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_ubyte)]
    return libc


#: What ``mmap`` returns when it fails, as a ``c_void_p`` result reads.
_MAP_FAILED = ctypes.c_void_p(-1).value


def _raise_errno(call: str, path: Path) -> NoReturn:
    """Raise the C library's last error for a call on a file.

    Parameters:
        call: The call that failed.
        path: The file.

    Raises:
        OSError: Always, with the error number the call left.
    """
    number = ctypes.get_errno()
    raise OSError(number, f'{call}: {os.strerror(number)}', str(path))


def cached_pages(path: Path) -> tuple[int, int]:
    """Count a file's pages and how many of them are in the page cache.

    The file is mapped without being read, and ``mincore`` reports which of the
    mapping's pages are resident, so counting reads nothing into the cache.

    Parameters:
        path: A regular file.

    Returns:
        The pages the file spans, and the pages of it that are cached.

    Raises:
        OSError: If the file cannot be opened, mapped or examined.
    """
    descriptor = os.open(path, os.O_RDONLY)
    try:
        size = os.fstat(descriptor).st_size
        if size == 0:
            return 0, 0
        pages = (size + PAGE_SIZE - 1) // PAGE_SIZE
        libc = _libc()
        address = libc.mmap(None, size, mmap.PROT_READ, mmap.MAP_SHARED, descriptor, 0)
        if address is None or address == _MAP_FAILED:
            _raise_errno('mmap', path)
        try:
            vector = (ctypes.c_ubyte * pages)()
            if libc.mincore(address, size, vector) != 0:
                _raise_errno('mincore', path)
            resident = bytes(vector).translate(_RESIDENT_BIT).count(1)
        finally:
            libc.munmap(address, size)
    finally:
        os.close(descriptor)
    return pages, resident


def page_residency(root: Path) -> CacheResidency:
    """Measure how much of a directory tree's files the page cache holds.

    Parameters:
        root: The directory.

    Returns:
        The tree's regular files, the pages they span, and the pages cached.
    """
    files = regular_files(root)
    counts = [cached_pages(path) for path in files]
    return CacheResidency(
        files=len(files),
        pages=sum(pages for pages, _ in counts),
        cached_pages=sum(resident for _, resident in counts),
    )


def evict_page_cache(root: Path) -> int:
    """Drop every regular file under a directory from the page cache.

    Each file is synced first, since a dirty page cannot be dropped, and then advised
    ``POSIX_FADV_DONTNEED`` over its whole length. Neither needs any privilege beyond
    opening the file.

    Parameters:
        root: The directory.

    Returns:
        The number of files advised.
    """
    files = regular_files(root)
    for path in files:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
            os.posix_fadvise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(descriptor)
    return len(files)
