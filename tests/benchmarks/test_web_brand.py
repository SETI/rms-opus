"""A web run's brand: what it refuses, and what a run on PostgreSQL does in MySQL's place.

The servers are stand-ins that record what they were asked to do, so a run's resets and
records are checked without starting any of them.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from benchmarks import bench_web, brand_copy, pg_server, results, web_command, web_postgresql
from benchmarks.app_servers import ServerError
from benchmarks.bench_server import GIB, SERVER_TOML
from benchmarks.bench_web import WebBench
from benchmarks.memory_scope import ScopeMemory
from benchmarks.results import make_label
from benchmarks.web_postgresql import PostgresWeb
from benchmarks.web_requests import WebRunError
from tests.benchmarks.conftest import verified_copy

#: A command line every test's starts from: a MySQL run of the test scale.
_BASE = [
    '--scale',
    'test',
    '--side',
    'before',
    '--pr',
    'PR-x',
    '--session',
    'a',
    '--python',
    'python',
    '--repo-root',
    '.',
]


def _refusals(*extra: str) -> list[str]:
    """Return what a command line's brand refuses."""
    return web_command.brand_refusals(bench_web._parse_arguments([*_BASE, *extra]))


def test_a_mysql_run_refuses_nothing_it_did_before() -> None:
    """Its options are those it always had, the memory scope added."""
    assert _refusals('--promotion-carts', '10', '--app-cold-only', '--memory-scope') == []
    assert bench_web._parse_arguments(_BASE).brand == 'mysql'


def test_a_mysql_run_refuses_a_postgresql_database() -> None:
    """It serves a schema of the MySQL server, which ``--schema`` names."""
    assert _refusals('--database', 'opus_probe') == [
        '--database names a PostgreSQL database; a MySQL run serves --schema'
    ]
    assert _refusals('--copy', '/dump') == ['--copy names the dump directory of a PostgreSQL copy']


def test_a_postgresql_run_needs_the_database_an_import_built_its_schema_in() -> None:
    """Without --copy it serves a schema an import built, from the database it names."""
    assert _refusals('--brand', 'postgresql', '--database', 'opus_x') == []
    assert _refusals('--brand', 'postgresql') == [
        '--brand postgresql serves a schema an import built in the database --database '
        'names, or with --copy DIR a copy whose dump directory holds its verification by '
        'python -m benchmarks.brand_copy verify: give --database NAME'
    ]


def test_a_postgresql_run_refuses_the_steps_only_mysql_has() -> None:
    """Each refusal says why, and none is dropped silently."""
    refused = _refusals(
        '--brand',
        'postgresql',
        '--copy',
        '/dump',
        '--promotion-carts',
        '10',
        '--app-cold-only',
        '--memory-scope',
    )
    assert [line.split(' ', 1)[0] for line in refused] == [
        '--promotion-carts',
        '--app-cold-only',
        '--memory-scope',
    ]
    assert 'MySQL alone' in refused[0]
    assert _refusals('--brand', 'postgresql', '--database', 'opus_port_r5', '--copy', '/d') == []


def _second_server_file(tmp_path: Path) -> Path:
    """Write a server file naming a second PostgreSQL installation, under ``~``."""
    path = tmp_path / 'pg16.toml'
    path.write_text(
        '[mysql]\nbasedir = "~/mysql"\nlibrary_dir = ""\ndata_root = "~/my"\n'
        'memory_budget_gb = 2\nio_capacity = 200\n'
        '[postgresql]\nbasedir = "~/pgsql16"\ndata_root = "~/pg16"\n'
        'scope_unit = "opus-bench-pg16"\nlibrary_dir = "~/llvm"\n'
        '[memcached]\nbinary = "memcached"\n'
    )
    return path


def test_a_run_reads_the_postgresql_server_from_server_toml_by_default() -> None:
    """Without ``--server-file`` the harness's one PostgreSQL server is served."""
    assert bench_web._parse_arguments(_BASE).server_file == SERVER_TOML


