"""What the PostgreSQL brand sends to write and read rows, and what it makes of the answers.

Against the stand-in psycopg connection (`tests.opus_import._pg_standin`), each test pins
the statements of one operation, their parameters, their order and their commits:
inserts, upserts and their conflict targets, updates and the rows they count, counters
and the cart, deletes, reads whole and streamed, the junction comparison, row locks, the
bulk load's ``COPY`` and the bytes it writes for each type of value, the text check that
refuses a value of an ASCII column before anything is sent, and the sessions carried over
from another schema. What a write checks of a table's columns is read from the catalog
first, once.
"""

from __future__ import annotations

import datetime
import importlib
import json
import re
from collections.abc import Generator
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import opus_import
from opus_import.importdb.definition import (
    TABLE_SCHEMA_DIR,
    packaged_table_definition,
    table_definition,
)
from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.pg_layout.schema_files import described_table_layout
from opus_import.importdb.postgresql import catalog, reads, writes
from opus_import.importdb.postgresql.connection import MAX_BOUND_PARAMETERS, CopyRows
from opus_import.importdb.rows import INSERT_PACKET_ROWS

from ._pg_standin import (
    SCHEMA,
    Connection,
    Logger,
    open_brand,
    query_events,
    statement_events,
)

psycopg = pytest.importorskip('psycopg')

#: What the catalog says of the test table ``t``, which has no packaged schema: a key, a
#: ``c_upper`` column, an ``icu_level1`` one and an integer, for `catalog.COLUMNS_QUERY`
#: and `writes.WRITE_COLUMNS_QUERY`.
_T_COLUMNS = [
    ('id', None, True, 'integer', 'b'),
    ('code', None, False, 'character varying(20)', 'b'),
    ('name', None, False, 'character varying(40)', 'b'),
    ('n', None, False, 'integer', 'b'),
]
_T_WRITE_COLUMNS = [
    ('id', None, False),
    ('code', 'C', False),
    ('name', 'case_accent_insensitive', False),
    ('n', None, False),
]

#: The catalog's queries for ``t``, as the first write into it sends them.
_T_CATALOG_EVENTS = [
    *query_events(catalog.COLUMNS_QUERY, [SCHEMA, 't']),
    *query_events(writes.WRITE_COLUMNS_QUERY, [SCHEMA, 't']),
]


def _cursor_events(cmd: str, params: Any) -> list[str]:
    """Return the events of one statement whose row count is read, outside a transaction."""
    return ['open', f'execute {cmd} {params}', 'close', 'commit']


#: What the catalog says of some of the packaged ``obs_pds``'s columns: the key, an ASCII
#: string-search column and one that is not ASCII, both ``c_upper``.
_OBS_PDS_COLUMNS = [
    ('obs_general_id', None, True, 'integer', 'b'),
    ('opus_id', None, True, 'character varying(50)', 'b'),
    ('note', None, False, 'character varying(255)', 'b'),
]
_OBS_PDS_WRITE_COLUMNS = [
    ('obs_general_id', None, False),
    ('opus_id', 'C', False),
    ('note', 'C', False),
]


def _t_conn(**kwargs: Any) -> Connection:
    """Return a stand-in whose catalog describes the table ``t``."""
    answers = {
        catalog.COLUMNS_QUERY: _T_COLUMNS,
        writes.WRITE_COLUMNS_QUERY: _T_WRITE_COLUMNS,
        **kwargs.pop('answers', {}),
    }
    return Connection(answers, **kwargs)


def _obs_pds_conn() -> Connection:
    """Return a stand-in whose catalog describes some columns of ``obs_pds``."""
    return Connection(
        {
            catalog.COLUMNS_QUERY: _OBS_PDS_COLUMNS,
            writes.WRITE_COLUMNS_QUERY: _OBS_PDS_WRITE_COLUMNS,
        }
    )


#: Each stand-in, by the table its catalog describes.
_TABLE_CONNS = {'t': _t_conn, 'obs_pds': _obs_pds_conn}


# The stand-in.


def test_the_stand_in_gives_each_statement_apart_from_its_parameters() -> None:
    """A statement with several parameters, and one with none, come back whole."""
    conn = Connection()
    with conn.cursor() as cur:
        cur.execute('SELECT %s, %s', [1, 2])
        cur.execute('SELECT 1')
    assert conn.statements() == ['SELECT %s, %s', 'SELECT 1']
    assert conn.executed == [('SELECT %s, %s', [1, 2]), ('SELECT 1', None)]


# Values.


