"""The owned PostgreSQL server: its sizing, configuration, memory scope and cold start."""

import dataclasses
import os
import re
import signal
import subprocess
from pathlib import Path
from typing import Any

import psycopg
import pytest

from benchmarks import pg_server
from benchmarks.app_servers import ServerError
from benchmarks.bench_server import GIB, MIB, SERVER_TOML
from benchmarks.memory_scope import ScopeMemory
from benchmarks.page_cache import CacheResidency
from benchmarks.pg_server import PostgresConfig, PostgresServer

SCOPE_CGROUP = '/user.slice/user-1000.slice/user@1000.service/app.slice/opus-bench-postgresql.scope'


@pytest.mark.parametrize(
    ('budget', 'expected'),
    [
        (512 * MIB, 128 * MIB),
        (1 * GIB, 256 * MIB),
        (24 * GIB, 6 * GIB),
        (1 * GIB + 40000, 256 * MIB + 8192),
    ],
    ids=['below-1g-default', 'at-1g', '24g-quarter', 'rounded-to-blocks'],
)
def test_shared_buffers_are_a_quarter_of_the_budget(budget: int, expected: int) -> None:
    """A quarter from 1 GiB up, in whole 8 KiB blocks; the default below."""
    assert pg_server.shared_buffers_size(budget) == expected


def _config(tmp_path: Path, budget: int = 24 * GIB) -> PostgresConfig:
    """Return a configuration rooted in a temporary directory."""
    return PostgresConfig(
        basedir=tmp_path / 'pg', data_root=tmp_path / 'root', memory_budget_bytes=budget
    )


def _settings(text: str) -> dict[str, str]:
    """Return a configuration file's settings, by name."""
    lines = (line for line in text.splitlines() if re.match(r'^[a-z]', line))
    return {name: value for name, _, value in (line.partition(' = ') for line in lines)}


def _rendered(tmp_path: Path) -> dict[str, str]:
    """Return the settings the template renders at a 24 GiB budget."""
    template = pg_server.PG_CONF_TEMPLATE.read_text()
    return _settings(_config(tmp_path).render_conf(template))


def test_the_template_renders_the_baseline(tmp_path: Path) -> None:
    """Every setting the baseline names, and no other, reaches the server's file."""
    assert _rendered(tmp_path) == {
        'listen_addresses': "''",
        'unix_socket_directories': f'\'"{tmp_path / "root"}"\'',
        'unix_socket_permissions': '0700',
        'shared_buffers': '6291456kB',
        'effective_cache_size': '25165824kB',
        'wal_level': 'minimal',
        'max_wal_senders': '0',
        'fsync': 'on',
        'synchronous_commit': 'on',
        'full_page_writes': 'on',
        'max_wal_size': '14336MB',
    }


@pytest.mark.parametrize(
    ('budget', 'expected'),
    [(1 * GIB, '100MB'), (3 * GIB, '1024MB'), (8 * GIB, '3072MB'), (256 * GIB, '131072MB')],
    ids=['below-2g', '2g-to-4g', '4g-to-10g', 'above-170g'],
)
def test_the_wal_is_as_large_as_mysqls_redo_log(tmp_path: Path, budget: int, expected: str) -> None:
    """``max_wal_size`` is the MySQL baseline's redo log capacity for the same budget."""
    text = _config(tmp_path, budget).render_conf(pg_server.PG_CONF_TEMPLATE.read_text())
    assert _settings(text)['max_wal_size'] == expected


def test_every_setting_cites_its_documentation(tmp_path: Path) -> None:
    """Each setting's page in the PostgreSQL 19 documentation is named in the template."""
    template = pg_server.PG_CONF_TEMPLATE.read_text()
    cited = set(
        re.findall(r'https://www\.postgresql\.org/docs/19/[a-z-]+\.html#GUC-([A-Z-]+)', template)
    )
    named = {name.upper().replace('_', '-') for name in _rendered(tmp_path)}
    assert named - cited == set()


def test_a_quote_in_the_socket_directory_is_doubled(tmp_path: Path) -> None:
    """The path stays one string in the configuration file."""
    config = PostgresConfig(
        basedir=tmp_path, data_root=tmp_path / "o'brien", memory_budget_bytes=GIB
    )
    text = config.render_conf(pg_server.PG_CONF_TEMPLATE.read_text())
    assert _settings(text)['unix_socket_directories'] == f"'\"{tmp_path}/o''brien\"'"


