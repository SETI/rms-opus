"""Import runs into the PostgreSQL server: what the brand refuses, configures and records.

The servers and connections are stand-ins that record each statement and answer it from
a table, so nothing here needs a server.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar

import pytest

from benchmarks import bench_import, import_postgresql, monitor, opus_config_file
from benchmarks.app_servers import ServerError
from benchmarks.bench_import import ImportBench
from benchmarks.bench_server import GIB
from benchmarks.import_postgresql import (
    PostgresImportBench,
    PostgresInvocationMonitor,
    PostgresTarget,
    brand_refusals,
)
from benchmarks.monitor import InvocationRecord, RunFailedError
from benchmarks.pg_server import PORT
from benchmarks.sides import Spelling
from import_tests.tools import build_run, schema_copy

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
        (('--register-only',), '--register-only'),
        (('--workers-sweep', '1,2'), '--workers-sweep'),
        (('--reuse-schema', 'bench_x'), '--reuse-schema'),
        (('--reuse-schema', 'bench_x', '--clone'), '--reuse-schema'),
        (('--reuse-schema', 'bench_x', '--finalize-only'), '--reuse-schema'),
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
    # Each PG variable the process already had is put back when the test ends.
    for name in [name for name in os.environ if name.startswith('PG')]:
        monkeypatch.setenv(name, os.environ[name])
    import_postgresql.set_client_environment()
    assert ('PGHOST' in os.environ, os.environ['PGPORT']) == (False, str(PORT))


class _Process:
    """A process of a stand-in process table, which maps each pid to its children's."""

    table: ClassVar[dict[int, list[int]]] = {}

    def __init__(self, pid: int) -> None:
        """Stand for one process."""
        self.pid = pid

    def children(self, *, recursive: bool) -> list[_Process]:
        """Return its descendants, depth first."""
        assert recursive
        found = []
        for child in self.table.get(self.pid, []):
            found += [_Process(child), *_Process(child).children(recursive=True)]
        return found


def test_the_servers_processes_are_left_out_of_the_importers_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The postmaster is this process's child and its backends are its own: none is counted,
    nor is the peak resident set any of theirs."""
    importer, worker, postmaster, backend, checkpointer = 10, 11, 20, 21, 22
    monkeypatch.setattr(
        _Process,
        'table',
        {
            os.getpid(): [importer, postmaster],
            importer: [worker],
            postmaster: [backend, checkpointer],
        },
    )
    monkeypatch.setitem(sys.modules, 'psutil', SimpleNamespace(Process=_Process, Error=OSError))
    figures = {importer: 100, worker: 50, postmaster: 6000, backend: 7000, checkpointer: 8000}
    monkeypatch.setattr(
        monitor, 'read_kb', lambda path, key: figures[int(path.parent.name)] + (key == 'VmHWM')
    )
    sampler = monitor._MemorySampler(lambda: {postmaster})
    sampler._sample()
    assert (sampler.peak_tree_pss_kb, max(sampler._peak_hwm.values())) == (150, 101)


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
    """A MySQL server of a 24 GiB budget that runs, in its scope or outside it."""

    def __init__(self, *, scoped: bool, in_scope: bool = False, pool: int | None = None) -> None:
        """Record whether the command asks for the scope, whether the server is in it, and
        its buffer pool: by default the one a start by the command gives it."""
        self.memory_scope = scoped
        self.in_scope = in_scope
        self.config = SimpleNamespace(memory_budget_bytes=24 * GIB)
        self.pool = (15 if scoped else 18) * GIB if pool is None else pool
        self.events: list[str] = []

    def connect(self) -> _Connection:
        """Answer the buffer pool's size."""
        return _Connection({'innodb_buffer_pool_size': [(self.pool,)]})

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