def test_a_postgresql_run_serves_the_server_its_server_file_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The copy, the scope, the libraries and the application's host are that server's."""
    monkeypatch.setenv('HOME', str(tmp_path))
    _second_server_file(tmp_path)
    read: list[tuple[Path, str]] = []

    def read_verified_copy(directory: Path, database: str) -> brand_copy.VerifiedCopy:
        read.append((directory, database))
        return verified_copy('bench_x', database=database)

    monkeypatch.setattr(web_command, 'read_verified_copy', read_verified_copy)
    args = bench_web._parse_arguments(
        [
            *_BASE,
            '--brand',
            'postgresql',
            '--database',
            'opus_x',
            '--copy',
            str(tmp_path / 'dump'),
            '--server-file',
            '~/pg16.toml',
        ]
    )
    assert args.server_file == tmp_path / 'pg16.toml'
    web = web_command.postgres_web(args, 'bench_x')
    assert read == [(tmp_path / 'dump', 'opus_x')]
    assert web.verified is not None
    assert web.verified.source_schema == 'bench_x'
    config = web.server.config
    root = tmp_path.resolve()
    assert (config.basedir, config.data_root) == (root / 'pgsql16', root / 'pg16')
    assert (config.scope_unit, config.library_dir) == ('opus-bench-pg16', root / 'llvm')
    assert config.memory_budget_bytes == 2 * GIB
    assert (web.database, web.schema) == ('opus_x', 'bench_x')
    assert web.database_section().host == str(root / 'pg16')


@pytest.mark.parametrize(('memory_scope', 'checked'), [(True, [None]), (False, [])])
def test_a_mysql_run_in_its_scope_refuses_every_postgresql_server(
    monkeypatch: pytest.MonkeyPatch, memory_scope: bool, checked: list[None]
) -> None:
    """No server is its own, so none may run beside it, whichever file names it."""
    own: list[Path | None] = []
    monkeypatch.setattr(web_postgresql, 'require_no_other_postmaster', own.append)
    stack = contextlib.ExitStack()
    monkeypatch.setattr(web_command, 'hold_server', lambda *_args, **_kwargs: stack)
    mysql = SimpleNamespace(memory_scope=memory_scope)
    held = web_command.hold_served_server(mysql, None, app_cold_only=False)  # type: ignore[arg-type]
    assert held is stack
    assert own == checked


def test_a_postgresql_run_serves_the_schema_its_mysql_import_built(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The copy has the name of the schema it is a copy of."""
    monkeypatch.setattr(web_command, 'RESULTS_DIR', tmp_path)
    monkeypatch.setenv('PDS_DROPBOX_ROOT', '/holdings-root')
    mysql = make_label(pr='PR-x', side='before', scale='test', session='a', date='2026-12-18')
    (tmp_path / mysql.file_name).write_text(
        json.dumps({'environment': {'schema': 'bench_test_before_a'}, 'runs': []})
    )
    monkeypatch.setattr(web_command, 'load_result', lambda path: json.loads(path.read_text()))
    label = make_label(
        pr='PR-x', side='before', scale='test', session='a', date='2026-12-18', brand='postgresql'
    )
    schema, _ = web_command.side_schema(label, None)
    assert schema == 'bench_test_before_a'