def test_a_comma_backslash_or_double_quote_in_the_socket_directory_stays_one_directory(
    tmp_path: Path,
) -> None:
    """The path is one quoted list element, and the configuration string escapes its backslash."""
    config = PostgresConfig(
        basedir=tmp_path, data_root=tmp_path / 'pg,co\\py"x', memory_budget_bytes=GIB
    )
    text = config.render_conf(pg_server.PG_CONF_TEMPLATE.read_text())
    assert _settings(text)['unix_socket_directories'] == (f'\'"{tmp_path}/pg,co\\\\py""x"\'')


def test_only_the_account_running_the_harness_may_connect(tmp_path: Path) -> None:
    """One rule: that account, through the socket, by peer authentication."""
    text = _config(tmp_path).render_hba('alice')
    rules = [line for line in text.splitlines() if not line.startswith('#')]
    assert rules == ['local all "alice" peer']


def _server_toml(tmp_path: Path, data_root: str = '~/pg') -> Path:
    """Write a ``server.toml`` with every table the loaders read."""
    path = tmp_path / 'server.toml'
    path.write_text(
        '[mysql]\nbasedir = "~/mysql"\nlibrary_dir = ""\ndata_root = "~/my"\n'
        'memory_budget_gb = 2\nio_capacity = 200\n'
        f'[postgresql]\nbasedir = "~/pgsql"\ndata_root = "{data_root}"\n'
        '[memcached]\nbinary = "memcached"\n'
    )
    return path


def test_the_budget_is_mysqls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both servers are given the one figure, and the paths are the running user's."""
    monkeypatch.setenv('HOME', str(tmp_path))
    config = pg_server.load_postgres_config(_server_toml(tmp_path))
    assert config == PostgresConfig(
        basedir=(tmp_path / 'pgsql').resolve(),
        data_root=(tmp_path / 'pg').resolve(),
        memory_budget_bytes=2 * GIB,
    )


def test_a_second_installation_names_its_own_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``scope_unit`` replaces the harness's scope, which a file that names none keeps."""
    monkeypatch.setenv('HOME', str(tmp_path))
    path = _server_toml(tmp_path)
    assert pg_server.load_postgres_config(path).scope_unit == pg_server.SCOPE_UNIT
    path.write_text(
        path.read_text().replace('[memcached]', 'scope_unit = "opus-bench-pg16"\n[memcached]')
    )
    assert pg_server.load_postgres_config(path).scope_unit == 'opus-bench-pg16'


def test_a_second_installation_starts_in_its_own_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scope waited for, made and checked is the configured one."""
    memory = _memory(cgroup=SCOPE_CGROUP.replace('postgresql', 'pg16'), memory_max=3 * GIB)
    server, started, calls = _start(tmp_path, monkeypatch, memory)
    server.config = dataclasses.replace(server.config, scope_unit='opus-bench-pg16')
    assert server.start() == memory
    assert '--unit=opus-bench-pg16' in started[0].command
    assert calls == ['wait opus-bench-pg16']


@pytest.mark.parametrize(
    ('line', 'expected'),
    [('', None), ('library_dir = ""\n', None), ('library_dir = "~/llvm"\n', 'llvm')],
    ids=['absent', 'empty', 'named'],
)
def test_a_library_directory_is_read_when_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str, expected: str | None
) -> None:
    """``library_dir`` is optional, an empty one is none, and ``~`` is expanded."""
    monkeypatch.setenv('HOME', str(tmp_path))
    path = _server_toml(tmp_path)
    path.write_text(path.read_text().replace('[memcached]', f'{line}[memcached]'))
    library_dir = pg_server.load_postgres_config(path).library_dir
    assert library_dir == (None if expected is None else (tmp_path / expected).resolve())


def test_every_start_puts_the_library_directory_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The postmaster's environment leads ``LD_LIBRARY_PATH`` with it, keeping the rest."""
    monkeypatch.setenv('LD_LIBRARY_PATH', '/usr/local/lib')
    monkeypatch.setenv('OPUS_PROBE', 'kept')
    memory = _memory(memory_max=3 * GIB)
    server, started, _ = _start(tmp_path, monkeypatch, memory)
    server.config = dataclasses.replace(server.config, library_dir=tmp_path / 'llvm')
    server.start()
    environment = started[0].env
    assert environment is not None
    assert environment['LD_LIBRARY_PATH'] == f'{tmp_path / "llvm"}:/usr/local/lib'
    assert environment['OPUS_PROBE'] == 'kept'


