"""What the PostgreSQL brand sends to create, drop, rename, analyze, settle and key a table.

Against the stand-in psycopg connection (`tests.opus_import._pg_standin`), each test pins
the statements of one operation, their parameters, their order and their commits: a
table created, with the advisory lock, the collation and the ``to_regclass`` block; a
table and its enum types dropped; the renames a swap sends, every object named from the
table renamed with it, each attempt bounded and retried; the ``obs_general`` view; a
table settled by ``VACUUM (ANALYZE)`` in autocommit with no lock limit, the session as it
was afterwards however the vacuum ends; the keys read back and built; and an identity's
next id. Every packaged table is created and
keyed with exactly the statements the layout renders, and the names the layout gives a
table under a swap's temporary names collide with no other.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from opus_import import import_util, surface_geometry, table_swap
from opus_import.importdb.definition import TABLE_SCHEMA_DIR
from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.index_build import IndexStatement
from opus_import.importdb.pg_layout.layout import (
    mult_id_type,
    renamed_objects,
    schema_layout,
    table_layout,
    view_layout,
)
from opus_import.importdb.pg_layout.schema_files import (
    described_table,
    described_view,
    packaged_mult_id_type,
)
from opus_import.importdb.pg_layout.statements import (
    create_statements,
    foreign_key_statement,
    foreign_keys_statement,
    index_statement,
    view_statement,
)
from opus_import.importdb.postgresql import catalog, ddl, keys, locks
from opus_import.table_keys import TableKey, add_secondary_indexes, is_key_filtered_table

from ._pg_standin import SCHEMA, Connection, Logger, open_brand, query_events, statement_events
from .conftest import make_context

psycopg = pytest.importorskip('psycopg')

#: Packaged schema files that describe no table the import creates.
_NOT_IMPORT_TABLES = frozenset(
    {'django_session', 'internal_def_product_types', 'param_info_ranges'}
)

#: A surface geometry body's table, named as the import names a body's category.
_TARGET_TABLE = surface_geometry.target_category(
    import_util.table_name_for_sfc_target('S/2004 S 12')
)

#: The advisory lock key creations in the schema ``opus_test`` serialize on.
_CREATE_LOCK = 1382300599417628499

#: The statements every table-locking statement of the brand starts and ends with.
_LIFT = 'SET LOCAL lock_timeout = 0'
_RESTORE = 'SET LOCAL lock_timeout TO DEFAULT'

#: The collation statement a table with application text creates first.
_COLLATION = (
    'CREATE COLLATION IF NOT EXISTS "opus_test"."case_accent_insensitive" '
    "(provider = icu, locale = 'und-u-ks-level1', deterministic = false)"
)

#: A table whose name cuts its index and foreign key names, with an enum, an identity,
#: a string-searched key with an ``upper()`` twin, and a foreign key out.
_LONG = 'swap_table_with_a_name_long_enough_to_cut'
_LONG_SCHEMA: list[dict[str, Any]] = [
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
        'field_key_foreign': ['swap_lookup', 'name'],
    },
]


def _schema(name: str) -> list[dict[str, Any]]:
    """Read a packaged table schema, or a body's, as the import reads it."""
    schema = import_util.read_schema_for_table(make_context(), name)
    assert schema is not None
    return schema


def _packaged_schemas() -> dict[str, list[dict[str, Any]]]:
    """Return every packaged import table's schema, and a surface geometry body's."""
    directory = Path(str(TABLE_SCHEMA_DIR))
    names = sorted(path.stem for path in directory.glob('*.json'))
    schemas = {name: _schema(name) for name in names if name not in _NOT_IMPORT_TABLES}
    schemas[_TARGET_TABLE] = _schema(_TARGET_TABLE)
    return schemas


def _sent(conn: Connection) -> list[str]:
    """Return every statement sent, each multi-statement string split into its statements;
    a rename's reads of each table's objects (`_checks`) are left out."""
    return [
        part
        for cmd in conn.statements()
        if not cmd.startswith(ddl.TABLE_OBJECTS_QUERY)
        for part in cmd.split(';\n')
    ]


def _checks(*tables: str) -> list[str]:
    """Return the events of a rename's read of each table's objects, in order."""
    return [
        event
        for table in tables
        for event in query_events(ddl.TABLE_OBJECTS_QUERY, [f'"{SCHEMA}"."{table}"'] * 5)
    ]


def _lifted(*statements: str) -> str:
    """Return statements as the brand sends a table-locking unit of them."""
    return ';\n'.join([_LIFT, *statements, _RESTORE])


# Creating a table


