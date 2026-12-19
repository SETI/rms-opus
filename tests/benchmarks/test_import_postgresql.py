"""Import runs into the PostgreSQL server: what the brand refuses, configures and records.

The servers and connections are stand-ins that record each statement and answer it from
a table, so nothing here needs a server.
"""

from __future__ import annotations

import argparse
import contextlib
import os
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from benchmarks import bench_import, import_postgresql, opus_config_file
from benchmarks.app_servers import ServerError
from benchmarks.bench_import import ImportBench
from benchmarks.import_postgresql import (
    PostgresImportBench,
    PostgresInvocationMonitor,
    PostgresTarget,
    brand_refusals,
)
from benchmarks.monitor import InvocationRecord, RunFailedError
from benchmarks.pg_server import PORT
from benchmarks.sides import Spelling

if TYPE_CHECKING:
    from collections.abc import Iterator


class _Connection:
    """A connection that records each statement and answers it by the first key it holds."""

    def __init__(self, answers: dict[str, list[tuple[Any, ...]]]) -> None:
        """Answer from `answers`; a statement holding no key returns no rows."""
        self.answers = answers
        self.statements: list[tuple[str, tuple[Any, ...]]] = []
        self._rows: list[tuple[Any, ...]] = []

    def cursor(self) -> _Connection:
        """Act as its own cursor."""
        return self

    def execute(self, statement: str, parameters: Any = None) -> _Connection:
        """Record a statement and choose its answer."""
        self.statements.append((statement, tuple(parameters or ())))
        self._rows = next((rows for key, rows in self.answers.items() if key in statement), [])
        return self

    def fetchall(self) -> list[tuple[Any, ...]]:
        """Return the answer to the last statement."""
        return self._rows

    def fetchone(self) -> tuple[Any, ...] | None:
        """Return the first row of the answer."""
        return self._rows[0] if len(self._rows) > 0 else None

    def close(self) -> None:
        """Nothing to close."""


def _args(*extra: str) -> argparse.Namespace:
    """Return a bench_import command line."""
    return bench_import._parse_arguments(
        [
            '--scale',
            'test',
            '--side',
            'after',
            '--pr',
            'PR-x',
            '--session',
            's',
            '--python',
            'python',
            '--repo-root',
            '.',
            *extra,
        ]
    )


def test_a_postgresql_run_needs_its_database() -> None:
    """The database the schemas go in is named, never assumed."""
    assert brand_refusals(_args('--brand', 'postgresql')) == [
        '--brand postgresql needs --database NAME, a database the server has'
    ]


def test_a_mysql_run_refuses_a_database() -> None:
    """``--database`` names a PostgreSQL database."""
    refused = brand_refusals(_args('--database', 'opus'))
    assert refused == ['--database names a PostgreSQL database; a MySQL run imports into schemas']


@pytest.mark.parametrize(
    ('options', 'refused'),
    [
        (('--importers', '2', '--import-key', 'workers=2'), '--importers'),
        (('--register-only',), '--register-only'),
        (('--workers-sweep', '1,2'), '--workers-sweep'),
        (('--reuse-schema', 'bench_x'), '--reuse-schema'),
        (('--memory-scope',), '--memory-scope'),
    ],
)
def test_a_postgresql_run_refuses_what_it_does_not_measure(
    options: tuple[str, ...], refused: str
) -> None:
    """Each mode it does not run is refused by name, with its reason."""
    found = brand_refusals(_args('--brand', 'postgresql', '--database', 'd', *options))
    assert [line.split(' ')[0] for line in found] == [refused]


def test_a_postgresql_run_takes_the_default_modes() -> None:
    """The timed runs themselves are refused nothing."""
    assert brand_refusals(_args('--brand', 'postgresql', '--database', 'd')) == []


