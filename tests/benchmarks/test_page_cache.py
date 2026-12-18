"""Counting a tree's pages in the page cache, and dropping them from it."""

import os
import socket
from pathlib import Path

import pytest

from benchmarks import page_cache
from benchmarks.page_cache import PAGE_SIZE, CacheResidency


def _tree(root: Path) -> list[Path]:
    """Make a tree of regular files beside a link and a socket, and return the files."""
    (root / 'base' / '1').mkdir(parents=True)
    files = [root / 'PG_VERSION', root / 'base' / '1' / '1259', root / 'base' / '1' / 'empty']
    files[0].write_bytes(b'19\n')
    files[1].write_bytes(b'x' * (3 * PAGE_SIZE + 1))
    files[2].write_bytes(b'')
    (root / 'link').symlink_to(files[1])
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(root / 'sock'))
    return sorted(files)


def test_only_regular_files_are_listed(tmp_path: Path) -> None:
    """Links and sockets are left out, and the files come back sorted."""
    files = _tree(tmp_path)
    assert page_cache.regular_files(tmp_path) == files


def test_an_empty_file_spans_no_pages(tmp_path: Path) -> None:
    """There is nothing to map, so nothing is counted."""
    path = tmp_path / 'empty'
    path.write_bytes(b'')
    assert page_cache.cached_pages(path) == (0, 0)


def test_a_file_just_read_is_cached_in_full(tmp_path: Path) -> None:
    """A partial last page counts as a page, and every page just read is resident."""
    path = tmp_path / 'data'
    path.write_bytes(b'y' * (3 * PAGE_SIZE + 1))
    path.read_bytes()
    assert page_cache.cached_pages(path) == (4, 4)


def test_a_missing_file_is_an_error(tmp_path: Path) -> None:
    """The error names the file."""
    with pytest.raises(FileNotFoundError, match='absent'):
        page_cache.cached_pages(tmp_path / 'absent')


def test_a_file_that_cannot_be_mapped_is_an_error(tmp_path: Path) -> None:
    """A directory opens but does not map, and the error names the call."""
    with pytest.raises(OSError, match=r'^\[Errno [0-9]+\] mmap: '):
        page_cache.cached_pages(tmp_path)


def test_residency_sums_the_tree(tmp_path: Path) -> None:
    """Files, pages and cached pages are totaled over every regular file."""
    files = _tree(tmp_path)
    for path in files:
        path.read_bytes()
    assert page_cache.page_residency(tmp_path) == CacheResidency(files=3, pages=5, cached_pages=5)


def test_eviction_syncs_and_advises_every_regular_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each file is synced and then advised DONTNEED over its whole length, in order."""
    files = _tree(tmp_path)
    calls: list[tuple[str, str]] = []
    names: dict[int, str] = {}
    real_open = os.open

    def opened(path: Path, flags: int) -> int:
        descriptor = real_open(path, flags)
        names[descriptor] = Path(path).name
        return descriptor

    def advised(descriptor: int, offset: int, length: int, advice: int) -> None:
        assert (offset, length, advice) == (0, 0, os.POSIX_FADV_DONTNEED)
        calls.append(('advise', names[descriptor]))

    monkeypatch.setattr(os, 'open', opened)
    monkeypatch.setattr(os, 'fsync', lambda fd: calls.append(('sync', names[fd])))
    monkeypatch.setattr(os, 'posix_fadvise', advised)
    assert page_cache.evict_page_cache(tmp_path) == 3
    assert calls == [(step, path.name) for path in files for step in ('sync', 'advise')]