def test_a_bool_is_sent_as_the_smallint_mysqls_driver_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every format psycopg may choose sends a bool as the integer 1 or 0, typed smallint."""
    _db, conn = open_brand(monkeypatch)
    for form in (psycopg.adapt.PyFormat.AUTO, psycopg.adapt.PyFormat.TEXT):
        dumper = conn.adapters.get_dumper(bool, form)(bool)
        assert dumper.oid == psycopg.postgres.types['int2'].oid
        assert (dumper.dump(True), dumper.dump(False)) == (b'1', b'0')


# Inserts.


def test_an_insert_checks_the_tables_columns_once_then_sends_its_sorted_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row's columns go sorted, every value a parameter; the catalog is read once."""
    db, conn = open_brand(monkeypatch, _t_conn())
    db.insert_row('t', {'n': 3, 'code': 'A', 'id': 1})
    db.insert_row('t', {'n': 4, 'code': 'B', 'id': 2})
    assert conn.events == [
        *_T_CATALOG_EVENTS,
        *statement_events('INSERT INTO "t" ("code","id","n") VALUES (%s,%s,%s)', ['A', 1, 3]),
        *statement_events('INSERT INTO "t" ("code","id","n") VALUES (%s,%s,%s)', ['B', 2, 4]),
    ]


def test_an_insert_returns_the_identity_it_generates_for_last_insert_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The statement returns the identity column's value, which is the last insert id."""
    conn = Connection(
        {
            catalog.COLUMNS_QUERY: [('process_id', None, True, 'integer', 'b')],
            writes.WRITE_COLUMNS_QUERY: [('process_id', None, True), ('host', None, False)],
            'INSERT': [(17,)],
        }
    )
    db, conn = open_brand(monkeypatch, conn)
    assert db.last_insert_id() == 0
    db.insert_row('import_process', {'host': 'h'})
    assert db.last_insert_id() == 17
    cmd = 'INSERT INTO "import_process" ("host") VALUES (%s) RETURNING "process_id"'
    assert conn.events[-5:] == ['open', f'execute {cmd} {["h"]}', 'fetchall', 'close', 'commit']


def test_an_insert_giving_the_identity_returns_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A row that names its identity value is a plain insert, and the last id stays."""
    conn = Connection(
        {
            catalog.COLUMNS_QUERY: [('process_id', None, True, 'integer', 'b')],
            writes.WRITE_COLUMNS_QUERY: [('process_id', None, True)],
        }
    )
    db, conn = open_brand(monkeypatch, conn)
    db.insert_row('import_process', {'process_id': 5})
    assert db.last_insert_id() == 0
    assert conn.statements()[-1] == 'INSERT INTO "import_process" ("process_id") VALUES (%s)'


def test_insert_rows_sends_a_packet_of_rows_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each row is a tuple of placeholders, the values in row order then column order."""
    db, conn = open_brand(monkeypatch, _t_conn())
    db.insert_rows('t', [{'id': 1, 'n': 5}, {'id': 2, 'n': None}])
    assert conn.events == [
        *_T_CATALOG_EVENTS,
        *statement_events('INSERT INTO "t" ("id","n") VALUES (%s,%s),(%s,%s)', [1, 5, 2, None]),
    ]


