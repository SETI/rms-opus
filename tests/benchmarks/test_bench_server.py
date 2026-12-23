"""The tuning baseline's sizing rules and the server configuration they render into."""

import contextlib
import math
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from benchmarks import bench_server, web_command
from benchmarks.app_servers import ServerError
from benchmarks.bench_server import GIB, MIB, MysqlConfig
from benchmarks.memory_scope import ScopeMemory


@pytest.mark.parametrize(
    ('budget', 'expected'),
    [
        (512 * MIB, 128 * MIB),
        (2 * GIB, 1 * GIB),
        (4 * GIB, 2 * GIB),
        (24 * GIB, 18 * GIB),
        (10 * GIB + 1, 7680 * MIB),
    ],
    ids=['below-1g', '2g-half', '4g-half', '24g-three-quarters', 'rounded-to-chunks'],
)
def test_the_buffer_pool_follows_the_dedicated_server_rule(budget: int, expected: int) -> None:
    """Without the scope: half up to 4 GiB, three quarters above, in whole 128 MiB chunks."""
    assert bench_server.buffer_pool_size(budget, memory_scope=False) == expected


@pytest.mark.parametrize(
    ('budget', 'expected'),
    [
        (512 * MIB, 128 * MIB),
        (2 * GIB, 1 * GIB),
        (4 * GIB, 2 * GIB),
        (24 * GIB, 15 * GIB),
        (10 * GIB + 200 * MIB, 6400 * MIB),
    ],
    ids=['below-1g', '2g-half', '4g-half', '24g-five-eighths', 'rounded-to-chunks'],
)
def test_a_server_in_its_scope_gets_five_eighths_above_4g(budget: int, expected: int) -> None:
    """In the scope the pool leaves room for key-build sorts; the small budgets keep their rule."""
    assert bench_server.buffer_pool_size(budget, memory_scope=True) == expected


@pytest.mark.parametrize(
    ('budget', 'expected'),
    [
        (1 * GIB, 100 * MIB),
        (2 * GIB, 512 * MIB),
        (3 * GIB, 1 * GIB),
        (6 * GIB, 2560 * MIB),
        (8 * GIB, 3 * GIB),
        (24 * GIB, 14 * GIB),
        (256 * GIB, 128 * GIB),
    ],
    ids=[
        'below-2g',
        'at-2g',
        '2g-to-4g',
        'half-rounds-up',
        '4g-to-10g',
        '10g-to-170g',
        'above-170g',
    ],
)
def test_the_redo_log_follows_the_dedicated_server_rule(budget: int, expected: int) -> None:
    """Each band of the documented table gives its capacity."""
    assert bench_server.redo_log_capacity(budget) == expected


def _config(tmp_path: Path) -> MysqlConfig:
    """Return a configuration rooted in a temporary directory."""
    return MysqlConfig(
        basedir=tmp_path / 'mysql',
        library_dir=None,
        data_root=tmp_path / 'data',
        memory_budget_bytes=24 * GIB,
        io_capacity=1000,
    )


@pytest.mark.parametrize(
    'line',
    [
        'innodb_buffer_pool_size = 19327352832',
        'innodb_redo_log_capacity = 15032385536',
        'innodb_io_capacity_max = 2000',
        'innodb_buffer_pool_instances = 1',
        'innodb_flush_method = O_DIRECT',
        'skip-log-bin',
        'local_infile = ON',
        'performance_schema_max_digest_length = 4096',
        'innodb_buffer_pool_dump_at_shutdown = OFF',
        'skip-networking',
    ],
)
def test_the_template_renders_the_baseline(tmp_path: Path, line: str) -> None:
    """Every setting the baseline names reaches the option file the server reads."""
    text = _config(tmp_path).render_my_cnf(
        bench_server.MY_CNF_TEMPLATE.read_text(), memory_scope=False
    )
    assert line in text.splitlines()