def test_the_client_environment_reaches_the_owned_server_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every PG variable is removed and the port set to the owned server's."""
    monkeypatch.setenv('PGHOST', 'elsewhere')
    monkeypatch.setenv('PGPORT', '1')
    import_postgresql.set_client_environment()
    assert ('PGHOST' in os.environ, os.environ['PGPORT']) == (False, str(PORT))


def _target(**changes: Any) -> PostgresTarget:
    """Return a target on a stand-in server."""
    server = SimpleNamespace(
        config=SimpleNamespace(socket_dir=Path('/run/pg'), datadir=Path('/data')),
        **changes,
    )
    return PostgresTarget(server, database='opus_x', cold_start_limit=10)  # type: ignore[arg-type]


def test_the_configuration_names_the_brand_socket_and_database() -> None:
    """The import connects through the socket directory as the harness's account."""
    section = _target().database_section()
    assert (section.brand, section.host, section.database, section.password) == (
        'PostgreSQL',
        '/run/pg',
        'opus_x',
        '',
    )


def test_the_suites_tools_reach_the_same_database() -> None:
    """The credentials the fixture scale and the clone use match the configuration."""
    credentials = _target().credentials()
    assert (credentials.brand, credentials.host, credentials.database) == (
        'PostgreSQL',
        '/run/pg',
        'opus_x',
    )


def _cold(cached: int) -> Any:
    """Return a cold restart that leaves `cached` pages cached."""
    residency = SimpleNamespace(files=3, pages=100, cached_pages=cached)
    return lambda: SimpleNamespace(before=residency, after=residency)


def test_a_cold_start_left_warm_fails() -> None:
    """A start that left more cached than the limit is refused."""
    with pytest.raises(ServerError, match='cached_pages_after_eviction 11, above the limit of 10'):
        _target(cold_restart=_cold(11)).cold_restart()


def _bench(target: PostgresTarget) -> PostgresImportBench:
    """Return a PostgreSQL bench on a stand-in target."""
    bench = object.__new__(PostgresImportBench)
    bench.target = target
    bench.scenario = SimpleNamespace(largest=None)  # type: ignore[assignment]
    return bench


def test_each_fresh_start_is_cold_and_recorded() -> None:
    """The restart's time and its cold-start figures are both in the run's details."""
    run: dict[str, Any] = {'details': {}}
    _bench(_target(cold_restart=_cold(0))).fresh_server(run, 'run')
    assert set(run['details']) == {'server_restarts', 'cold_starts'}
    assert run['details']['cold_starts']['run']['cached_pages_after_eviction'] == 0


def _connected(connection: _Connection) -> PostgresTarget:
    """Return a target whose every connection is `connection`."""
    target = _target()
    object.__setattr__(target, 'connect', lambda: connection)
    return target


def test_a_runs_rows_are_counted_in_the_postgresql_base_table() -> None:
    """The rows per bundle come from the base table, quoted for PostgreSQL."""
    connection = _Connection(
        {
            'pg_wal_lsn_diff': [(1000,)],
            'information_schema.TABLES': [(1,)],
            'GROUP BY bundle_id': [('A', 30), ('B', 10)],
        }
    )
    _counters, by_bundle = _bench(_connected(connection)).landed('dst')
    assert by_bundle == {'A': 30, 'B': 10}
    assert '"dst"."obs_general_rows"' in connection.statements[-1][0]


def test_the_counter_is_the_write_ahead_log_written(tmp_path: Path) -> None:
    """A run records how far the log advanced, and none of MySQL's counters."""
    positions = iter([(1000,), (1600,)])
    connection = _Connection(
        {
            'information_schema.TABLES': [(1,)],
            'GROUP BY bundle_id': [('A', 30)],
            'pg_total_relation_size': [(4096,)],
        }
    )
    target = _connected(connection)
    object.__setattr__(target.server, 'held_to_budget', lambda: SimpleNamespace(peak=9))
    bench = _bench(target)
    original = connection.execute

    def execute(statement: str, parameters: Any = None) -> _Connection:
        original(statement, parameters)
        if 'pg_wal_lsn_diff' in statement:
            connection._rows = [next(positions)]
        return connection

    connection.execute = execute  # type: ignore[method-assign]
    before = bench._status()
    monitor = SimpleNamespace(
        records=[InvocationRecord(name='validate', arguments=('--validate',), wall_s=1.0)],
        is_bundle_import=lambda arguments: False,
        summary=dict,
    )
    run: dict[str, Any] = {'metrics': {}, 'details': {}}
    bench._fill_run(run, monitor, 'dst', before, full=False, log_dir=tmp_path)  # type: ignore[arg-type]
    servers = {name: value for name, value in run['metrics'].items() if '.server.' in name}
    assert servers == {'import.server.wal_bytes': 600}


