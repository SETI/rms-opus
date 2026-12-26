"""The schema a web run on PostgreSQL serves, over stand-in connections.

Its admission when an import built it, the physical state read of it, and the rows a
command on a copy saves and puts back.
"""

from __future__ import annotations

import re
from typing import Any

import psycopg
import pytest

from benchmarks import web_pg_served
from benchmarks.app_servers import ServerError
from benchmarks.web_pg_served import SavedRows
from tests.benchmarks.conftest import connect_rules

#: The schema the tests serve, and the one a copy's rows are saved into.
SCHEMA = 'bench_test_before_a_1'
SAVED = f'{SCHEMA}_bench_web_saved'


def _saved() -> SavedRows:
    """Return the saved rows of a copy `SCHEMA` of ``opus_probe``."""
    return SavedRows(database='opus_probe', schema=SCHEMA)


#: What a schema an import finished holds: no completion record, one ``ready`` row.
_IMPORT_BUILT: list[tuple[str, list[tuple[Any, ...]]]] = [
    ('COUNT(*) FROM pg_namespace', [(1,)]),
    ("obj_description(oid, 'pg_namespace')", [(None,)]),
    ('information_schema.tables', [(1,)]),
    ('SELECT state', [('ready',)]),
]


def _admitted(*changed: tuple[str, list[tuple[Any, ...]]]) -> Any:
    """Return a connection to a schema an import finished, with some answers changed."""
    return connect_rules([*changed, *_IMPORT_BUILT])


def test_a_schema_an_import_finished_is_admitted_without_a_write() -> None:
    """Its one version row is ``ready``, and it holds no copy's record."""
    connection = _admitted()
    web_pg_served.require_import_built(connection, database='opus_x', schema=SCHEMA)
    assert not any(
        statement.split()[0] in {'UPDATE', 'INSERT', 'DELETE', 'TRUNCATE', 'ANALYZE', 'VACUUM'}
        for statement in connection.statements
    )


@pytest.mark.parametrize(
    ('changed', 'refused'),
    [
        (('COUNT(*) FROM pg_namespace', [(0,)]), 'database opus_x holds no schema '),
        (
            ("obj_description(oid, 'pg_namespace')", [('{"dump": "a", "layout": "application"}',)]),
            'holds a copy that brand_copy loaded, not a schema an import built: serve it with '
            '--copy DIR',
        ),
        (('information_schema.tables', [(0,)]), 'has no schema_version row'),
        (('SELECT state', []), 'has no schema_version row'),
        (('SELECT state', [('ready',), ('ready',)]), 'has 2 schema_version rows'),
        (('SELECT state', [('importing',)]), "is 'importing', not 'ready': its import has not"),
    ],
    ids=['no-schema', 'a-copy', 'no-version-table', 'no-version-row', 'two-rows', 'unfinished'],
)
def test_a_schema_that_is_not_a_finished_import_is_refused(
    changed: tuple[str, list[tuple[Any, ...]]], refused: str
) -> None:
    """Only an import that finished leaves one ``ready`` row; a copy is served with --copy."""
    with pytest.raises(ServerError, match=refused):
        web_pg_served.require_import_built(_admitted(changed), database='opus_x', schema=SCHEMA)


def test_the_schema_state_is_read_from_the_catalog_alone() -> None:
    """One statement over the catalog and the statistics views, its sums named."""
    connection = connect_rules(
        [('FROM pg_class', [(3, 8192, 4096, 16384, 1000.0, 10, 4, 990, 12, 1, 0)])]
    )
    assert web_pg_served.schema_state(connection, SCHEMA) == {
        'tables': 3,
        'heap_bytes': 8192,
        'index_bytes': 4096,
        'total_bytes': 16384,
        'reltuples': 1000,
        'relpages': 10,
        'relallvisible': 4,
        'n_live_tup': 990,
        'n_dead_tup': 12,
        'tables_never_analyzed': 1,
        'tables_without_reltuples': 0,
        'all_visible_fraction': 0.4,
    }
    assert connection.statements == [web_pg_served.STATE_QUERY]
    assert connection.parameters == [[SCHEMA]]
    read = set(re.findall(r'(?:FROM|JOIN) (\w+)', web_pg_served.STATE_QUERY))
    assert read == {'pg_class', 'pg_namespace', 'pg_stat_all_tables'}


