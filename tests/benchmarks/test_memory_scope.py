"""The memory scope both harness-owned servers can be held to, and how it is checked."""

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from benchmarks import app_servers, memory_scope
from benchmarks.app_servers import ServerError
from benchmarks.bench_server import GIB
from benchmarks.memory_scope import ScopeMemory

UNIT = 'opus-bench-x'
SCOPE_CGROUP = f'/user.slice/user-1000.slice/user@1000.service/app.slice/{UNIT}.scope'


def test_the_scope_limit_is_the_budget_in_whole_pages() -> None:
    """The kernel keeps ``memory.max`` in pages, rounding down."""
    assert memory_scope.scope_limit(3 * GIB + 1) == 3 * GIB


def test_the_command_names_the_scope_its_limit_and_no_swap() -> None:
    """systemd-run makes the scope, collected when it ends, around the program."""
    assert memory_scope.scope_command(UNIT, 3 * GIB, ['server', '-x']) == [
        'systemd-run',
        '--user',
        '--scope',
        '--quiet',
        '--collect',
        f'--unit={UNIT}',
        '--property',
        f'MemoryMax={3 * GIB}',
        '--property',
        'MemorySwapMax=0',
        '--',
        'server',
        '-x',
    ]


def _cgroup(root: Path, *, limit: str = str(24 * GIB), swap: str = '0') -> Path:
    """Write a cgroup's memory files under a fake hierarchy, and return the hierarchy."""
    directory = root / SCOPE_CGROUP.lstrip('/')
    directory.mkdir(parents=True)
    for name, value in [
        ('memory.max', limit),
        ('memory.swap.max', swap),
        ('memory.current', '52428800'),
        ('memory.peak', '104857600'),
    ]:
        (directory / name).write_text(value + '\n')
    return root


def test_the_scope_accounting_is_read_from_the_cgroup(tmp_path: Path) -> None:
    """Limits, current use and peak are read as bytes."""
    memory = memory_scope.scope_memory(SCOPE_CGROUP, _cgroup(tmp_path))
    assert memory == ScopeMemory(
        cgroup=SCOPE_CGROUP,
        memory_max=24 * GIB,
        swap_max=0,
        current=52428800,
        peak=104857600,
    )


def test_the_accounting_is_recorded_in_bytes() -> None:
    """A result names each figure with its unit."""
    memory = ScopeMemory(cgroup=SCOPE_CGROUP, memory_max=GIB, swap_max=0, current=5, peak=7)
    assert memory.record() == {
        'cgroup': SCOPE_CGROUP,
        'memory_max_bytes': GIB,
        'swap_max_bytes': 0,
        'current_bytes': 5,
        'peak_bytes': 7,
    }


def test_an_unlimited_cgroup_reads_as_none(tmp_path: Path) -> None:
    """``max`` is no limit."""
    memory = memory_scope.scope_memory(SCOPE_CGROUP, _cgroup(tmp_path, limit='max'))
    assert memory.memory_max is None


def test_a_cgroup_without_the_memory_controller_is_an_error(tmp_path: Path) -> None:
    """A limit that cannot be read is not taken to hold."""
    with pytest.raises(ServerError, match=re.escape('no memory.max')):
        memory_scope.scope_memory('/elsewhere.scope', tmp_path)


@pytest.mark.parametrize(
    ('name', 'value', 'cause'),
    [('memory.peak', None, FileNotFoundError), ('memory.swap.max', 'none\n', ValueError)],
    ids=['missing', 'not-a-number'],
)
def test_a_controller_file_that_cannot_be_read_is_a_server_error(
    tmp_path: Path, name: str, value: str | None, cause: type[Exception]
) -> None:
    """A start's handler, which stops the server on a `ServerError`, sees it, with its cause."""
    file = _cgroup(tmp_path) / SCOPE_CGROUP.lstrip('/') / name
    if value is None:
        file.unlink()
    else:
        file.write_text(value)
    with pytest.raises(ServerError, match='cannot read the memory accounting of cgroup') as raised:
        memory_scope.scope_memory(SCOPE_CGROUP, tmp_path)
    assert isinstance(raised.value.__cause__, cause)


def test_this_process_cgroup_is_read_from_proc() -> None:
    """The unified hierarchy's line gives the path."""
    lines = Path('/proc/self/cgroup').read_text().splitlines()
    expected = next(line[3:] for line in lines if line.startswith('0::'))
    assert memory_scope.process_cgroup(os.getpid()) == expected