def test_a_schemas_bytes_are_its_relations() -> None:
    """The size is read from the server, for the schema named."""
    connection = _Connection({'pg_total_relation_size': [(4096,)]})
    assert _bench(_connected(connection)).schema_bytes('dst') == 4096
    assert connection.statements[-1][1] == ('dst',)


def test_the_scope_peak_is_the_postgresql_servers() -> None:
    """The peak is read from the PostgreSQL server's scope."""
    target = _target(held_to_budget=lambda: SimpleNamespace(peak=77))
    assert _bench(target).scope_peak() == 77


def test_a_bundle_without_rows_fails_the_postgresql_check() -> None:
    """A bundle the invocation left out of obs_general fails the run, by name."""
    connection = _Connection({'information_schema.TABLES': [(0,)], 'SELECT DISTINCT': [('A',)]})
    monitor = object.__new__(PostgresInvocationMonitor)
    monitor._connect = lambda: connection  # type: ignore[assignment,return-value]
    monitor._schema = 'dst'
    monitor.generation = None
    with pytest.raises(RunFailedError, match=r"has no row for \['B'\]"):
        monitor.check_bundles_landed(['A', 'B'])


def test_the_postgresql_check_reads_the_bundles_as_one_array() -> None:
    """The bundles are bound as one array parameter, the schema quoted for PostgreSQL."""
    connection = _Connection({'information_schema.TABLES': [(0,)], 'SELECT DISTINCT': [('A',)]})
    monitor = object.__new__(PostgresInvocationMonitor)
    monitor._connect = lambda: connection  # type: ignore[assignment,return-value]
    monitor._schema = 'dst'
    monitor.generation = None
    monitor.check_bundles_landed(['A'])
    statement, parameters = connection.statements[-1]
    assert ('"dst"."obs_general"' in statement, parameters) == (True, (['A'],))


def test_the_postgresql_monitor_spells_a_run_as_mysqls_does() -> None:
    """The monitor recognizes a bundle import the same way, from the side's spelling."""
    spelling = Spelling.from_help('--import --finalize --validate --drop-all-tables')
    monitor = PostgresInvocationMonitor(
        connect=lambda: _Connection({}),  # type: ignore[arg-type,return-value]
        server=None,
        schema='dst',
        spelling=spelling,
        expand=lambda groups: [],
        timing_file=None,
        excluded_pids=set,
    )
    assert monitor.is_bundle_import(['--import', 'A'])


def _mysql_bench(datadir: Path, *, scoped: bool) -> ImportBench:
    """Return a MySQL bench whose server's data directory is `datadir`."""
    bench = object.__new__(ImportBench)
    bench.server = SimpleNamespace(  # type: ignore[assignment]
        config=SimpleNamespace(datadir=datadir),
        memory_scope=scoped,
        held_to_budget=lambda: SimpleNamespace(peak=55),
    )
    return bench


def test_a_mysql_schemas_bytes_are_its_files(tmp_path: Path) -> None:
    """A MySQL schema's size is the sum of its directory's files."""
    (tmp_path / 'dst').mkdir()
    (tmp_path / 'dst' / 'a.ibd').write_bytes(b'x' * 300)
    (tmp_path / 'dst' / 'b.ibd').write_bytes(b'x' * 200)
    assert _mysql_bench(tmp_path, scoped=False).schema_bytes('dst') == 500


