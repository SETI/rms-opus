"""The database layer's row operations on a real server, with one set of expectations.

Each test runs on the brand the suite's credentials name
(`import_tests.tools.db_credentials`), as ``test_session_layer.py`` does: MySQL unless
``OPUS_TEST_DB_BRAND`` or the configuration's ``[database] brand`` says ``PostgreSQL``,
when ``OPUS_TEST_DB_DATABASE`` or ``[database] database`` names the database the tests
create their schemas in. Every table is created through the layer from a table schema,
packaged or written here, except Django's ``django_session``, which Django creates and
the test creates as Django does. Each test works in schemas of its own, dropped on the
way out.

What is checked is what a unit test against a stand-in cannot say: that each value
comes back as it went in, that a conflict has the same effect and a write the same
count, that a write of more values than PostgreSQL binds in one statement -- packets of
a wide table's rows, a chunk of ids -- is written whole, that the cart follows an OPUS id
differing only in case, that a bulk load stores every class of column and is refused text
an ASCII column cannot hold, that every write path stores free text outside ASCII and is
refused it in an ASCII column, that rows load parent first where the server checks
foreign keys while they load, that a streamed read returns every row, that a row lock
holds across connections, that sessions carry over between schemas, and that a duplicate
key inside a transaction leaves the connection usable.
"""

from __future__ import annotations

import datetime
import functools
import json
import logging
import os
from collections.abc import Generator
from typing import TYPE_CHECKING, Any

import numpy as np
import pdslogger
import pytest

from import_tests.tools import fixture_layout, golden_io
from opus_import import bundle_registry, generations, importdb
from opus_import.cli import _create_argument_parser
from opus_import.context import ImportContext
from opus_import.generations import GenerationState
from opus_import.importdb.definition import TABLE_SCHEMA_DIR
from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.mysql import BULK_LOAD_PATH_FILE
from opus_import.importdb.postgresql.connection import MAX_BOUND_PARAMETERS
from opus_import.importdb.postgresql.copy_load import BULK_LOAD_PATH_COPY
from opus_import.importdb.rows import INSERT_PACKET_ROWS
from opus_import.schema_version import SCHEMA_STATE_READY, SCHEMA_VERSION
from opus_import.steps import do_duplicate_ids, do_import_index, do_import_tables
from opus_import.table_keys import TableKey

if TYPE_CHECKING:
    from collections.abc import Iterator

    from import_tests.tools.golden_io import DatabaseCredentials
    from opus_import.importdb.super import ImportDBSuper

#: The suffix of the schemas this module's tests create.
_CASE = 'rows'

#: How long a second connection waits for a table lock, in milliseconds, where a test
#: asserts that nothing holds one.
_SHORT_LOCK_WAIT_MS = 2000

#: A table of every kind of column the layout gives, keyed on ``id``.
_KINDS: list[dict[str, Any]] = [
    {'field_name': 'id', 'field_type': 'uint4', 'field_key': 'primary', 'field_notnull': True},
    {'field_name': 'code', 'field_type': 'varchar20', 'field_charset': 'ascii'},
    {'field_name': 'name', 'field_type': 'varchar40'},
    {'field_name': 'm', 'field_type': 'mult_idx'},
    {'field_name': 'd', 'field_type': 'datetime'},
    {'field_name': 'r4', 'field_type': 'real4'},
    {'field_name': 'r8', 'field_type': 'real8'},
    {'field_name': 'flag', 'field_type': 'int1'},
    {'field_name': 'big', 'field_type': 'uint8'},
    {'field_name': 't', 'field_type': 'text'},
    {'field_name': 'j', 'field_type': 'json'},
    {'field_name': 'e', 'field_type': 'enum', 'field_enum_options': "'a','b'"},
]

#: The columns of `_KINDS`, in order.
_KIND_COLUMNS = [str(column['field_name']) for column in _KINDS]

#: A table of a counter, keyed on ``id``.
_COUNTER: list[dict[str, Any]] = [
    {'field_name': 'id', 'field_type': 'uint4', 'field_key': 'primary', 'field_notnull': True},
    {'field_name': 'n', 'field_type': 'uint4', 'field_notnull': True},
]

#: Django's ``django_session`` on each brand, as its migrations create it.
_DJANGO_SESSION = {
    'MYSQL': 'CREATE TABLE django_session (session_key VARCHAR(40) NOT NULL PRIMARY KEY, '
    'session_data LONGTEXT NOT NULL, expire_date DATETIME(6) NOT NULL)',
    'POSTGRESQL': 'CREATE TABLE django_session (session_key varchar(40) NOT NULL PRIMARY KEY, '
    'session_data text NOT NULL, expire_date timestamp with time zone NOT NULL)',
}


@functools.cache
def _logger() -> pdslogger.PdsLogger:
    """Return a quiet logger, created once: a `pdslogger.PdsLogger` name is one a process."""
    logger = pdslogger.PdsLogger('opus_import.import_tests.rows_layer')
    logger.set_level(logging.CRITICAL)
    return logger


def _is_postgresql(credentials: DatabaseCredentials) -> bool:
    """Return whether the credentials name PostgreSQL."""
    return credentials.brand.upper() == 'POSTGRESQL'