def test_without_a_library_directory_the_environment_is_this_process_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing is added, and an unset ``LD_LIBRARY_PATH`` stays unset."""
    monkeypatch.delenv('LD_LIBRARY_PATH', raising=False)
    memory = _memory(memory_max=3 * GIB)
    server, started, _ = _start(tmp_path, monkeypatch, memory)
    server.start()
    assert started[0].env == dict(os.environ)


def test_a_budget_given_replaces_mysqls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The override is in GiB, as ``server.toml``'s figure is."""
    monkeypatch.setenv('HOME', str(tmp_path))
    config = pg_server.load_postgres_config(_server_toml(tmp_path), memory_budget_gb=0.5)
    assert config.memory_budget_bytes == 512 * MIB


def test_a_budget_that_is_not_positive_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing could be sized or limited from it."""
    monkeypatch.setenv('HOME', str(tmp_path))
    with pytest.raises(ServerError, match=re.escape('must be positive, not 0.0 GiB')):
        pg_server.load_postgres_config(_server_toml(tmp_path), memory_budget_gb=0.0)


def test_a_data_root_holding_a_comma_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connection's ``host`` would read it as two hosts, so the server could not be reached."""
    monkeypatch.setenv('HOME', str(tmp_path))
    with pytest.raises(ServerError, match=r'data root .*/pg,copy holds a comma'):
        pg_server.load_postgres_config(_server_toml(tmp_path, data_root='~/pg,copy'))


def test_a_socket_path_the_server_would_refuse_is_refused_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path of 107 bytes or more is reported before any server is started."""
    monkeypatch.setenv('HOME', str(tmp_path))
    with pytest.raises(ServerError, match='107 bytes or more'):
        pg_server.load_postgres_config(_server_toml(tmp_path, data_root='~/' + 'd' * 120))


def _memory(
    cgroup: str = SCOPE_CGROUP, memory_max: int | None = 24 * GIB, swap_max: int | None = 0
) -> ScopeMemory:
    """Return a scope's accounting."""
    return ScopeMemory(cgroup=cgroup, memory_max=memory_max, swap_max=swap_max, current=0, peak=0)


def test_a_server_held_to_the_budget_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its scope's accounting is returned."""
    server = PostgresServer(_config(tmp_path))
    monkeypatch.setattr(server, 'scope_memory', lambda: _memory())
    assert server.held_to_budget() == _memory()


@pytest.mark.parametrize(
    ('memory', 'message'),
    [
        (None, 'no PostgreSQL server of'),
        (_memory(cgroup='/user.slice/app.slice/other.scope'), 'not in opus-bench-postgresql.scope'),
        (_memory(memory_max=12 * GIB), f'memory.max {12 * GIB}, not the budget {24 * GIB}'),
    ],
    ids=['down', 'other-cgroup', 'other-limit'],
)
def test_a_server_not_held_to_the_budget_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory: ScopeMemory | None, message: str
) -> None:
    """A command that times the server refuses one that is not in its scope at the budget."""
    server = PostgresServer(_config(tmp_path))
    monkeypatch.setattr(server, 'scope_memory', lambda: memory)
    with pytest.raises(ServerError, match=re.escape(message)):
        server.held_to_budget()


def test_two_commands_cannot_hold_the_server_at_once(tmp_path: Path) -> None:
    """The second is refused at once, naming the lock, which is free again afterwards."""
    first = PostgresServer(_config(tmp_path))
    second = PostgresServer(_config(tmp_path))
    with (
        first.held(),
        pytest.raises(ServerError, match='another harness command holds'),
        second.held(),
    ):
        pass
    with second.held():
        pass