def test_the_option_file_has_no_binary_log_setting(tmp_path: Path) -> None:
    """``log_bin = OFF`` would name a log file and turn logging on."""
    text = _config(tmp_path).render_my_cnf(
        bench_server.MY_CNF_TEMPLATE.read_text(), memory_scope=False
    )
    assert not any(line.startswith('log_bin') for line in text.splitlines())


def test_a_socket_path_mysqld_would_refuse_is_refused_first(tmp_path: Path) -> None:
    """A path of 107 bytes or more is reported before any server is started."""
    deep = tmp_path / ('d' * 120)
    path = tmp_path / 'server.toml'
    path.write_text(
        f'[mysql]\nbasedir = "{tmp_path}"\nlibrary_dir = ""\ndata_root = "{deep}"\n'
        'memory_budget_gb = 1\nio_capacity = 200\n[memcached]\nbinary = "memcached"\n'
    )
    with pytest.raises(ServerError, match='107 bytes or more'):
        bench_server.load_server_config(path)


def test_the_configured_paths_expand_the_home_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path written with ``~`` is the running user's, so no user's home is written down."""
    monkeypatch.setenv('HOME', str(tmp_path))
    path = tmp_path / 'server.toml'
    path.write_text(
        '[mysql]\nbasedir = "~/mysql"\nlibrary_dir = "~/lib"\ndata_root = "~/d"\n'
        'memory_budget_gb = 1\nio_capacity = 200\n[memcached]\nbinary = "memcached"\n'
    )
    config, binary = bench_server.load_server_config(path)
    assert config.data_root == (tmp_path / 'd').resolve()
    assert config.library_dir == (tmp_path / 'lib').resolve()
    assert binary == 'memcached'


def test_a_memcached_path_expands_the_home_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A memcached binary given as a path is expanded; a bare name is left for PATH."""
    monkeypatch.setenv('HOME', str(tmp_path))
    path = tmp_path / 'server.toml'
    path.write_text(
        '[mysql]\nbasedir = "~/mysql"\nlibrary_dir = ""\ndata_root = "~/d"\n'
        'memory_budget_gb = 1\nio_capacity = 200\n[memcached]\nbinary = "~/bin/memcached"\n'
    )
    _, binary = bench_server.load_server_config(path)
    assert binary == str((tmp_path / 'bin' / 'memcached').resolve())


def test_the_counters_move_by_their_difference() -> None:
    """A counter absent from either snapshot is left out rather than guessed."""
    deltas = bench_server.counter_deltas({'a': 1, 'b': 5}, {'a': 4, 'c': 9}, ['a', 'b', 'c'])
    assert deltas == {'a': 3}


@pytest.mark.parametrize(
    ('name', 'expected'), [('obs_general', '`obs_general`'), ('a`b', '`a``b`')]
)
def test_identifiers_are_quoted(name: str, expected: str) -> None:
    """A backquote inside a name is doubled."""
    assert bench_server.quote_identifier(name) == expected


def test_web_commands_share_the_web_runs_lock(tmp_path: Path) -> None:
    """Any number of bench_web commands hold it together."""
    server = bench_server.MysqlServer(_config(tmp_path))
    with server.web_runs_held(exclusive=False), server.web_runs_held(exclusive=False):
        pass


#: What a refusal of the web-runs lock wanted exclusive names as its possible holders.
_EXCLUSIVE_HOLDERS = (
    'a brand_copy command, a bench_web command, a generation switch or a brand_probe session'
)


@pytest.mark.parametrize(
    ('first', 'second', 'holder'),
    [
        (False, True, _EXCLUSIVE_HOLDERS),
        (True, False, 'a brand_copy command, a generation switch or a brand_probe session'),
        (True, True, _EXCLUSIVE_HOLDERS),
    ],
    ids=['exclusive-beside-web', 'web-beside-exclusive', 'exclusive-beside-exclusive'],
)
def test_an_exclusive_holder_and_a_web_command_exclude_each_other(
    first: bool, second: bool, holder: str, tmp_path: Path
) -> None:
    """The second is refused at once, naming what holds the lock, which is then free."""
    server = bench_server.MysqlServer(_config(tmp_path))
    with (
        server.web_runs_held(exclusive=first),
        pytest.raises(ServerError, match=f'^{holder} holds '),
        server.web_runs_held(exclusive=second),
    ):
        pass
    with server.web_runs_held(exclusive=second):
        pass