@pytest.fixture
def credentials(db_credentials: DatabaseCredentials) -> DatabaseCredentials:
    """Return the suite's credentials, skipping where they name nothing to run on."""
    brand = db_credentials.brand.upper()
    if brand not in _DJANGO_SESSION:
        pytest.skip(f'No row tests for the brand {db_credentials.brand!r}')
    if brand == 'POSTGRESQL':
        pytest.importorskip('psycopg')
        if not db_credentials.database:
            pytest.skip('The PostgreSQL credentials name no database to create a schema in')
    return db_credentials


def _admin(credentials: DatabaseCredentials, statement: str) -> None:
    """Run one statement outside the layer, in a connection of its own."""
    if _is_postgresql(credentials):
        import psycopg

        with psycopg.connect(
            host=credentials.host,
            dbname=credentials.database,
            user=credentials.user,
            password=credentials.password,
            autocommit=True,
        ) as conn:
            conn.execute(statement)
        return
    golden_io.execute(credentials, None, statement)


def _drop_schema(credentials: DatabaseCredentials, schema: str) -> None:
    """Drop a schema and everything in it, if the server has it."""
    if _is_postgresql(credentials):
        _admin(credentials, f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    else:
        _admin(credentials, f'DROP DATABASE IF EXISTS `{schema}`')


def _open(credentials: DatabaseCredentials, schema: str) -> ImportDBSuper:
    """Open the layer on the credentials' brand, as the pipeline opens it."""
    return importdb.get_db(
        credentials.brand,
        credentials.host,
        credentials.database,
        schema,
        credentials.user,
        credentials.password,
        logger=_logger(),
    )


@pytest.fixture
def schemas(credentials: DatabaseCredentials) -> Iterator[tuple[str, str]]:
    """Yield the names of this test's two schemas, dropped before and after.

    Yields:
        The schema the test writes, and a second one.
    """
    names = (
        fixture_layout.schema_name(os.getpid(), _CASE),
        fixture_layout.schema_name(os.getpid(), f'{_CASE}_other'),
    )
    for name in names:
        _drop_schema(credentials, name)
    yield names
    for name in names:
        _drop_schema(credentials, name)


@pytest.fixture
def db(credentials: DatabaseCredentials, schemas: tuple[str, str]) -> Iterator[ImportDBSuper]:
    """Yield the layer connected to this test's first schema, which it creates."""
    connection = _open(credentials, schemas[0])
    yield connection
    connection.close()


def _packaged(name: str) -> list[dict[str, Any]]:
    """Read a packaged table schema."""
    schema: list[dict[str, Any]] = json.loads(
        (TABLE_SCHEMA_DIR / f'{name}.json').read_text(encoding='utf-8')
    )
    return schema


def _rows(db: ImportDBSuper, cmd: str, params: Any = None) -> list[tuple[Any, ...]]:
    """Return a query's rows as tuples."""
    return [tuple(row) for row in db.general_select(cmd, params)]


def _obs_general_row(number: int, **values: Any) -> dict[str, Any]:
    """Return an ``obs_general`` row of every column its schema requires."""
    return {
        'id': number,
        'opus_id': f'obs-{number}',
        'bundle_id': 'B_1',
        'instrument_id': 1,
        'mission_id': 1,
        'inst_host_id': 1,
        'planet_id': 1,
        'target_name': '[]',
        'target_class': '[]',
        'quantity': 1,
        'observation_type': 1,
        generations.ADDED_GENERATION_COLUMN: 1,
        generations.REMOVED_GENERATION_COLUMN: None,
        **values,
    }


def _add_foreign_key(db: ImportDBSuper, table: str) -> None:
    """Give a table the foreign key its schema declares on ``obs_general``."""
    key = TableKey('foreign', ('obs_general_id',), ('obs_general', ('id',)), 'restrict')
    db.run_ddl(db.add_foreign_key_statement(table, key))


# Values.


_VALUES = {
    'id': 1,
    'code': 'AB-1',
    'name': 'Io',
    'm': 3,
    'd': datetime.datetime(2026, 12, 18, 20, 0, 5),
    'r4': 0.1,
    'r8': np.float64(0.25),
    'flag': True,
    'big': 2**40,
    't': np.str_("tab\there, back\\slash, new\nline, quote's"),
    'j': '[1, 2]',
    'e': 'b',
}

#: What `_VALUES` reads back as on either brand.
_READ = (
    1,
    'AB-1',
    'Io',
    3,
    datetime.datetime(2026, 12, 18, 20, 0, 5),
    0.1,
    0.25,
    1,
    2**40,
    "tab\there, back\\slash, new\nline, quote's",
    '[1, 2]',
    'b',
)


@pytest.mark.parametrize('how', ['insert_row', 'insert_rows', 'bulk_load_rows'])
def test_each_type_of_value_comes_back_as_it_went_in(db: ImportDBSuper, how: str) -> None:
    """Whatever path writes it, and whether it is read whole or streamed."""
    db.create_table('kinds', _KINDS, ignore_if_exists=False)
    nulls = dict.fromkeys(_KIND_COLUMNS[1:]) | {'id': 2}
    if how == 'insert_row':
        db.insert_row('kinds', _VALUES)
        db.insert_row('kinds', nulls)
    else:
        getattr(db, how)('kinds', [_VALUES, nulls])
    listed = ', '.join(db.quote_identifier(name) for name in _KIND_COLUMNS)
    query = f'{listed} FROM {db.quote_identifier("kinds")} ORDER BY {db.quote_identifier("id")}'
    expected = [_READ, (2, *[None] * (len(_KIND_COLUMNS) - 1))]
    assert _rows(db, query) == expected
    assert [tuple(row) for row in db.stream_select(query)] == expected


# Inserts and upserts under a conflict.


def test_an_upsert_updates_the_stored_row_and_keeping_existing_keeps_it(
    db: ImportDBSuper,
) -> None:
    """The key's row takes the upsert's values, keeps its own on a keeping insert, and a
    plain insert of the key fails as a duplicate."""
    db.create_table('mult_group', _packaged('mult_group'), ignore_if_exists=False)
    first = {'field_id': 3, 'grouping': 'Saturn', 'group_pin': None, 'group_rank': 1}
    db.upsert_rows('mult_group', 'grouping', [first, {**first, 'grouping': 'Jupiter'}])
    db.upsert_rows('mult_group', 'grouping', [{**first, 'group_rank': 5}])
    db.upsert_row('mult_group', 'grouping', {**first, 'grouping': 'Jupiter', 'group_pin': 2})
    db.insert_rows_keeping_existing('mult_group', 'field_id', [{**first, 'group_rank': 9}])
    with pytest.raises(ImportDBError) as raised, db.failures_expected():
        db.insert_row('mult_group', first)
    assert db.is_duplicate_key_error(raised.value)
    q = db.quote_identifier
    rows = _rows(
        db,
        f'{q("grouping")}, {q("group_pin")}, {q("group_rank")} FROM {q("mult_group")} '
        f'ORDER BY {q("group_rank")}',
    )
    assert rows == [('Jupiter', 2, 1), ('Saturn', None, 5)]


def test_a_duplicate_inside_a_transaction_leaves_the_connection_usable(
    db: ImportDBSuper,
) -> None:
    """The caller that expects a duplicate reads the stored row back afterwards, as
    the mult import does, and a later transaction commits."""
    db.create_table('mult_group', _packaged('mult_group'), ignore_if_exists=False)
    row = {'field_id': 3, 'grouping': 'Saturn', 'group_pin': None, 'group_rank': 1}
    db.insert_row('mult_group', row)

    def insert_twice() -> None:
        db.insert_row('mult_group', {**row, 'grouping': 'Mars'})
        db.insert_row('mult_group', row)

    with pytest.raises(ImportDBError) as raised:
        db.retrying('inserting a duplicate', insert_twice, expected=db.is_duplicate_key_error)
    assert db.is_duplicate_key_error(raised.value)
    q = db.quote_identifier
    assert _rows(db, f'{q("grouping")} FROM {q("mult_group")}') == [('Saturn',)]
    db.retrying('inserting', lambda: db.insert_row('mult_group', {**row, 'grouping': 'Mars'}))
    assert len(_rows(db, f'{q("grouping")} FROM {q("mult_group")}')) == 2


def test_packets_of_a_table_too_wide_for_the_servers_parameters_are_all_written(
    db: ImportDBSuper,
) -> None:
    """A packet of `INSERT_PACKET_ROWS` rows of ``obs_ring_geometry`` would bind more
    parameters than PostgreSQL's protocol carries: every row is inserted, upserted and
    passed over by an insert keeping existing rows all the same."""
    schema = _packaged('obs_ring_geometry')
    db.create_table('obs_ring_geometry', schema, ignore_if_exists=False)
    columns = [str(column['field_name']) for column in schema if 'field_name' in column]
    assert len(columns) * INSERT_PACKET_ROWS > MAX_BOUND_PARAMETERS
    rows = [
        {**dict.fromkeys(columns, 1.5), 'obs_general_id': number}
        for number in range(1, INSERT_PACKET_ROWS + 2)
    ]
    db.insert_rows('obs_ring_geometry', rows)
    db.upsert_rows(
        'obs_ring_geometry', 'obs_general_id', [{**row, 'ring_radius1': 2.5} for row in rows]
    )
    db.insert_rows_keeping_existing('obs_ring_geometry', 'obs_general_id', rows)
    q = db.quote_identifier
    assert _rows(
        db,
        f'COUNT(*), MIN({q("ring_radius1")}), MAX({q("ring_radius1")}) FROM {q("obs_ring_geometry")}',
    ) == [(len(rows), 2.5, 2.5)]


def test_last_insert_id_is_the_identity_the_last_insert_generated(db: ImportDBSuper) -> None:
    """Each insert into ``import_process`` takes the next id, which the connection gives."""
    db.create_table('import_process', _packaged('import_process'), ignore_if_exists=False)
    when = datetime.datetime(2026, 12, 18, 20, 0, 0)
    row = {
        'host': 'h',
        'pid': 1,
        'log_path': 'l',
        'started_at': when,
        'progress_at': when,
        'state': 'running',
    }
    ids = []
    for _ in range(2):
        with db.transaction():
            db.insert_row('import_process', row)
            ids.append(db.last_insert_id())
    assert ids == [ids[0], ids[0] + 1]
    assert ids[0] > 0


# Counts.


def test_an_update_counts_the_rows_matched_and_a_conditional_one_those_changed(
    db: ImportDBSuper,
) -> None:
    """Of two rows one already holding the values, both match and one changes; a value
    equal as stored -- a real to single precision, a time to the second -- is no change,
    and text differing only in case is."""
    db.create_table('kinds', _KINDS, ignore_if_exists=False)
    same = {'code': 'AB', 'r4': 0.1, 'd': datetime.datetime(2026, 1, 1, 0, 0, 0), 'e': 'a'}
    db.insert_rows('kinds', [{'id': 1, **same}, {'id': 2, **same, 'e': 'b'}])
    q = db.quote_identifier
    every = f'{q("id")} >= %s'
    assert db.update_row('kinds', {'e': 'a'}, every, [0]) == 2
    assert db.conditional_update('kinds', {'e': 'b'}, every, [0]) == 2
    assert db.conditional_update('kinds', {'e': 'b'}, every, [0]) == 0
    later = {'code': 'AB', 'r4': 0.1, 'd': datetime.datetime(2026, 1, 1, 0, 0, 0, 400_000)}
    assert db.conditional_update('kinds', later, every, [0]) == 0
    assert db.conditional_update('kinds', {'code': 'ab'}, f'{q("id")} = %s', [1]) == 1


def test_a_counter_advances_and_the_cart_follows_a_generation(db: ImportDBSuper) -> None:
    """The counter returns each new value; the cart's rows move to the generation's row
    of their OPUS id, or go."""
    db.create_table('counter', _COUNTER, ignore_if_exists=False)
    db.insert_row('counter', {'id': 1, 'n': 4})
    assert [db.increment_counter('counter', 'n', 'id', 1) for _ in range(2)] == [5, 6]
    with pytest.raises(ImportDBError):
        db.increment_counter('counter', 'n', 'id', 2)
    db.create_table('obs_general', _packaged('obs_general'), ignore_if_exists=False)
    db.create_table('cart', _packaged('cart'), ignore_if_exists=False)
    db.insert_rows(
        'obs_general',
        [
            _obs_general_row(1, opus_id='a', removed_generation=2),
            _obs_general_row(2, opus_id='b', removed_generation=2),
            _obs_general_row(3, opus_id='a', added_generation=2),
        ],
    )
    db.insert_rows(
        'cart',
        [
            {'id': 1, 'session_id': 's', 'obs_general_id': 1, 'opus_id': 'a', 'recycled': 0},
            {'id': 2, 'session_id': 's', 'obs_general_id': 2, 'opus_id': 'b', 'recycled': 0},
        ],
    )
    assert db.repoint_cart(2) == (1, 1)
    assert db.repoint_cart(2) == (0, 0)
    q = db.quote_identifier
    assert _rows(db, f'{q("id")}, {q("obs_general_id")} FROM {q("cart")}') == [(1, 3)]


def test_the_cart_follows_an_opus_id_differing_only_in_case(db: ImportDBSuper) -> None:
    """The generation's row whose OPUS id differs from the cart row's observation's in
    case alone is the same observation, as MySQL's collation of the column compares them,
    and as duplicate detection and the carrying over of carts do."""
    db.create_table('obs_general', _packaged('obs_general'), ignore_if_exists=False)
    db.create_table('cart', _packaged('cart'), ignore_if_exists=False)
    db.insert_rows(
        'obs_general',
        [
            _obs_general_row(1, opus_id='co-v1', removed_generation=2),
            _obs_general_row(2, opus_id='CO-V1', added_generation=2),
        ],
    )
    db.insert_rows(
        'cart',
        [{'id': 1, 'session_id': 's', 'obs_general_id': 1, 'opus_id': 'co-v1', 'recycled': 0}],
    )
    assert db.repoint_cart(2) == (1, 0)
    q = db.quote_identifier
    assert _rows(db, f'{q("id")}, {q("obs_general_id")} FROM {q("cart")}') == [(1, 2)]


def test_more_ids_than_a_statements_parameters_are_retired_restored_and_deleted(
    db: ImportDBSuper,
) -> None:
    """The duplicate step's retirement, an abandon's restore and the deletion of
    observations each send a chunk of up to ``transaction_rows`` ids, more than
    PostgreSQL's protocol binds as parameters of one statement, and each does all of it."""
    db.create_table('obs_general', _packaged('obs_general'), ignore_if_exists=False)
    db.create_table('obs_ring_geometry', _packaged('obs_ring_geometry'), ignore_if_exists=False)
    copies = MAX_BOUND_PARAMETERS + 2
    assert db.transaction_rows >= copies
    db.bulk_load_rows(
        'obs_general',
        [_obs_general_row(number, opus_id='co-v1') for number in range(1, copies + 1)],
    )
    db.insert_rows('obs_ring_geometry', [{'obs_general_id': copies}, {'obs_general_id': 1}])
    ctx = ImportContext(args=_create_argument_parser().parse_args([]), logger=_logger())
    ctx.db = db
    ctx.generation_state = GenerationState(
        SCHEMA_VERSION, SCHEMA_STATE_READY, 1, 2, 'writing', False
    )
    ctx.import_generation = 2
    q = db.quote_identifier
    removed = f'{q(generations.REMOVED_GENERATION_COLUMN)}'
    counts = f'COUNT(*), COUNT({removed}) FROM {q("obs_general")}'

    assert do_duplicate_ids.delete_duplicate_opus_ids(ctx)
    assert _rows(db, counts) == [(copies, copies - 1)]
    retired = list(range(1, copies))
    do_import_tables.restore_retired_rows(ctx, retired, 2)
    assert _rows(db, counts) == [(copies, 0)]
    do_import_tables.delete_observations(ctx, retired)
    assert _rows(db, f'{q("id")} FROM {q("obs_general")}') == [(copies,)]
    assert _rows(db, f'{q("obs_general_id")} FROM {q("obs_ring_geometry")}') == [(copies,)]


# The bulk load.


def test_a_bulk_load_stores_every_class_of_column(db: ImportDBSuper) -> None:
    """Text limited to ASCII, other text, a mult field's column, a date and time, over
    more than one transaction."""
    schema = [*_KINDS, {'field_name': 'mf', 'field_type': 'varchar20', 'pi_form_type': 'GROUP'}]
    db.create_table('kinds', schema, ignore_if_exists=False)
    db.transaction_rows = 2
    rows = [
        {
            **dict.fromkeys(_KIND_COLUMNS),
            'id': number,
            'code': f'C-{number}',
            'name': f'Name {number} ',
            'd': datetime.datetime(2026, 1, number, 1, 2, 3),
            'mf': number,
        }
        for number in range(1, 6)
    ]
    db.bulk_load_rows('kinds', rows)
    q = db.quote_identifier
    read = _rows(
        db,
        f'{q("id")}, {q("code")}, {q("name")}, {q("d")}, {q("mf")} FROM {q("kinds")} ORDER BY {q("id")}',
    )
    assert [(*row[:4], str(row[4])) for row in read] == [
        (row['id'], row['code'], row['name'], row['d'], str(row['mf'])) for row in rows
    ]


@pytest.mark.parametrize(
    ('column', 'value', 'problem'),
    [
        ('code', 'É', 'c_upper column "code" holds a character outside ASCII'),
        ('code', 'AB ', 'c_upper column "code" ends in a space'),
    ],
)
def test_postgresql_refuses_text_an_ascii_column_cannot_hold(
    credentials: DatabaseCredentials,
    db: ImportDBSuper,
    column: str,
    value: str,
    problem: str,
) -> None:
    """The load fails naming the row and the column, and its chunk stores nothing."""
    if not _is_postgresql(credentials):
        pytest.skip(
            "MySQL's server refuses a character outside ASCII itself, and stores a trailing "
            'space, which its ASCII collation ignores'
        )
    db.create_table('kinds', _KINDS, ignore_if_exists=False)
    db.transaction_rows = 2
    rows = [{'id': 1, column: 'ok'}, {'id': 2, column: 'ok'}, {'id': 3, column: value}]
    with pytest.raises(ImportDBError, match=f'Row 3 of 3 written to "kinds": its {problem}'):
        db.bulk_load_rows('kinds', rows)
    q = db.quote_identifier
    assert _rows(db, f'{q("id")} FROM {q("kinds")} ORDER BY {q("id")}') == [(1,), (2,)]


@pytest.mark.parametrize('method', ['update_row', 'conditional_update'])
def test_postgresql_refuses_an_update_assigning_text_its_column_class_cannot_hold(
    credentials: DatabaseCredentials, db: ImportDBSuper, method: str
) -> None:
    """The update fails naming the column, and the stored row keeps its value."""
    if not _is_postgresql(credentials):
        pytest.skip('MySQL compares such text as its collation does')
    db.create_table('kinds', _KINDS, ignore_if_exists=False)
    db.insert_row('kinds', {'id': 1, 'code': 'OK'})
    q = db.quote_identifier
    with pytest.raises(ImportDBError, match='its c_upper column "code" ends in a space'):
        getattr(db, method)('kinds', {'code': 'AB '}, f'{q("id")} = %s', [1])
    assert _rows(db, f'{q("code")} FROM {q("kinds")}') == [('OK',)]


# Free text, and the ASCII columns beside it.

#: A value of free text: letters outside ASCII, a character outside the Basic Multilingual
#: Plane, a symbol, and a trailing space.
_FREE_TEXT = 'Sánchez, Ío, \U0001d6fc and 5 °C '

#: A value an ASCII column cannot hold.
_NOT_ASCII = 'co-iss-ñ1460960653'

#: Each packaged table written below: the column identifying its row, and a row of every
#: column it requires, all ASCII.
_FREE_TEXT_TABLES: dict[str, tuple[str, dict[str, Any]]] = {
    'table_names': ('id', {'id': 1, 'table_name': 'obs_pds', 'label': 'PDS', 'disp_order': 1}),
    'obs_pds': (
        'obs_general_id',
        {
            'obs_general_id': 1,
            'opus_id': 'co-iss-n1460960653',
            'bundle_id': 'COISS_2001',
            'primary_filespec': 'COISS_2001/data/N1460960653_1.IMG',
            'note': 'none',
        },
    ),
}

#: What each brand's refusal of `_NOT_ASCII` in ``obs_pds.opus_id`` says, as a pattern.
_NOT_ASCII_REFUSALS = {
    'MYSQL': r'Incorrect string value',
    'POSTGRESQL': (
        r'Row 1 of 1 written to "obs_pds": its c_upper column "opus_id" holds a character '
        r'outside ASCII'
    ),
}

#: The bulk-load path each brand takes when its server allows the fast one.
_FAST_BULK_LOAD_PATHS = {'MYSQL': BULK_LOAD_PATH_FILE, 'POSTGRESQL': BULK_LOAD_PATH_COPY}

#: The write paths a value is written by below.
_WRITE_PATHS = ['insert_rows', 'bulk_load_rows', 'upsert_rows', 'update_row']


def _write(db: ImportDBSuper, path: str, table: str, values: dict[str, Any]) -> None:
    """Write `_FREE_TEXT_TABLES`' row of a table, with `values` over it, by one path.

    ``update_row`` inserts the row as it is first, then assigns `values` to it.
    """
    key, base = _FREE_TEXT_TABLES[table]
    row = {**base, **values}
    if path == 'insert_rows':
        db.insert_rows(table, [row])
    elif path == 'bulk_load_rows':
        db.bulk_load_rows(table, [row])
    elif path == 'upsert_rows':
        db.upsert_rows(table, key, [row])
    else:
        db.insert_rows(table, [base])
        db.update_row(table, values, f'{db.quote_identifier(key)} = %s', [base[key]])


@pytest.mark.parametrize('path', _WRITE_PATHS)
@pytest.mark.parametrize(
    ('table', 'column'),
    [
        pytest.param('table_names', 'label', id='icu_level1'),
        pytest.param('obs_pds', 'note', id='c_upper'),
    ],
)
def test_free_text_outside_ascii_is_stored_as_it_is(
    credentials: DatabaseCredentials, db: ImportDBSuper, table: str, column: str, path: str
) -> None:
    """A text column that is not ASCII by its schema, of either PostgreSQL class, stores
    the value by every write path and reads it back equal, on both brands."""
    db.create_table(table, _packaged(table), ignore_if_exists=False)
    assert db.bulk_load_path == _FAST_BULK_LOAD_PATHS[credentials.brand.upper()]
    _write(db, path, table, {column: _FREE_TEXT})
    q = db.quote_identifier
    assert _rows(db, f'{q(column)} FROM {q(table)}') == [(_FREE_TEXT,)]


@pytest.mark.parametrize('path', _WRITE_PATHS)
def test_an_ascii_column_refuses_text_outside_ascii(
    credentials: DatabaseCredentials, db: ImportDBSuper, path: str
) -> None:
    """``obs_pds.opus_id`` refuses what ``obs_pds.note`` stores, by every write path, on
    both brands, and the stored rows are as they were."""
    db.create_table('obs_pds', _packaged('obs_pds'), ignore_if_exists=False)
    pattern = _NOT_ASCII_REFUSALS[credentials.brand.upper()]
    with pytest.raises(ImportDBError, match=pattern):
        _write(db, path, 'obs_pds', {'opus_id': _NOT_ASCII})
    q = db.quote_identifier
    stored = [(_FREE_TEXT_TABLES['obs_pds'][1]['opus_id'],)] if path == 'update_row' else []
    assert _rows(db, f'{q("opus_id")} FROM {q("obs_pds")}') == stored


def _sink_context(db: ImportDBSuper) -> ImportContext:
    """Return a context of the pipeline's defaults on `db`, importing bundle ``B_1``."""
    ctx = ImportContext(args=_create_argument_parser().parse_args([]), logger=_logger())
    ctx.db = db
    ctx.import_generation = 1
    ctx.bundle_ids = bundle_registry.BundleIds(
        bundle_registry.BundleRange(
            1, 'B_1', 1, 1, 1000, 'importing', datetime.datetime(2026, 1, 1)
        )
    )
    return ctx


def test_rows_load_whole_whatever_order_their_tables_fill_in(db: ImportDBSuper) -> None:
    """A junction table fills a transaction before ``obs_general`` does. Where the server
    checks the foreign key while rows load, the observation's row is loaded first; where
    the load turns the checks off, as a bundle's does, each table loads alone. Either way
    every row is stored."""
    db.create_table('obs_general', _packaged('obs_general'), ignore_if_exists=False)
    db.create_table(
        'obs_general_target_name', _packaged('obs_general_target_name'), ignore_if_exists=False
    )
    _add_foreign_key(db, 'obs_general_target_name')
    db.transaction_rows = 2
    ctx = _sink_context(db)
    schemas = {'obs_general': _packaged('obs_general')}
    junctions = {'obs_general': ['target_name']}
    sink = do_import_index.TableRowSink(
        ctx, ['obs_general'], junctions, parents=do_import_index._parents(ctx, schemas, junctions)
    )
    with db.foreign_keys_unchecked():
        sink.add('obs_general', _obs_general_row(10, target_name='[4, 9]'))
        sink.add('obs_general', _obs_general_row(11, target_name='[4]'))
        sink.finish()
    expected_first = (
        ['obs_general', 'obs_general_target_name']
        if db.keeps_foreign_keys_checked
        else ['obs_general_target_name', 'obs_general']
    )
    assert list(sink.first_loaded) == expected_first
    q = db.quote_identifier
    assert _rows(db, f'COUNT(*) FROM {q("obs_general_rows")}') == [(2,)]
    assert db.list_junction_mismatches(
        'obs_general', 'target_name', 'obs_general_target_name', 'id'
    ) == (0, None)


def test_postgresql_refuses_a_child_row_whose_parent_is_not_stored(
    credentials: DatabaseCredentials, db: ImportDBSuper
) -> None:
    """Its foreign keys stay checked inside the switch that turns MySQL's off."""
    if not _is_postgresql(credentials):
        pytest.skip("MySQL's switch turns the checks off")
    db.create_table('obs_general', _packaged('obs_general'), ignore_if_exists=False)
    db.create_table(
        'obs_general_target_name', _packaged('obs_general_target_name'), ignore_if_exists=False
    )
    _add_foreign_key(db, 'obs_general_target_name')
    with db.foreign_keys_unchecked(), pytest.raises(ImportDBError), db.failures_expected():
        db.bulk_load_rows('obs_general_target_name', [{'mult_id': 1, 'obs_general_id': 99}])


# Deletes, reads and the junction comparison.


def test_deletes_select_their_rows_directly_or_through_the_parent(db: ImportDBSuper) -> None:
    """A delete by a clause, and one of the rows joining a parent the clause selects."""
    db.create_table('obs_general', _packaged('obs_general'), ignore_if_exists=False)
    db.create_table(
        'obs_general_target_name', _packaged('obs_general_target_name'), ignore_if_exists=False
    )
    db.insert_rows(
        'obs_general',
        [_obs_general_row(1), _obs_general_row(2, bundle_id='B_2')],
    )
    db.insert_rows(
        'obs_general_target_name',
        [{'mult_id': m, 'obs_general_id': o} for o in (1, 2) for m in (4, 5)],
    )
    q = db.quote_identifier
    parent = q(db.JOINED_PARENT_ALIAS)
    db.delete_joined_rows(
        'obs_general_target_name',
        'obs_general_id',
        'obs_general',
        'id',
        f'{parent}.{q("bundle_id")} = %s',
        ['B_2'],
    )
    db.delete_rows('obs_general_target_name', f'{q("mult_id")} = %s', [5])
    assert _rows(
        db, f'{q("mult_id")}, {q("obs_general_id")} FROM {q("obs_general_target_name")}'
    ) == [(4, 1)]
    assert db.find_column_max('obs_general', 'id') == 2


def test_a_streamed_read_returns_every_row_in_order(
    db: ImportDBSuper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More rows than one fetch reads, on PostgreSQL's server-side cursor."""
    from opus_import.importdb.postgresql import reads

    monkeypatch.setattr(reads, 'STREAM_FETCH_ROWS', 7)
    db.create_table('counter', _COUNTER, ignore_if_exists=False)
    db.bulk_load_rows('counter', [{'id': number, 'n': number * 2} for number in range(1, 26)])
    q = db.quote_identifier
    streamed = list(
        db.stream_select(
            f'{q("id")}, {q("n")} FROM {q("counter")} WHERE {q("n")} > %s ORDER BY {q("id")}', [4]
        )
    )
    assert [tuple(row) for row in streamed] == [(number, number * 2) for number in range(3, 26)]


def _stream_table(db: ImportDBSuper, monkeypatch: pytest.MonkeyPatch) -> int:
    """Create a counter table of more rows than one fetch reads, ``n`` 0 in one late row.

    Returns:
        The server's id for the connection's session, read before any stream.
    """
    from opus_import.importdb.postgresql import reads

    monkeypatch.setattr(reads, 'STREAM_FETCH_ROWS', 7)
    db.create_table('counter', _COUNTER, ignore_if_exists=False)
    db.insert_rows('counter', [{'id': number, 'n': number % 20} for number in range(1, 26)])
    return int(_rows(db, 'pg_backend_pid()')[0][0])


def _assert_idle_holding_nothing(db: ImportDBSuper, backend: int) -> None:
    """Assert that a session is idle outside a transaction and another may alter its table.

    Parameters:
        db: The connection whose session is checked; a sibling is opened to check it.
        backend: The session's id on the server.
    """
    other = db.open_sibling_connection()
    try:
        state = _rows(other, 'state FROM pg_stat_activity WHERE pid = %s', [backend])
        assert state == [('idle',)]
        other.run_ddl(f"SET lock_timeout = '{_SHORT_LOCK_WAIT_MS}ms'")
        other.run_ddl('ALTER TABLE counter ADD COLUMN altered integer')
    finally:
        other.close()


def test_postgresql_a_stream_that_fails_in_a_fetch_leaves_the_connection_idle(
    credentials: DatabaseCredentials, db: ImportDBSuper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure past the first fetch is the import's error, and the next statement runs."""
    if not _is_postgresql(credentials):
        pytest.skip("MySQL's streamed read fails as the statement does")
    backend = _stream_table(db, monkeypatch)
    q = db.quote_identifier
    streamed: list[Any] = []
    with pytest.raises(ImportDBError, match='division by zero'):
        streamed.extend(db.stream_select(f'100 / {q("n")} FROM {q("counter")} ORDER BY {q("id")}'))
    assert len(streamed) == 14
    _assert_idle_holding_nothing(db, backend)
    assert _rows(db, f'COUNT(*) FROM {q("counter")}') == [(25,)]


def test_postgresql_a_stream_closed_early_leaves_the_connection_idle(
    credentials: DatabaseCredentials, db: ImportDBSuper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stream its reader stops holds no lock on the table it read."""
    if not _is_postgresql(credentials):
        pytest.skip("MySQL's streamed read holds the connection until it is read through")
    backend = _stream_table(db, monkeypatch)
    q = db.quote_identifier
    stream = db.stream_select(f'{q("id")} FROM {q("counter")} ORDER BY {q("id")}')
    assert isinstance(stream, Generator)
    assert tuple(next(stream)) == (1,)
    stream.close()
    _assert_idle_holding_nothing(db, backend)
    assert _rows(db, f'COUNT(*) FROM {q("counter")}') == [(25,)]


def test_a_junction_mismatch_is_counted_from_either_side(db: ImportDBSuper) -> None:
    """A listed id without its row, and a row whose id the list lacks, each count their
    observation; a scan from an id counts only from there."""
    db.create_table('obs_general', _packaged('obs_general'), ignore_if_exists=False)
    db.create_table(
        'obs_general_target_name', _packaged('obs_general_target_name'), ignore_if_exists=False
    )
    db.insert_rows(
        'obs_general',
        [
            _obs_general_row(1, target_name='[4, 5]'),
            _obs_general_row(2, target_name='[4]'),
            _obs_general_row(3, target_name='[6]'),
        ],
    )
    db.insert_rows(
        'obs_general_target_name',
        [
            {'mult_id': 4, 'obs_general_id': 1},
            {'mult_id': 4, 'obs_general_id': 2},
            {'mult_id': 7, 'obs_general_id': 2},
            {'mult_id': 6, 'obs_general_id': 3},
        ],
    )
    compare = functools.partial(
        db.list_junction_mismatches, 'obs_general', 'target_name', 'obs_general_target_name', 'id'
    )
    assert compare() == (2, 1)
    assert compare(2) == (1, 2)
    assert compare(3) == (0, None)


# Row locks.


def test_a_locked_row_is_skipped_by_another_connection(db: ImportDBSuper) -> None:
    """Until the holder's transaction ends, the other sees the next row, or none."""
    db.create_table('counter', _COUNTER, ignore_if_exists=False)
    db.insert_rows('counter', [{'id': 1, 'n': 1}, {'id': 2, 'n': 2}])
    other = db.open_sibling_connection()
    q = db.quote_identifier
    try:
        with db.transaction():
            assert db.lock_row('counter', ['id', 'n'], f'{q("id")} = %s', [2]) == (2, 2)
            assert other.lock_first_row('counter', 'id', f'{q("n")} > %s', [0], ['n']) == 1
            with other.transaction():
                assert other.lock_row('counter', ['id'], f'{q("id")} = %s', [2]) is None
        with other.transaction():
            assert other.lock_row('counter', ['id'], f'{q("id")} = %s', [2]) == (2,)
    finally:
        other.close()


# Sessions carried over.


def _session_tables(credentials: DatabaseCredentials, db: ImportDBSuper) -> None:
    """Create ``obs_general``, ``cart`` and Django's ``django_session`` in a schema."""
    db.create_table('obs_general', _packaged('obs_general'), ignore_if_exists=False)
    db.create_table('cart', _packaged('cart'), ignore_if_exists=False)
    db.run_ddl(_DJANGO_SESSION[credentials.brand.upper()])


def test_sessions_and_carts_carry_over_from_another_schema(
    credentials: DatabaseCredentials, db: ImportDBSuper, schemas: tuple[str, str]
) -> None:
    """Only unexpired sessions that own a cart row come across, and each cart row is
    joined to this schema's observation of its OPUS id, whatever its case."""
    source = _open(credentials, schemas[1])
    try:
        _session_tables(credentials, source)
        _session_tables(credentials, db)
        future = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) + datetime.timedelta(
            days=1
        )
        past = future - datetime.timedelta(days=3)
        source.insert_rows(
            'django_session',
            [
                {'session_key': 'live', 'session_data': 'x', 'expire_date': future},
                {'session_key': 'gone', 'session_data': 'y', 'expire_date': past},
                {'session_key': 'idle', 'session_data': 'z', 'expire_date': future},
            ],
        )
        source.insert_rows('obs_general', [_obs_general_row(1, opus_id='abc')])
        source.insert_rows(
            'cart',
            [
                {
                    'id': 1,
                    'session_id': 'live',
                    'obs_general_id': 1,
                    'opus_id': 'abc',
                    'recycled': 1,
                },
                {
                    'id': 2,
                    'session_id': 'gone',
                    'obs_general_id': 1,
                    'opus_id': 'abc',
                    'recycled': 0,
                },
            ],
        )
        db.insert_rows('obs_general', [_obs_general_row(7, opus_id='ABC')])
        carried = db.carry_over_sessions(schemas[1])
    finally:
        source.close()
    assert (carried.sessions, carried.cart_rows, carried.source_cart_rows) == (1, 1, 2)
    q = db.quote_identifier
    assert _rows(db, f'{q("session_key")} FROM {q("django_session")}') == [('live',)]
    assert _rows(
        db,
        f'{q("session_id")}, {q("obs_general_id")}, {q("opus_id")}, {q("recycled")} FROM {q("cart")}',
    ) == [('live', 7, 'ABC', 1)]


def test_a_carry_over_from_this_schema_is_refused(
    db: ImportDBSuper, schemas: tuple[str, str]
) -> None:
    """Emptying this schema's tables would empty the source."""
    with (
        pytest.raises(ImportDBError, match='the schema it would write into'),
        db.failures_expected(),
    ):
        db.carry_over_sessions(schemas[0])
