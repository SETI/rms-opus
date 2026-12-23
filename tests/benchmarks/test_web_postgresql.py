"""What a web run on PostgreSQL asks of the server and the copy, over stand-in connections."""

from __future__ import annotations

import contextlib
import os
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest

from benchmarks import side_probe, web_postgresql
from benchmarks.app_servers import ServerError
from benchmarks.page_cache import CacheResidency
from benchmarks.pg_server import ColdStart, PostgresServer
from benchmarks.sides import SideError
from benchmarks.web_postgresql import PostgresWeb
from tests.benchmarks.conftest import connect_rules, verified_copy

#: The schema of the copy the tests serve.
SCHEMA = 'bench_test_before_a_1'


#: The completion record of the copy the tests serve, as its verification recorded it.
_LOAD = {'dump': 'a', 'finished': '2026-12-18T20:00:00+00:00', 'layout': 'application'}


def _web(server: Any = None, limit: int = 256) -> PostgresWeb:
    """Return a PostgresWeb serving `SCHEMA` of ``opus_probe``, verified on ``/pg/data``."""
    stand_in: Any = (
        server
        if server is not None
        else SimpleNamespace(config=SimpleNamespace(datadir=Path('/pg/data')))
    )
    return PostgresWeb(
        stand_in,
        database='opus_probe',
        schema=SCHEMA,
        cold_start_limit=limit,
        verified=verified_copy(SCHEMA, {'reload': None, 'postgresql': _LOAD}),
    )


def test_the_configuration_names_the_socket_directory_and_the_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Peer authentication: the account's own name, no password."""
    monkeypatch.setattr(web_postgresql, 'os_user', lambda: 'runner')
    server = SimpleNamespace(config=SimpleNamespace(socket_dir=Path('/data/pg')))
    section = _web(server).database_section()
    assert (section.brand, section.host, section.database, section.user, section.password) == (
        'PostgreSQL',
        '/data/pg',
        'opus_probe',
        'runner',
        '',
    )


def test_the_client_environment_names_the_port_and_drops_other_pg_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``PGHOST`` or ``PGDATABASE`` of the caller's must not send a connection elsewhere."""
    monkeypatch.setenv('PGHOST', 'elsewhere')
    monkeypatch.setenv('PGPORT', '6543')
    monkeypatch.setenv('HOME', '/home/runner')
    env = PostgresWeb.client_environment(Path('/run/opus.toml'))
    assert env['PGPORT'] == '5432'
    assert 'PGHOST' not in env
    assert env['OPUS_CONFIG'] == '/run/opus.toml'
    assert env['HOME'] == '/home/runner'


def test_a_schema_no_load_finished_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The message names the load command."""
    monkeypatch.setattr(web_postgresql, 'read_postgres_completion', lambda _c, _s: None)
    with pytest.raises(ServerError, match='load-postgresql --application-layout'):
        _web().require_served_schema(connect_rules([]))


def test_a_copy_in_one_text_collation_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The application's columns need their own collations, which only that layout gives."""
    monkeypatch.setattr(
        web_postgresql, 'read_postgres_completion', lambda _c, _s: {'dump': 'd', 'layout': None}
    )
    with pytest.raises(ServerError, match='not in the application layout'):
        _web().require_served_schema(connect_rules([]))