@pytest.mark.parametrize(
    ('scoped', 'pool', 'start'),
    [(True, 18 * GIB, 'start --memory-scope'), (False, 15 * GIB, 'start`')],
    ids=['scoped-command-unscoped-pool', 'unscoped-command-scoped-pool'],
)
def test_a_mysql_server_whose_pool_a_restart_would_change_is_refused(
    scoped: bool, pool: int, start: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The environment is read before the runs' restarts, so it must hold the pool they give."""
    monkeypatch.setattr(import_postgresql, 'require_no_other_postmaster', lambda own: None)
    mysql = _Mysql(scoped=scoped, in_scope=True, pool=pool)
    with pytest.raises(ServerError, match=f'innodb_buffer_pool_size {pool}.*{start}'):
        import_postgresql.hold_import_server(mysql, None)  # type: ignore[arg-type]
    assert mysql.events == ['running']


def test_a_postgresql_session_refuses_a_running_mysql_server() -> None:
    """As ``bench_web --brand postgresql`` does: a second server is no condition to time in."""
    with pytest.raises(ServerError, match='the owned MySQL server is running'):
        _target().hold(_Mysql(scoped=False))  # type: ignore[arg-type]


def test_a_postgresql_session_records_no_mysql_fact(monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment holds the server's facts, the database, what is not recorded and
    the scope the imports were held to."""
    monkeypatch.setattr(
        import_postgresql,
        'postgres_environment',
        lambda server: {'server_scope_memory_max_bytes': 64},
    )
    facts = import_postgresql.import_server_facts(_Mysql(scoped=False), _target())  # type: ignore[arg-type]
    assert set(facts) == {
        'server_scope_memory_max_bytes',
        'database',
        'not_recorded',
        'import_measurement',
    }
    assert facts['import_measurement'] == {'server_scope_memory_max_bytes': 64}


@pytest.mark.parametrize(('scoped', 'limit'), [(False, None), (True, 100)])
def test_a_mysql_session_records_the_scope_its_imports_were_held_to(
    scoped: bool, limit: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Held to its scope or not, a MySQL import says which, so the two never share a file."""
    monkeypatch.setattr(import_postgresql, 'mysql_environment', lambda server: {})
    mysql = _Mysql(scoped=scoped, in_scope=True)
    facts = import_postgresql.import_server_facts(mysql, None)  # type: ignore[arg-type]
    assert facts['import_measurement'] == {'server_scope_memory_max_bytes': limit}


def test_the_clock_an_append_starts_by_is_read_to_the_second() -> None:
    """The registry records a start to the second, so the clock it is compared with is too."""
    second = datetime.datetime(2026, 12, 21, 12, 0, 0)
    connection = _Connection({"date_trunc('second', localtimestamp)": [(second, second)]})
    assert _bench(_connected(connection))._server_now() == (second, second)
    assert connection.statements == [
        (
            "SELECT date_trunc('second', localtimestamp), date_trunc('second', localtimestamp)",
            (),
        )
    ]


def test_an_append_begun_in_the_second_of_the_reading_is_its_reload() -> None:
    """A registered start equal to the clock read to the second is a reload's."""
    second = datetime.datetime(2026, 12, 21, 12, 0, 0)
    connection = _Connection(
        {
            'information_schema.TABLES': [(0,)],
            'information_schema.columns': [(0,)],
            'FROM "dst"."obs_general" WHERE': [(5,)],
            'import_bundle': [('done', second, 5)],
        }
    )
    bench = _bench(_connected(connection))
    assert bench._rows_written_since('dst', 'A', (second, second)) == (5, 0)


def test_the_wait_ends_once_the_registered_second_has_passed_whole() -> None:
    """The wait compares the clock to the second with the registered start."""
    connection = _Connection({'information_schema.tables': [(1,)], 'started_at': [(True,)]})
    _bench(_connected(connection))._wait_past_registered_start('dst', 'A')
    assert connection.statements[-1][0].startswith(
        "SELECT date_trunc('second', localtimestamp) > started_at::timestamp FROM "
    )


@pytest.mark.parametrize(
    ('name', 'refused'), [('d' * 63, False), ('d' * 64, True), ('é' * 32, True)]
)
def test_a_name_postgresql_would_cut_is_refused(name: str, refused: bool) -> None:
    """A name of more than 63 bytes would be cut to another's, so it is refused."""
    if refused:
        with pytest.raises(ServerError, match='cuts a name to 63 bytes'):
            import_postgresql.require_whole_names('schema', ['short', name])
    else:
        import_postgresql.require_whole_names('schema', ['short', name])


def test_a_database_name_postgresql_would_cut_is_refused_before_the_server_file() -> None:
    """The database is checked before anything is read or connected."""
    with pytest.raises(ServerError, match=r"database name \['d{64}'\]"):
        import_postgresql.postgres_target(Path('/nonexistent/server.toml'), 'd' * 64)


def _labeled(connection: _Connection | None, session: str = 's') -> PostgresImportBench:
    """Return a bench labeled at test scale, whose connections are `connection`.

    With no connection, connecting fails the test.
    """

    def refuse() -> Any:
        raise AssertionError('connected')

    target = _target()
    object.__setattr__(target, 'connect', refuse if connection is None else lambda: connection)
    bench = _bench(target)
    bench.label = SimpleNamespace(scale='test', side='after', session=session)  # type: ignore[assignment]
    return bench


def test_a_session_whose_schema_names_postgresql_would_cut_is_refused_unconnected() -> None:
    """The longest schema a run would make, an incremental one, is checked before anything."""
    session = 's' * (64 - len('bench_test_after__10_incremental'))
    connection = _Connection({'pg_namespace': []})
    _labeled(connection, session).check_session(range(1, 10))
    with pytest.raises(ServerError, match=rf'bench_test_after_{session}_10_incremental'):
        _labeled(None, session).check_session(range(1, 11))


def test_a_session_names_every_schema_its_runs_may_drop() -> None:
    """The warm-up and each index's schemas, with each suffix, are looked for."""
    connection = _Connection({'pg_namespace': []})
    _labeled(connection).check_session(range(2, 4))
    assert connection.statements[-1][1] == (
        [
            'bench_test_after_s_warmup',
            *(
                f'bench_test_after_s_{index}{suffix}'
                for index in (2, 3)
                for suffix in ('', '_largest', '_incremental')
            ),
        ],
    )


_RECORD = '{"dump": "abc", "finished": "2026-12-20T10:00:00+00:00"}'


@pytest.mark.parametrize('comment', [_RECORD])
def test_a_schema_holding_a_copy_is_never_dropped(
    comment: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy keeps the MySQL schema's name; its completion record keeps it from the drop."""
    dropped: list[str] = []
    monkeypatch.setattr(
        build_run,
        'drop_schema',
        lambda credentials, schema: dropped.append(schema),
    )
    bench = _labeled(_Connection({'pg_namespace': [('bench_test_after_s_1', comment)]}))
    with pytest.raises(ServerError, match='holds a copy that brand_copy loaded') as refused:
        bench.drop('bench_test_after_s_1')
    assert 'import into another database, or drop the copy deliberately' in str(refused.value)
    assert dropped == []
    with pytest.raises(ServerError, match='holds a copy'):
        bench.check_session(range(1, 2))


def test_a_copy_is_never_copied_over(monkeypatch: pytest.MonkeyPatch) -> None:
    """The clone drops its target first, so a target holding a copy is refused."""
    cloned: list[str] = []
    monkeypatch.setattr(
        schema_copy,
        'clone_schema',
        lambda credentials, source, target: cloned.append(target),
    )
    bench = _labeled(_Connection({'pg_namespace': [('dst', _RECORD)]}))
    with pytest.raises(ServerError, match='schema dst of database opus_x holds a copy'):
        bench.clone('src', 'dst')
    assert cloned == []


@pytest.mark.parametrize('comment', [None, 'made by hand', '{"finished": "x"}'])
def test_a_schema_without_a_completion_record_is_dropped(
    comment: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any other schema of the name is dropped, as a run's own leftover is."""
    dropped: list[str] = []
    monkeypatch.setattr(
        build_run,
        'drop_schema',
        lambda credentials, schema: dropped.append(schema),
    )
    bench = _labeled(_Connection({'pg_namespace': [('dst', comment)]}))
    bench.drop('dst')
    assert dropped == ['dst']


def test_a_mysql_session_checks_nothing() -> None:
    """MySQL's bench refuses nothing and connects to nothing for the check."""
    _mysql_bench(Path(), scoped=False).check_session(range(1, 100))