@pytest.mark.parametrize(
    ('environment', 'expected'),
    [
        ({'schema': 'bench_test_before_a_clone'}, 'bench_test_before_a_clone'),
        ({'served_schema': 'bench_test_before_a_1'}, None),
    ],
)
def test_a_postgresql_run_serves_only_a_schema_an_import_recorded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    environment: dict[str, str],
    expected: str | None,
) -> None:
    """A reused schema is the import's; a file of web runs alone names none, and is refused.

    No PostgreSQL result file exists, and none is looked for: the schema comes from the
    label's MySQL file or from ``--schema``, never from a generated name.
    """
    monkeypatch.setattr(web_command, 'RESULTS_DIR', tmp_path)
    monkeypatch.setenv('PDS_DROPBOX_ROOT', '/holdings-root')
    mysql = make_label(pr='PR-x', side='before', scale='test', session='a', date='2026-12-18')
    (tmp_path / mysql.file_name).write_text(json.dumps({'environment': environment, 'runs': []}))
    monkeypatch.setattr(web_command, 'load_result', lambda path: json.loads(path.read_text()))
    label = make_label(
        pr='PR-x', side='before', scale='test', session='a', date='2026-12-18', brand='postgresql'
    )
    if expected is None:
        with pytest.raises(WebRunError, match=r'records no import.*--schema'):
            web_command.side_schema(label, None)
    else:
        assert web_command.side_schema(label, None)[0] == expected
    assert web_command.side_schema(label, 'named')[0] == 'named'
    assert sorted(path.name for path in tmp_path.iterdir()) == [mysql.file_name]


class _Postgres:
    """A stand-in for `benchmarks.web_postgresql.PostgresWeb` recording what it is asked.

    It serves a copy, whose saved rows are a placeholder, unless `copy` is false.
    """

    def __init__(self, calls: list[str], state: str | None = 'ready', *, copy: bool = True) -> None:
        self.calls = calls
        self.state = state
        self.saved: object | None = object() if copy else None
        self.taken: dict[str, dict[str, int]] = {}

    def connect(self) -> object:
        self.calls.append('postgres.connect')
        return object()

    def reset_search_tables(self, _connection: object) -> None:
        self.calls.append('postgres.reset_search_tables')

    def cold_restart(self, prefix: str) -> dict[str, int]:
        self.calls.append(f'postgres.cold_restart {prefix}')
        self.taken[prefix] = {'cached_pages_after_eviction': 0}
        return self.taken[prefix]

    def take_cold_starts(self) -> dict[str, dict[str, int]]:
        taken, self.taken = self.taken, {}
        return taken

    def restamp_version(self, _connection: object, version: int) -> str | None:
        self.calls.append(f'postgres.restamp_version {version}')
        return self.state


class _Recorder:
    """Records each method called of it as ``<name>.<method>``."""

    def __init__(self, name: str, calls: list[str]) -> None:
        self.name = name
        self.calls = calls

    def __getattr__(self, method: str) -> Any:
        def record(*_args: Any, **_kwargs: Any) -> None:
            self.calls.append(f'{self.name}.{method}')

        return record


def _bench(
    calls: list[str],
    peaks: list[int] | None = None,
    state: str | None = 'ready',
    *,
    copy: bool = True,
) -> Any:
    """Return a WebBench on a stand-in PostgreSQL schema, its scope reading `peaks` in turn.

    The schema is a copy, or with `copy` false one an import built.
    """
    bench = object.__new__(WebBench)
    bench.cold_states = ('db-cold', 'app-cold')
    bench.warm_states = frozenset()
    bench.server = _Recorder('mysql', calls)  # type: ignore[assignment]
    bench.gunicorn = _Recorder('gunicorn', calls)  # type: ignore[assignment]
    bench.gunicorn.served = lambda: []  # type: ignore[method-assign]
    bench.gunicorn.base_url = 'http://127.0.0.1:8000'  # type: ignore[misc]
    bench.memcached = _Recorder('memcached', calls)  # type: ignore[assignment]
    bench.side = SimpleNamespace(schema_version=lambda: 7)  # type: ignore[assignment]
    bench.schema = 'bench_x'
    bench._connection = None
    bench.postgres = _Postgres(calls, state, copy=copy)  # type: ignore[assignment]
    readings = iter(peaks or [])

    def read() -> ScopeMemory:
        calls.append('scope')
        return ScopeMemory('/s.scope', 4 * GIB, 0, 0, next(readings))

    bench.scope_reader = read if peaks is not None else None
    bench.scope = None
    return bench