def test_a_schema_without_pages_has_no_all_visible_fraction() -> None:
    """Nothing to divide by: an empty schema, or one never vacuumed or analyzed."""
    connection = connect_rules([('FROM pg_class', [(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)])])
    assert web_pg_served.schema_state(connection, SCHEMA)['all_visible_fraction'] is None


def test_the_saved_schema_is_named_after_the_copy() -> None:
    """One saved schema per copy, so two copies of one database never share one."""
    assert _saved().saved_schema == SAVED


def test_a_copy_whose_saved_schema_would_be_cut_short_is_refused() -> None:
    """PostgreSQL would truncate the name, and two copies could then share it."""
    with pytest.raises(ServerError, match='longer than PostgreSQL keeps'):
        web_pg_served.saved_schema_name('x' * 50)


#: What the copy holds: every saved table but the cart, with one identity sequence.
_COPY_RULES: list[tuple[str, list[tuple[Any, ...]]]] = [
    (
        "table_type = 'BASE TABLE'",
        [('user_searches',), ('search_results',), ('django_session',), ('schema_version',)],
    ),
    ('pg_get_serial_sequence', [(f'"{SCHEMA}".user_searches_id_seq',), (None,)]),
]


def test_the_rows_are_saved_in_one_transaction_after_the_tables_are_made() -> None:
    """The mark's row is the transaction's last statement, so a mark means a whole save."""
    connection = connect_rules(_COPY_RULES)
    saved = _saved()
    assert saved.save_rows(connection) == [
        'user_searches',
        'search_results',
        'django_session',
        'schema_version',
    ]
    statements = connection.statements
    made_at = statements.index(f'CREATE SCHEMA "{SAVED}"')
    assert statements[made_at - 1 : made_at + 3] == [
        'BEGIN',
        f'CREATE SCHEMA "{SAVED}"',
        f'CREATE TABLE "{SAVED}"."bench_web_saved_mark" (id integer)',
        'COMMIT',
    ]
    begin = statements.index('BEGIN', made_at + 3)
    made = [statement for statement in statements[:begin] if statement.startswith('CREATE')]
    assert f'CREATE TABLE "{SAVED}"."cart" (LIKE "{SCHEMA}"."cart")' not in made
    assert f'CREATE TABLE "{SAVED}"."user_searches" (LIKE "{SCHEMA}"."user_searches")' in made
    inserted = statements[begin + 1 : statements.index('COMMIT', begin)]
    assert (
        inserted[0]
        == f'INSERT INTO "{SAVED}"."user_searches" SELECT * FROM "{SCHEMA}"."user_searches"'
    )
    assert inserted[-1] == f'INSERT INTO "{SAVED}"."bench_web_saved_mark" VALUES (1)'
    assert any(f'FROM "{SCHEMA}".user_searches_id_seq' in statement for statement in inserted)
    assert saved.restore_pending


def test_the_rows_are_put_back_atomically_then_the_saved_schema_is_dropped() -> None:
    """Emptied, refilled with their own ids, sequences set back, the mark emptied."""
    saved = _saved()
    saved.save_rows(connect_rules(_COPY_RULES))
    connection = connect_rules(_COPY_RULES)
    saved.restore_rows(connection)
    statements = connection.statements
    put_back = statements[statements.index('BEGIN') + 1 : statements.index('COMMIT')]
    assert put_back[0].startswith(f'TRUNCATE "{SCHEMA}"."user_searches", ')
    assert (
        f'INSERT INTO "{SCHEMA}"."django_session" OVERRIDING SYSTEM VALUE '
        f'SELECT * FROM "{SAVED}"."django_session"'
    ) in put_back
    assert put_back[-2].startswith('SELECT setval(')
    assert put_back[-1] == f'DELETE FROM "{SAVED}"."bench_web_saved_mark"'
    after = statements[statements.index('COMMIT') + 1 :]
    assert f'ANALYZE "{SCHEMA}"."user_searches"' in after
    assert after[-1] == f'DROP SCHEMA "{SAVED}" CASCADE'
    assert not saved.restore_pending