def test_a_table_is_created_as_the_layout_gives_it_when_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the schema's creation lock, the collation first, the table's block only if absent."""
    db, conn = open_brand(monkeypatch)
    assert db.create_table('contexts', _schema('contexts')) is True
    assert conn.events == statement_events(
        _lifted(
            f'SELECT pg_advisory_xact_lock({_CREATE_LOCK})',
            _COLLATION,
            'DO $create_table$ BEGIN IF to_regclass(\'"opus_test"."contexts"\') IS NULL THEN\n'
            'CREATE TABLE "opus_test"."contexts" (\n'
            '  "name" varchar(50) COLLATE "opus_test"."case_accent_insensitive" NOT NULL,\n'
            '  "description" varchar(100) COLLATE "opus_test"."case_accent_insensitive" NOT NULL,\n'
            '  "parent" varchar(25) COLLATE "opus_test"."case_accent_insensitive" NOT NULL,\n'
            '  "id" integer GENERATED BY DEFAULT AS IDENTITY '
            '(SEQUENCE NAME "opus_test"."contexts__id__seq") NOT NULL,\n'
            '  CONSTRAINT "contexts__pkey" PRIMARY KEY ("id")\n'
            ');\n'
            'CREATE UNIQUE INDEX "contexts__name__key" ON "opus_test"."contexts" ("name" ASC);\n'
            'END IF; END $create_table$',
        )
    )
    assert db.table_exists('contexts')


def test_a_table_created_unconditionally_runs_its_statements_bare(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No block: a table of the name already there fails the statement, as on MySQL."""
    db, conn = open_brand(monkeypatch)
    db.create_table('contexts', _schema('contexts'), ignore_if_exists=False)
    sent = _sent(conn)
    assert sent[:3] == [_LIFT, f'SELECT pg_advisory_xact_lock({_CREATE_LOCK})', _COLLATION]
    assert sent[3].startswith('CREATE TABLE "opus_test"."contexts" (')
    assert sent[4:] == [
        'CREATE UNIQUE INDEX "contexts__name__key" ON "opus_test"."contexts" ("name" ASC)',
        _RESTORE,
    ]


def test_a_table_without_application_text_creates_no_collation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``import_process`` has only numbers, an enum and a time."""
    db, conn = open_brand(monkeypatch)
    db.create_table('search_results', _schema('search_results'), ignore_if_exists=False)
    assert not any(statement.startswith('CREATE COLLATION') for statement in _sent(conn))


def _layout_statements(name: str, schema: list[dict[str, Any]], mult: str | None) -> list[str]:
    """Return what the layout renders for a table: created, every key, every foreign key."""
    table = table_layout(described_table(name, schema), mult_id_type=mult)
    statements = create_statements(SCHEMA, table)
    statements += [
        index_statement(SCHEMA, table.name, index) for index in (*table.indexes, *table.upper_twins)
    ]
    if is_key_filtered_table(name):
        statements += [
            foreign_key_statement(SCHEMA, table.name, foreign, validated=True)
            for foreign in table.foreign_keys
        ]
    else:
        foreign = foreign_keys_statement(SCHEMA, table, validated=True)
        statements += [] if foreign is None else [foreign]
    view = described_view(name, schema)
    if view is not None:
        statements.append(view_statement(SCHEMA, view_layout(view), replace=True))
    return statements


@pytest.mark.parametrize('name', sorted(_packaged_schemas()))
def test_every_packaged_table_is_created_and_keyed_with_the_layouts_statements(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Created, then keyed as finalization keys an observation or mult table: nothing else."""
    schema = _packaged_schemas()[name]
    db, conn = open_brand(monkeypatch)
    db.create_table(name, schema, ignore_if_exists=False)
    if is_key_filtered_table(name):
        secondary = add_secondary_indexes(name, schema)
        plain = [key for key in secondary if key.kind != 'foreign']
        for statement in db.add_keys_statements(name, schema, plain, None):
            db.run_ddl(statement.sql)
        for key in secondary:
            if key.kind == 'foreign':
                db.run_ddl(db.add_foreign_key_statement(name, key))
    sent = [
        statement
        for statement in _sent(conn)
        if statement not in (_LIFT, _RESTORE, _COLLATION)
        and not statement.startswith('SELECT pg_advisory_xact_lock')
    ]
    expected = _layout_statements(name, schema, packaged_mult_id_type())
    assert sorted(sent) == sorted(expected)
    assert len(sent) == len(set(sent))


def test_obs_general_is_created_as_its_table_and_then_its_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The table is ``obs_general_rows``; the view replaces any of its name, with no limit,
    under the lock that serializes creations in the schema."""
    db, conn = open_brand(monkeypatch)
    db.create_table('obs_general', _schema('obs_general'), ignore_if_exists=False)
    commands = conn.statements()
    assert len(commands) == 2
    assert 'CREATE TABLE "opus_test"."obs_general_rows" (' in commands[0]
    assert commands[1].startswith(
        f'{_LIFT};\nSELECT pg_advisory_xact_lock({_CREATE_LOCK});\n'
        'CREATE OR REPLACE VIEW "opus_test"."obs_general" '
        'WITH (security_invoker = true) AS select "opus_test"."obs_general_rows"."id" AS "id", '
    )
    assert commands[1].endswith(f' from "opus_test"."obs_general_rows";\n{_RESTORE}')


# Dropping a table


def test_a_table_is_dropped_with_its_enum_types(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its enum types are read first, and dropped after it, in one unit."""
    conn = Connection(
        {
            catalog.TABLE_NAMES_QUERY: [('import_bundle',)],
            ddl.ENUM_TYPES_QUERY: [('import_bundle__state',)],
        }
    )
    db, conn = open_brand(monkeypatch, conn)
    db.drop_table('import_bundle')
    assert conn.events == [
        *query_events(ddl.ENUM_TYPES_QUERY, ['opus_test', 'import_bundle']),
        *statement_events(
            _lifted(
                'DROP TABLE "opus_test"."import_bundle"',
                'DROP TYPE "opus_test"."import_bundle__state"',
            )
        ),
    ]
    assert not db.table_exists('import_bundle')


