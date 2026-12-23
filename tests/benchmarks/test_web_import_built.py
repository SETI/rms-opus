"""A web run on a PostgreSQL schema an import built, served without ``--copy``.

The server and its connection are stand-ins: the connection records each statement and
answers it from rules (`tests.benchmarks.conftest.RecordingConnection`).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from benchmarks import bench_web, pg_server, web_command
from benchmarks.app_servers import ServerError
from benchmarks.bench_server import GIB
from benchmarks.results import make_label
from benchmarks.web_postgresql import PostgresWeb
from benchmarks.web_requests import WebRunError
from tests.benchmarks.conftest import connect_rules

#: The schema an import built, and the database it built it in.
SCHEMA = 'bench_test_after_p_1'
DATABASE = 'opus_import_x'

#: What the schema holds: no completion record, one ``ready`` row, and three tables.
_IMPORT_BUILT: list[tuple[str, list[tuple[Any, ...]]]] = [
    ('COUNT(*) FROM pg_namespace', [(1,)]),
    ("obj_description(oid, 'pg_namespace')", [(None,)]),
    ('information_schema.tables', [(1,)]),
    ('SELECT state', [('ready',)]),
    ('FROM pg_class', [(3, 8192, 4096, 16384, 1000.0, 10, 5, 990, 12, 0, 0)]),
]

#: The statements the harness never runs on a schema an import built.
_MAINTENANCE = ('ANALYZE', 'VACUUM', 'CLUSTER', 'REINDEX')


def _import_built() -> PostgresWeb:
    """Return a PostgresWeb serving `SCHEMA` of `DATABASE`, as an import built it."""
    server: Any = SimpleNamespace(config=SimpleNamespace(datadir=Path('/pg/data')))
    return PostgresWeb(
        server, database=DATABASE, schema=SCHEMA, cold_start_limit=256, verified=None
    )


def _arguments(*extra: str) -> Any:
    """Return a PostgreSQL run's command line, with `extra` after it."""
    return bench_web._parse_arguments(
        [
            *('--scale', 'test', '--side', 'after', '--pr', 'PR-x', '--session', 'a'),
            *('--python', 'python', '--repo-root', '.', '--brand', 'postgresql'),
            *extra,
        ]
    )


def test_without_copy_the_schema_served_is_one_an_import_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No verification is read, and nothing of the schema's rows is saved."""
    monkeypatch.setattr(web_command, 'load_postgres_config', lambda path: SimpleNamespace())
    monkeypatch.setattr(web_command, 'read_verified_copy', pytest.fail)
    web = web_command.postgres_web(_arguments('--database', DATABASE), SCHEMA)
    assert (web.database, web.schema, web.origin) == (DATABASE, SCHEMA, 'import')
    assert web.verified is None
    assert web.saved is None


def test_a_schema_an_import_built_keeps_a_name_too_long_to_save_beside() -> None:
    """Only a copy's rows are saved, so only a copy's saved schema's name is checked."""
    server: Any = SimpleNamespace()
    web = PostgresWeb(server, database=DATABASE, schema='x' * 60, cold_start_limit=1, verified=None)
    assert web.saved is None


def _write_result(directory: Path, brand: str, environment: dict[str, Any]) -> None:
    """Write the label's result file of a brand, holding only an environment."""
    label = make_label(
        pr='PR-x', side='after', scale='test', session='a', date='2026-12-23', brand=brand
    )
    (directory / label.file_name).write_text(json.dumps({'environment': environment, 'runs': []}))


@pytest.fixture
def results_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the result files at `tmp_path`, read as plain JSON."""
    monkeypatch.setattr(web_command, 'RESULTS_DIR', tmp_path)
    monkeypatch.setenv('PDS_DROPBOX_ROOT', '/holdings-root')
    monkeypatch.setattr(web_command, 'load_result', lambda path: json.loads(path.read_text()))
    return tmp_path


def _label() -> Any:
    """Return the PostgreSQL label the tests serve under."""
    return make_label(
        pr='PR-x', side='after', scale='test', session='a', date='2026-12-23', brand='postgresql'
    )


def test_the_schema_is_the_one_the_labels_postgresql_import_built(results_dir: Path) -> None:
    """The label's PostgreSQL result names it; the MySQL result is not read."""
    _write_result(results_dir, 'postgresql', {'schema': SCHEMA, 'database': DATABASE})
    _write_result(results_dir, 'mysql', {'schema': 'bench_test_after_m_1'})
    assert web_command.side_schema(_label(), None, import_database=DATABASE)[0] == SCHEMA