def test_the_data_root_is_private_to_the_account(tmp_path: Path) -> None:
    """Its socket reaches a superuser, so nobody else may enter it."""
    (tmp_path / 'root').mkdir(mode=0o755)
    with PostgresServer(_config(tmp_path)).held():
        pass
    assert (tmp_path / 'root').stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        (None, None),
        ('', None),
        ('garbage\n', None),
        ('{own}\n/data\n', 'own'),
    ],
    ids=['no-file', 'empty', 'not-a-number', 'alive'],
)
def test_the_postmaster_is_found_by_its_pid_file(
    tmp_path: Path, text: str | None, expected: str | None
) -> None:
    """The first line of ``postmaster.pid`` names a live process, or there is none."""
    config = _config(tmp_path)
    if text is not None:
        config.datadir.mkdir(parents=True)
        config.pid_file.write_text(text.format(own=os.getpid()))
    found = PostgresServer(config).pid()
    assert found == (os.getpid() if expected == 'own' else None)


def test_a_pid_file_removed_while_read_means_no_postmaster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The postmaster removes its pid file as it exits, perhaps between the check and the read."""
    config = _config(tmp_path)
    config.datadir.mkdir(parents=True)
    config.pid_file.write_text(f'{os.getpid()}\n')

    def read_text(self: Path, **_: Any) -> str:
        raise FileNotFoundError(self)

    monkeypatch.setattr(Path, 'read_text', read_text)
    assert PostgresServer(config).pid() is None


def test_initializing_twice_is_refused(tmp_path: Path) -> None:
    """A data directory with anything in it is left alone."""
    config = _config(tmp_path)
    config.datadir.mkdir(parents=True)
    (config.datadir / 'PG_VERSION').write_text('19\n')
    with pytest.raises(ServerError, match='is not empty; it is initialized already'):
        PostgresServer(config).initialize()


def test_an_uninitialized_server_is_not_started(tmp_path: Path) -> None:
    """The error says how to initialize it."""
    with pytest.raises(ServerError, match=re.escape('python -m benchmarks.pg_server init')):
        PostgresServer(_config(tmp_path)).start()


def _initialized(tmp_path: Path, budget: int = 24 * GIB) -> PostgresConfig:
    """Return a configuration whose data directory looks initialized."""
    config = _config(tmp_path, budget)
    config.datadir.mkdir(parents=True)
    (config.datadir / 'PG_VERSION').write_text('19\n')
    return config


def test_a_second_server_is_not_started(tmp_path: Path) -> None:
    """A live postmaster of the data directory is reported rather than joined."""
    config = _initialized(tmp_path)
    config.pid_file.write_text(f'{os.getpid()}\n')
    with pytest.raises(ServerError, match='a server is already running'):
        PostgresServer(config).start()


class _Postmaster:
    """A process as ``subprocess.Popen`` returns it, still running until signaled."""

    def __init__(self, command: list[str], **kwargs: Any) -> None:
        self.command = command
        self.env: dict[str, str] | None = kwargs.get('env')
        self.returncode: int | None = None
        self.signals: list[int] = []

    def poll(self) -> int | None:
        return self.returncode

    def send_signal(self, number: int) -> None:
        self.signals.append(number)
        self.returncode = 0

    def wait(self, timeout: float) -> int:
        return 0


def _start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory: ScopeMemory
) -> tuple[PostgresServer, list[_Postmaster], list[str]]:
    """Start a server whose process, connection and scope are faked, recording each."""
    config = _initialized(tmp_path, 3 * GIB)
    server = PostgresServer(config)
    started: list[_Postmaster] = []
    calls: list[str] = []

    def popen(command: list[str], **kwargs: Any) -> _Postmaster:
        started.append(_Postmaster(command, **kwargs))
        config.socket.touch()
        return started[-1]

    monkeypatch.setattr(subprocess, 'Popen', popen)
    monkeypatch.setattr(pg_server, 'wait_for_unit_gone', lambda unit: calls.append(f'wait {unit}'))
    monkeypatch.setattr(server, 'is_running', lambda: True)
    monkeypatch.setattr(server, 'scope_memory', lambda: memory)
    monkeypatch.setattr(server, '_shut_down', lambda: calls.append('shut down'))
    return server, started, calls


def test_the_postmaster_starts_in_a_scope_limited_to_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """systemd-run makes the scope, with the budget as MemoryMax and no swap."""
    memory = _memory(memory_max=3 * GIB)
    server, started, _ = _start(tmp_path, monkeypatch, memory)
    assert server.start() == memory
    assert started[0].command[:10] == [
        'systemd-run',
        '--user',
        '--scope',
        '--quiet',
        '--collect',
        '--unit=opus-bench-postgresql',
        '--property',
        f'MemoryMax={3 * GIB}',
        '--property',
        'MemorySwapMax=0',
    ]
    assert started[0].command[10:] == [
        '--',
        str(tmp_path / 'pg' / 'bin' / 'postgres'),
        '-D',
        str(tmp_path / 'root' / 'data'),
    ]


def test_the_start_waits_for_the_last_scope_of_the_name_to_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scope systemd has not yet collected would refuse the name, so nothing else is done."""
    server, _, calls = _start(tmp_path, monkeypatch, _memory(memory_max=3 * GIB))
    server.start()
    assert calls == ['wait opus-bench-postgresql']