def test_a_postgresql_reset_truncates_and_restarts_cold() -> None:
    """The harness empties the search tables; the restart is the checked cold one."""
    calls: list[str] = []
    bench = _bench(calls)
    bench.reset('db-cold', prefix='web.db-cold.landing')
    assert calls == [
        'postgres.connect',
        'postgres.reset_search_tables',
        'gunicorn.stop',
        'postgres.cold_restart web.db-cold.landing',
        'gunicorn.start',
        'memcached.restart',
    ]


def test_a_reset_of_a_schema_an_import_built_is_the_sides_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As on MySQL, the side's opus_import empties the search tables; the harness does not."""
    calls: list[str] = []
    monkeypatch.setattr(
        bench_web, 'reset_search_tables', lambda *_args: calls.append('side.reset_search_tables')
    )
    bench = _bench(calls, copy=False)
    bench.spelling = SimpleNamespace()
    bench.env = {}
    bench.errors_log = Path('ERRORS.log')
    bench.reset('db-cold', prefix='web.db-cold.landing')
    assert calls == [
        'side.reset_search_tables',
        'gunicorn.stop',
        'postgres.cold_restart web.db-cold.landing',
        'gunicorn.start',
        'memcached.restart',
    ]


def test_a_postgresql_app_cold_reset_leaves_the_server_running() -> None:
    """Only the db-cold pass restarts a database server."""
    calls: list[str] = []
    _bench(calls).reset('app-cold', prefix='web.app-cold.landing')
    assert not any('restart' in call and 'memcached' not in call for call in calls)


def test_the_runs_first_restart_starts_the_scope_reading() -> None:
    """Before it, the scope holds what the server did before the run, which is not read."""
    calls: list[str] = []
    bench = _bench(calls, peaks=[1])
    bench.restart_database('web.db-cold.landing')
    assert calls == ['postgres.cold_restart web.db-cold.landing', 'scope']
    assert bench.scope.peak == 1


def test_a_later_restart_reads_the_scope_before_and_after() -> None:
    """A restart makes a new scope, so the old one's peak is read just before it."""
    calls: list[str] = []
    bench = _bench(calls, peaks=[1, 2])
    bench.scope = SimpleNamespace(add=lambda memory: calls.append(f'add {memory.peak}'))
    bench.restart_database('web.db-cold.landing')
    assert calls == [
        'scope',
        'add 1',
        'postgres.cold_restart web.db-cold.landing',
        'scope',
        'add 2',
    ]


def _landing_run(bench: Any) -> dict[str, Any]:
    """Make one run of one scenario on a stand-in bench."""
    bench.config = SimpleNamespace(scenarios=[SimpleNamespace(name='landing')], concurrency=None)
    bench.promotion_source = None

    def run_scenario(state: str, *_args: Any) -> list[Any]:
        bench._cache_gets += 1
        return []

    bench.run_scenario = run_scenario
    bench.warm_up = lambda issued: {'rounds': 0}
    result: dict[str, Any] = bench.one_run()
    return result


def test_a_run_records_its_scopes_peak_and_its_cold_starts() -> None:
    """Read after its restart and at its end, beside what a MySQL run records there."""
    calls: list[str] = []
    run = _landing_run(_bench(calls, peaks=[9, 4]))
    assert run['details']['memory_scope'] == {
        'memory_max_bytes': 4 * GIB,
        'peak_bytes': 9,
        'since': 'first_restart',
    }
    assert run['details']['cold_start'] == {
        'web.db-cold.landing': {'cached_pages_after_eviction': 0}
    }
    assert calls.count('scope') == 2
    assert 'mysql.restart' not in calls


def test_a_run_that_never_restarts_records_the_scope_since_the_server_started() -> None:
    """Its peak is read when it starts too, and says what it covers."""
    calls: list[str] = []
    bench = _bench(calls, peaks=[7, 3])
    bench.cold_states = ('app-cold',)
    run = _landing_run(bench)
    assert run['details']['memory_scope'] == {
        'memory_max_bytes': 4 * GIB,
        'peak_bytes': 7,
        'since': 'server_start',
    }


