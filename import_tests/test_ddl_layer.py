"""The PostgreSQL brand's tables, keys, swaps and view, on a real server, against the layout.

Every test is PostgreSQL's and runs on the brand the suite's credentials name
(`import_tests.tools.db_credentials`); on MySQL the module skips, since MySQL's tables
are checked by the rest of the suite. A run on PostgreSQL names this file alone.

What is checked is what a unit test against a stand-in cannot say. Every packaged table,
and a surface geometry body's, is created through the brand and keyed through the index
build's hooks, and the schema's catalog is then the one the layout's own statements
produce in a schema beside it, object for object: relations, columns, indexes,
constraints, sequences and their owners, enum types, the collation and the view. A swap
under a reader's open transaction and a writer's held lock waits, retries and leaves
every object under the name the layout gives it; the view is replaced under a reader and
dropped; an identity's next id is set; a table is analyzed; the finishing step leaves
every page of a table it settles all-visible; two connections creating one table at once
both succeed; several creating the view at once in a schema without it all succeed, as
do several connections opened at once on a schema that does not exist.

Every test works in schemas of its own, created by the connections it opens and dropped
on the way out.
"""

from __future__ import annotations

import functools
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pdslogger
import pytest

from import_tests.tools import fixture_layout
from opus_import import import_util, importdb, surface_geometry, table_swap
from opus_import.cli import _create_argument_parser
from opus_import.context import ImportContext
from opus_import.importdb.definition import TABLE_SCHEMA_DIR
from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.pg_layout.column_types import APPLICATION_TEXT_COLLATION
from opus_import.importdb.pg_layout.layout import table_layout, view_layout
from opus_import.importdb.pg_layout.schema_files import (
    described_table,
    described_view,
    packaged_mult_id_type,
)
from opus_import.importdb.pg_layout.statements import (
    create_statements,
    foreign_keys_statement,
    index_statement,
    view_statement,
)
from opus_import.steps import do_import_tables
from opus_import.table_keys import add_secondary_indexes, declared_keys, is_key_filtered_table

if TYPE_CHECKING:
    from collections.abc import Iterator

    from import_tests.tools.golden_io import DatabaseCredentials
    from opus_import.importdb.super import ImportDBSuper

psycopg = pytest.importorskip('psycopg')

#: The suffix of the schemas this module's tests create.
_CASE = 'ddl'

#: Packaged schema files that describe no table the import creates.
_NOT_IMPORT_TABLES = frozenset(
    {'django_session', 'internal_def_product_types', 'param_info_ranges'}
)

#: A surface geometry body's table, named as the import names a body's category.
_TARGET_TABLE = surface_geometry.target_category(
    import_util.table_name_for_sfc_target('S/2004 S 12')
)

#: A table whose name cuts its index and foreign key names, with an enum, an identity, a
#: string-searched key with an ``upper()`` twin, and a foreign key out to `_LOOKUP`.
_LONG = 'swap_table_with_a_name_long_enough_to_cut'
_LOOKUP = 'swap_lookup'
_SYNTHETIC: dict[str, list[dict[str, Any]]] = {
    _LOOKUP: [
        {'field_name': 'id', 'field_type': 'uint4', 'field_key': 'primary', 'field_notnull': True},
        {
            'field_name': 'name',
            'field_type': 'varchar50',
            'field_key': 'unique',
            'field_notnull': True,
        },
    ],
    _LONG: [
        {
            'field_name': 'id',
            'field_type': 'uint4',
            'field_autoincrement': True,
            'field_key': 'primary',
            'field_notnull': True,
        },
        {
            'field_name': 'state',
            'field_type': 'enum',
            'field_enum_options': "'new','done'",
            'field_default': 'new',
            'field_notnull': True,
        },
        {
            'field_name': 'title_long_enough_to_cut_its_index_names',
            'field_type': 'varchar50',
            'field_notnull': True,
            'field_key': True,
            'pi_form_type': 'STRING',
        },
        {
            'field_name': 'lookup_name',
            'field_type': 'varchar50',
            'field_notnull': True,
            'field_key': 'foreign',
            'field_key_foreign': [_LOOKUP, 'name'],
        },
    ],
}

#: How long a holder keeps its lock while a swap or the view waits for it, in seconds:
#: past one attempt's bound, so that the waiter retries.
_HELD_S = table_swap.SWAP_LOCK_WAIT_TIMEOUT_S + 1.5

#: How long the holders of `_holding` have, in all, to take their locks, in seconds.
_HOLD_WITHIN_S = 30.0

#: How many connections create the ``obs_general`` view at once.
_VIEW_CREATORS = 4

#: How many connections are opened at once on a schema that does not exist.
_SCHEMA_OPENERS = 6

#: How long a test waits for every creator to wait behind the lock it holds, in seconds.
_GATE_TIMEOUT_S = 30.0

