"""Commands that record the MySQL server's settings and then restart it refuse a pool the
restarts would change, before anything is recorded."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from benchmarks import bench_db, bench_server, option_prototypes
from benchmarks.app_servers import ServerError
from benchmarks.bench_server import GIB, buffer_pool_size, require_sized_pool
from benchmarks.brand_probe._targets import MysqlTarget
from benchmarks.results import REPO_ROOT

#: The pools of a 24 GiB budget, in the memory scope and without it.
SCOPED_POOL = buffer_pool_size(24 * GIB, memory_scope=True)
DEDICATED_POOL = buffer_pool_size(24 * GIB, memory_scope=False)


class _PoolConnection:
    """A connection that answers every statement with one buffer pool size."""

    def __init__(self, pool: int, statements: list[str]) -> None:
        self.pool = pool
        self.statements = statements

    def cursor(self) -> _PoolConnection:
        return self

    def execute(self, statement: str, parameters: object = None) -> None:
        self.statements.append(statement)

    def fetchall(self) -> list[tuple[int]]:
        return [(self.pool,)]

    def close(self) -> None:
        pass


class _Server:
    """The owned MySQL server of a 24 GiB budget, running with `pool`."""

    def __init__(self, *, scoped: bool, pool: int) -> None:
        self.memory_scope = scoped
        self.config = SimpleNamespace(memory_budget_bytes=24 * GIB)
        self.pool = pool
        self.statements: list[str] = []

    def connect(self, schema: str | None = None) -> _PoolConnection:
        return _PoolConnection(self.pool, self.statements)

    @contextlib.contextmanager
    def running(self) -> Iterator[_Server]:
        yield self


class _RecordedError(Exception):
    """Raised where a command reads the environment it records."""


def _refuse_recording(*_args: object, **_kwargs: object) -> Any:
    raise _RecordedError('the environment was read')


@pytest.mark.parametrize(
    ('scoped', 'pool', 'start'),
    [(False, SCOPED_POOL, 'start`'), (True, DEDICATED_POOL, 'start --memory-scope`')],
    ids=['unscoped-restart-scoped-pool', 'scoped-restart-unscoped-pool'],
)
def test_a_pool_a_restart_would_change_is_refused(scoped: bool, pool: int, start: str) -> None:
    """The message names both sizes and the start that gives the restarts' pool."""
    server = _Server(scoped=scoped, pool=pool)
    sized = SCOPED_POOL if scoped else DEDICATED_POOL
    with pytest.raises(ServerError, match=f'innodb_buffer_pool_size {pool}.*with {sized}.*{start}'):
        require_sized_pool(server)  # type: ignore[arg-type]
    assert server.statements == ['SELECT @@GLOBAL.innodb_buffer_pool_size']


@pytest.mark.parametrize('scoped', [False, True], ids=['unscoped', 'scoped'])
def test_the_pool_a_restart_gives_is_accepted(scoped: bool) -> None:
    """A server started as the command restarts it passes."""
    pool = SCOPED_POOL if scoped else DEDICATED_POOL
    require_sized_pool(_Server(scoped=scoped, pool=pool))  # type: ignore[arg-type]


def _bench_db(monkeypatch: pytest.MonkeyPatch, server: _Server, *extra: str) -> None:
    """Run bench_db's command against `server`, up to the environment it records."""
    monkeypatch.delenv('PYTHONPATH', raising=False)
    monkeypatch.setattr(bench_db, 'load_server_config', lambda: (None, None))
    monkeypatch.setattr(bench_db, 'reexec_with_socket', lambda *_args: None)
    monkeypatch.setattr(bench_db, 'MysqlServer', lambda _config: server)
    monkeypatch.setattr(bench_db, 'measured_side', lambda *_args: SimpleNamespace(environment=dict))
    monkeypatch.setattr(bench_db, 'side_schema', lambda *_args: ('bench_x', (None, None)))
    monkeypatch.setattr(bench_db, 'host_environment', dict)
    monkeypatch.setattr(bench_db, 'server_environment', _refuse_recording)
    arguments = ['--scale', 'test', '--side', 'after', '--pr', 'PR-nn', '--session', 'a']
    arguments += ['--python', 'python', '--repo-root', str(REPO_ROOT), *extra]
    bench_db.main(arguments)


def test_the_option_probe_refuses_a_pool_its_cold_starts_would_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its cold starts restart the server outside any scope, after the environment is read."""
    server = _Server(scoped=False, pool=SCOPED_POOL)
    with pytest.raises(SystemExit, match=f'innodb_buffer_pool_size {SCOPED_POOL}'):
        _bench_db(monkeypatch, server, '--dump-queries', '--option-probe')


def test_bench_db_without_the_option_probe_never_checks_the_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing else it runs restarts the server, so it records the pool it finds."""
    server = _Server(scoped=False, pool=SCOPED_POOL)
    with pytest.raises(_RecordedError, match='the environment was read'):
        _bench_db(monkeypatch, server, '--dump-queries')
    assert server.statements == []


def test_a_prototype_build_refuses_a_pool_its_settle_would_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The settle restarts the server outside any scope, after the environment is read."""
    server = _Server(scoped=False, pool=SCOPED_POOL)
    monkeypatch.delenv('PYTHONPATH', raising=False)
    monkeypatch.setattr(option_prototypes, 'load_server_config', lambda: (None, None))
    monkeypatch.setattr(option_prototypes, 'reexec_with_socket', lambda *_args: None)
    monkeypatch.setattr(option_prototypes, 'MysqlServer', lambda _config: server)
    monkeypatch.setattr(
        option_prototypes, 'measured_side', lambda *_args: SimpleNamespace(environment=dict)
    )
    monkeypatch.setattr(option_prototypes, 'host_environment', dict)
    monkeypatch.setattr(option_prototypes, 'server_environment', _refuse_recording)
    arguments = ['--scale', 'test', '--side', 'after', '--pr', 'PR-nn', '--session', 'a']
    arguments += ['--python', 'python', '--repo-root', str(REPO_ROOT)]
    arguments += ['--source', 'full', '--target', 'copy', '--option', 'facet']
    with pytest.raises(SystemExit, match=f'innodb_buffer_pool_size {SCOPED_POOL}'):
        option_prototypes.main(arguments)


def _probe_target(monkeypatch: pytest.MonkeyPatch, pool: int) -> MysqlTarget:
    """Return a MySQL probe target on a server in its scope running with `pool`."""
    monkeypatch.setattr(bench_server, 'server_environment', lambda _server: {'recorded': True})
    return MysqlTarget(_Server(scoped=True, pool=pool), None, 'bench_x')  # type: ignore[arg-type]


def test_a_mysql_probe_session_refuses_a_pool_its_cold_starts_would_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe session restarts the server in its scope for each cold pass."""
    target = _probe_target(monkeypatch, DEDICATED_POOL)
    with pytest.raises(ServerError, match=f'innodb_buffer_pool_size {DEDICATED_POOL}'):
        target.environment()


def test_a_mysql_probe_session_records_the_pool_its_cold_starts_give(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server started in its scope is recorded as it runs."""
    assert _probe_target(monkeypatch, SCOPED_POOL).environment() == {'recorded': True}