def test_a_server_started_outside_the_budget_is_shut_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No unlimited server is left running: start fails loudly after shutting it down."""
    server, _, calls = _start(tmp_path, monkeypatch, _memory(memory_max=None))
    with pytest.raises(ServerError, match=re.escape('memory.max None, not the budget')):
        server.start()
    assert calls == ['wait opus-bench-postgresql', 'shut down']


def test_a_server_that_never_answers_is_shut_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A postmaster still alive at the timeout is not left to come up later unchecked."""
    server, _, calls = _start(tmp_path, monkeypatch, _memory(memory_max=3 * GIB))

    def timed_out(condition: Any, timeout: float, what: str) -> None:
        raise ServerError(f'timed out after {timeout:.0f} s waiting for {what}')

    monkeypatch.setattr(pg_server, 'wait_for', timed_out)
    with pytest.raises(ServerError, match='waiting for postgres to accept connections'):
        server.start()
    assert calls == ['wait opus-bench-postgresql', 'shut down']


class _Cursor:
    """What ``execute`` returns: the one row of ``SHOW data_directory``, or none."""

    def __init__(self, row: tuple[str] | None) -> None:
        self.row = row

    def fetchone(self) -> tuple[str] | None:
        return self.row


class _Connection:
    """A psycopg connection to a server serving `datadir`, recording what it is asked."""

    def __init__(self, datadir: str | None, parameters: dict[str, Any]) -> None:
        self.parameters = parameters
        self.datadir = datadir
        self.closed = False

    def execute(self, statement: str) -> _Cursor:
        assert statement == 'SHOW data_directory'
        return _Cursor(None if self.datadir is None else (self.datadir,))

    def close(self) -> None:
        self.closed = True


def _connecting(monkeypatch: pytest.MonkeyPatch, datadir: str | None) -> list[_Connection]:
    """Make ``psycopg.connect`` return connections to a server serving `datadir`.

    Every libpq variable a connection would refuse is removed from the environment first.
    """
    for name in pg_server.inherited_environment(()):
        monkeypatch.delenv(name)
    opened: list[_Connection] = []

    def connect(**parameters: Any) -> _Connection:
        opened.append(_Connection(datadir, parameters))
        return opened[-1]

    monkeypatch.setattr(psycopg, 'connect', connect)
    return opened


def test_a_connection_reads_nothing_that_chooses_the_server_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``hostaddr`` and ``options`` are given empty, so ``PGHOSTADDR`` and ``PGOPTIONS`` go unread."""
    config = _config(tmp_path)
    opened = _connecting(monkeypatch, str(config.datadir))
    connection: object = PostgresServer(config).connect('opus')
    assert connection is opened[0]
    assert opened[0].parameters == {
        'host': str(config.socket_dir),
        'hostaddr': '',
        'port': pg_server.PORT,
        'user': pg_server.os_user(),
        'dbname': 'opus',
        'options': '',
        'autocommit': True,
    }
    assert not opened[0].closed


def test_the_variables_of_the_parameters_given_are_left_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They fill in nothing given, and a service file is read only for a service."""
    config = _config(tmp_path)
    opened = _connecting(monkeypatch, str(config.datadir))
    for name, value in [
        ('PGHOST', '/elsewhere'),
        ('PGHOSTADDR', '203.0.113.1'),
        ('PGPORT', '1'),
        ('PGUSER', 'someone'),
        ('PGDATABASE', 'other'),
        ('PGOPTIONS', '-c work_mem=7MB'),
        ('PGSERVICEFILE', str(tmp_path / 'pg_service.conf')),
    ]:
        monkeypatch.setenv(name, value)
    PostgresServer(config).connect('opus')
    assert opened[0].parameters['host'] == str(config.socket_dir)
    assert opened[0].parameters['dbname'] == 'opus'