class _HeldServer:
    """The owned server of a 24 GiB budget as a web command takes it, recording what it does.

    Its buffer pool is by default the one a restart outside the memory scope gives it.
    """

    def __init__(self, *, up: bool, switching: bool = False, pool: int | None = None) -> None:
        self.up = up
        self.switching = switching
        self.calls: list[str] = []
        self.memory_scope = False
        self.config = SimpleNamespace(memory_budget_bytes=24 * GIB)
        self.pool = 18 * GIB if pool is None else pool

    def connect(self) -> '_MaxConnections':
        self.calls.append('pool read')
        return _MaxConnections(self.pool)

    def is_running(self) -> bool:
        return self.up

    @contextlib.contextmanager
    def web_runs_held(self, *, exclusive: bool) -> Iterator[None]:
        if self.switching:
            raise ServerError('a generation switch holds lock')
        self.calls.append(f'lock exclusive={exclusive}')
        yield
        self.calls.append('unlock')

    @contextlib.contextmanager
    def running(self) -> Iterator[None]:
        self.calls.append('start if down')
        yield
        self.calls.append('stop if started')


@pytest.mark.parametrize('up', [True, False], ids=['up', 'down'])
def test_a_web_command_making_every_pass_owns_the_server(up: bool) -> None:
    """It may start the server, and stops it after if so, all under the shared lock."""
    server = _HeldServer(up=up)
    with web_command.hold_server(server, app_cold_only=False):  # type: ignore[arg-type]
        assert server.calls == ['lock exclusive=False', 'start if down', 'pool read']
    assert server.calls[3:] == ['stop if started', 'unlock']


def test_a_web_command_making_every_pass_refuses_a_pool_its_restarts_would_change() -> None:
    """Its db-cold passes restart the server after the environment is recorded; what was
    taken is released."""
    server = _HeldServer(up=True, pool=15 * GIB)
    with pytest.raises(ServerError, match=f'innodb_buffer_pool_size {15 * GIB}'):
        web_command.hold_server(server, app_cold_only=False)  # type: ignore[arg-type]
    assert server.calls[3:] == ['stop if started', 'unlock']


def test_an_app_cold_only_command_never_starts_or_stops_the_server() -> None:
    """Stopping it would stop the incremental update sharing it; it never restarts it, so
    the pool it records is the one it measures with, whichever it is."""
    server = _HeldServer(up=True, pool=15 * GIB)
    with web_command.hold_server(server, app_cold_only=True):  # type: ignore[arg-type]
        pass
    assert server.calls == ['lock exclusive=False', 'unlock']
    stopped = _HeldServer(up=False)
    with pytest.raises(ServerError, match='is not running'):
        web_command.hold_server(stopped, app_cold_only=True)  # type: ignore[arg-type]
    assert stopped.calls == []


def test_a_web_command_is_refused_during_a_switch() -> None:
    """Nothing is started when the lock is refused."""
    server = _HeldServer(up=False, switching=True)
    with pytest.raises(ServerError, match='switch holds'):
        web_command.hold_server(server, app_cold_only=False)  # type: ignore[arg-type]
    assert server.calls == []


class _MaxConnections:
    """A connection whose one query answers with a ``max_connections``."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.statements: list[str] = []

    def cursor(self) -> '_MaxConnections':
        return self

    def execute(self, statement: str, parameters: object = None) -> None:
        self.statements.append(statement)

    def fetchall(self) -> list[tuple[int]]:
        return [(self.limit,)]

    def close(self) -> None:
        pass


def _slots_bench(connection: _MaxConnections, postgres: object = None) -> Any:
    """Return a bench of 8 workers of 4 threads, connected through `connection`."""
    return SimpleNamespace(
        connection=connection,
        postgres=postgres,
        gunicorn=SimpleNamespace(workers=8, threads=4),
    )


def test_a_server_with_room_for_every_slot_and_the_harness_is_accepted() -> None:
    """One connection more than the slots and the harness's own is enough."""
    connection = _MaxConnections(32 + web_command.HARNESS_CONNECTIONS + 1)
    assert web_command.require_connection_room(_slots_bench(connection)) == connection.limit
    assert connection.statements == ['SELECT @@GLOBAL.max_connections']