def test_an_import_into_another_database_is_refused(results_dir: Path) -> None:
    """The schema of that name in the database named would be another import's, or none."""
    _write_result(results_dir, 'postgresql', {'schema': SCHEMA, 'database': 'opus_other'})
    with pytest.raises(
        WebRunError, match=f'records an import into database opus_other, not {DATABASE}'
    ):
        web_command.side_schema(_label(), None, import_database=DATABASE)


def test_a_label_without_a_postgresql_import_is_refused(results_dir: Path) -> None:
    """A MySQL import of the label names a MySQL schema, which no PostgreSQL import built."""
    _write_result(results_dir, 'mysql', {'schema': 'bench_test_after_m_1'})
    with pytest.raises(WebRunError, match=r'_postgresql_a\.json does not exist'):
        web_command.side_schema(_label(), None, import_database=DATABASE)


def _served_facts(monkeypatch: pytest.MonkeyPatch, connection: Any) -> dict[str, Any]:
    """Return what a command records of the import-built schema it serves."""
    monkeypatch.setattr(
        pg_server,
        'server_environment',
        lambda _server: {
            'brand': 'postgresql',
            'server_scope_memory_max_bytes': 6 * GIB,
            'server_memory_budget_bytes': 6 * GIB,
        },
    )
    bench = SimpleNamespace(postgres=_import_built(), connection=connection, schema=SCHEMA)
    return web_command.served_server_facts(bench, SimpleNamespace())  # type: ignore[arg-type]


def test_a_run_records_the_schema_an_import_built_apart_from_any_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its origin is pinned with the schema, so a file never holds runs of both kinds."""
    facts = _served_facts(monkeypatch, connect_rules(_IMPORT_BUILT))
    assert facts['web_measurement'] == {
        'server_scope_memory_max_bytes': 6 * GIB,
        'served_schema': SCHEMA,
        'served_origin': 'import',
        'served_database': DATABASE,
        'copy': None,
        'server_memory_budget_bytes': 6 * GIB,
    }
    assert set(facts['replaced_steps']) == {'database_restart'}
    assert facts['served_schema_state']['n_dead_tup'] == 12
    assert facts['served_schema_state']['all_visible_fraction'] == 0.5


def test_the_harness_neither_writes_nor_maintains_the_schema_before_the_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It is served as the import and the server's own autovacuum left it."""
    connection = connect_rules(_IMPORT_BUILT)
    _served_facts(monkeypatch, connection)
    first_words = {statement.split()[0] for statement in connection.statements}
    assert first_words == {'SELECT'}
    assert not any(
        word in statement for statement in connection.statements for word in _MAINTENANCE
    )


def test_a_copy_named_without_copy_is_refused_before_anything_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal names the option that serves a copy."""
    connection = connect_rules(
        [("obj_description(oid, 'pg_namespace')", [('{"dump": "a"}',)]), *_IMPORT_BUILT]
    )
    with pytest.raises(ServerError, match='serve it with --copy DIR'):
        _served_facts(monkeypatch, connection)


@pytest.mark.parametrize(('copy', 'made'), [(False, 'make_runs'), (True, 'make_runs_on_copy')])
def test_only_a_copy_has_its_rows_saved_around_the_runs(
    monkeypatch: pytest.MonkeyPatch, copy: bool, made: str
) -> None:
    """A schema an import built keeps what the runs write, as a MySQL schema does."""
    calls: list[str] = []
    for name in ('make_runs', 'make_runs_on_copy'):
        monkeypatch.setattr(web_command, name, lambda *_args, name=name: calls.append(name))
    postgres = SimpleNamespace(saved=object() if copy else None)
    web_command.make_served_runs(SimpleNamespace(postgres=postgres), {}, None, 1)  # type: ignore[arg-type]
    assert calls == [made]