@pytest.mark.parametrize(
    'error', [FileNotFoundError, ProcessLookupError], ids=['reaped', 'exiting']
)
def test_a_process_that_exits_while_read_has_no_cgroup(
    monkeypatch: pytest.MonkeyPatch, error: type[OSError]
) -> None:
    """A process may exit before or while ``/proc`` is read; it is then gone, not an error."""

    def read_text(self: Path, **_: Any) -> str:
        raise error

    monkeypatch.setattr(Path, 'read_text', read_text)
    assert memory_scope.process_cgroup(4242) is None


@pytest.mark.parametrize(
    'error', [FileNotFoundError, ProcessLookupError], ids=['reaped', 'exiting']
)
def test_a_process_that_exits_while_its_status_is_read_is_not_alive(
    monkeypatch: pytest.MonkeyPatch, error: type[OSError]
) -> None:
    """The same holds for the status a stop waits on."""

    def read_text(self: Path, **_: Any) -> str:
        raise error

    monkeypatch.setattr(Path, 'read_text', read_text)
    assert not app_servers.pid_alive(4242)


def _memory(
    cgroup: str = SCOPE_CGROUP, memory_max: int | None = 24 * GIB, swap_max: int | None = 0
) -> ScopeMemory:
    """Return a scope's accounting."""
    return ScopeMemory(cgroup=cgroup, memory_max=memory_max, swap_max=swap_max, current=0, peak=0)


def test_a_scope_holding_the_budget_passes() -> None:
    """The named scope, the budget as ``memory.max``, and no swap."""
    memory_scope.check_scope(_memory(), 24 * GIB, UNIT)


@pytest.mark.parametrize(
    ('memory', 'message'),
    [
        (_memory(cgroup='/user.slice/app.slice/other.scope'), f'not in {UNIT}.scope'),
        (_memory(cgroup=f'/user.slice/x{UNIT}.scope'), f'not in {UNIT}.scope'),
        (_memory(memory_max=None), 'memory.max None, not the budget'),
        (_memory(memory_max=12 * GIB), f'memory.max {12 * GIB}, not the budget {24 * GIB}'),
        (_memory(swap_max=None), 'memory.swap.max None, not 0'),
    ],
    ids=['other-cgroup', 'name-suffix', 'unlimited', 'other-limit', 'may-swap'],
)
def test_a_scope_not_holding_the_budget_is_refused(memory: ScopeMemory, message: str) -> None:
    """Each way the limit can fail to be in force is named."""
    with pytest.raises(ServerError, match=re.escape(message)):
        memory_scope.check_scope(memory, 24 * GIB, UNIT)


def _systemctl(monkeypatch: pytest.MonkeyPatch, answers: list[tuple[int, str]]) -> list[list[str]]:
    """Fake ``systemctl`` answering in turn, with no wait between polls; return the calls."""
    calls: list[list[str]] = []

    def run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        code, out = answers[min(len(calls), len(answers)) - 1]
        return subprocess.CompletedProcess(command, code, stdout=out, stderr='no bus\n')

    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(time, 'sleep', lambda seconds: None)
    return calls


def test_the_start_waits_until_the_old_scope_is_collected(monkeypatch: pytest.MonkeyPatch) -> None:
    """A scope still held is asked about again until systemd no longer knows it."""
    calls = _systemctl(monkeypatch, [(0, 'loaded\n'), (0, 'not-found\n')])
    memory_scope.wait_for_unit_gone(UNIT)
    show = ['systemctl', '--user', 'show', '--property=LoadState', '--value', f'{UNIT}.scope']
    assert calls == [show, show]


def test_a_failing_systemctl_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its own error is passed on rather than waited out."""
    _systemctl(monkeypatch, [(1, '')])
    with pytest.raises(ServerError, match=re.escape(f'systemctl --user show {UNIT}.scope failed')):
        memory_scope.wait_for_unit_gone(UNIT)


def test_a_scopes_peak_over_a_stretch_of_work_is_the_largest_read() -> None:
    """A restart makes a new scope, whose peak starts again; the largest is kept."""
    readings = [
        ScopeMemory(cgroup=SCOPE_CGROUP, memory_max=4 * GIB, swap_max=0, current=0, peak=peak)
        for peak in (3 * GIB, 1 * GIB, 2 * GIB)
    ]
    scope = memory_scope.ScopePeak(readings[0])
    for reading in readings[1:]:
        scope.add(reading)
    assert scope.record() == {'memory_max_bytes': 4 * GIB, 'peak_bytes': 3 * GIB}