def test_a_server_without_room_for_every_slot_and_the_harness_is_refused() -> None:
    """A server at exactly the slots and the harness's own connections could refuse one."""
    connection = _MaxConnections(32 + web_command.HARNESS_CONNECTIONS)
    with pytest.raises(ServerError, match=r'max_connections is 34.*my\.cnf\.template'):
        web_command.require_connection_room(_slots_bench(connection))


def test_a_postgresql_server_without_room_names_its_own_template() -> None:
    """Its limit is read through the copy, and the fix is in the PostgreSQL template."""
    postgres = SimpleNamespace(connection_limit=lambda _connection: 34)
    bench = _slots_bench(_MaxConnections(0), postgres)
    with pytest.raises(ServerError, match=r'max_connections is 34.*postgresql\.conf\.template'):
        web_command.require_connection_room(bench)
    postgres.connection_limit = lambda _connection: 100
    assert web_command.require_connection_room(bench) == 100


def _server_toml(tmp_path: Path) -> Path:
    """Write a ``server.toml`` with a 2 GiB budget."""
    path = tmp_path / 'server.toml'
    path.write_text(
        f'[mysql]\nbasedir = "{tmp_path}"\nlibrary_dir = ""\ndata_root = "{tmp_path / "d"}"\n'
        'memory_budget_gb = 2\nio_capacity = 200\n[memcached]\nbinary = "memcached"\n'
    )
    return path


def test_a_budget_given_replaces_the_configured_one(tmp_path: Path) -> None:
    """The override is in GiB, as ``server.toml``'s figure is."""
    config, _ = bench_server.load_server_config(_server_toml(tmp_path), memory_budget_gb=0.5)
    assert config.memory_budget_bytes == 512 * MIB


def test_a_budget_that_is_not_positive_is_refused(tmp_path: Path) -> None:
    """Nothing could be sized or limited from it."""
    with pytest.raises(ServerError, match=re.escape('must be positive, not 0.0 GiB')):
        bench_server.load_server_config(_server_toml(tmp_path), memory_budget_gb=0.0)


@pytest.mark.parametrize('budget', [math.nan, math.inf])
def test_a_budget_that_is_not_finite_is_refused(tmp_path: Path, budget: float) -> None:
    """It would pass a positivity test and fail as a conversion error, not as a refusal."""
    with pytest.raises(ServerError, match=re.escape(f'must be positive, not {budget} GiB')):
        bench_server.load_server_config(_server_toml(tmp_path), memory_budget_gb=budget)


SCOPE_CGROUP = '/user.slice/user-1000.slice/user@1000.service/app.slice/opus-bench-mysql.scope'


def _memory(cgroup: str = SCOPE_CGROUP, memory_max: int | None = 24 * GIB) -> ScopeMemory:
    """Return a scope's accounting."""
    return ScopeMemory(cgroup=cgroup, memory_max=memory_max, swap_max=0, current=1, peak=2)


def _running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cgroup: str | None, memory: ScopeMemory
) -> bench_server.MysqlServer:
    """Return a server whose mysqld runs in a cgroup whose accounting is faked."""
    server = bench_server.MysqlServer(_config(tmp_path), memory_scope=True)
    monkeypatch.setattr(server, 'pid', lambda: 4242)
    monkeypatch.setattr(bench_server, 'process_cgroup', lambda pid: cgroup)
    monkeypatch.setattr(bench_server, 'scope_memory', lambda path: memory)
    return server