def test_a_copy_in_the_application_layout_is_described(monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment records which copy, of which dump, the runs served."""
    monkeypatch.setattr(web_postgresql, 'read_postgres_completion', lambda _c, _s: dict(_LOAD))
    web = _web()
    copy = web.require_served_schema(connect_rules([]))
    assert copy == {
        'database': 'opus_probe',
        'schema': SCHEMA,
        'layout': 'application',
        'dump': 'a',
        'finished': '2026-12-18T20:00:00+00:00',
    }
    environment = web.environment(copy)
    assert environment['served_schema'] == SCHEMA
    assert environment['served_origin'] == 'copy'
    assert environment['served_database'] == 'opus_probe'
    assert set(environment['not_applicable']) >= {'server_counters', 'statements'}
    assert set(environment['replaced_steps']) == {'reset_search_tables', 'database_restart'}
    assert environment['replaced_steps']['reset_search_tables'].endswith(
        "a run on a copy runs no step of the side's opus_import"
    )


def test_a_promotion_is_not_run_since_its_steps_are_mysqls() -> None:
    """Its reason says so, as the result records it and the refused option names it."""
    assert web_postgresql.NOT_APPLICABLE['promotion_carts'].endswith(
        'with statements of MySQL alone'
    )


def test_an_app_cold_only_run_is_not_made_since_no_update_runs_beside_it() -> None:
    """The reason holds for a schema an import built as for a copy."""
    reason = web_postgresql.NOT_APPLICABLE['app_cold_only']
    assert 'bench_generation makes on MySQL alone' in reason
    assert 'copy' not in reason


@pytest.mark.parametrize(
    ('live', 'datadir', 'refused'),
    [
        ({**_LOAD, 'dump': 'b'}, '/pg/data', "postgresql: its load recorded dump 'b', not 'a'"),
        (
            {**_LOAD, 'finished': 'later'},
            '/pg/data',
            'postgresql: its load recorded finished',
        ),
        (_LOAD, '/pg16/data', 'verified on the PostgreSQL server of /pg/data, not on the one'),
    ],
    ids=['another-dump', 'loaded-again', 'another-server'],
)
def test_a_copy_that_is_not_the_load_verified_is_refused(
    monkeypatch: pytest.MonkeyPatch, live: dict[str, Any], datadir: str, refused: str
) -> None:
    """A load that finished, in the right layout, is not enough: verify must have read it."""
    monkeypatch.setattr(web_postgresql, 'read_postgres_completion', lambda _c, _s: dict(live))
    web = _web(SimpleNamespace(config=SimpleNamespace(datadir=Path(datadir))))
    with pytest.raises(ServerError, match=refused) as found:
        web.require_served_schema(connect_rules([]))
    if 'load' in refused:
        assert 'python -m benchmarks.brand_copy verify --dir /dump' in str(found.value)


def test_the_search_tables_are_emptied_in_one_statement() -> None:
    """``TRUNCATE`` keeps each identity where it was, so new ids are above the old."""
    connection = connect_rules([])
    _web().reset_search_tables(connection)
    assert connection.statements == [
        f'TRUNCATE "{SCHEMA}"."user_searches", "{SCHEMA}"."search_results"'
    ]


def test_a_ready_version_row_is_restamped() -> None:
    """The side's version is written and committed before the call returns."""
    connection = connect_rules(
        [('information_schema.tables', [(1,)]), ('SELECT state', [('ready',)])]
    )
    assert _web().restamp_version(connection, 7) == 'ready'
    assert connection.statements[-3:] == [
        'BEGIN',
        f'UPDATE "{SCHEMA}"."schema_version" SET version = %s',
        'COMMIT',
    ]
    assert connection.parameters[-1] == [7]


def test_the_harness_connection_commits_each_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its transaction block is a real one, not a savepoint inside an open transaction.

    So the restamp is committed before the db-cold reset closes the connection, and the
    application's first connection reads it.
    """
    opened: dict[str, Any] = {}
    shown = SimpleNamespace(fetchone=lambda: ('/run/pg/data',))

    def connect(**kwargs: Any) -> object:
        """Record what the connection is opened with; it serves the configured server."""
        opened.update(kwargs)
        return SimpleNamespace(execute=lambda _statement: shown)

    monkeypatch.setattr(psycopg, 'connect', connect)
    config = SimpleNamespace(socket_dir=Path('/run/pg'), datadir=Path('/run/pg/data'))
    _web(server=PostgresServer(config)).connect()  # type: ignore[arg-type]
    assert opened['autocommit'] is True
    assert opened['dbname'] == 'opus_probe'


def test_a_version_row_that_is_not_ready_is_left_alone() -> None:
    """Its state is returned for the bench to refuse."""
    connection = connect_rules(
        [('information_schema.tables', [(1,)]), ('SELECT state', [('importing',)])]
    )
    assert _web().restamp_version(connection, 7) == 'importing'
    assert not any(statement.startswith('UPDATE') for statement in connection.statements)


@pytest.mark.parametrize(
    'rules',
    [[('information_schema.tables', [(0,)])], [('information_schema.tables', [(1,)])]],
    ids=['no-table', 'no-row'],
)
def test_a_copy_without_a_version_row_has_no_state(
    rules: list[tuple[str, list[tuple[Any, ...]]]],
) -> None:
    """Nothing is written."""
    connection = connect_rules(rules)
    assert _web().restamp_version(connection, 7) is None
    assert not any(statement.startswith('UPDATE') for statement in connection.statements)


def test_a_copy_with_two_version_rows_is_refused() -> None:
    """No side would serve it."""
    connection = connect_rules(
        [('information_schema.tables', [(1,)]), ('SELECT state', [('ready',), ('ready',)])]
    )
    with pytest.raises(ServerError, match='2 schema_version rows'):
        _web().restamp_version(connection, 7)


class _ColdServer:
    """A server whose cold restart leaves a given number of pages cached."""

    def __init__(self, cached: int) -> None:
        self.config = SimpleNamespace()
        self.cached = cached

    def cold_restart(self) -> ColdStart:
        return ColdStart(CacheResidency(9, 900, 600), CacheResidency(9, 900, self.cached))


def test_a_cold_start_is_recorded_under_its_scenario() -> None:
    """And taken once: the next run starts with none."""
    web = _web(_ColdServer(cached=12))
    figures = web.cold_restart('web.db-cold.landing')
    assert figures == {
        'files': 9,
        'pages': 900,
        'cached_pages_at_stop': 600,
        'cached_pages_after_eviction': 12,
    }
    assert web.take_cold_starts() == {'web.db-cold.landing': figures}
    assert web.take_cold_starts() == {}


def test_a_start_that_was_not_cold_fails_the_run() -> None:
    """The message names the figure, its value and the limit."""
    web = _web(_ColdServer(cached=257), limit=256)
    with pytest.raises(
        ServerError, match='cached_pages_after_eviction 257, above the limit of 256'
    ):
        web.cold_restart('web.db-cold.landing')


def test_the_cold_start_limit_is_the_probes() -> None:
    """``brand_probe.toml``'s ``[cold_start.postgresql]`` sets it."""
    limits = {'postgresql': {'cached_pages_after_eviction': 256}, 'mysql': {}}
    assert web_postgresql.cold_start_limit(limits) == 256
    with pytest.raises(ServerError, match=r'sets no cold_start\.postgresql'):
        web_postgresql.cold_start_limit({'mysql': {}})


def test_the_connection_limit_is_read_with_show() -> None:
    """``max_connections`` is a setting, read as text."""
    connection = connect_rules([('SHOW max_connections', [('100',)])])
    assert PostgresWeb.connection_limit(connection) == 100


@pytest.mark.parametrize(
    ('pid', 'refused'), [(None, False), (1234, True)], ids=['stopped', 'running']
)
def test_postgresql_is_timed_with_the_mysql_server_stopped(pid: int | None, refused: bool) -> None:
    """Each server is sized from the same budget, so two would compete for it."""
    server = SimpleNamespace(pid=lambda: pid)
    if refused:
        with pytest.raises(ServerError, match='owned MySQL server is running'):
            web_postgresql.require_alone(server)  # type: ignore[arg-type]
    else:
        web_postgresql.require_alone(server)  # type: ignore[arg-type]


def _process(proc: Path, pid: int, parent: int, *command: str) -> None:
    """List a stand-in process: its command line and its parent, as ``/proc`` shows them."""
    entry = proc / str(pid)
    entry.mkdir(parents=True)
    (entry / 'cmdline').write_bytes(b''.join(word.encode() + b'\0' for word in command))
    (entry / 'stat').write_text(f'{pid} (a (b) c) S {parent} {pid} {pid} 0 -1\n')


def _machine(tmp_path: Path) -> Path:
    """Return a process list of two installations' servers, their children and others."""
    proc = tmp_path / 'proc'
    _process(proc, 1, 0, '/sbin/init')
    _process(proc, 50, 1, '/lib/systemd/systemd', '--user')
    _process(proc, 100, 50, '/opt/pg19/bin/postgres', '-D', '/data/pg19')
    _process(proc, 101, 100, 'postgres: checkpointer ')
    _process(proc, 102, 100, '/opt/pg19/bin/postgres', '-D', '/data/pg19')
    _process(proc, 200, 50, '/opt/pg16/bin/postgres', '-D/data/pg16', '-c', 'jit=on')
    _process(proc, 300, 50, '/opt/mysql/bin/mysqld', '--defaults-file=/data/my.cnf')
    _process(proc, 400, 50, '/usr/bin/python3', '/opt/pg19/bin/postgres')
    (proc / 'self').mkdir()
    return proc


def test_the_servers_are_the_postgres_processes_whose_parent_is_not_one(
    tmp_path: Path,
) -> None:
    """A server's children, forked or rewriting their command lines, are not servers."""
    assert web_postgresql.running_postmasters(_machine(tmp_path)) == [
        web_postgresql.Postmaster(100, Path('/opt/pg19/bin/postgres'), Path('/data/pg19')),
        web_postgresql.Postmaster(200, Path('/opt/pg16/bin/postgres'), Path('/data/pg16')),
    ]


def test_another_accounts_servers_are_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only this account's processes are listed."""
    proc = _machine(tmp_path)
    monkeypatch.setattr(os, 'getuid', lambda: proc.stat().st_uid + 1)
    assert web_postgresql.running_postmasters(proc) == []


def test_a_session_runs_beside_no_server_but_its_own(tmp_path: Path) -> None:
    """The other installation's server is named with the command that stops it."""
    proc = _machine(tmp_path)
    with pytest.raises(ServerError) as refused:
        web_postgresql.require_no_other_postmaster(Path('/data/pg19'), proc)
    message = str(refused.value)
    assert 'process 200 (/opt/pg16/bin/postgres), data directory /data/pg16' in message
    assert '`/opt/pg16/bin/pg_ctl stop -D /data/pg16 -m fast`' in message
    assert 'process 100' not in message


def test_a_mysql_session_runs_beside_no_postgresql_server(tmp_path: Path) -> None:
    """Every server is named."""
    with pytest.raises(ServerError, match=r'(?s)process 100 .*\n  process 200 '):
        web_postgresql.require_no_other_postmaster(None, _machine(tmp_path))


def test_a_server_alone_is_no_refusal(tmp_path: Path) -> None:
    """The session's own server, found by its data directory, may run."""
    proc = tmp_path / 'proc'
    _process(proc, 100, 50, '/opt/pg19/bin/postgres', '-D', str(tmp_path / 'pg19'))
    web_postgresql.require_no_other_postmaster(tmp_path / 'pg19', proc)
    empty = tmp_path / 'empty'
    empty.mkdir()
    web_postgresql.require_no_other_postmaster(None, empty)


def test_a_server_whose_data_directory_cannot_be_told_is_refused(tmp_path: Path) -> None:
    """Without ``-D``, or with a relative one, it might be any server."""
    proc = tmp_path / 'proc'
    _process(proc, 100, 50, '/opt/pg19/bin/postgres')
    _process(proc, 200, 50, '/opt/pg16/bin/postgres', '-D', 'data')
    with pytest.raises(ServerError) as refused:
        web_postgresql.require_no_other_postmaster(Path('data').resolve(), proc)
    assert 'process 100 (/opt/pg19/bin/postgres), data directory not on its command line' in str(
        refused.value
    )
    assert 'process 200' in str(refused.value)


def _held_server(tmp_path: Path, calls: list[Any], scope: str | None) -> SimpleNamespace:
    """Return a server stand-in recording what is taken and released, and its scope check.

    Parameters:
        tmp_path: Where its data directory is.
        calls: The record.
        scope: The refusal its scope check raises, or None when it is held to its budget.
    """

    @contextlib.contextmanager
    def taken(name: str) -> Iterator[None]:
        calls.append(name)
        yield
        calls.append(f'released {name}')

    def held_to_budget() -> None:
        calls.append('scope')
        if scope is not None:
            raise ServerError(scope)

    return SimpleNamespace(
        config=SimpleNamespace(datadir=tmp_path / 'data'),
        held=lambda: taken('held'),
        running=lambda: taken('running'),
        held_to_budget=held_to_budget,
    )


def test_the_postgresql_hold_refuses_other_servers_before_taking_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check is given the session's own data directory, and runs before the lock."""
    calls: list[Any] = []
    monkeypatch.setattr(web_postgresql, 'require_alone', lambda mysql: calls.append('alone'))
    monkeypatch.setattr(web_postgresql, 'require_no_other_postmaster', calls.append)
    server = _held_server(tmp_path, calls, None)
    web = PostgresWeb(
        server,  # type: ignore[arg-type]
        database='opus',
        schema=SCHEMA,
        cold_start_limit=1,
        verified=verified_copy(SCHEMA),
    )
    web.hold(SimpleNamespace()).close()  # type: ignore[arg-type]
    assert calls == [
        'alone',
        tmp_path / 'data',
        'held',
        'running',
        'scope',
        'released running',
        'released held',
    ]


def test_a_running_server_outside_its_budget_is_refused_before_anything_is_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One started with another budget would be timed under a limit the result does not name."""
    calls: list[Any] = []
    monkeypatch.setattr(web_postgresql, 'require_alone', lambda mysql: None)
    monkeypatch.setattr(web_postgresql, 'require_no_other_postmaster', lambda own: None)
    server = _held_server(tmp_path, calls, 'memory.max 6442450944, not the budget')
    web = PostgresWeb(
        server,  # type: ignore[arg-type]
        database='opus',
        schema=SCHEMA,
        cold_start_limit=1,
        verified=verified_copy(SCHEMA),
    )
    with pytest.raises(ServerError, match='not the budget'):
        web.hold(SimpleNamespace())  # type: ignore[arg-type]
    assert calls == ['held', 'running', 'scope', 'released running', 'released held']


def _served(**connected: Any) -> dict[str, Any]:
    """Return what ``side_probe database`` answers for an application serving the copy."""
    return {
        'vendor': 'postgresql',
        'name': 'opus_probe',
        'database': 'opus_probe',
        'schema': SCHEMA,
        'server': list(_IDENTITY),
        **connected,
    }


#: The server identity the harness's connection reads (system identifier, start).
_IDENTITY = ('7720114243455488188', '1797630133.271334')


def _harness() -> Any:
    """Return a stand-in harness connection reporting `_IDENTITY`."""
    return connect_rules([('pg_control_system', [_IDENTITY])])


def test_an_application_serving_the_copy_is_accepted() -> None:
    """The vendor, the server, the database and the schema are the copy's."""
    _web().require_served(_served, _harness())


def test_an_application_on_another_server_is_refused() -> None:
    """The same database and schema names on another server are not the copy."""
    with pytest.raises(ServerError) as refused:
        _web().require_served(lambda: _served(server=['1', '2']), _harness())
    assert str(refused.value) == (
        f"the measured side's application does not serve schema {SCHEMA} of "
        f'PostgreSQL database opus_probe: it connected to PostgreSQL database opus_probe on '
        f"a server identified as ['1', '2'], not the harness's, identified as "
        f'{list(_IDENTITY)} (system identifier, postmaster start) instead'
    )


def test_an_application_whose_probe_reports_no_server_is_refused() -> None:
    """A probe that names no server identity cannot vouch for the copy."""
    with pytest.raises(ServerError, match='on a server identified as None'):
        _web().require_served(lambda: _served(server=None), _harness())


@pytest.mark.parametrize(
    ('connected', 'instead'),
    [
        (
            {'database': SCHEMA, 'name': SCHEMA, 'schema': 'public'},
            f'PostgreSQL database {SCHEMA}, resolving unqualified names in schema public',
        ),
        (
            {'schema': None},
            'PostgreSQL database opus_probe, resolving unqualified names in no schema',
        ),
        (
            {'vendor': 'mysql', 'name': SCHEMA, 'database': None, 'schema': None},
            f'a mysql server, database {SCHEMA}',
        ),
    ],
    ids=['database-named-like-the-schema', 'schema-absent', 'mysql'],
)
def test_an_application_connecting_elsewhere_is_refused(
    connected: dict[str, Any], instead: str
) -> None:
    """The message says the copy is not served, and what the application reached instead."""
    with pytest.raises(ServerError) as refused:
        _web().require_served(lambda: _served(**connected), _harness())
    assert str(refused.value) == (
        f"the measured side's application does not serve schema {SCHEMA} of "
        f'PostgreSQL database opus_probe: it connected to {instead} instead'
    )


def test_an_application_that_cannot_connect_is_refused_rather_than_failing_later() -> None:
    """A side that predates PostgreSQL fails the probe itself; that failure is the refusal."""

    def ask() -> dict[str, Any]:
        raise SideError('python side_probe.py database exited 1:\nOperationalError: ...')

    with pytest.raises(ServerError, match=r'could not say which database it connects to: python'):
        _web().require_served(ask, _harness())


class _DjangoCursor:
    """A cursor of a stand-in Django connection, answering the one PostgreSQL query."""

    def __init__(self, executed: list[str]) -> None:
        self.executed = executed

    def __enter__(self) -> _DjangoCursor:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def execute(self, statement: str) -> None:
        self.executed.append(statement)

    def fetchone(self) -> tuple[str, ...]:
        if 'pg_control_system' in self.executed[-1]:
            return _IDENTITY
        return ('opus_probe', SCHEMA)


@pytest.mark.parametrize('vendor', ['postgresql', 'mysql'])
def test_the_side_probe_reports_what_the_application_connects_to(
    monkeypatch: pytest.MonkeyPatch, vendor: str
) -> None:
    """Only Django names every side has are used; MySQL is asked nothing but to connect."""
    executed: list[str] = []
    connection = SimpleNamespace(
        vendor=vendor, settings_dict={'NAME': 'opus_probe'}, cursor=lambda: _DjangoCursor(executed)
    )
    django = types.ModuleType('django')
    django.setup = lambda: None  # type: ignore[attr-defined]
    db = types.ModuleType('django.db')
    db.connection = connection  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, 'django', django)
    monkeypatch.setitem(sys.modules, 'django.db', db)
    answer = side_probe._database()
    if vendor == 'postgresql':
        assert answer == _served()
        assert executed == [
            'SELECT current_database(), current_schema()',
            side_probe.SERVER_IDENTITY_QUERY,
        ]
    else:
        assert answer == {
            'vendor': 'mysql',
            'name': 'opus_probe',
            'database': None,
            'schema': None,
            'server': None,
        }
        assert executed == []