def test_keeping_existing_rows_is_a_targetless_on_conflict_do_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No target is named, so a row meeting any unique key is passed over."""
    db, conn = open_brand(monkeypatch, _t_conn())
    db.insert_rows_keeping_existing('t', 'id', [{'id': 1, 'n': 5}])
    db.insert_rows_keeping_existing('t', 'id', [])
    assert conn.events == [
        *_T_CATALOG_EVENTS,
        *statement_events(
            'INSERT INTO "t" ("id","n") VALUES (%s,%s) ON CONFLICT DO NOTHING', [1, 5]
        ),
    ]


def test_a_wide_tables_packets_bind_no_more_parameters_than_the_server_takes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A packet of `INSERT_PACKET_ROWS` rows of a table that wide would bind more than
    `MAX_BOUND_PARAMETERS`, so each packet of an insert, an upsert and an insert keeping
    existing rows carries as many rows as the limit allows, and every row is sent."""
    definition = packaged_table_definition('obs_ring_geometry')
    assert definition is not None
    columns = [column.name for column in definition.columns]
    width = len(columns)
    assert width * INSERT_PACKET_ROWS > MAX_BOUND_PARAMETERS
    rows = [dict.fromkeys(columns, number) for number in range(INSERT_PACKET_ROWS + 1)]
    db, conn = open_brand(monkeypatch)
    db.insert_rows('obs_ring_geometry', rows)
    db.upsert_rows('obs_ring_geometry', 'obs_general_id', rows)
    db.insert_rows_keeping_existing('obs_ring_geometry', 'obs_general_id', rows)
    writes_sent = [params for cmd, params in conn.executed if cmd.startswith('INSERT')]
    full = MAX_BOUND_PARAMETERS // width
    packets = [full] * (len(rows) // full) + [len(rows) % full]
    assert [len(params) // width for params in writes_sent] == packets * 3
    assert all(len(params) <= MAX_BOUND_PARAMETERS for params in writes_sent)


# Upserts.


#: A call of `upsert_row` or `upsert_rows` whose table is a module constant; the group is
#: the constant's name.
_UPSERT_CALL = re.compile(r'\.upsert_rows?\(\s*([A-Z_]+)\s*,')


def _upserted_tables() -> list[str]:
    """Return every table the import pipeline upserts into, read from its calls."""
    source = Path(opus_import.__file__).parent
    found: set[str] = set()
    for path in sorted(source.rglob('*.py')):
        if 'importdb' in path.relative_to(source).parts:
            continue
        text = path.read_text(encoding='utf-8')
        if '.upsert_row' not in text:
            continue
        module = importlib.import_module(
            '.'.join(('opus_import', *path.relative_to(source).with_suffix('').parts))
        )
        assert len(_UPSERT_CALL.findall(text)) == text.count('.upsert_row'), path
        found.update(getattr(module, name) for name in _UPSERT_CALL.findall(text))
    return sorted(found)


@pytest.mark.parametrize('table', _upserted_tables())
def test_an_upserted_tables_conflict_target_is_its_layouts_primary_key(table: str) -> None:
    """The one unique key the layout gives the table is what an upsert names."""
    schema = json.loads((TABLE_SCHEMA_DIR / f'{table}.json').read_text(encoding='utf-8'))
    layout = described_table_layout(table_definition(table, schema))
    assert writes.conflict_target(table) == layout.primary_key


def test_mult_groups_conflict_target_is_its_field_and_its_grouping() -> None:
    """The table every mult upsert writes is keyed on both columns."""
    assert writes.conflict_target('mult_group') == ('field_id', 'grouping')


def test_a_table_with_two_unique_keys_has_no_conflict_target() -> None:
    """``mult`` is unique on its id and on its value: no one target covers both."""
    with pytest.raises(ImportDBError, match='unique keys beside its primary key'):
        writes.conflict_target('mult')


def test_a_table_without_a_packaged_schema_has_no_conflict_target() -> None:
    """The key is never guessed."""
    with pytest.raises(ImportDBError, match='no packaged schema'):
        writes.conflict_target('no_such_table')


def test_an_upsert_updates_every_column_but_the_key_on_its_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every column but the caller's key takes the new row's value."""
    conn = Connection(
        {
            catalog.COLUMNS_QUERY: [('grouping', None, True, 'character varying(50)', 'b')],
            writes.WRITE_COLUMNS_QUERY: [
                ('field_id', None, False),
                ('grouping', 'case_accent_insensitive', False),
                ('disp_order', None, False),
            ],
        }
    )
    db, conn = open_brand(monkeypatch, conn)
    rows = [
        {'field_id': 3, 'grouping': 'Saturn', 'disp_order': 1},
        {'field_id': 3, 'grouping': 'Jupiter', 'disp_order': 2},
    ]
    db.upsert_rows('mult_group', 'grouping', rows)
    db.upsert_row('mult_group', 'grouping', {'grouping': 'Saturn'})
    assert conn.events[-8:] == [
        *statement_events(
            'INSERT INTO "mult_group" ("disp_order","field_id","grouping") '
            'VALUES (%s,%s,%s),(%s,%s,%s) '
            'ON CONFLICT ("field_id","grouping") DO UPDATE SET '
            '"disp_order"=EXCLUDED."disp_order","field_id"=EXCLUDED."field_id"',
            [1, 3, 'Saturn', 2, 3, 'Jupiter'],
        ),
        *statement_events('INSERT INTO "mult_group" ("grouping") VALUES (%s)', ['Saturn']),
    ]


# Updates.


def test_an_update_returns_the_rows_its_where_clause_matched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PostgreSQL's row count is the rows matched, changed or not; the columns' classes are
    read first, for the text check."""
    db, conn = open_brand(monkeypatch, _t_conn(rowcounts={'UPDATE': 4}))
    assert db.update_row('t', {'n': 1}, '"id" > %s', [0]) == 4
    assert conn.events == [
        *_T_CATALOG_EVENTS,
        *_cursor_events('UPDATE "t" SET "n"=%s WHERE "id" > %s', [1, 0]),
    ]


def test_a_conditional_update_updates_only_the_rows_a_value_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each new value is compared as stored: text by its bytes, a real to single
    precision, a date and time to the second; the count is the rows changed."""
    conn = Connection(
        {
            catalog.COLUMNS_QUERY: [
                ('state', None, True, 'import_bundle__state', 'e'),
                ('label', None, False, 'character varying(30)', 'b'),
                ('ratio', None, False, 'real', 'b'),
                ('started_at', None, False, 'timestamp(0) with time zone', 'b'),
                ('rows_done', None, False, 'bigint', 'b'),
            ],
        },
        rowcounts={'UPDATE': 1},
    )
    db, conn = open_brand(monkeypatch, conn)
    when = datetime.datetime(2026, 12, 18, 20, 0, 0)
    row = {'state': 'done', 'label': 'x', 'ratio': 0.1, 'started_at': when, 'rows_done': 9}
    assert db.conditional_update('import_bundle', row, '"bundle_id" = %s', ['B']) == 1
    cmd = (
        'UPDATE "import_bundle" SET "label"=%s,"ratio"=%s,"rows_done"=%s,"started_at"=%s,'
        '"state"=%s WHERE ("bundle_id" = %s) AND ('
        '"label" COLLATE "C" IS DISTINCT FROM %s OR '
        '"ratio" IS DISTINCT FROM CAST(%s AS real) OR '
        '"rows_done" IS DISTINCT FROM %s OR '
        '"started_at" IS DISTINCT FROM CAST(%s AS timestamp(0) with time zone) OR '
        '"state" IS DISTINCT FROM %s)'
    )
    values = ['x', 0.1, 9, when, 'done']
    assert conn.events[-4:] == _cursor_events(cmd, [*values, 'B', *values])


# Counters and the cart.


def test_a_counter_is_advanced_and_read_by_one_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    """The update returns the value it set."""
    db, conn = open_brand(monkeypatch, Connection({'UPDATE': [(8,)]}))
    assert db.increment_counter('mult_group', 'next_id', 'field_id', 3) == 8
    cmd = 'UPDATE "mult_group" SET "next_id" = "next_id" + 1 WHERE "field_id" = %s RETURNING "next_id"'
    assert conn.events == query_events(cmd, [3])


def test_a_counter_without_its_row_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """No row returned means no row has the key."""
    db, _conn = open_brand(monkeypatch)
    with pytest.raises(ImportDBError, match='no row whose field_id is 3'):
        db.increment_counter('mult_group', 'next_id', 'field_id', 3)


def test_the_cart_is_repointed_and_pruned_in_one_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The update and the delete share a cursor and one commit, each counted; the update
    matches OPUS ids without regard to case, as MySQL's collation of the column does."""
    db, conn = open_brand(monkeypatch, Connection(rowcounts={'UPDATE': 3, 'DELETE': 1}))
    assert db.repoint_cart(5) == (3, 1)
    in_old = '"o"."added_generation" <= %s AND ("o"."removed_generation" IS NULL OR "o"."removed_generation" > %s)'
    in_new = '"n"."added_generation" <= %s AND ("n"."removed_generation" IS NULL OR "n"."removed_generation" > %s)'
    update = (
        'UPDATE "cart" AS "c" SET "obs_general_id" = "n"."id" '
        'FROM "obs_general_rows" AS "o" JOIN "obs_general_rows" AS "n" '
        'ON upper("n"."opus_id") COLLATE "C" = upper("o"."opus_id") COLLATE "C" '
        f'AND {in_new} '
        f'WHERE "o"."id" = "c"."obs_general_id" AND NOT ({in_old})'
    )
    delete = (
        'DELETE FROM "cart" AS "c" USING "obs_general_rows" AS "o" '
        f'WHERE "o"."id" = "c"."obs_general_id" AND NOT ({in_old})'
    )
    assert conn.events == [
        'open',
        f'execute {update} {[5] * 4}',
        f'execute {delete} {[5] * 2}',
        'close',
        'commit',
    ]


# Deletes.


def test_a_delete_needs_a_where_clause_or_all_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clause, or every row when asked, never both and never neither."""
    db, conn = open_brand(monkeypatch)
    db.delete_rows('t', '"id" >= %s', [4])
    db.delete_rows('t', all_rows=True)
    with pytest.raises(ImportDBError, match='needs a WHERE clause'):
        db.delete_rows('t')
    assert conn.events == [
        *statement_events('DELETE FROM "t" WHERE "id" >= %s', [4]),
        *statement_events('DELETE FROM "t"', None),
    ]


def test_a_joined_delete_selects_its_rows_through_the_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The parent is joined with USING, the caller's clause kept whole."""
    db, conn = open_brand(monkeypatch)
    db.delete_joined_rows(
        'obs_files', 'obs_general_id', 'obs_general', 'id', '"p"."bundle_id" = %s', ['B']
    )
    assert conn.events == statement_events(
        'DELETE FROM "obs_files" AS "c" USING "obs_general_rows" AS "p" '
        'WHERE "p"."id" = "c"."obs_general_id" AND ("p"."bundle_id" = %s)',
        ['B'],
    )


# Reads.


def test_a_streamed_read_fetches_through_a_named_cursor_until_it_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows come a fetch at a time from a server-side cursor, in order."""
    monkeypatch.setattr(reads, 'STREAM_FETCH_ROWS', 2)
    rows = [(1,), (2,), (3,)]
    db, conn = open_brand(monkeypatch, Connection({'SELECT "id"': rows}))
    assert list(db.stream_select('"id" FROM "t" WHERE "n" = %s', [7])) == rows
    assert conn.events == [
        f'open {reads.STREAM_CURSOR_NAME}',
        f'execute SELECT "id" FROM "t" WHERE "n" = %s {[7]}',
        'fetchmany 2',
        'fetchmany 2',
        'fetchmany 2',
        'close',
        'commit',
    ]


def test_a_streamed_read_closed_early_is_rolled_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reader that stops leaves no transaction open, and commits nothing."""
    monkeypatch.setattr(reads, 'STREAM_FETCH_ROWS', 2)
    db, conn = open_brand(monkeypatch, Connection({'SELECT "id"': [(1,), (2,), (3,)]}))
    stream = db.stream_select('"id" FROM "t"')
    assert isinstance(stream, Generator)
    assert next(stream) == (1,)
    stream.close()
    assert conn.events[-3:] == ['fetchmany 2', 'close', 'rollback']


def test_a_streamed_read_in_a_transaction_is_left_to_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Closed early inside a caller's transaction, the transaction's own end is the one."""
    db, conn = open_brand(monkeypatch, Connection({'SELECT "id"': [(1,), (2,)]}))
    with db.transaction():
        stream = db.stream_select('"id" FROM "t"')
        assert isinstance(stream, Generator)
        assert next(stream) == (1,)
        stream.close()
    assert conn.events[-2:] == ['close', 'commit']


def test_a_general_select_and_a_column_max_read_every_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller's query and the largest value are each one read."""
    db, conn = open_brand(
        monkeypatch, Connection({'SELECT MAX': [(9,)], 'SELECT "n"': [(1,), (2,)]})
    )
    assert db.general_select('"n" FROM "t"') == [(1,), (2,)]
    assert db.find_column_max('t', 'id') == 9
    assert conn.events == [
        *query_events('SELECT "n" FROM "t"', None),
        *query_events('SELECT MAX("id") FROM "t"', None),
    ]


@pytest.mark.parametrize(('first_id', 'params'), [(None, None), (40, [40, 40])])
def test_the_junction_comparison_reads_each_list_as_rows(
    monkeypatch: pytest.MonkeyPatch, first_id: int | None, params: list[int] | None
) -> None:
    """Two anti-joins over the list's elements, each an integer, counted together."""
    db, conn = open_brand(monkeypatch, Connection({'SELECT COUNT': [(2, 41)]}))
    found = db.list_junction_mismatches(
        'obs_general', 'target_name', 'obs_general_target_name', 'id', first_id
    )
    assert found == (2, 41)
    listed_from = '"t"."id" >= %s AND ' if first_id else ''
    linked_from = '"x"."obs_general_id" >= %s AND ' if first_id else ''
    listed = (
        '"obs_general_rows" AS "t" CROSS JOIN LATERAL '
        'jsonb_array_elements("t"."target_name") AS "j"("v")'
    )
    cmd = (
        'SELECT COUNT(DISTINCT "d"."obs"), MIN("d"."obs") FROM ('
        f'SELECT "t"."id" AS "obs" FROM {listed} WHERE {listed_from}NOT EXISTS '
        '(SELECT 1 FROM "obs_general_target_name" AS "x" WHERE "x"."mult_id" = '
        '("j"."v")::integer AND "x"."obs_general_id" = "t"."id") UNION ALL '
        'SELECT "x"."obs_general_id" FROM "obs_general_target_name" AS "x" WHERE '
        f'{linked_from}NOT EXISTS (SELECT 1 FROM {listed} WHERE "t"."id" = '
        '"x"."obs_general_id" AND ("j"."v")::integer = "x"."mult_id")) AS "d"'
    )
    assert conn.events == query_events(cmd, params)


def test_a_row_lock_skips_a_row_another_session_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both locks are FOR UPDATE SKIP LOCKED; none found is None."""
    db, conn = open_brand(monkeypatch, Connection({'SELECT "bundle_id"': [('B',)]}))
    assert (
        db.lock_first_row(
            'import_bundle', 'bundle_id', '"state" = %s', ['queued'], ['priority', 'id']
        )
        == 'B'
    )
    assert db.lock_row('import_bundle', ['state', 'process_id'], '"bundle_id" = %s', ['B']) is None
    assert conn.statements() == [
        'SELECT "bundle_id" FROM "import_bundle" WHERE "state" = %s '
        'ORDER BY "priority" DESC, "id" DESC LIMIT 1 FOR UPDATE SKIP LOCKED',
        'SELECT "state","process_id" FROM "import_bundle" WHERE "bundle_id" = %s FOR UPDATE SKIP LOCKED',
    ]


# The text check.


@pytest.mark.parametrize(
    ('row', 'message'),
    [
        (
            {'id': 1, 'code': 'É'},
            'Row 1 of 1 written to "t": its c_upper column "code" holds a character '
            "outside ASCII: 'É'",
        ),
        (
            {'id': 1, 'code': 'A '},
            'Row 1 of 1 written to "t": its c_upper column "code" ends in a space: \'A \'',
        ),
        (
            {'obs_general_id': 1, 'opus_id': 'co-iss-ñ1'},
            'Row 1 of 1 written to "obs_pds": its c_upper column "opus_id" holds a '
            "character outside ASCII: 'co-iss-ñ1'",
        ),
    ],
)
def test_text_an_ascii_column_cannot_hold_is_refused_before_anything_is_sent(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, Any], message: str
) -> None:
    """The error names the table, the column, its class and the row; nothing is sent.

    A ``c_upper`` column of a table with no packaged schema is held to ASCII, and one a
    packaged schema limits to ASCII is.
    """
    table = 't' if 'id' in row else 'obs_pds'
    logger = Logger()
    db, conn = open_brand(monkeypatch, _TABLE_CONNS[table](), logger=logger)
    with pytest.raises(ImportDBError) as raised:
        db.insert_row(table, row)
    assert str(raised.value) == message
    assert conn.events == [
        *query_events(catalog.COLUMNS_QUERY, [SCHEMA, table]),
        *query_events(writes.WRITE_COLUMNS_QUERY, [SCHEMA, table]),
    ]
    assert ('fatal', message) in logger.messages


@pytest.mark.parametrize('method', ['update_row', 'conditional_update'])
def test_an_update_assigning_text_a_column_class_cannot_hold_is_refused_before_it_is_sent(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """An assigned value is checked as an inserted one is; the condition's are not."""
    logger = Logger()
    db, conn = open_brand(monkeypatch, _t_conn(), logger=logger)
    message = 'Row 1 of 1 written to "t": its c_upper column "code" ends in a space: \'A \''
    with pytest.raises(ImportDBError) as raised:
        getattr(db, method)('t', {'code': 'A '}, '"name" = %s', ['É'])
    assert str(raised.value) == message
    assert conn.events == _T_CATALOG_EVENTS
    assert ('fatal', message) in logger.messages


#: Free text: a column of each text class that is not ASCII by its schema, and a value
#: outside ASCII ending in a space, which each is sent as it is.
_FREE_TEXT = [
    pytest.param('t', 'id', 'name', 'Io\u0301 ', id='icu_level1'),
    pytest.param('obs_pds', 'obs_general_id', 'note', 'Sánchez °C ', id='c_upper'),
]


@pytest.mark.parametrize(('table', 'key', 'column', 'value'), _FREE_TEXT)
def test_free_text_is_inserted_as_it_is(
    monkeypatch: pytest.MonkeyPatch, table: str, key: str, column: str, value: str
) -> None:
    """Neither a character outside ASCII nor a trailing space is refused."""
    db, conn = open_brand(monkeypatch, _TABLE_CONNS[table]())
    row = dict(sorted({key: 1, column: value}.items()))
    db.insert_row(table, row)
    listed = ','.join(f'"{name}"' for name in row)
    assert conn.events[-4:] == statement_events(
        f'INSERT INTO "{table}" ({listed}) VALUES (%s,%s)', list(row.values())
    )


@pytest.mark.parametrize(('table', 'key', 'column', 'value'), _FREE_TEXT)
def test_free_text_is_copied_as_it_is(
    monkeypatch: pytest.MonkeyPatch, table: str, key: str, column: str, value: str
) -> None:
    """The bulk load sends the value's UTF-8 bytes."""
    db, conn = open_brand(monkeypatch, _TABLE_CONNS[table]())
    db.bulk_load_rows(table, [{key: 1, column: value}])
    fields = [text for _name, text in sorted({key: '1', column: value}.items())]
    written = ('\t'.join(fields) + '\n').encode()
    assert f'write_row {written!r}' in conn.events


@pytest.mark.parametrize(
    'value', [None, 5, 2.5, b'\xc3\x89', datetime.datetime(2026, 1, 1)], ids=repr
)
def test_only_text_is_checked(value: Any) -> None:
    """A value that is not text is the column type's to judge."""
    assert writes.text_problem(value) is None


@pytest.mark.parametrize(
    ('value', 'problem'),
    [
        ('VGISS_6210', None),
        ('', None),
        (' VG', None),
        ('VGÍSS', 'holds a character outside ASCII'),
        ('VG ', 'ends in a space'),
        ('VGÍ ', 'holds a character outside ASCII'),
    ],
)
def test_an_ascii_columns_text_is_ascii_without_a_trailing_space(
    value: str, problem: str | None
) -> None:
    """A character outside ASCII is reported before a trailing space."""
    assert writes.text_problem(value) == problem


# The bulk load.


def _bulk_conn(**kwargs: Any) -> Connection:
    """Return a stand-in describing ``t`` for a bulk load."""
    return _t_conn(**kwargs)


def test_a_bulk_load_copies_each_chunk_in_a_transaction_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chunks of `transaction_rows`, each a COPY of its rows, checked and committed."""
    db, conn = open_brand(monkeypatch, _bulk_conn())
    db.transaction_rows = 2
    db.bulk_load_rows('t', [{'id': 1, 'n': 4}, {'id': 2, 'n': None}, {'id': 3, 'n': 6}])
    copy = 'COPY "t" ("id","n") FROM STDIN'
    assert conn.events == [
        *_T_CATALOG_EVENTS,
        'open',
        f'copy {copy}',
        "write_row b'1\\t4\\n'",
        "write_row b'2\\t\\\\N\\n'",
        'end copy',
        'close',
        'commit',
        'open',
        f'copy {copy}',
        "write_row b'3\\t6\\n'",
        'end copy',
        'close',
        'commit',
    ]


@pytest.mark.parametrize(
    ('value', 'written'),
    [
        ('tab\there\\back\nline', b'tab\\there\\\\back\\nline\n'),
        (None, b'\\N\n'),
        (7, b'7\n'),
        (np.int64(7), b'7\n'),
        (2.5, b'2.5\n'),
        (np.float64(0.1), b'0.1\n'),
        (True, b'1\n'),
        (False, b'0\n'),
        (datetime.datetime(2026, 12, 18, 20, 0, 5), b'2026-12-18 20:00:05\n'),
        (np.str_('Io'), b'Io\n'),
    ],
    ids=repr,
)
def test_each_type_of_value_is_copied_as_the_connections_adapters_write_it(
    monkeypatch: pytest.MonkeyPatch, value: Any, written: bytes
) -> None:
    """The text format, with the brand's own bool dumper."""
    db, conn = open_brand(monkeypatch, _bulk_conn())
    db.bulk_load_rows('t', [{'n': value}])
    assert f'write_row {written!r}' in conn.events


def test_a_bulk_load_the_server_stores_short_is_an_error_rolled_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A count other than the chunk's fails the load, naming the table."""
    db, conn = open_brand(monkeypatch, _bulk_conn(rowcounts={'COPY': 1}))
    with pytest.raises(ImportDBError, match='the server stored 1 rows of 2'):
        db.bulk_load_rows('t', [{'id': 1}, {'id': 2}])
    assert conn.events[-3:] == ['end copy', 'close', 'rollback']


def test_a_bulk_loads_text_is_checked_before_the_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    """The row is numbered in the whole load, and nothing of its chunk is sent."""
    db, conn = open_brand(monkeypatch, _bulk_conn())
    db.transaction_rows = 2
    rows = [{'id': 1, 'code': 'A'}, {'id': 2, 'code': 'B'}, {'id': 3, 'code': 'C '}]
    with pytest.raises(ImportDBError, match=r'Row 3 of 3 written to "t": its c_upper column'):
        db.bulk_load_rows('t', rows)
    assert [event for event in conn.events if event.startswith('copy')] == [
        'copy COPY "t" ("code","id") FROM STDIN'
    ]


def test_copy_rows_give_each_rows_values_in_the_statements_order() -> None:
    """A row is read as it is written; the logged form names the count and columns."""
    rows = CopyRows([{'b': 2, 'a': 1}, {'b': 4, 'a': 3}], ['a', 'b'])
    assert (len(rows), list(rows), rows[1], rows[:1]) == (2, [(1, 2), (3, 4)], (3, 4), [(1, 2)])
    assert repr(rows) == '<2 rows of a, b>'


@pytest.mark.parametrize(
    ('read_only', 'bulk_load', 'line'),
    [
        (False, True, '  Bulk load path: COPY FROM STDIN'),
        (True, True, '  Bulk load path: insert_rows packets (a read-only run)'),
        (False, False, '  Bulk load path: insert_rows packets ([import] bulk_load is false)'),
    ],
)
def test_the_bulk_load_path_is_logged_at_connect(
    monkeypatch: pytest.MonkeyPatch, read_only: bool, bulk_load: bool, line: str
) -> None:
    """COPY unless the run is read-only or the configuration turns the bulk load off."""
    logger = Logger()
    open_brand(monkeypatch, read_only=read_only, bulk_load=bulk_load, logger=logger)
    assert ('info', line) in logger.messages


def test_foreign_keys_stay_checked_and_nothing_is_sent_to_stop_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The brand says it keeps them checked, and its switch sends nothing."""
    db, conn = open_brand(monkeypatch)
    assert db.keeps_foreign_keys_checked
    with db.foreign_keys_unchecked():
        pass
    assert conn.events == []


# Sessions carried over.


def test_sessions_and_carts_are_carried_over_from_another_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two reads, then four writes, all one transaction; the counts are the inserts'."""
    conn = Connection(
        {'SELECT count(*)': [(6,)], 'SELECT 1': [(1,)]},
        rowcounts={
            'DELETE FROM "cart"': 2,
            'DELETE FROM "django': 3,
            'INSERT INTO "django': 4,
            'INSERT INTO "cart"': 5,
        },
    )
    db, conn = open_brand(monkeypatch, conn)
    carried = db.carry_over_sessions('opus_old')
    assert (carried.sessions, carried.cart_rows, carried.source_cart_rows) == (4, 5, 6)
    assert conn.events[0] == 'open'
    assert conn.events[-2:] == ['close', 'commit']
    assert conn.statements() == [
        'SELECT 1 FROM "opus_old"."django_session" LIMIT 1',
        'SELECT count(*) FROM "opus_old"."cart"',
        'DELETE FROM "cart"',
        'DELETE FROM "django_session"',
        'INSERT INTO "django_session" ("session_key", "session_data", "expire_date") '
        'SELECT "session_key", "session_data", "expire_date" FROM "opus_old"."django_session" '
        'WHERE "expire_date" > statement_timestamp() '
        'AND "session_key" COLLATE "C" IN (SELECT "session_id" COLLATE "C" FROM "opus_old"."cart")',
        'INSERT INTO "cart" ("session_id", "obs_general_id", "opus_id", "recycled") '
        'SELECT "s"."session_key", "n"."id", "n"."opus_id", "c"."recycled" '
        'FROM "opus_old"."cart" AS "c" '
        'JOIN "obs_general" AS "n" '
        'ON upper("n"."opus_id") COLLATE "C" = upper("c"."opus_id") COLLATE "C" '
        'JOIN "django_session" AS "s" '
        'ON "s"."session_key" COLLATE "C" = "c"."session_id" COLLATE "C"',
    ]


def test_a_source_schema_named_as_a_mapped_table_keeps_its_own_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source schema ``obs_general`` is read as itself, not as ``obs_general_rows``."""
    conn = Connection({'SELECT count(*)': [(0,)], 'SELECT 1': [(1,)]})
    db, conn = open_brand(monkeypatch, conn)
    db.carry_over_sessions('obs_general')
    assert conn.statements()[:2] == [
        'SELECT 1 FROM "obs_general"."django_session" LIMIT 1',
        'SELECT count(*) FROM "obs_general"."cart"',
    ]


@pytest.mark.parametrize(
    ('source', 'read_only', 'reason'),
    [
        (SCHEMA, False, 'is the schema it would write into'),
        ('opus_old', True, 'the connection is read-only'),
        ('bad"name', False, 'Unsafe SQL identifier'),
    ],
)
def test_a_carry_over_that_could_not_copy_anything_is_refused_before_any_statement(
    monkeypatch: pytest.MonkeyPatch, source: str, read_only: bool, reason: str
) -> None:
    """This schema itself, a read-only connection, or a name that is no identifier."""
    db, conn = open_brand(monkeypatch, read_only=read_only)
    with pytest.raises(ImportDBError, match=reason):
        db.carry_over_sessions(source)
    assert conn.events == []