def test_obs_general_drops_its_view_before_its_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """The view reads the table, so it goes first."""
    conn = Connection(
        {
            catalog.TABLE_NAMES_QUERY: [('obs_general_rows',)],
            catalog.TABLE_TYPE_QUERY: [('VIEW',)],
        }
    )
    db, conn = open_brand(monkeypatch, conn)
    db.drop_table('obs_general')
    assert conn.events == [
        *query_events(catalog.TABLE_TYPE_QUERY, ['opus_test', 'obs_general']),
        *statement_events(_lifted('DROP VIEW "opus_test"."obs_general"')),
        *query_events(ddl.ENUM_TYPES_QUERY, ['opus_test', 'obs_general_rows']),
        *statement_events(_lifted('DROP TABLE "opus_test"."obs_general_rows"')),
    ]


def test_a_schema_without_the_view_drops_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only what ``information_schema`` calls a view is dropped as one."""
    db, conn = open_brand(monkeypatch)
    db.drop_obs_general_view()
    assert conn.events == query_events(catalog.TABLE_TYPE_QUERY, ['opus_test', 'obs_general'])


# Renaming tables


def _renamer(
    monkeypatch: pytest.MonkeyPatch,
    tables: list[str],
    refusals: list[Exception] | None = None,
    logger: Logger | None = None,
) -> tuple[Any, Connection]:
    """Open the brand over a schema holding `tables`, an attempt refused per error given."""
    conn = Connection(
        {catalog.TABLE_NAMES_QUERY: [(table,) for table in tables]},
        {'SET LOCAL lock_timeout = 5000': refusals or []},
    )
    return open_brand(monkeypatch, conn, logger=logger)


def test_a_swap_renames_every_object_the_layout_names_from_the_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cut names, the twin, the foreign key out, the sequence and the enum type, in one unit.

    The live table and its objects move to ``__old`` names first, so every name the
    ``__new`` table's objects take is free. Each attempt waits at most five seconds for a
    lock.
    """
    db, conn = _renamer(monkeypatch, [_LONG, f'{_LONG}__new'])
    db.rename_tables_atomically(
        [(_LONG, f'{_LONG}__old'), (f'{_LONG}__new', _LONG)],
        schemas={_LONG: _LONG_SCHEMA, f'{_LONG}__new': _LONG_SCHEMA},
        lock_wait_timeout_s=5,
        attempts=3,
    )
    s, t = '"opus_test"', _LONG
    assert conn.events == _checks(_LONG, f'{_LONG}__new') + statement_events(
        ';\n'.join(
            [
                'SET LOCAL lock_timeout = 5000',
                f'ALTER TABLE {s}."{t}" RENAME TO "{t}__old"',
                f'ALTER INDEX {s}."{t}__pkey" RENAME TO "{t}__old__pkey"',
                f'ALTER INDEX {s}."{t}__title_long__06ffa9d6" RENAME TO "{t}__old__title__02762299"',
                f'ALTER INDEX {s}."{t}__lookup_name__idx" RENAME TO "{t}__old__lookup_cac95d5a"',
                f'ALTER INDEX {s}."{t}__title_long__657524a0" RENAME TO "{t}__old__title__8df8815d"',
                f'ALTER TABLE {s}."{t}__old" RENAME CONSTRAINT "{t}__lookup_name__fkey" '
                f'TO "{t}__old__lookup_24460e0e"',
                f'ALTER SEQUENCE {s}."{t}__id__seq" RENAME TO "{t}__old__id__seq"',
                f'ALTER TYPE {s}."{t}__state" RENAME TO "{t}__old__state"',
                f'ALTER TABLE {s}."{t}__new" RENAME TO "{t}"',
                f'ALTER INDEX {s}."{t}__new__pkey" RENAME TO "{t}__pkey"',
                f'ALTER INDEX {s}."{t}__new__title__14ce8dec" RENAME TO "{t}__title_long__06ffa9d6"',
                f'ALTER INDEX {s}."{t}__new__lookup_18b32068" RENAME TO "{t}__lookup_name__idx"',
                f'ALTER INDEX {s}."{t}__new__title__5266e5bc" RENAME TO "{t}__title_long__657524a0"',
                f'ALTER TABLE {s}."{t}" RENAME CONSTRAINT "{t}__new__lookup_c8eb1f24" '
                f'TO "{t}__lookup_name__fkey"',
                f'ALTER SEQUENCE {s}."{t}__new__id__seq" RENAME TO "{t}__id__seq"',
                f'ALTER TYPE {s}."{t}__new__state" RENAME TO "{t}__state"',
            ]
        )
    )
    assert db.table_exists(_LONG)
    assert db.table_exists(f'{_LONG}__old')
    assert not db.table_exists(f'{_LONG}__new')