@pytest.mark.parametrize(
    'name', ['PGSERVICE', 'PGTZ', 'PGDATESTYLE', 'PGGEQO', 'PGSSLMODE', 'PGCLIENTENCODING']
)
def test_a_libpq_variable_a_connection_would_take_from_is_refused_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A service or a session setting from the environment would reach the session."""
    config = _config(tmp_path)
    opened = _connecting(monkeypatch, str(config.datadir))
    monkeypatch.setenv(name, 'x')
    with pytest.raises(ServerError, match=f'the environment sets {name}, which a connection'):
        PostgresServer(config).connect()
    assert opened == []


def test_libpq_names_the_variable_of_each_parameter_not_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The driver's own list is read, so a parameter given is not refused for its variable."""
    monkeypatch.setenv('PGSERVICE', 'b1_nonexistent_service')
    monkeypatch.setenv('PGHOST', '/elsewhere')
    monkeypatch.delenv('PGTZ', raising=False)
    assert 'PGSERVICE' in pg_server.inherited_environment(('host',))
    assert 'PGHOST' not in pg_server.inherited_environment(('host',))
    assert 'PGHOST' in pg_server.inherited_environment(())
    assert 'PGTZ' not in pg_server.inherited_environment(())


@pytest.mark.parametrize('served', ['/elsewhere/data', None], ids=['another', 'unread'])
def test_a_connection_to_another_server_is_refused_and_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, served: str | None
) -> None:
    """Nothing is done over a connection whose server serves another data directory."""
    config = _config(tmp_path)
    opened = _connecting(monkeypatch, served)
    with pytest.raises(ServerError, match=f'serves {served}, not {re.escape(str(config.datadir))}'):
        PostgresServer(config).connect()
    assert opened[0].closed


def test_a_server_started_elsewhere_is_not_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A postmaster outside the harness's scope is left running, and nothing is run."""
    server = PostgresServer(_initialized(tmp_path))
    ran: list[list[str]] = []
    monkeypatch.setattr(server, 'pid', lambda: 4242)
    monkeypatch.setattr(pg_server, 'process_cgroup', lambda pid: '/user.slice/term.scope')
    monkeypatch.setattr(subprocess, 'run', lambda command, **_: ran.append(command))
    with pytest.raises(ServerError, match='the harness did not start it, and leaves it alone'):
        server.stop()
    assert ran == []


def test_stopping_a_server_still_starting_signals_it(tmp_path: Path) -> None:
    """With no pid file yet, the process started here gets the fast-shutdown signal."""
    server = PostgresServer(_initialized(tmp_path))
    process = _Postmaster(['postgres'])
    server._process = process  # type: ignore[assignment]  # a stand-in for the started process
    server.stop()
    assert process.signals == [signal.SIGINT]


def test_a_cold_restart_evicts_between_the_stop_and_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Residency is measured once stopped and once evicted, and both are returned."""
    config = _initialized(tmp_path)
    server = PostgresServer(config)
    calls: list[str] = []
    residencies = iter([CacheResidency(3, 30, 20), CacheResidency(3, 30, 0)])

    def residency(root: Path) -> CacheResidency:
        calls.append(f'measure {root.name}')
        return next(residencies)

    monkeypatch.setattr(server, 'stop', lambda: calls.append('stop'))
    monkeypatch.setattr(server, 'start', lambda: calls.append('start'))
    monkeypatch.setattr(pg_server, 'page_residency', residency)
    monkeypatch.setattr(
        pg_server, 'evict_page_cache', lambda root: calls.append(f'evict {root.name}')
    )
    cold = server.cold_restart()
    assert calls == ['stop', 'measure data', 'evict data', 'measure data', 'start']
    assert cold == pg_server.ColdStart(
        before=CacheResidency(3, 30, 20), after=CacheResidency(3, 30, 0)
    )


def test_the_command_reports_a_refusal_in_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `ServerError` is the command's message and exit status, not a traceback."""
    monkeypatch.setattr(pg_server, 'load_postgres_config', lambda **_: _config(tmp_path))

    def start(self: PostgresServer) -> None:
        raise ServerError('pg_ctl start failed')

    monkeypatch.setattr(PostgresServer, 'start', start)
    status = pg_server.main(['start'])
    assert status == 1
    assert capsys.readouterr().err == 'python -m benchmarks.pg_server start: pg_ctl start failed\n'