#: How many rows the test of the finishing step writes: enough for several pages, and
#: fewer than the inserted rows after which autovacuum vacuums a table, at the server's
#: default ``autovacuum_vacuum_insert_threshold`` of 1000.
_SETTLED_ROWS = 600

#: How long a test waits for every older transaction of the database to end before a
#: vacuum, in seconds (`_wait_for_horizon`).
_HORIZON_TIMEOUT_S = 60.0

#: The query for how many other sessions of this database hold a snapshot or a
#: transaction that began no later than a transaction id, given twice.
_HELD_BACK_QUERY = (
    'SELECT count(*) FROM pg_stat_activity '
    'WHERE datname = current_database() AND pid <> pg_backend_pid() '
    'AND (age(backend_xmin) >= age(%s::xid) OR age(backend_xid) >= age(%s::xid))'
)

#: The query for how many connections to this database wait for a lock another holds.
_BLOCKED_QUERY = (
    'SELECT count(*) FROM pg_stat_activity '
    'WHERE datname = current_database() AND cardinality(pg_blocking_pids(pid)) > 0'
)

#: The catalog queries a schema is compared by, each with the schema's name as its
#: parameters; every row is text with the schema's name written as ``S``. A ``NOT NULL``
#: constraint, which PostgreSQL 18 and later record, is compared without its name: the
#: server names it from the table's name at creation and a rename leaves it.
_CATALOG_QUERIES = {
    'relations': (
        'SELECT c.relname, c.relkind, coalesce(c.reloptions, ARRAY[]::text[])::text '
        'FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s'
    ),
    'columns': (
        'SELECT c.relname, a.attnum, a.attname, format_type(a.atttypid, a.atttypmod), '
        "coalesce(cn.nspname || '.', '') || coalesce(co.collname, ''), a.attnotnull, "
        "a.attidentity, coalesce(pg_get_expr(d.adbin, d.adrelid), '') "
        'FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid '
        'JOIN pg_namespace n ON n.oid = c.relnamespace '
        'LEFT JOIN pg_collation co ON co.oid = a.attcollation AND a.attcollation <> 0 '
        'LEFT JOIN pg_namespace cn ON cn.oid = co.collnamespace '
        'LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum '
        "WHERE n.nspname = %s AND c.relkind IN ('r', 'v') AND a.attnum > 0 "
        'AND NOT a.attisdropped'
    ),
    'indexes': (
        'SELECT t.relname, i.relname, pg_get_indexdef(i.oid) FROM pg_index x '
        'JOIN pg_class i ON i.oid = x.indexrelid JOIN pg_class t ON t.oid = x.indrelid '
        'JOIN pg_namespace n ON n.oid = t.relnamespace WHERE n.nspname = %s'
    ),
    'constraints': (
        "SELECT t.relname, CASE c.contype WHEN 'n' THEN '' ELSE c.conname END, c.contype, "
        'pg_get_constraintdef(c.oid), c.convalidated '
        'FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid '
        'JOIN pg_namespace n ON n.oid = t.relnamespace WHERE n.nspname = %s'
    ),
    'sequences': (
        'SELECT s.relname, t.relname, a.attname, d.deptype FROM pg_depend d '
        "JOIN pg_class s ON s.oid = d.objid AND s.relkind = 'S' "
        'JOIN pg_class t ON t.oid = d.refobjid '
        'JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid '
        'JOIN pg_namespace n ON n.oid = s.relnamespace '
        "WHERE n.nspname = %s AND d.classid = 'pg_class'::regclass"
    ),
    'types': (
        "SELECT t.typname, t.typtype, coalesce(string_agg(e.enumlabel, ',' "
        "ORDER BY e.enumsortorder), '') FROM pg_type t "
        'JOIN pg_namespace n ON n.oid = t.typnamespace '
        'LEFT JOIN pg_enum e ON e.enumtypid = t.oid WHERE n.nspname = %s '
        'GROUP BY t.typname, t.typtype'
    ),
    'collations': (
        'SELECT c.collname, c.collprovider, c.collisdeterministic FROM pg_collation c '
        'JOIN pg_namespace n ON n.oid = c.collnamespace WHERE n.nspname = %s'
    ),
    'views': (
        'SELECT c.relname, pg_get_viewdef(c.oid) FROM pg_class c '
        "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s AND c.relkind = 'v'"
    ),
}


@functools.cache
def _logger() -> pdslogger.PdsLogger:
    """Return a quiet logger, created once: a `pdslogger.PdsLogger` name is one a process."""
    logger = pdslogger.PdsLogger('opus_import.import_tests.ddl_layer')
    logger.set_level(logging.CRITICAL)
    return logger