def test_a_server_in_its_scope_at_the_budget_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scope's accounting is returned for the session to record."""
    server = _running(tmp_path, monkeypatch, SCOPE_CGROUP, _memory())
    assert server.held_to_budget() == _memory()


@pytest.mark.parametrize(
    ('cgroup', 'memory', 'message'),
    [
        (None, _memory(), 'no MySQL server of'),
        ('/user.slice/term.scope', _memory(), 'start it with `python -m benchmarks.bench_server'),
        (SCOPE_CGROUP, _memory(memory_max=12 * GIB), f'memory.max {12 * GIB}, not the budget'),
    ],
    ids=['down', 'unscoped', 'other-limit'],
)
def test_a_server_not_held_to_the_budget_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cgroup: str | None,
    memory: ScopeMemory,
    message: str,
) -> None:
    """Each way the limit can fail to be in force is named."""
    server = _running(tmp_path, monkeypatch, cgroup, memory)
    with pytest.raises(ServerError, match=re.escape(message)):
        server.held_to_budget()


class _Mysqld:
    """A process as ``subprocess.Popen`` returns it, running."""

    def __init__(self, command: list[str], **_: Any) -> None:
        self.command = command

    def poll(self) -> int | None:
        return None


def _start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, scoped: bool, memory: ScopeMemory
) -> tuple[bench_server.MysqlServer, list[_Mysqld], list[str]]:
    """Start a server whose process, connection and scope are faked, recording each."""
    config = _config(tmp_path)
    (config.datadir / 'mysql').mkdir(parents=True)
    server = bench_server.MysqlServer(config, memory_scope=scoped)
    started: list[_Mysqld] = []
    calls: list[str] = []

    def popen(command: list[str], **kwargs: Any) -> _Mysqld:
        started.append(_Mysqld(command, **kwargs))
        config.socket.touch()
        return started[-1]

    monkeypatch.setattr(subprocess, 'Popen', popen)
    monkeypatch.setattr(bench_server, 'wait_for_unit_gone', lambda unit: calls.append(unit))
    monkeypatch.setattr(server, 'pid', lambda: None)
    monkeypatch.setattr(server, 'is_running', lambda: True)
    monkeypatch.setattr(server, 'held_to_budget', lambda: _checked(memory))
    monkeypatch.setattr(server, 'stop', lambda: calls.append('stop'))
    return server, started, calls


def _checked(memory: ScopeMemory) -> ScopeMemory:
    """Return the accounting, or refuse it as a check of a 24 GiB budget does."""
    if memory.memory_max != 24 * GIB:
        raise ServerError(f'{memory.cgroup} has memory.max {memory.memory_max}, not the budget')
    return memory


def test_mysqld_starts_in_a_scope_limited_to_the_budget_when_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """systemd-run wraps mysqld, once the scope's name is free."""
    server, started, calls = _start(tmp_path, monkeypatch, scoped=True, memory=_memory())
    assert server.start() == _memory()
    assert started[0].command[:11] == [
        'systemd-run',
        '--user',
        '--scope',
        '--quiet',
        '--collect',
        '--unit=opus-bench-mysql',
        '--property',
        f'MemoryMax={24 * GIB}',
        '--property',
        'MemorySwapMax=0',
        '--',
    ]
    assert calls == ['opus-bench-mysql']


