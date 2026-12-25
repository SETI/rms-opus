"""Hold a server the harness starts to a memory budget, in a systemd user scope.

A server started through `scope_command` runs in a transient scope of the user's own
systemd instance whose ``MemoryMax`` is the budget and whose ``MemorySwapMax`` is zero.
Every process it starts runs in the scope, and the page cache a process reads into is
charged to its cgroup, so the server's own memory and the cache of its files are held to
the budget together. A page already cached before the scope started stays charged to the
cgroup that first read it, so the scope reads it uncharged: only a start after the
server's files were evicted from the page cache (`benchmarks.page_cache.evict_page_cache`)
holds the whole of their cache to the budget. No administrator access is involved, but
the memory controller has to be available to the user's instance.

The scope is checked rather than trusted: `process_cgroup` reads the server's cgroup
from ``/proc``, `scope_memory` reads that cgroup's limits and use, and `check_scope`
refuses a server outside its scope, under another limit, or allowed to swap.
`benchmarks.pg_server` always starts PostgreSQL this way; `benchmarks.bench_server`
starts MySQL this way when asked.
"""

from __future__ import annotations

import subprocess  # nosec B404 - systemd-run and systemctl, for the harness's own scopes
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchmarks.app_servers import STOP_TIMEOUT_S, ServerError, wait_for
from benchmarks.page_cache import PAGE_SIZE

if TYPE_CHECKING:
    from collections.abc import Sequence

#: Where the unified cgroup hierarchy is mounted.
CGROUP_ROOT = Path('/sys/fs/cgroup')

#: What ``systemctl show`` reports as the load state of a unit systemd does not hold.
UNIT_GONE = 'not-found'


@dataclass(frozen=True)
class ScopeMemory:
    """The memory accounting of the cgroup a process runs in.

    Attributes:
        cgroup: The cgroup's path in the unified hierarchy.
        memory_max: Its ``memory.max`` in bytes, or None when unlimited.
        swap_max: Its ``memory.swap.max`` in bytes, or None when unlimited.
        current: Its ``memory.current``: everything charged to it now, page cache
            included.
        peak: Its ``memory.peak``, the most ``memory.current`` has been since the cgroup
            was made.
    """

    cgroup: str
    memory_max: int | None
    swap_max: int | None
    current: int
    peak: int

    def record(self) -> dict[str, Any]:
        """Return the accounting as a result records it.

        Returns:
            The cgroup, ``memory_max_bytes``, ``swap_max_bytes``, ``current_bytes`` and
            ``peak_bytes``.
        """
        return {
            'cgroup': self.cgroup,
            'memory_max_bytes': self.memory_max,
            'swap_max_bytes': self.swap_max,
            'current_bytes': self.current,
            'peak_bytes': self.peak,
        }


def scope_limit(budget_bytes: int) -> int:
    """Return the ``memory.max`` a scope given a budget reports.

    Parameters:
        budget_bytes: The budget given as ``MemoryMax``.

    Returns:
        The budget rounded down to whole pages, as the kernel stores it.
    """
    return budget_bytes // PAGE_SIZE * PAGE_SIZE


def scope_command(unit: str, budget_bytes: int, command: Sequence[str]) -> list[str]:
    """Return the command line that runs a program in a scope held to a budget.

    Parameters:
        unit: The scope's name, without the ``.scope`` suffix.
        budget_bytes: The scope's ``MemoryMax``.
        command: The program and its arguments.

    Returns:
        ``systemd-run --user --scope`` with the unit named, collected when it ends,
        ``MemoryMax`` the budget and ``MemorySwapMax`` zero, then the command. The
        program runs as the same process, so its exit and its pid are the server's.
    """
    return [
        'systemd-run',
        '--user',
        '--scope',
        '--quiet',
        '--collect',
        f'--unit={unit}',
        '--property',
        f'MemoryMax={budget_bytes}',
        '--property',
        'MemorySwapMax=0',
        '--',
        *command,
    ]


def wait_for_unit_gone(unit: str) -> None:
    """Wait until systemd no longer holds a scope of a name, so the name can be used again.

    A scope ends when its last process exits, and systemd collects it a moment later; a
    scope of the same name started in that moment would be refused.

    Parameters:
        unit: The scope's name, without the ``.scope`` suffix.

    Raises:
        ServerError: If ``systemctl`` fails, or the scope is still held after the stop
            timeout.
    """

    def gone() -> bool:
        """Return whether systemd has collected the scope."""
        finished = subprocess.run(  # nosec B603 B607 - the user's own systemctl, fixed arguments
            ['systemctl', '--user', 'show', '--property=LoadState', '--value', f'{unit}.scope'],
            capture_output=True,
            text=True,
            check=False,
        )
        if finished.returncode != 0:
            raise ServerError(f'systemctl --user show {unit}.scope failed: {finished.stderr}')
        return finished.stdout.strip() == UNIT_GONE

    wait_for(gone, STOP_TIMEOUT_S, f'systemd to collect {unit}.scope')