def test_the_dictionary_swap_leaves_the_foreign_key_into_contexts_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``definitions``' key into ``contexts`` is named from ``definitions`` and follows it.

    The renames of ``contexts`` name nothing of ``definitions``; those of ``definitions``
    rename its own key, which already references the live ``contexts`` by identity.
    """
    tables = ['contexts', 'definitions', 'contexts__new', 'definitions__new']
    db, conn = _renamer(monkeypatch, tables)
    schemas = {name: _schema(name.removesuffix('__new')) for name in tables}
    db.rename_tables_atomically(
        [
            ('contexts', 'contexts__old'),
            ('contexts__new', 'contexts'),
            ('definitions', 'definitions__old'),
            ('definitions__new', 'definitions'),
        ],
        schemas=schemas,
        lock_wait_timeout_s=5,
        attempts=1,
    )
    sent = _sent(conn)
    assert sent[1:9] == [
        'ALTER TABLE "opus_test"."contexts" RENAME TO "contexts__old"',
        'ALTER INDEX "opus_test"."contexts__pkey" RENAME TO "contexts__old__pkey"',
        'ALTER INDEX "opus_test"."contexts__name__key" RENAME TO "contexts__old__name__key"',
        'ALTER SEQUENCE "opus_test"."contexts__id__seq" RENAME TO "contexts__old__id__seq"',
        'ALTER TABLE "opus_test"."contexts__new" RENAME TO "contexts"',
        'ALTER INDEX "opus_test"."contexts__new__pkey" RENAME TO "contexts__pkey"',
        'ALTER INDEX "opus_test"."contexts__new__name__key" RENAME TO "contexts__name__key"',
        'ALTER SEQUENCE "opus_test"."contexts__new__id__seq" RENAME TO "contexts__id__seq"',
    ]
    assert [statement for statement in sent if 'CONSTRAINT' in statement] == [
        'ALTER TABLE "opus_test"."definitions__old" RENAME CONSTRAINT '
        '"definitions__context__fkey" TO "definitions__old__context__fkey"',
        'ALTER TABLE "opus_test"."definitions" RENAME CONSTRAINT '
        '"definitions__new__context__fkey" TO "definitions__context__fkey"',
    ]


#: What the catalog holds of ``contexts`` as its layout gives it.
_CONTEXTS_OBJECTS = [
    ('TABLE', 'contexts'),
    ('INDEX', 'contexts__pkey'),
    ('INDEX', 'contexts__name__key'),
    ('SEQUENCE', 'contexts__id__seq'),
]


def test_a_table_holding_its_layouts_objects_is_renamed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The catalog's objects are read first; when they are the layout's, the rename runs."""
    conn = Connection(
        {
            catalog.TABLE_NAMES_QUERY: [('contexts',)],
            ddl.TABLE_OBJECTS_QUERY: _CONTEXTS_OBJECTS,
        }
    )
    db, _ = open_brand(monkeypatch, conn)
    db.rename_tables_atomically(
        [('contexts', 'contexts__old')],
        schemas={'contexts': _schema('contexts')},
        lock_wait_timeout_s=5,
        attempts=1,
    )
    assert conn.events[: len(_checks('contexts'))] == _checks('contexts')
    assert db.table_exists('contexts__old')


@pytest.mark.parametrize(
    ('objects', 'differences'),
    [
        (
            [row for row in _CONTEXTS_OBJECTS if row[1] != 'contexts__name__key'],
            'missing INDEX contexts__name__key',
        ),
        (
            [*_CONTEXTS_OBJECTS, ('INDEX', 'contexts__label__idx')],
            'unexpected INDEX contexts__label__idx',
        ),
        (
            [*_CONTEXTS_OBJECTS[:2], ('INDEX', 'contexts__name__idx'), _CONTEXTS_OBJECTS[3]],
            'missing INDEX contexts__name__key; unexpected INDEX contexts__name__idx',
        ),
    ],
    ids=['missing', 'unexpected', 'both'],
)
def test_a_table_not_built_from_these_schemas_is_not_renamed(
    monkeypatch: pytest.MonkeyPatch, objects: list[tuple[str, str]], differences: str
) -> None:
    """The error names the table and every object that differs; only the read was sent."""
    logger = Logger()
    conn = Connection(
        {catalog.TABLE_NAMES_QUERY: [('contexts',)], ddl.TABLE_OBJECTS_QUERY: objects}
    )
    db, _ = open_brand(monkeypatch, conn, logger=logger)
    with pytest.raises(ImportDBError) as raised:
        db.rename_tables_atomically(
            [('contexts', 'contexts__old')],
            schemas={'contexts': _schema('contexts')},
            lock_wait_timeout_s=5,
            attempts=1,
        )
    message = str(raised.value)
    assert message.startswith(
        f'Table "contexts" does not hold the objects its table schema gives it ({differences})'
    )
    assert "it was not built from this release's table schemas" in message
    assert message.endswith('nothing was renamed')
    assert conn.events == _checks('contexts')
    assert ('fatal', message) in logger.messages
    assert db.table_exists('contexts')