def test_the_command_passes_the_budget_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--memory-budget-gb`` reaches the configuration, and status names the server."""
    given: list[tuple[Path, float | None]] = []

    def load(*, path: Path, memory_budget_gb: float | None) -> PostgresConfig:
        given.append((path, memory_budget_gb))
        return _config(tmp_path)

    monkeypatch.setattr(pg_server, 'load_postgres_config', load)
    pg_server.main(['status', '--memory-budget-gb', '3'])
    assert given == [(SERVER_TOML, 3.0)]
    assert capsys.readouterr().out == (
        f'postgres from {tmp_path / "pg"}\n  data root {tmp_path / "root"}\n  not running\n'
    )


def test_the_command_reads_the_server_file_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--server-file`` replaces ``server.toml``, its ``~`` expanded."""
    given: list[Path] = []

    def load(*, path: Path, memory_budget_gb: float | None) -> PostgresConfig:
        given.append(path)
        return _config(tmp_path)

    monkeypatch.setattr(pg_server, 'load_postgres_config', load)
    monkeypatch.setenv('HOME', str(tmp_path))
    pg_server.main(['status', '--server-file', '~/pg16.toml'])
    assert given == [tmp_path / 'pg16.toml']


def test_status_reports_the_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A running server's scope, limits, current use and peak are shown."""
    server = PostgresServer(_config(tmp_path))
    monkeypatch.setattr(server, 'pid', lambda: 4242)
    monkeypatch.setattr(server, 'scope_memory', lambda: _memory())
    assert pg_server._status_lines(server)[2:] == [
        '  running, pid 4242',
        f'  cgroup {SCOPE_CGROUP}',
        f'  memory.max {24 * GIB}, memory.swap.max 0',
        '  memory.current 0, memory.peak 0',
    ]


def _completed(returncode: int, stderr: str = '') -> subprocess.CompletedProcess[str]:
    """Return a finished program's result."""
    return subprocess.CompletedProcess([], returncode, stdout='', stderr=stderr)