def test_mysqld_starts_as_before_without_the_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the option nothing wraps mysqld, and nothing is checked."""
    server, started, calls = _start(tmp_path, monkeypatch, scoped=False, memory=_memory())
    assert server.start() is None
    assert started[0].command == [
        str(tmp_path / 'mysql' / 'bin' / 'mysqld'),
        f'--defaults-file={tmp_path / "data" / "my.cnf"}',
    ]
    assert calls == []


@pytest.mark.parametrize(
    ('scoped', 'line'),
    [
        (True, f'innodb_buffer_pool_size = {15 * GIB}'),
        (False, f'innodb_buffer_pool_size = {18 * GIB}'),
    ],
    ids=['in-the-scope', 'without-it'],
)
def test_mysqld_starts_with_the_pool_its_scope_sizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scoped: bool, line: str
) -> None:
    """The option file a start writes sizes the pool by whether the server is in its scope."""
    server, _, _ = _start(tmp_path, monkeypatch, scoped=scoped, memory=_memory())
    server.start()
    assert line in server.config.my_cnf.read_text().splitlines()


def test_a_mysqld_started_outside_the_budget_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No server is left up without the limit it was started to have."""
    memory = _memory(memory_max=None)
    server, _, calls = _start(tmp_path, monkeypatch, scoped=True, memory=memory)
    with pytest.raises(ServerError, match='not the budget'):
        server.start()
    assert calls == ['opus-bench-mysql', 'stop']


def test_a_pid_file_removed_while_read_means_no_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """mysqld removes its pid file as it exits, perhaps between the check and the read."""

    def read_text(self: Path, **_: Any) -> str:
        raise FileNotFoundError(self)

    monkeypatch.setattr(Path, 'read_text', read_text)
    assert bench_server.MysqlServer(_config(tmp_path)).pid() is None


@pytest.mark.parametrize(('alive', 'raised'), [(True, True), (False, False)], ids=['up', 'gone'])
def test_a_failed_shutdown_is_reported_only_while_mysqld_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alive: bool, raised: bool
) -> None:
    """mysqladmin fails on a server that exited after it was found; the stop is still done."""
    server = bench_server.MysqlServer(_config(tmp_path))
    monkeypatch.setattr(server, 'pid', lambda: 4242)
    monkeypatch.setattr(bench_server, 'pid_alive', lambda pid: alive)
    monkeypatch.setattr(
        subprocess,
        'run',
        lambda command, **_: subprocess.CompletedProcess(command, 1, '', 'cannot connect\n'),
    )
    stopping = (
        pytest.raises(ServerError, match=r'^mysqladmin shutdown failed: cannot connect$')
        if raised
        else contextlib.nullcontext()
    )
    with stopping:
        server.stop()


def test_status_reports_the_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A server in its scope is shown with the scope's limits, current use and peak."""
    server = _running(tmp_path, monkeypatch, SCOPE_CGROUP, _memory())
    monkeypatch.setattr(server, 'is_running', lambda: True)
    assert bench_server._status_lines(server)[2:] == [
        '  running, pid 4242',
        f'  cgroup {SCOPE_CGROUP}',
        f'  memory.max {24 * GIB}, memory.swap.max 0',
        '  memory.current 1, memory.peak 2',
    ]


def test_the_command_reports_a_refusal_in_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `ServerError` is the command's message and exit status, not a traceback."""

    def load(*, memory_budget_gb: float | None) -> tuple[MysqlConfig, str]:
        raise ServerError(f'the memory budget must be positive, not {memory_budget_gb} GiB')

    monkeypatch.setattr(bench_server, 'load_server_config', load)
    status = bench_server.main(['start', '--memory-budget-gb', '0'])
    assert status == 1
    assert capsys.readouterr().err == (
        'python -m benchmarks.bench_server start: the memory budget must be positive, not 0.0 GiB\n'
    )


def test_the_command_passes_the_budget_and_the_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--memory-budget-gb`` reaches the configuration and ``--memory-scope`` the server."""
    given: list[float | None] = []
    scoped: list[bool] = []

    def load(*, memory_budget_gb: float | None) -> tuple[MysqlConfig, str]:
        given.append(memory_budget_gb)
        return _config(tmp_path), 'memcached'

    def start(self: bench_server.MysqlServer) -> None:
        scoped.append(self.memory_scope)

    monkeypatch.setattr(bench_server, 'load_server_config', load)
    monkeypatch.setattr(bench_server.MysqlServer, 'start', start)
    bench_server.main(['start', '--memory-scope', '--memory-budget-gb', '3'])
    assert (given, scoped) == ([3.0], [True])
    assert capsys.readouterr().out.endswith('  not running\n')