def test_a_ready_copy_is_stamped_with_the_sides_version() -> None:
    """As the MySQL schema is."""
    calls: list[str] = []
    assert _bench(calls).stamp_schema_version() == 7
    assert 'postgres.restamp_version 7' in calls


@pytest.mark.parametrize(
    ('state', 'message'),
    [(None, 'has no schema_version row'), ('importing', "is 'importing', not 'ready'")],
    ids=['no-row', 'not-ready'],
)
def test_a_copy_no_side_would_serve_is_refused(state: str | None, message: str) -> None:
    """The application would answer every request 503."""
    with pytest.raises(WebRunError, match=message):
        _bench([], state=state).stamp_schema_version()


def test_a_postgresql_scenario_records_no_mysql_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its table count, worker memory and cache figures are recorded as MySQL's are."""
    statements: list[str] = []

    def query(_connection: object, statement: str, _parameters: object = ()) -> list[Any]:
        statements.append(statement)
        return [(3,)]

    monkeypatch.setattr(bench_web, 'query', query)
    calls: list[str] = []
    bench = _bench(calls)
    stats = {'cmd_get': '5', 'evictions': '0'}
    bench.memcached = SimpleNamespace(stats=lambda: stats)
    bench.gunicorn = SimpleNamespace(worker_pids=list)
    bench._cache_gets = 0
    before = bench._scenario_start()
    assert before == ({}, stats)
    run: dict[str, Any] = {'metrics': {}, 'details': {}}
    assert bench._scenario_end('web.db-cold.landing', run, before) == 0
    assert set(run['metrics']) == {
        'web.db-cold.landing.table_count',
        'web.db-cold.landing.worker_peak_rss_kb',
    }
    assert not any('performance_schema' in statement for statement in statements)
    assert 'top_statements' not in run['details']


def _real_bench(tmp_path: Path, database: str) -> WebBench:
    """Return a WebBench of one PostgreSQL label over stand-in servers, writing under `tmp_path`."""
    config = SimpleNamespace(server=SimpleNamespace(port=8123, workers=2, threads=2))
    postgres = PostgresWeb(
        SimpleNamespace(config=SimpleNamespace(socket_dir=tmp_path / 'pg')),  # type: ignore[arg-type]
        database=database,
        schema='bench_test_before_a_1',
        cold_start_limit=256,
        verified=verified_copy('bench_test_before_a_1', database=database),
    )
    return WebBench(
        server=SimpleNamespace(),  # type: ignore[arg-type]
        memcached=SimpleNamespace(location='127.0.0.1:11299'),  # type: ignore[arg-type]
        side=SimpleNamespace(python=Path('python'), repo_root=tmp_path),  # type: ignore[arg-type]
        spelling=SimpleNamespace(),  # type: ignore[arg-type]
        label=make_label(pr='PR-x', side='before', scale='test', session='a', brand='postgresql'),
        config=config,  # type: ignore[arg-type]
        schema='bench_test_before_a_1',
        holdings=(tmp_path / 'pds3', tmp_path / 'pds4'),
        postgres=postgres,
    )