def test_initializing_creates_a_utf8_c_locale_cluster_for_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """initdb is given UTF-8, the C locale, checksums, peer authentication and the account."""
    config = _config(tmp_path, GIB)
    ran: list[list[str]] = []

    def initdb(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        ran.append(command)
        config.datadir.mkdir()
        return _completed(0)

    monkeypatch.setattr(subprocess, 'run', initdb)
    PostgresServer(config).initialize()
    assert ran == [
        [
            str(tmp_path / 'pg' / 'bin' / 'initdb'),
            f'--pgdata={config.datadir}',
            '--encoding=UTF8',
            '--locale=C',
            '--data-checksums',
            f'--username={pg_server.os_user()}',
            '--auth-local=peer',
            '--auth-host=reject',
            '--no-instructions',
        ]
    ]
    assert config.hba_file.read_text() == config.render_hba(pg_server.os_user())


def test_initdb_runs_with_the_library_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It loads the installation's libraries as the server does."""
    monkeypatch.delenv('LD_LIBRARY_PATH', raising=False)
    config = dataclasses.replace(_config(tmp_path, GIB), library_dir=tmp_path / 'llvm')
    environments: list[dict[str, str]] = []

    def initdb(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        environments.append(kwargs['env'])
        config.datadir.mkdir()
        return _completed(0)

    monkeypatch.setattr(subprocess, 'run', initdb)
    PostgresServer(config).initialize()
    assert [env['LD_LIBRARY_PATH'] for env in environments] == [str(tmp_path / 'llvm')]


def test_a_failed_initdb_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its own error is passed on."""
    monkeypatch.setattr(subprocess, 'run', lambda command, **_: _completed(1, 'no space\n'))
    with pytest.raises(ServerError, match=r'^initdb failed: no space$'):
        PostgresServer(_config(tmp_path)).initialize()


def _owned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    result: subprocess.CompletedProcess[str],
    alive_after: bool = False,
) -> tuple[PostgresServer, list[list[str]]]:
    """Return a server whose postmaster runs in the harness's scope, recording what runs."""
    server = PostgresServer(_initialized(tmp_path))
    ran: list[list[str]] = []

    def run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        ran.append(command)
        return result

    monkeypatch.setattr(server, 'pid', lambda: 4242)
    monkeypatch.setattr(pg_server, 'process_cgroup', lambda pid: SCOPE_CGROUP)
    monkeypatch.setattr(pg_server, 'pid_alive', lambda pid: alive_after)
    monkeypatch.setattr(subprocess, 'run', run)
    return server, ran


def test_the_harness_stops_its_own_server_in_fast_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pg_ctl shuts down this data directory's postmaster and waits for it."""
    server, ran = _owned(tmp_path, monkeypatch, _completed(0))
    server.stop()
    assert ran == [
        [
            str(tmp_path / 'pg' / 'bin' / 'pg_ctl'),
            'stop',
            f'--pgdata={tmp_path / "root" / "data"}',
            '--mode=fast',
            '--wait',
            '--timeout=600',
            '--silent',
        ]
    ]


def test_a_failed_shutdown_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pg_ctl's own error is passed on while the postmaster still runs."""
    failed = _completed(1, 'server does not shut down\n')
    server, _ = _owned(tmp_path, monkeypatch, failed, alive_after=True)
    with pytest.raises(ServerError, match=r'^pg_ctl stop failed: server does not shut down$'):
        server.stop()


def test_a_postmaster_gone_before_pg_ctl_is_stopped_all_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pg_ctl fails on a postmaster that exited after it was found; the stop is still done."""
    server, ran = _owned(tmp_path, monkeypatch, _completed(1, 'PID file does not exist\n'))
    server.stop()
    assert len(ran) == 1


def test_a_server_with_no_postmaster_is_not_running(tmp_path: Path) -> None:
    """Without a live pid there is nothing to connect to, and nothing is tried."""
    assert not PostgresServer(_initialized(tmp_path)).is_running()


def test_a_postmaster_that_does_not_answer_is_not_running(tmp_path: Path) -> None:
    """A live pid with no socket behind it fails to connect."""
    config = _initialized(tmp_path)
    config.pid_file.write_text(f'{os.getpid()}\n')
    assert not PostgresServer(config).is_running()


@pytest.mark.parametrize(
    ('up', 'expected'),
    [(True, ['use']), (False, ['start', 'use', 'stop'])],
    ids=['up', 'down'],
)
def test_a_server_started_for_a_block_is_stopped_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, up: bool, expected: list[str]
) -> None:
    """One that was already up is left up."""
    server = PostgresServer(_config(tmp_path))
    calls: list[str] = []
    monkeypatch.setattr(server, 'is_running', lambda: up)
    monkeypatch.setattr(server, 'start', lambda: calls.append('start'))
    monkeypatch.setattr(server, 'stop', lambda: calls.append('stop'))
    with server.running():
        calls.append('use')
    assert calls == expected


def test_a_server_that_is_down_has_no_environment(tmp_path: Path) -> None:
    """A result never records settings it could not read from the server."""
    with pytest.raises(ServerError, match='is not running'):
        pg_server.server_environment(PostgresServer(_config(tmp_path)))


@pytest.mark.parametrize(
    ('action', 'method'),
    [('init', 'initialize'), ('start', 'start'), ('stop', 'stop')],
)
def test_each_action_runs_under_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str, method: str
) -> None:
    """A second command arriving meanwhile would be refused."""
    monkeypatch.setattr(pg_server, 'load_postgres_config', lambda **_: _config(tmp_path))
    locked: list[bool] = []

    def act(self: PostgresServer) -> None:
        with (
            pytest.raises(ServerError, match='another harness command holds'),
            PostgresServer(self.config).held(),
        ):
            pass
        locked.append(True)

    monkeypatch.setattr(PostgresServer, method, act)
    pg_server.main([action])
    assert locked == [True]


def test_the_cold_restart_command_reports_the_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The pages cached once stopped and once evicted are printed after the status."""
    monkeypatch.setattr(pg_server, 'load_postgres_config', lambda **_: _config(tmp_path))
    cold = pg_server.ColdStart(before=CacheResidency(9, 900, 90), after=CacheResidency(9, 900, 0))
    monkeypatch.setattr(PostgresServer, 'cold_restart', lambda self: cold)
    pg_server.main(['cold-restart'])
    assert capsys.readouterr().out.splitlines()[-1] == (
        'cold restart: 90 of 900 pages cached once stopped, 0 once evicted (9 files)'
    )