def test_a_saved_schema_without_its_mark_is_never_left() -> None:
    """The schema and its mark are made in one transaction, so a failure leaves neither."""
    saved = _saved()
    connection = connect_rules(_COPY_RULES, failing='bench_web_saved_mark" (id integer)')
    with pytest.raises(psycopg.Error):
        saved.save_rows(connection)
    assert connection.statements[-1] == 'ROLLBACK'
    nothing = connect_rules([])
    saved.restore_rows(nothing)
    assert nothing.statements == []


def test_a_failed_analyze_is_not_reported_as_rows_left_unrestored() -> None:
    """The rows are back once the transaction commits; only the statistics are missing."""
    saved = _saved()
    saved.save_rows(connect_rules(_COPY_RULES))
    connection = connect_rules(_COPY_RULES, failing='ANALYZE')
    with pytest.raises(ServerError) as failed:
        saved.restore_rows(connection)
    assert str(failed.value).startswith(f'the rows of schema {SCHEMA} were put back from schema')
    assert 'nothing left to put back' in str(failed.value)
    assert not saved.restore_pending


def test_rows_that_cannot_be_put_back_keep_the_saved_schema() -> None:
    """It holds the only copy of them; the message names it."""
    saved = _saved()
    saved.save_rows(connect_rules(_COPY_RULES))
    connection = connect_rules(_COPY_RULES, failing='OVERRIDING SYSTEM VALUE')
    with pytest.raises(ServerError, match=f'schema {SAVED} of database opus_probe is kept'):
        saved.restore_rows(connection)
    assert 'ROLLBACK' in connection.statements
    assert not any(statement.startswith('DROP') for statement in connection.statements)


def test_nothing_is_put_back_when_nothing_was_saved() -> None:
    """A command that failed before its save has no schema to drop."""
    connection = connect_rules([])
    _saved().restore_rows(connection)
    assert connection.statements == []


def test_no_saved_schema_is_nothing_to_drop() -> None:
    """The usual case: the last command on the copy finished."""
    connection = connect_rules([('pg_namespace', [(0,)])])
    assert not _saved().drop_leftover(connection)
    assert len(connection.statements) == 1


def test_a_schema_of_the_saved_name_the_harness_did_not_make_is_kept() -> None:
    """It is refused rather than dropped."""
    connection = connect_rules([('pg_namespace', [(1,)]), ('information_schema.tables', [(0,)])])
    with pytest.raises(ServerError, match='the harness did not make it'):
        _saved().drop_leftover(connection)
    assert not any(statement.startswith('DROP') for statement in connection.statements)


def test_rows_an_unfinished_command_saved_are_put_back_before_the_drop() -> None:
    """A mark row means the copy still holds that command's runs' rows."""
    connection = connect_rules(
        [
            ('pg_namespace', [(1,)]),
            ('table_name = %s', [(1,)]),
            ('bench_web_saved_mark"', [(1,)]),
            *_COPY_RULES,
        ]
    )
    assert _saved().drop_leftover(connection)
    statements = connection.statements
    assert statements.index('COMMIT') < statements.index(f'DROP SCHEMA "{SAVED}" CASCADE')


def test_a_saved_schema_with_an_empty_mark_is_dropped() -> None:
    """Its rows were put back; only the drop did not happen."""
    connection = connect_rules(
        [('pg_namespace', [(1,)]), ('table_name = %s', [(1,)]), ('bench_web_saved_mark"', [(0,)])]
    )
    assert not _saved().drop_leftover(connection)
    assert connection.statements[-1] == f'DROP SCHEMA "{SAVED}" CASCADE'
    assert 'BEGIN' not in connection.statements