def test_a_command_writes_its_configuration_only_when_told(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A second command of the label, refused the server, leaves the first's file alone.

    Building the bench writes nothing; the command writes the file under its hold.
    """
    monkeypatch.setattr(results, 'SCRATCH_DIR', tmp_path / 'scratch')
    first = _real_bench(tmp_path, 'opus_first')
    first.write_configuration()
    written = first.config_file.read_text()
    assert 'database = "opus_first"' in written
    second = _real_bench(tmp_path, 'opus_second')
    assert second.config_file == first.config_file
    assert first.config_file.read_text() == written
    second.write_configuration()
    assert 'database = "opus_second"' in first.config_file.read_text()


class _Copy:
    """A stand-in copy recording its saves and restores; a leftover may be refused."""

    def __init__(self, calls: list[str], leftover: str | None = None) -> None:
        self.calls = calls
        self.leftover = leftover
        self.saved_schema = 'bench_x_bench_web_saved'
        self.schema = 'bench_x'

    def drop_leftover(self, _connection: object) -> bool:
        self.calls.append('drop_leftover')
        if self.leftover is not None:
            raise ServerError(self.leftover)
        return False

    def save_rows(self, _connection: object) -> None:
        self.calls.append('save_rows')

    def restore_rows(self, _connection: object) -> None:
        self.calls.append('restore_rows')


def _copy_bench(calls: list[str], leftover: str | None = None) -> Any:
    """Return a stand-in bench whose PostgreSQL copy saves its rows in a `_Copy`."""
    return SimpleNamespace(
        postgres=SimpleNamespace(saved=_Copy(calls, leftover)), connection=object()
    )


@pytest.mark.parametrize(
    ('stop', 'raised'),
    [
        (lambda: (_ for _ in ()).throw(WebRunError('a request failed')), WebRunError),
        (lambda: (_ for _ in ()).throw(KeyboardInterrupt()), KeyboardInterrupt),
        (lambda: os.kill(os.getpid(), signal.SIGTERM), SystemExit),
        (lambda: os.kill(os.getpid(), signal.SIGHUP), SystemExit),
    ],
    ids=['failure', 'interrupt', 'sigterm', 'sighup'],
)
def test_the_rows_of_the_copy_are_put_back_however_the_runs_end(
    monkeypatch: pytest.MonkeyPatch, stop: Any, raised: type[BaseException]
) -> None:
    """A failed request, an interrupt or a termination signal still restores the copy.

    The process's own signal handlers are back in place afterwards.
    """
    calls: list[str] = []

    def runs(*_args: object) -> None:
        calls.append('make_runs')
        stop()

    monkeypatch.setattr(web_command, 'make_runs', runs)
    before = {number: signal.getsignal(number) for number in web_command.CLEANUP_SIGNALS}
    with pytest.raises(raised):
        web_command.make_runs_on_copy(_copy_bench(calls), {}, None, 1)  # type: ignore[arg-type]
    assert calls == ['drop_leftover', 'save_rows', 'make_runs', 'restore_rows']
    assert {number: signal.getsignal(number) for number in web_command.CLEANUP_SIGNALS} == before


def test_a_leftover_save_that_cannot_be_restored_stops_the_command_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing is saved over it and no run is made; the refusal says what to do."""
    calls: list[str] = []
    monkeypatch.setattr(web_command, 'make_runs', lambda *_args: calls.append('make_runs'))
    with pytest.raises(WebRunError, match='copy them'):
        web_command.make_runs_on_copy(
            _copy_bench(calls, leftover='copy them back, then drop it'),
            {},
            None,  # type: ignore[arg-type]
            1,
        )
    assert calls == ['drop_leftover']


@pytest.mark.parametrize('memory_scope', [False, True], ids=['unscoped', 'scoped'])
def test_a_mysql_run_records_its_web_measurement(
    monkeypatch: pytest.MonkeyPatch, memory_scope: bool
) -> None:
    """The scope's absence is recorded too, so the two kinds never share a file."""
    monkeypatch.setattr(
        web_command,
        'server_environment',
        lambda _server: {'brand': 'mysql', 'server_memory_budget_bytes': 24 * GIB},
    )
    server = SimpleNamespace(
        memory_scope=memory_scope, held_to_budget=lambda: SimpleNamespace(memory_max=24 * GIB)
    )
    bench = SimpleNamespace(postgres=None, schema='bench_s')
    facts = web_command.served_server_facts(bench, server)  # type: ignore[arg-type]
    assert facts['web_measurement'] == {
        'server_scope_memory_max_bytes': 24 * GIB if memory_scope else None,
        'served_schema': 'bench_s',
        'served_origin': None,
        'served_database': None,
        'copy': None,
        'server_memory_budget_bytes': 24 * GIB,
    }


def test_a_postgresql_run_records_its_copy_in_its_web_measurement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The copy's load, not only its name, is part of what the runs measured."""
    copy = {'database': 'opus', 'schema': 'bench_s', 'dump': 'd', 'finished': '20:00'}
    monkeypatch.setattr(
        pg_server,
        'server_environment',
        lambda _server: {
            'brand': 'postgresql',
            'server_scope_memory_max_bytes': 6 * GIB,
            'server_memory_budget_bytes': 6 * GIB,
        },
    )
    monkeypatch.setattr(web_command, 'schema_state', lambda _connection, _schema: {'tables': 1})
    postgres = SimpleNamespace(
        server=SimpleNamespace(),
        require_served_schema=lambda _connection: copy,
        environment=lambda found: {
            'copy': dict(found),
            'served_origin': 'copy',
            'served_database': 'opus',
            'served_schema': 'bench_s',
        },
    )
    bench = SimpleNamespace(postgres=postgres, connection=None, schema='bench_s')
    facts = web_command.served_server_facts(bench, SimpleNamespace())  # type: ignore[arg-type]
    assert facts['web_measurement'] == {
        'server_scope_memory_max_bytes': 6 * GIB,
        'served_schema': 'bench_s',
        'served_origin': 'copy',
        'served_database': 'opus',
        'copy': copy,
        'server_memory_budget_bytes': 6 * GIB,
    }
    assert facts['served_schema_state'] == {'tables': 1}


def test_memcached_that_fails_to_start_is_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A process started but never ready is stopped with the rest, as after any failure."""
    calls: list[str] = []
    monkeypatch.setattr(web_command, 'drop_promotion_source', lambda _bench: calls.append('drop'))

    def start() -> None:
        calls.append('start')
        raise ServerError('memcached did not answer')

    bench = SimpleNamespace(
        stamp_schema_version=lambda: calls.append('stamp'),
        memcached=SimpleNamespace(start=start, stop=lambda: calls.append('memcached stop')),
        gunicorn=SimpleNamespace(stop=lambda: calls.append('gunicorn stop')),
    )
    with pytest.raises(WebRunError, match='memcached did not answer'):
        web_command.make_runs(bench, {}, SimpleNamespace(), 1)  # type: ignore[arg-type]
    assert calls == ['stamp', 'start', 'gunicorn stop', 'memcached stop', 'drop']


def _postgres_args(tmp_path: Path, *extra: str) -> Any:
    """Return a PostgreSQL run's command line on a copy whose dump directory is under `tmp_path`."""
    return bench_web._parse_arguments(
        [*_BASE, '--brand', 'postgresql', '--copy', str(tmp_path / 'dump'), *extra]
    )


def test_a_server_file_that_cannot_be_read_is_named(tmp_path: Path) -> None:
    """The refusal names the file, not a traceback of the open."""
    args = _postgres_args(tmp_path, '--server-file', str(tmp_path / 'missing.toml'))
    with pytest.raises(ServerError, match=r'cannot read the server file .*missing\.toml'):
        web_command.postgres_web(args, 'bench_x')


@pytest.mark.parametrize(
    ('verified', 'refused'),
    [
        (None, 'holds no verification of database opus_probe'),
        ('bench_other', 'is of a copy of schema bench_other, not of bench_x, the schema served'),
    ],
    ids=['unverified', 'another-schema'],
)
def test_a_copy_without_a_clean_verification_of_the_schema_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, verified: str | None, refused: str
) -> None:
    """The runs serve only a copy that ``brand_copy verify`` found equal to its source."""

    def read_verified_copy(directory: Path, database: str) -> brand_copy.VerifiedCopy:
        if verified is None:
            raise brand_copy.CopyError(f'{directory} holds no verification of database {database}')
        return verified_copy(verified, database=database)

    monkeypatch.setattr(web_command, 'read_verified_copy', read_verified_copy)
    with pytest.raises(ServerError, match=refused):
        web_command.postgres_web(_postgres_args(tmp_path), 'bench_x')