@pytest.fixture
def credentials(db_credentials: DatabaseCredentials) -> DatabaseCredentials:
    """Return the suite's credentials, skipping unless they name a PostgreSQL database."""
    if db_credentials.brand.upper() != 'POSTGRESQL':
        pytest.skip(f'PostgreSQL alone has these; the run is on {db_credentials.brand}')
    if not db_credentials.database:
        pytest.skip('The PostgreSQL credentials name no database to create a schema in')
    return db_credentials


def _connect(credentials: DatabaseCredentials, *, autocommit: bool = True) -> Any:
    """Open a psycopg connection outside the layer."""
    return psycopg.connect(
        host=credentials.host,
        dbname=credentials.database,
        user=credentials.user,
        password=credentials.password,
        autocommit=autocommit,
    )


def _admin(credentials: DatabaseCredentials, statement: str, params: Any = None) -> list[Any]:
    """Run one statement outside the layer, in a connection of its own, and return its rows."""
    with _connect(credentials) as conn, conn.cursor() as cur:
        cur.execute(statement, params)
        return list(cur.fetchall()) if cur.description else []


@pytest.fixture
def schemas(credentials: DatabaseCredentials) -> Iterator[tuple[str, str]]:
    """Yield the names of this test's schema and of the layout's beside it, both dropped.

    Yields:
        The schema the brand creates its tables in, and the one the layout's statements
        are run in.
    """
    names = (
        fixture_layout.schema_name(os.getpid(), _CASE),
        fixture_layout.schema_name(os.getpid(), f'{_CASE}_layout'),
    )
    for name in names:
        _admin(credentials, f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
    yield names
    for name in names:
        _admin(credentials, f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


@pytest.fixture
def db(credentials: DatabaseCredentials, schemas: tuple[str, str]) -> Iterator[ImportDBSuper]:
    """Yield the brand connected to this test's schema, which it creates."""
    connection = importdb.get_db(
        credentials.brand,
        credentials.host,
        credentials.database,
        schemas[0],
        credentials.user,
        credentials.password,
        logger=_logger(),
    )
    yield connection
    connection.close()


def _context(db: ImportDBSuper) -> ImportContext:
    """Return a context of the pipeline's default arguments, opened on `db`."""
    ctx = ImportContext(args=_create_argument_parser().parse_args([]), logger=_logger())
    ctx.db = db
    return ctx


def _schema(name: str) -> list[dict[str, Any]]:
    """Read a packaged table schema, or a body's, as the import reads it."""
    schema = _SYNTHETIC.get(name) or import_util.read_schema_for_table(_reading_context(), name)
    assert schema is not None
    return schema


@functools.cache
def _reading_context() -> ImportContext:
    """Return a context with no database, which reading a schema needs for its logger."""
    return ImportContext(args=_create_argument_parser().parse_args([]), logger=_logger())


def _packaged_names() -> list[str]:
    """Return every packaged import table and a body's, parents before their children."""
    directory = Path(str(TABLE_SCHEMA_DIR))
    names = [path.stem for path in sorted(directory.glob('*.json'))]
    names = [name for name in names if name not in _NOT_IMPORT_TABLES] + [_TARGET_TABLE]
    return _parents_first(names)


def _parents_first(names: list[str]) -> list[str]:
    """Order tables so each comes after every table its foreign keys reference."""
    referenced = {
        name: {
            key.references[0]
            for key in declared_keys(_schema(name))
            if key.kind == 'foreign' and key.references is not None and key.references[0] != name
        }
        for name in names
    }
    ordered: list[str] = []
    while len(ordered) < len(names):
        ready = [name for name in names if name not in ordered and referenced[name] <= set(ordered)]
        assert ready, f'a cycle among {set(names) - set(ordered)}'
        ordered += ready
    return ordered


def _lay_out(credentials: DatabaseCredentials, schema: str, names: list[str]) -> None:
    """Run the layout's own statements for tables, in a schema of their own."""
    mult = packaged_mult_id_type()
    layouts = [
        table_layout(described_table(name, _schema(name)), mult_id_type=mult) for name in names
    ]
    statements = [
        f'CREATE SCHEMA "{schema}"',
        APPLICATION_TEXT_COLLATION.create_statement(schema),
    ]
    for layout in layouts:
        statements += create_statements(schema, layout)
        statements += [
            index_statement(schema, layout.name, index)
            for index in (*layout.indexes, *layout.upper_twins)
        ]
    for layout in layouts:
        foreign = foreign_keys_statement(schema, layout, validated=True)
        statements += [] if foreign is None else [foreign]
    for name in names:
        view = described_view(name, _schema(name))
        if view is not None:
            statements.append(view_statement(schema, view_layout(view)))
    with _connect(credentials) as conn:
        for statement in statements:
            conn.execute(statement)


def _catalog(credentials: DatabaseCredentials, schema: str) -> dict[str, list[tuple[str, ...]]]:
    """Return a schema's catalog as `_CATALOG_QUERIES` reads it, the schema's name as ``S``."""
    found: dict[str, list[tuple[str, ...]]] = {}
    for what, query in _CATALOG_QUERIES.items():
        rows = _admin(credentials, query, [schema])
        found[what] = sorted(
            tuple(
                str(value).replace(f'"{schema}".', 'S.').replace(f'{schema}.', 'S.')
                for value in row
            )
            for row in rows
        )
    return found


def _build_keys(db: ImportDBSuper, names: list[str]) -> None:
    """Add every key finalization adds, as `opus_import.steps.do_indexes` adds them."""
    existing = db.read_table_keys()
    plain = {}
    foreign = []
    for name in names:
        if not is_key_filtered_table(name):
            continue
        schema = _schema(name)
        have = existing.get(name, [])
        missing = [key for key in add_secondary_indexes(name, schema) if key not in have]
        keys = [key for key in missing if key.kind != 'foreign']
        if keys:
            plain[name] = db.add_keys_statements(name, schema, keys, None)
        foreign += [
            db.add_foreign_key_statement(name, key) for key in missing if key.kind == 'foreign'
        ]
    db.build_indexes(plain, workers=2)
    from opus_import.importdb.index_build import IndexStatement

    db.add_foreign_keys([IndexStatement(sql, 'fk', 0, 0, 0) for sql in foreign])


def test_every_packaged_table_is_created_and_keyed_as_the_layout_lays_it_out(
    credentials: DatabaseCredentials, db: ImportDBSuper, schemas: tuple[str, str]
) -> None:
    """Object for object, against the layout's own statements; then no key is missing."""
    names = _packaged_names()
    for name in names:
        db.create_table(name, _schema(name), ignore_if_exists=False)
    _build_keys(db, names)
    _lay_out(credentials, schemas[1], names)
    built = _catalog(credentials, schemas[0])
    laid = _catalog(credentials, schemas[1])
    for what in _CATALOG_QUERIES:
        assert built[what] == laid[what], what
    found = db.read_table_keys()
    for name in names:
        expected = add_secondary_indexes(name, _schema(name)) + declared_keys(_schema(name))
        assert [key for key in expected if key not in found.get(name, [])] == [], name


class _Holder:
    """One transaction a thread keeps open, and what its thread says of it."""

    def __init__(self, credentials: DatabaseCredentials, statement: str) -> None:
        """Remember what to run; nothing runs until `hold` does.

        Parameters:
            credentials: How to reach the server.
            statement: What the transaction runs, which takes the locks it holds.
        """
        self._credentials = credentials
        self.statement = statement
        self.holds = threading.Event()
        self.error: Exception | None = None

    def hold(self, released: threading.Event) -> None:
        """Run the statement in a transaction, say it holds, and keep it open until
        `released` is set. An error before it holds is kept in `error` instead."""
        try:
            conn = _connect(self._credentials, autocommit=False)
        except Exception as error:
            self._failed(error)
            return
        with conn:
            try:
                conn.execute(self.statement)
            except Exception as error:
                conn.rollback()
                self._failed(error)
                return
            self.holds.set()
            released.wait(30)
            conn.commit()

    def _failed(self, error: Exception) -> None:
        """Keep the error that stopped the holder from holding, and say it is done."""
        self.error = error
        self.holds.set()


def _holding(
    credentials: DatabaseCredentials, statements: list[str]
) -> tuple[list[threading.Thread], threading.Event]:
    """Start a transaction per statement, each holding its locks; wait until all hold.

    Raises:
        Exception: What a holder raised before it held, or `TimeoutError` when one does
            not hold within `_HOLD_WITHIN_S`; every holder is let go first.
    """
    released = threading.Event()
    holders = [_Holder(credentials, statement) for statement in statements]
    threads = [threading.Thread(target=holder.hold, args=(released,)) for holder in holders]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + _HOLD_WITHIN_S
    for holder in holders:
        if not holder.holds.wait(max(0.0, deadline - time.monotonic())):
            failure: Exception = TimeoutError(
                f'A holder did not hold within {_HOLD_WITHIN_S} s: {holder.statement}'
            )
            break
        if holder.error is not None:
            failure = holder.error
            break
    else:
        return threads, released
    released.set()
    for thread in threads:
        thread.join(_HOLD_WITHIN_S)
    raise failure


def _release_after(
    threads: list[threading.Thread], released: threading.Event, seconds: float
) -> threading.Thread:
    """Set `released` after some seconds, from a thread of its own, and join the holders."""

    def release() -> None:
        time.sleep(seconds)
        released.set()
        for thread in threads:
            thread.join()

    releaser = threading.Thread(target=release)
    releaser.start()
    return releaser


def test_the_dictionary_swaps_in_under_a_reader_and_a_writer(
    credentials: DatabaseCredentials, db: ImportDBSuper, schemas: tuple[str, str]
) -> None:
    """The swap waits past one attempt's bound, retries, and leaves the layout's names.

    A reader's transaction holds ``definitions`` and a writer's holds ``contexts``; the
    rename's first attempt gives up after its bound and the next one renames, once they
    end. The foreign key between the two follows the new ``contexts``, each identity
    sequence is owned by its table's column, and the ``__old`` tables are dropped.
    """
    tables = ['contexts', 'definitions']
    ctx = _context(db)
    for name in tables:
        db.create_table(name, _schema(name), ignore_if_exists=False)
    db.run_ddl("INSERT INTO contexts (name, description, parent) VALUES ('old', 'o', 'p')")
    table_swap.create_swap_tables(ctx, tables)
    db.run_ddl("INSERT INTO contexts__new (name, description, parent) VALUES ('new', 'n', 'p')")
    db.run_ddl("INSERT INTO definitions__new (term, context, definition) VALUES ('t', 'new', 'd')")
    s = schemas[0]
    threads, released = _holding(
        credentials,
        [
            f'SELECT count(*) FROM "{s}"."definitions"',
            f"INSERT INTO \"{s}\".\"contexts\" (name, description, parent) VALUES ('w', 'w', 'p')",
        ],
    )
    releaser = _release_after(threads, released, _HELD_S)
    started = time.monotonic()
    table_swap.swap_in_new_tables(ctx, tables)
    waited = time.monotonic() - started
    releaser.join()
    assert waited > table_swap.SWAP_LOCK_WAIT_TIMEOUT_S
    assert _admin(credentials, f'SELECT name FROM "{s}"."contexts"') == [('new',)]
    assert _admin(credentials, f'SELECT context FROM "{s}"."definitions"') == [('new',)]
    _lay_out(credentials, schemas[1], tables)
    assert _catalog(credentials, s) == _catalog(credentials, schemas[1])
    assert _admin(
        credentials, "SELECT pg_get_serial_sequence(%s, 'id')", [f'"{s}"."contexts"']
    ) == [(f'{s}.contexts__id__seq',)]


def test_a_long_named_table_with_an_enum_swaps_every_name(
    credentials: DatabaseCredentials, db: ImportDBSuper, schemas: tuple[str, str]
) -> None:
    """Cut index names, the twin, the foreign key out, the sequence and the enum type."""
    for name in (_LOOKUP, _LONG, f'{_LONG}__new'):
        db.create_table(name, _SYNTHETIC[name.removesuffix('__new')], ignore_if_exists=False)
    db.rename_tables_atomically(
        [(_LONG, f'{_LONG}__old'), (f'{_LONG}__new', _LONG)],
        schemas={_LONG: _SYNTHETIC[_LONG], f'{_LONG}__new': _SYNTHETIC[_LONG]},
        lock_wait_timeout_s=1,
        attempts=1,
    )
    _SYNTHETIC[f'{_LONG}__old'] = _SYNTHETIC[_LONG]
    try:
        _lay_out(credentials, schemas[1], [_LOOKUP, _LONG, f'{_LONG}__old'])
    finally:
        del _SYNTHETIC[f'{_LONG}__old']
    assert _catalog(credentials, schemas[0]) == _catalog(credentials, schemas[1])


def _relations(credentials: DatabaseCredentials, schema: str) -> list[Any]:
    """Return the name and kind of every relation of a schema, in name order."""
    return _admin(
        credentials,
        'SELECT c.relname, c.relkind FROM pg_class c JOIN pg_namespace n '
        'ON n.oid = c.relnamespace WHERE n.nspname = %s ORDER BY 1',
        [schema],
    )


def _without_name_key(schema: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a copy of a table schema whose ``name`` column carries no key."""
    return [
        {key: value for key, value in entry.items() if key != 'field_key'}
        if entry.get('field_name') == 'name'
        else dict(entry)
        for entry in schema
    ]


@pytest.mark.parametrize('difference', ['missing', 'unexpected'])
def test_a_table_whose_keys_are_not_its_schemas_is_not_swapped(
    credentials: DatabaseCredentials,
    db: ImportDBSuper,
    schemas: tuple[str, str],
    difference: str,
) -> None:
    """The swap names the table and the object, and renames nothing."""

    s = schemas[0]
    packaged = _schema('param_info')
    if difference == 'missing':
        db.create_table('param_info', _without_name_key(packaged), ignore_if_exists=False)
        expected = 'missing INDEX param_info__name__idx'
    else:
        db.create_table('param_info', packaged, ignore_if_exists=False)
        _admin(credentials, f'CREATE INDEX extra_index ON "{s}"."param_info" (label)')
        expected = 'unexpected INDEX extra_index'
    db.create_table('param_info__new', packaged, ignore_if_exists=False)
    before = _relations(credentials, s)
    with pytest.raises(ImportDBError) as raised:
        db.rename_tables_atomically(
            [('param_info', 'param_info__old'), ('param_info__new', 'param_info')],
            schemas={'param_info': packaged, 'param_info__new': packaged},
            lock_wait_timeout_s=1,
            attempts=1,
        )
    message = str(raised.value)
    assert 'Table "param_info" ' in message
    assert expected in message
    assert "not built from this release's table schemas" in message
    assert _relations(credentials, s) == before


@pytest.mark.parametrize('change', ['removed', 'moved'])
def test_a_view_of_other_columns_is_refused_saying_why(db: ImportDBSuper, change: str) -> None:
    """The error names the view and why PostgreSQL will not replace it in place."""
    schema = _schema('obs_general')
    db.create_table('obs_general', schema, ignore_if_exists=False)
    other = [entry for entry in schema if entry.get('field_name') != 'mission_id']
    if change == 'moved':
        other += [entry for entry in schema if entry.get('field_name') == 'mission_id']
    for bound in (None, 1):
        with pytest.raises(ImportDBError) as raised:
            db.create_obs_general_view(other, 1, lock_wait_timeout_s=bound)
        message = str(raised.value)
        assert message.startswith('The view "obs_general" cannot be replaced in place')
        assert "this release's obs_general table schema" in message


def _not_null_constraints(credentials: DatabaseCredentials, schema: str) -> list[Any]:
    """Return each ``NOT NULL`` constraint's table, column and name, and whether it holds."""
    return _admin(
        credentials,
        'SELECT t.relname, a.attname, c.conname, c.convalidated FROM pg_constraint c '
        'JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace '
        'JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = c.conkey[1] '
        "WHERE n.nspname = %s AND c.contype = 'n' ORDER BY 1, 2",
        [schema],
    )


def test_a_table_swapped_twice_keeps_one_not_null_constraint_per_column(
    credentials: DatabaseCredentials, db: ImportDBSuper, schemas: tuple[str, str]
) -> None:
    """The second swap of a table finds no name the first left taken.

    From PostgreSQL 18 each ``NOT NULL`` column's constraint is named from the
    ``__new`` table it was created on, and the swap keeps that name; a second ``__new``
    table of the same name is created and swapped in beside it all the same, and every
    ``NOT NULL`` column still has the one constraint, holding. PostgreSQL 16 and 17
    record none.
    """
    s = schemas[0]
    db.create_table('contexts', _schema('contexts'), ignore_if_exists=False)
    for _ in range(2):
        db.create_table('contexts__new', _schema('contexts'), ignore_if_exists=False)
        db.rename_tables_atomically(
            [('contexts', 'contexts__old'), ('contexts__new', 'contexts')],
            schemas={'contexts': _schema('contexts'), 'contexts__new': _schema('contexts')},
            lock_wait_timeout_s=1,
            attempts=1,
        )
        db.drop_table('contexts__old')
    db.run_ddl("INSERT INTO contexts (name, description, parent) VALUES ('a', 'b', 'c')")
    version = int(_admin(credentials, 'SHOW server_version_num')[0][0])
    found = _not_null_constraints(credentials, s)
    columns = _admin(
        credentials,
        'SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 '
        'AND attnotnull ORDER BY 1',
        [f'"{s}"."contexts"'],
    )
    if version < 180000:
        assert found == []
    else:
        assert [(row[0], row[1], row[3]) for row in found] == [
            ('contexts', column, True) for (column,) in columns
        ]
    _lay_out(credentials, schemas[1], ['contexts'])
    assert _catalog(credentials, s) == _catalog(credentials, schemas[1])


def test_the_view_is_replaced_under_a_reader_and_dropped(
    credentials: DatabaseCredentials, db: ImportDBSuper, schemas: tuple[str, str]
) -> None:
    """A reader's transaction holds the view past one attempt; the next one replaces it."""
    db.create_table('obs_general', _schema('obs_general'), ignore_if_exists=False)
    s = schemas[0]
    threads, released = _holding(credentials, [f'SELECT count(*) FROM "{s}"."obs_general"'])
    releaser = _release_after(threads, released, 2.5)
    db.create_obs_general_view(_schema('obs_general'), 4, lock_wait_timeout_s=1, attempts=5)
    releaser.join()
    (definition,) = _admin(
        credentials, 'SELECT pg_get_viewdef(%s::regclass)', [f'"{s}"."obs_general"']
    )[0]
    assert 'added_generation <= 4' in definition
    db.drop_table('obs_general')
    left = _admin(
        credentials,
        'SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace '
        'WHERE n.nspname = %s',
        [s],
    )
    assert left == [(0,)]


def test_the_holders_hold_their_locks_once_holding_returns(
    credentials: DatabaseCredentials,
    db: ImportDBSuper,
    schemas: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A holder slow to connect still holds its lock when `_holding` returns, so a test
    that waits on the lock meets it."""
    s = schemas[0]
    _admin(credentials, f'CREATE TABLE "{s}"."held" (a integer)')
    connect = _connect

    def slow(credentials: DatabaseCredentials, *, autocommit: bool = True) -> Any:
        if not autocommit:
            time.sleep(1.5)
        return connect(credentials, autocommit=autocommit)

    monkeypatch.setattr(sys.modules[__name__], '_connect', slow)
    threads, released = _holding(credentials, [f'SELECT count(*) FROM "{s}"."held"'])
    try:
        held = _admin(
            credentials,
            'SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation '
            'JOIN pg_namespace n ON n.oid = c.relnamespace '
            "WHERE n.nspname = %s AND c.relname = 'held' AND l.granted",
            [s],
        )
    finally:
        released.set()
        for thread in threads:
            thread.join()
    assert held == [(1,)]


def test_a_holder_that_cannot_hold_fails_the_test_with_its_error(
    credentials: DatabaseCredentials, db: ImportDBSuper, schemas: tuple[str, str]
) -> None:
    """The error a holder's statement raised is raised where `_holding` is called, rather
    than leaving a test to go on with no lock held."""
    with pytest.raises(psycopg.errors.UndefinedTable):
        _holding(credentials, [f'SELECT count(*) FROM "{schemas[0]}"."absent"'])


def test_the_next_id_is_never_one_a_row_holds(
    credentials: DatabaseCredentials, db: ImportDBSuper, schemas: tuple[str, str]
) -> None:
    """Above the largest id the next row takes the id given; at or below it, the next one."""
    db.create_table('user_searches', _schema('user_searches'), ignore_if_exists=False)
    s = schemas[0]

    def insert() -> int:
        rows = _admin(
            credentials,
            f'INSERT INTO "{s}"."user_searches" (search_hash, last_used_at) '
            'VALUES (gen_random_uuid()::text::bytea, now()) RETURNING id',
        )
        return int(rows[0][0])

    assert insert() == 1
    db.set_next_id('user_searches', 1)
    assert insert() == 2
    db.set_next_id('user_searches', 40)
    assert insert() == 40


def test_a_table_is_analyzed(
    credentials: DatabaseCredentials, db: ImportDBSuper, schemas: tuple[str, str]
) -> None:
    """Its statistics count its rows."""
    db.create_table('contexts', _schema('contexts'), ignore_if_exists=False)
    db.run_ddl("INSERT INTO contexts (name, description, parent) VALUES ('a', 'b', 'c')")
    db.analyze_table('contexts')
    rows = _admin(
        credentials,
        'SELECT reltuples FROM pg_class WHERE oid = %s::regclass',
        [f'"{schemas[0]}"."contexts"'],
    )
    assert rows == [(1.0,)]


def _wait_for_horizon(credentials: DatabaseCredentials, xid: str) -> int:
    """Wait until no other session of the database holds a transaction older than ``xid``.

    Until then a vacuum cannot mark the pages of rows ``xid`` wrote all-visible, since
    the session's snapshot may not see them; another test's open transaction in the
    database the suite shares would otherwise decide the outcome.

    Parameters:
        credentials: How to reach the server.
        xid: The transaction id that wrote the rows.

    Returns:
        How many sessions still hold one when the wait gave up; 0 once none does.
    """
    deadline = time.monotonic() + _HORIZON_TIMEOUT_S
    while True:
        held = int(_admin(credentials, _HELD_BACK_QUERY, [xid, xid])[0][0])
        if held == 0 or time.monotonic() > deadline:
            return held
        time.sleep(0.2)


def test_the_finishing_step_marks_every_page_of_a_table_all_visible(
    credentials: DatabaseCredentials, db: ImportDBSuper, schemas: tuple[str, str]
) -> None:
    """``--analyze-tables`` vacuums as it analyzes, so no index-only scan reads the table."""
    table = f'"{schemas[0]}"."mult_field"'
    db.create_table('mult_field', _schema('mult_field'), ignore_if_exists=False)
    _admin(
        credentials,
        f'INSERT INTO {table} (field_id, qualified_name, pinned) '
        "SELECT g, 'obs_table.column_' || g, 0 FROM generate_series(1, %s) AS g",
        [_SETTLED_ROWS],
    )
    xid = _admin(credentials, f'SELECT DISTINCT xmin::text FROM {table}')[0][0]
    assert _wait_for_horizon(credentials, xid) == 0, 'an older transaction is still open'

    do_import_tables.analyze_all_tables(_context(db))

    rows = _admin(
        credentials,
        'SELECT relpages, relallvisible, reltuples FROM pg_class WHERE oid = %s::regclass',
        [table],
    )
    pages, all_visible, tuples = rows[0]
    assert pages > 1
    assert (all_visible, tuples) == (pages, float(_SETTLED_ROWS))


def test_two_connections_creating_one_table_both_succeed(
    credentials: DatabaseCredentials, db: ImportDBSuper
) -> None:
    """The creation lock lets one create it and the other find it there."""
    sibling = db.open_sibling_connection()
    errors: list[Exception] = []

    def create(connection: ImportDBSuper) -> None:
        try:
            connection.create_table('import_bundle', _schema('import_bundle'))
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=create, args=(c,)) for c in (db, sibling)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    sibling.close()
    assert errors == []
    db.forget_table_names()
    assert db.table_exists('import_bundle')


def _wait_until_blocked(credentials: DatabaseCredentials, count: int) -> None:
    """Wait until `count` connections to the database wait for a lock another holds.

    Raises:
        AssertionError: If fewer are waiting after `_GATE_TIMEOUT_S` seconds.
    """
    deadline = time.monotonic() + _GATE_TIMEOUT_S
    blocked = 0
    while time.monotonic() < deadline:
        blocked = int(_admin(credentials, _BLOCKED_QUERY)[0][0])
        if blocked >= count:
            return
        time.sleep(0.05)
    raise AssertionError(f'{blocked} of {count} creators waited behind the gate')


@pytest.mark.parametrize('entry', ['create_obs_general_view', 'create_table'])
def test_connections_creating_the_view_at_once_all_succeed(
    credentials: DatabaseCredentials, db: ImportDBSuper, schemas: tuple[str, str], entry: str
) -> None:
    """Creators let go at once on a schema without the view each succeed, and one view is left.

    The schema has ``obs_general_rows`` and no view. Each creator, on a connection of its
    own, sends the view's statement while another transaction holds ``obs_general_rows``
    exclusively, and all of them are waiting when that transaction ends. With
    ``create_table`` each is a connection that has not seen the table, which finds it
    without its view and creates the view.
    """
    schema = _schema('obs_general')
    db.create_table('obs_general', schema, ignore_if_exists=False)
    db.drop_obs_general_view()
    creators = [db.open_sibling_connection() for _ in range(_VIEW_CREATORS)]
    errors: list[BaseException] = []

    def create(connection: ImportDBSuper) -> None:
        try:
            if entry == 'create_table':
                connection.create_table('obs_general', schema)
            else:
                connection.create_obs_general_view(schema)
        except Exception as error:
            errors.append(error.__cause__ or error)

    threads = [threading.Thread(target=create, args=(c,)) for c in creators]
    with _connect(credentials, autocommit=False) as gate:
        gate.execute(f'LOCK TABLE "{schemas[0]}"."obs_general_rows" IN ACCESS EXCLUSIVE MODE')
        for thread in threads:
            thread.start()
        try:
            _wait_until_blocked(credentials, _VIEW_CREATORS)
        finally:
            gate.commit()
    for thread in threads:
        thread.join()
    for creator in creators:
        creator.close()
    assert [repr(error) for error in errors] == []
    kind = _admin(
        credentials,
        'SELECT relkind FROM pg_class WHERE oid = to_regclass(%s)',
        [f'"{schemas[0]}"."obs_general"'],
    )
    assert kind == [('v',)]


def test_connections_opened_at_once_on_an_absent_schema_all_succeed(
    credentials: DatabaseCredentials,
) -> None:
    """Of several connections let go at once on a schema that does not exist, none fails."""
    schema = fixture_layout.schema_name(os.getpid(), f'{_CASE}_absent')
    _admin(credentials, f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    barrier = threading.Barrier(_SCHEMA_OPENERS)
    opened: list[ImportDBSuper] = []
    errors: list[BaseException] = []

    def open_connection() -> None:
        barrier.wait()
        try:
            opened.append(
                importdb.get_db(
                    credentials.brand,
                    credentials.host,
                    credentials.database,
                    schema,
                    credentials.user,
                    credentials.password,
                )
            )
        except Exception as error:
            errors.append(error.__cause__ or error)

    threads = [threading.Thread(target=open_connection) for _ in range(_SCHEMA_OPENERS)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        for connection in opened:
            connection.close()
        assert [repr(error) for error in errors] == []
        found = _admin(
            credentials, 'SELECT count(*) FROM pg_namespace WHERE nspname = %s', [schema]
        )
        assert found == [(1,)]
    finally:
        _admin(credentials, f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_this_server_names_no_not_null_constraint(
    credentials: DatabaseCredentials, db: ImportDBSuper, schemas: tuple[str, str]
) -> None:
    """PostgreSQL 16 keeps NOT NULL on the column alone; 18 and later name a constraint."""
    db.create_table('contexts', _schema('contexts'), ignore_if_exists=False)
    version = int(_admin(credentials, 'SHOW server_version_num')[0][0])
    count = _admin(
        credentials,
        'SELECT count(*) FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace '
        "WHERE n.nspname = %s AND c.contype = 'n'",
        [schemas[0]],
    )[0][0]
    assert (count == 0) is (version < 180000)