def test_a_rename_without_a_schema_is_refused_before_anything_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The objects to rename are the schema's, so a table without one cannot be renamed."""
    db, conn = _renamer(monkeypatch, ['contexts'])
    with pytest.raises(ValueError, match='No schema is given for contexts'):
        db.rename_tables_atomically(
            [('contexts', 'contexts__old')], schemas={}, lock_wait_timeout_s=5, attempts=1
        )
    assert conn.events == []


@pytest.mark.parametrize(
    'error',
    [psycopg.errors.LockNotAvailable('lock timeout'), psycopg.errors.DeadlockDetected('deadlock')],
    ids=['lock-timeout', 'deadlock'],
)
def test_a_rename_that_waited_too_long_is_rolled_back_and_tried_again(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Each failed attempt is rolled back whole and logged; the next one renames."""
    logger = Logger()
    db, conn = _renamer(monkeypatch, ['contexts'], [error], logger)
    db.rename_tables_atomically(
        [('contexts', 'contexts__old')],
        schemas={'contexts': _schema('contexts')},
        lock_wait_timeout_s=5,
        attempts=2,
    )
    cmd = conn.statements()[-1]
    assert conn.events == [
        *_checks('contexts'),
        'open',
        f'execute {cmd} None',
        'rollback',
        'close',
        *statement_events(cmd),
    ]
    assert ('info', '  RENAME TABLE waited 5 s for a lock (attempt 1 of 2); trying again') in (
        logger.messages
    )
    assert db.table_exists('contexts__old')


def test_a_rename_that_waits_too_long_every_time_fails_having_changed_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failure says how long each attempt waited and how many there were."""
    logger = Logger()
    refusals: list[Exception] = [psycopg.errors.LockNotAvailable('lock timeout')] * 2
    db, conn = _renamer(monkeypatch, ['contexts'], refusals, logger)
    with pytest.raises(ImportDBError):
        db.rename_tables_atomically(
            [('contexts', 'contexts__old')],
            schemas={'contexts': _schema('contexts')},
            lock_wait_timeout_s=5,
            attempts=2,
        )
    assert conn.events.count('rollback') == 2
    assert logger.messages[-1][0] == 'fatal'
    assert logger.messages[-1][1].startswith('RENAME TABLE waited 5 s for a lock 2 times')
    assert db.table_exists('contexts')


def test_a_rename_another_failure_ends_is_not_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a lock wait or a deadlock is worth another attempt."""
    logger = Logger()
    refusals: list[Exception] = [psycopg.errors.DuplicateTable('exists')]
    db, conn = _renamer(monkeypatch, ['contexts'], refusals, logger)
    with pytest.raises(ImportDBError):
        db.rename_tables_atomically(
            [('contexts', 'contexts__old')],
            schemas={'contexts': _schema('contexts')},
            lock_wait_timeout_s=5,
            attempts=3,
        )
    assert conn.events.count('rollback') == 1
    assert logger.messages[-1] == ('fatal', 'Failed in RENAME TABLE: exists')


def test_swapped_names_collide_with_no_other_and_keep_none_of_the_final_ones() -> None:
    """Every packaged table and a body's, under its final, ``__new``, ``__old`` and ``__prev``
    names together: no two relations, types or constraints of a table share a name, and
    every object a table's name names is renamed by a swap."""
    schemas = _packaged_schemas()
    described = {name: described_table(name, schema) for name, schema in schemas.items()}
    mult = mult_id_type(list(described.values()))
    states = (
        table_swap.swap_new_name,
        table_swap.swap_old_name,
        table_swap.swap_prev_name,
    )
    tables = [
        described_table(name_for(name), schema)
        for name, schema in schemas.items()
        for name_for in states
    ]
    view = described_view('obs_general', schemas['obs_general'])
    assert view is not None
    # schema_layout refuses two relations or two types of one name.
    laid = schema_layout([*described.values(), *tables], [view])
    for laid_table in laid.tables:
        constraints = [
            laid_table.primary_key_name,
            *(foreign.name for foreign in laid_table.foreign_keys),
        ]
        assert len(constraints) == len(set(constraints)), laid_table.name
    for name, table in described.items():
        final = table_layout(table, mult_id_type=mult)
        new = table_layout(
            described_table(table_swap.swap_new_name(name), schemas[name]), mult_id_type=mult
        )
        objects = (
            2
            + len(final.indexes)
            + len(final.upper_twins)
            + len(final.foreign_keys)
            + sum(1 for column in final.columns if column.identity_sequence is not None)
            + sum(1 for column in final.columns if len(column.enum_values) > 0)
        )
        assert len(renamed_objects(final, new)) == objects, name


def test_a_body_table_is_created_and_swapped_by_the_layout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``obs_surface_geometry__<target>`` lays out as the target template does under the
    body's table name: long index names cut, and each renamed by a swap."""
    schema = _schema(_TARGET_TABLE)
    new = table_swap.swap_new_name(_TARGET_TABLE)
    db, conn = _renamer(monkeypatch, [_TARGET_TABLE])
    db.create_table(new, schema, ignore_if_exists=False)
    names = [part.split('"')[1] for part in _sent(conn) if part.startswith('CREATE INDEX')]
    assert any(len(name) == 63 for name in names)
    conn.clear()
    db.rename_tables_atomically(
        [(_TARGET_TABLE, f'{_TARGET_TABLE}__old'), (new, _TARGET_TABLE)],
        schemas={_TARGET_TABLE: schema, new: schema},
        lock_wait_timeout_s=5,
        attempts=1,
    )
    mult = packaged_mult_id_type()
    final, new_layout, old_layout = (
        table_layout(described_table(name, schema), mult_id_type=mult)
        for name in (_TARGET_TABLE, new, f'{_TARGET_TABLE}__old')
    )
    renamed = _sent(conn)[1:]
    expected = renamed_objects(final, old_layout) + renamed_objects(new_layout, final)
    assert [statement.rsplit(' TO ', 1)[1] for statement in renamed] == [
        f'"{renamed_object.new_name}"' for renamed_object in expected
    ]
    assert set(names) <= {index.name for index in (*new_layout.indexes, *new_layout.upper_twins)}


# The view


def test_the_view_is_replaced_for_the_served_generation_within_a_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The generation is written as a number into the condition; each attempt is bounded,
    the wait for the creation lock as well as the view's."""
    db, conn = open_brand(monkeypatch)
    db.create_obs_general_view(_schema('obs_general'), 7, lock_wait_timeout_s=5, attempts=2)
    (cmd,) = conn.statements()
    assert cmd.startswith(
        f'SET LOCAL lock_timeout = 5000;\nSELECT pg_advisory_xact_lock({_CREATE_LOCK});\n'
        'CREATE OR REPLACE VIEW "opus_test"."obs_general" '
    )
    assert cmd.endswith(
        ' from "opus_test"."obs_general_rows" where '
        '"obs_general_rows"."added_generation" <= 7 AND '
        '("obs_general_rows"."removed_generation" IS NULL OR '
        '"obs_general_rows"."removed_generation" > 7)'
    )


@pytest.mark.parametrize('bound', [None, 5], ids=['unbounded', 'bounded'])
def test_a_view_the_server_will_not_replace_in_place_is_refused_saying_why(
    monkeypatch: pytest.MonkeyPatch, bound: int | None
) -> None:
    """The view in the schema was made from other columns; the error says so."""
    logger = Logger()
    refusal = psycopg.errors.InvalidTableDefinition('cannot drop columns from view')
    prefix = 'SET LOCAL lock_timeout' if bound is not None else _LIFT
    conn = Connection(refusals={prefix: refusal})
    db, _ = open_brand(monkeypatch, conn, logger=logger)
    with pytest.raises(ImportDBError) as raised:
        db.create_obs_general_view(_schema('obs_general'), 7, lock_wait_timeout_s=bound)
    message = str(raised.value)
    assert message.startswith('The view "obs_general" cannot be replaced in place')
    assert "made from this release's obs_general table schema" in message
    assert message.endswith('cannot drop columns from view')
    assert ('fatal', message) in logger.messages


def test_a_view_with_no_attempts_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Before anything is sent."""
    db, conn = open_brand(monkeypatch)
    with pytest.raises(ValueError, match='attempts must be at least 1'):
        db.create_obs_general_view(_schema('obs_general'), attempts=0)
    assert conn.events == []


# Statistics


def test_a_table_is_analyzed_with_no_lock_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """``obs_general`` is its base table."""
    db, conn = open_brand(monkeypatch)
    db.analyze_table('obs_general')
    assert conn.events == statement_events(_lifted('ANALYZE "opus_test"."obs_general_rows"'))


#: The vacuum that settles ``obs_general``'s base table.
_VACUUM = 'VACUUM (ANALYZE) "opus_test"."obs_general_rows"'

#: The session's ``lock_timeout`` as the stand-in reads it.
_SESSION_LOCK_TIMEOUT = '50s'

#: The events before the vacuum: the session's lock limit read and lifted for the session
#: in one unit, committed, then the connection put in autocommit.
_LIFTED_FOR_THE_SESSION = [
    'open',
    f'execute {locks.LOCK_TIMEOUT_QUERY} None',
    'fetchall',
    f"execute {ddl.SESSION_LOCK_TIMEOUT_STATEMENT} ['0']",
    'close',
    'commit',
    'autocommit True',
]

#: The events after the vacuum: the connection out of autocommit, and the session's lock
#: limit given back the value read, committed.
_SESSION_RESTORED = [
    'autocommit False',
    *statement_events(ddl.SESSION_LOCK_TIMEOUT_STATEMENT, [_SESSION_LOCK_TIMEOUT]),
]


def _settling() -> Connection:
    """Return a stand-in connection that reads the session's ``lock_timeout``."""
    return Connection({locks.LOCK_TIMEOUT_QUERY: [(_SESSION_LOCK_TIMEOUT,)]})


def test_a_table_is_settled_by_a_vacuum_in_autocommit_with_no_lock_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``obs_general`` is its base table; the session is as it was afterwards."""
    db, conn = open_brand(monkeypatch, _settling())

    db.settle_table('obs_general')

    assert conn.events == [
        *_LIFTED_FOR_THE_SESSION,
        *statement_events(_VACUUM),
        *_SESSION_RESTORED,
    ]
    assert conn.autocommit is False
    assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE


def test_a_refused_vacuum_is_fatal_and_leaves_the_session_as_it_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server's failure is raised as the import's, logged; the session is put back."""
    conn = _settling()
    conn.refusals = {'VACUUM': psycopg.errors.QueryCanceled('canceling statement')}
    logger = Logger()
    db, conn = open_brand(monkeypatch, conn, logger=logger)

    with pytest.raises(ImportDBError, match='canceling statement') as excinfo:
        db.settle_table('obs_general')

    assert isinstance(excinfo.value.__cause__, psycopg.errors.QueryCanceled)
    assert ('fatal', 'Failed to settle table "obs_general": canceling statement') in (
        logger.messages
    )
    assert conn.events == [
        *_LIFTED_FOR_THE_SESSION,
        'open',
        f'execute {_VACUUM} None',
        'rollback',
        'close',
        *_SESSION_RESTORED,
    ]
    assert conn.autocommit is False


def test_a_refused_lift_vacuums_nothing_and_leaves_autocommit_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lift's unit is rolled back, which undoes the session's setting with it."""
    conn = _settling()
    conn.refusals = {
        ddl.SESSION_LOCK_TIMEOUT_STATEMENT: [psycopg.errors.QueryCanceled('canceling statement')]
    }
    db, conn = open_brand(monkeypatch, conn)

    with pytest.raises(ImportDBError, match='canceling statement'):
        db.settle_table('obs_general')

    assert conn.events == [
        'open',
        f'execute {locks.LOCK_TIMEOUT_QUERY} None',
        'fetchall',
        f"execute {ddl.SESSION_LOCK_TIMEOUT_STATEMENT} ['0']",
        'rollback',
        'close',
    ]
    assert conn.autocommit is False


def test_a_table_is_not_settled_inside_a_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refused before anything is sent, since ``VACUUM`` runs in no transaction."""
    db, conn = open_brand(monkeypatch, _settling())

    with pytest.raises(ImportDBError, match='outside a transaction'), db.transaction():
        db.settle_table('obs_general')

    assert conn.events == ['rollback']
    assert conn.autocommit is False


def test_a_read_only_run_logs_the_vacuum_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not the read of the session's lock limit either, nor a change to autocommit."""
    logger = Logger()
    db, conn = open_brand(monkeypatch, _settling(), read_only=True, logger=logger)
    db.log_sql = True

    db.settle_table('obs_general')

    assert conn.events == []
    assert ('debug', f'[SIM]  SQL COMMAND: {_VACUUM} PARAMS: None') in logger.messages
    assert ('debug', '[SIM] Settled table "obs_general"') in logger.messages


# Keys


def test_a_tables_keys_are_read_without_their_twins(monkeypatch: pytest.MonkeyPatch) -> None:
    """A twin is an expression index and is no key; names are the import's."""
    conn = Connection(
        {
            keys.INDEXES_QUERY: [
                ('cart', 'cart__pkey', True, True, ['id'], False),
                ('cart', 'cart__session_id__idx', False, False, ['session_id'], False),
                ('cart', 'cart__session_id__upper__idx', False, False, [], True),
                ('obs_general_rows', 'obs_general_rows__pkey', True, True, ['id'], False),
            ],
            keys.FOREIGN_KEYS_QUERY: [
                (
                    'cart',
                    'cart__obs_general_id__fkey',
                    'obs_general_id',
                    'obs_general_rows',
                    'id',
                    'c',
                ),
                ('definitions', 'definitions__context__fkey', 'context', 'contexts', 'name', 'r'),
            ],
        }
    )
    db, conn = open_brand(monkeypatch, conn)
    assert db.read_table_keys() == {
        'cart': [
            TableKey('primary', ('id',)),
            TableKey('key', ('session_id',)),
            TableKey('foreign', ('obs_general_id',), ('obs_general', ('id',)), 'cascade'),
        ],
        'obs_general': [TableKey('primary', ('id',))],
        'definitions': [
            TableKey('foreign', ('context',), ('contexts', ('name',)), 'restrict'),
        ],
    }
    assert conn.events == [
        *query_events(keys.INDEXES_QUERY, ['opus_test']),
        *query_events(keys.FOREIGN_KEYS_QUERY, ['opus_test']),
    ]


def test_each_key_is_a_statement_building_its_index_and_its_twin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Labeled by the key, counting the indexes it builds, with no estimate."""
    db, conn = open_brand(monkeypatch)
    statements = db.add_keys_statements(
        _LONG, _LONG_SCHEMA, [TableKey('key', ('title_long_enough_to_cut_its_index_names',))], None
    )
    assert [(s.label, s.space_bytes, s.sort_bytes, s.key_count) for s in statements] == [
        ('KEY (title_long_enough_to_cut_its_index_names)', 0, 0, 2)
    ]
    assert statements[0].sql == _lifted(
        f'CREATE INDEX "{_LONG}__title_long__06ffa9d6" ON "opus_test"."{_LONG}" '
        '("title_long_enough_to_cut_its_index_names" ASC)',
        f'CREATE INDEX "{_LONG}__title_long__657524a0" ON "opus_test"."{_LONG}" '
        '((upper("title_long_enough_to_cut_its_index_names")) ASC)',
    )
    assert conn.events == []


def test_a_key_the_layout_lacks_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing is built that the layout does not give."""
    db, _conn = open_brand(monkeypatch)
    with pytest.raises(ValueError, match='has no key on state'):
        db.add_keys_statements(_LONG, _LONG_SCHEMA, [TableKey('key', ('state',))], None)


def test_a_foreign_key_is_added_checked_as_the_layout_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Onto ``obs_general_rows`` for ``obs_general``, cascading an update."""
    db, conn = open_brand(monkeypatch)
    key = TableKey('foreign', ('obs_general_id',), ('obs_general', ('id',)), 'cascade')
    assert db.add_foreign_key_statement('cart', key) == _lifted(
        'ALTER TABLE "opus_test"."cart" ADD CONSTRAINT "cart__obs_general_id__fkey" '
        'FOREIGN KEY ("obs_general_id") REFERENCES "opus_test"."obs_general_rows" ("id") '
        'ON UPDATE CASCADE ON DELETE CASCADE'
    )
    assert conn.events == []


def test_foreign_keys_are_added_one_at_a_time_with_checks_left_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No setting is sent around them: PostgreSQL's keys stay checked."""
    db, conn = open_brand(monkeypatch)
    key = TableKey('foreign', ('context',), ('contexts', ('name',)), 'restrict')
    sql = db.add_foreign_key_statement('definitions', key)
    statement = IndexStatement(sql, 'definitions:FK', 0, 0, 0)
    timed = db.add_foreign_keys([statement, statement])
    assert [label for label, _seconds in timed] == ['definitions:FK', 'definitions:FK']
    assert conn.events == [*statement_events(sql), *statement_events(sql)]


def test_the_index_build_is_left_to_the_servers_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """No budget, and nothing sent to prepare a session or size a sort."""
    db, conn = open_brand(monkeypatch)
    assert db.index_space_budget('/var/tmp/mysql_ddl') is None
    db._prepare_index_session(4, '/var/tmp/mysql_ddl')
    db._size_index_sort(1 << 30, 2)
    assert conn.events == []


# The next id


@pytest.mark.parametrize(
    ('largest', 'next_id', 'restart'),
    [(None, 5, 5), (3, 5, 5), (9, 5, 10)],
    ids=['empty', 'above-the-largest', 'at-or-below-the-largest'],
)
def test_the_next_id_is_never_one_a_row_holds(
    monkeypatch: pytest.MonkeyPatch, largest: int | None, next_id: int, restart: int
) -> None:
    """As ``AUTO_INCREMENT = n`` is on MySQL, the table locked from the read to the restart."""
    max_query = 'SELECT max("id") FROM "user_searches"'
    conn = Connection({keys.IDENTITY_COLUMN_QUERY: [('id',)], max_query: [(largest,)]})
    db, conn = open_brand(monkeypatch, conn)
    db.set_next_id('user_searches', next_id)
    lock = _lifted('LOCK TABLE "opus_test"."user_searches" IN ACCESS EXCLUSIVE MODE')
    restart_cmd = (
        f'ALTER TABLE "opus_test"."user_searches" ALTER COLUMN "id" RESTART WITH {restart}'
    )
    assert conn.events == [
        *query_events(keys.IDENTITY_COLUMN_QUERY, ['opus_test', 'user_searches']),
        *['open', f'execute {lock} None', 'close'],
        *['open', f'execute {max_query} None', 'fetchall', 'close'],
        *['open', f'execute {restart_cmd} None', 'close'],
        'commit',
    ]


def test_a_read_only_next_id_takes_no_lock_and_restarts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the reads are sent."""
    max_query = 'SELECT max("id") FROM "user_searches"'
    conn = Connection({keys.IDENTITY_COLUMN_QUERY: [('id',)], max_query: [(3,)]})
    db, conn = open_brand(monkeypatch, conn, read_only=True)
    db.set_next_id('user_searches', 5)
    assert conn.statements() == [keys.IDENTITY_COLUMN_QUERY, max_query]


def test_a_table_without_an_identity_has_no_next_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Naming the table."""
    db, _conn = open_brand(monkeypatch)
    with pytest.raises(ValueError, match='obs_files has no identity column'):
        db.set_next_id('obs_files', 3)


def test_the_body_table_is_named_as_the_import_names_a_body() -> None:
    """From a body's label name, as the import's categories are."""
    assert _TARGET_TABLE == 'obs_surface_geometry__s___2004____s____12'