def process_cgroup(pid: int) -> str | None:
    """Return the cgroup a process belongs to in the unified hierarchy.

    Parameters:
        pid: The process.

    Returns:
        The path from ``/proc/<pid>/cgroup``'s ``0::`` line, such as
        ``/user.slice/.../opus-bench-postgresql.scope``; None when the process has exited,
        which it may do at any moment before or while the file is read.

    Raises:
        ServerError: If the process has no unified-hierarchy cgroup.
    """
    try:
        text = Path(f'/proc/{pid}/cgroup').read_text(encoding='utf-8')
    except (FileNotFoundError, ProcessLookupError):
        # The directory is gone once the process is reaped; between its exit and then,
        # reading the file fails with ESRCH.
        return None
    for line in text.splitlines():
        if line.startswith('0::'):
            return line[3:]
    raise ServerError(f'process {pid} has no cgroup in the unified hierarchy')


def _limit(text: str) -> int | None:
    """Read a cgroup limit file's value.

    Parameters:
        text: The file's contents.

    Returns:
        The bytes, or None for ``max``.
    """
    value = text.strip()
    return None if value == 'max' else int(value)


def scope_memory(cgroup: str, root: Path = CGROUP_ROOT) -> ScopeMemory:
    """Read a cgroup's memory limits and use.

    Parameters:
        cgroup: The cgroup's path in the unified hierarchy.
        root: Where the hierarchy is mounted.

    Returns:
        Its limits, current use and peak.

    Raises:
        ServerError: If the cgroup has no memory controller files, or one of the files
            read cannot be read or holds no number.
    """
    directory = root / cgroup.lstrip('/')
    if not (directory / 'memory.max').exists():
        raise ServerError(f'cgroup {cgroup} has no memory.max: no memory controller there')

    def read(name: str) -> str:
        """Return one of the cgroup's files."""
        return (directory / name).read_text(encoding='ascii')

    try:
        return ScopeMemory(
            cgroup=cgroup,
            memory_max=_limit(read('memory.max')),
            swap_max=_limit(read('memory.swap.max')),
            current=int(read('memory.current')),
            peak=int(read('memory.peak')),
        )
    except (OSError, ValueError) as err:
        raise ServerError(f'cannot read the memory accounting of cgroup {cgroup}: {err}') from err


def in_scope(cgroup: str, unit: str) -> bool:
    """Say whether a cgroup is a scope of a name.

    Parameters:
        cgroup: The cgroup's path in the unified hierarchy.
        unit: The scope's name, without the ``.scope`` suffix.

    Returns:
        Whether the path's last part is ``<unit>.scope``.
    """
    return cgroup.endswith(f'/{unit}.scope')


def check_scope(memory: ScopeMemory, budget_bytes: int, unit: str) -> None:
    """Refuse a server that is not held to its memory budget.

    Parameters:
        memory: The accounting of the cgroup the server runs in.
        budget_bytes: The budget it was started with.
        unit: The scope it was started in, without the ``.scope`` suffix.

    Raises:
        ServerError: If the cgroup is not that scope, its ``memory.max`` is not the
            budget, or it may swap.
    """
    if not in_scope(memory.cgroup, unit):
        raise ServerError(f'the server runs in {memory.cgroup}, not in {unit}.scope')
    expected = scope_limit(budget_bytes)
    if memory.memory_max != expected:
        raise ServerError(
            f'{memory.cgroup} has memory.max {memory.memory_max}, not the budget {expected}'
        )
    if memory.swap_max != 0:
        raise ServerError(f'{memory.cgroup} has memory.swap.max {memory.swap_max}, not 0')


class ScopePeak:
    """A scope's readings over a stretch of work: its limit and the largest peak seen.

    ``memory.peak`` starts again with each new scope, and a server's restart makes a new
    one, so a stretch that restarts the server reads the scope just before each restart
    as well as after it, and keeps the largest peak of every scope it read.
    """

    def __init__(self, first: ScopeMemory) -> None:
        """Start from the reading taken when the stretch begins.

        Parameters:
            first: The scope's accounting then.
        """
        self.memory_max = first.memory_max
        self.peak = first.peak

    def add(self, memory: ScopeMemory) -> None:
        """Take another reading of the scope, already checked against the budget.

        Parameters:
            memory: The scope's accounting.
        """
        self.peak = max(self.peak, memory.peak)

    def record(self) -> dict[str, Any]:
        """Return the stretch's ``memory_scope`` entry.

        Returns:
            ``memory_max_bytes``, the scope's limit, and ``peak_bytes``, the largest
            ``memory.peak`` read during the stretch.
        """
        return {'memory_max_bytes': self.memory_max, 'peak_bytes': self.peak}