@pytest.mark.parametrize(('scoped', 'expected'), [(False, None), (True, 55)])
def test_a_mysql_scope_peak_is_read_only_from_a_scope(scoped: bool, expected: int | None) -> None:
    """A MySQL server not held to a scope has no peak to record."""
    assert _mysql_bench(Path(), scoped=scoped).scope_peak() == expected


def test_the_mysql_import_configuration_is_unchanged() -> None:
    """A MySQL run's configuration names the MySQL section, as before the brand existed."""
    assert _mysql_bench(Path(), scoped=False).database_section() is opus_config_file.MYSQL_SECTION


def test_the_mysql_drop_still_goes_through_the_module_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MySQL drop is `benchmarks.bench_server.drop_schema`, as before."""
    dropped: list[str] = []
    monkeypatch.setattr(bench_import, 'drop_schema', lambda server, schema: dropped.append(schema))
    _mysql_bench(Path(), scoped=False).drop('dst')
    assert dropped == ['dst']


class _Mysql:
    """A MySQL server that runs, in its scope or outside it."""

    def __init__(self, *, scoped: bool, in_scope: bool = False) -> None:
        """Record whether the command asks for the scope and whether the server is in it."""
        self.memory_scope = scoped
        self.in_scope = in_scope
        self.events: list[str] = []

    @contextlib.contextmanager
    def running(self) -> Iterator[_Mysql]:
        """Record the use of the running server."""
        self.events.append('running')
        yield self

    def held_to_budget(self) -> SimpleNamespace:
        """Refuse a server outside its scope, as the harness's does."""
        if not self.in_scope:
            raise ServerError('mysqld runs outside its scope: start it with bench_server start')
        return SimpleNamespace(memory_max=100)

    def restart(self) -> None:
        """Record a restart, which the command must never ask for."""
        self.events.append('restart')

    def pid(self) -> int:
        """Run."""
        return 1


def test_a_scoped_mysql_command_refuses_a_server_outside_its_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server is refused with the scope's message, and nothing restarts it."""
    monkeypatch.setattr(import_postgresql, 'require_no_other_postmaster', lambda own: None)
    mysql = _Mysql(scoped=True)
    with pytest.raises(ServerError, match='start it with'):
        import_postgresql.hold_import_server(mysql, None)  # type: ignore[arg-type]
    assert mysql.events == ['running']


def test_a_scoped_mysql_command_takes_a_server_in_its_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server already in its scope is used as it runs."""
    monkeypatch.setattr(import_postgresql, 'require_no_other_postmaster', lambda own: None)
    mysql = _Mysql(scoped=True, in_scope=True)
    with import_postgresql.hold_import_server(mysql, None):  # type: ignore[arg-type]
        pass
    assert mysql.events == ['running']


def test_an_unscoped_mysql_command_leaves_the_server_as_it_runs() -> None:
    """Without the scope nothing is checked or restarted before the runs."""
    mysql = _Mysql(scoped=False)
    with import_postgresql.hold_import_server(mysql, None):  # type: ignore[arg-type]
        pass
    assert mysql.events == ['running']


def test_a_postgresql_session_refuses_a_running_mysql_server() -> None:
    """As ``bench_web --brand postgresql`` does: a second server is no condition to time in."""
    with pytest.raises(ServerError, match='the owned MySQL server is running'):
        _target().hold(_Mysql(scoped=False))  # type: ignore[arg-type]


def test_a_postgresql_session_records_no_mysql_fact(monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment holds the server's facts, the database and what is not recorded."""
    monkeypatch.setattr(import_postgresql, 'postgres_environment', lambda server: {})
    facts = import_postgresql.import_server_facts(_Mysql(scoped=False), _target())  # type: ignore[arg-type]
    assert set(facts) == {'database', 'not_recorded'}
