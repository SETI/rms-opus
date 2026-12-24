"""The flows the brand-independent layers own, run against a stand-in brand.

The brand here is no database: it renders each statement as a short tag, its driver is a
connection that records every statement, commit and rollback in order, and each hook it
implements records what it was handed. So each test pins what any brand gets from the
layers above it without writing the flow itself:

* **The catalog** (`opus_import.importdb.catalog.ImportDBCatalog`): table names read once
  and named logically, columns read once per table and forgotten after a definition
  changes, a table schema handed to the brand as a neutral definition with the keys it is
  created with, and each ``obs_`` and mult table settled by the finishing step, outside
  a transaction.
* **Rows** (`opus_import.importdb.rows.ImportDBRows`): batches split into packets of
  `opus_import.importdb.rows.INSERT_PACKET_ROWS`, an upsert's rows grouped by the columns
  they carry first.
* **The bulk load** (`opus_import.importdb.bulk_load.ImportDBBulkLoad`): chunks of
  ``transaction_rows``, the fall back to packets when the brand's fast path is refused,
  and a guard around each chunk's transaction.
* **A read-only run**: every write is logged and none is sent, and what the run reads
  back is answered from what it kept -- no table created, an update matching nothing, a
  conditional update reporting -1, a counter advanced in the run's own copy, a cart
  repointed nowhere, no named lock taken.
"""

from __future__ import annotations

import abc
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from opus_import.importdb.bulk_load import (
    BULK_LOAD_PATH_INSERT,
    BULK_LOAD_PATH_PREFIX,
    BulkLoadRefusedError,
)
from opus_import.importdb.definition import ColumnDefinition, TableDefinition
from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.index_build import IndexStatement
from opus_import.importdb.mysql import ImportDBMySQL
from opus_import.importdb.rows import INSERT_PACKET_ROWS, ImportDBRows
from opus_import.importdb.settings import ConnectionSettings
from opus_import.importdb.super import ImportDBSuper
from opus_import.steps import do_import_tables
from opus_import.table_keys import TableKey, create_time_keys, declared_keys

if TYPE_CHECKING:
    import pdslogger

    from opus_import.context import ImportContext

#: The fast path the stand-in brand names.
_FAST_PATH = 'stand-in load'


class _DriverError(Exception):
    """The stand-in driver's error."""


class _Cursor:
    """A cursor recording into its connection, answering queries from a table of rows."""

    def __init__(self, conn: _Connection) -> None:
        self._conn = conn
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, cmd: str, param_list: Any = None) -> None:
        self._conn.events.append(f'{cmd} {param_list}' if param_list is not None else cmd)
        self._rows = self._conn.answers.get(cmd, [])

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


class _Connection:
    """A connection recording statements, commits and rollbacks in order."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.answers: dict[str, list[tuple[Any, ...]]] = {}

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def commit(self) -> None:
        self.events.append('commit')

    def rollback(self) -> None:
        self.events.append('rollback')


class _Logger:
    """A logger keeping every message."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def log(self, level: str, message: str) -> None:
        self.messages.append((level, message))

    def text(self) -> str:
        """Return every message, one to a line."""
        return '\n'.join(message for _, message in self.messages)


class _Brand(ImportDBSuper):
    """A brand of tags: each hook records what it was handed and sends a tagged statement."""

    def __init__(self, *, read_only: bool = False, transaction_rows: int = 3) -> None:
        self.log = _Logger()
        super().__init__(
            ConnectionSettings('host', 'db', 'schema', 'user', 'password'),
            logger=cast('pdslogger.PdsLogger', self.log),
            read_only=read_only,
            transaction_rows=transaction_rows,
        )
        self.driver = _Connection()
        self.conn = self.driver
        self.calls: list[tuple[Any, ...]] = []
        self.listed_tables: list[str] = ['obs_general_rows', 'cart', 'mult_obs_general_planet_id']
        self.refuse_at: int | None = None

    @property
    def events(self) -> list[str]:
        """What the connection was sent, in order."""
        return self.driver.events

    def _run_statement(self, cur: Any, cmd: str, param_list: Any) -> None:
        cur.execute(cmd, param_list)

    def _translate_error(self, error: Exception) -> ImportDBError | None:
        return ImportDBError(error) if isinstance(error, _DriverError) else None

    def quote_identifier(self, s: str) -> str:
        return f'"{s}"'

    def _read_table_names(self) -> list[str]:
        self.calls.append(('read_table_names',))
        return list(self.listed_tables)

    def _read_columns(self, table_name: str) -> list[dict[str, Any]]:
        self.calls.append(('read_columns', table_name))
        return [{'field_name': 'id', 'field_type': 'uint4'}]

    def _create_table_statement(
        self, definition: TableDefinition, keys: Any, *, if_not_exists: bool
    ) -> str:
        self.calls.append(('create', definition, list(keys), if_not_exists))
        return f'CREATE {definition.name}'

    def _drop_table_statement(self, table_name: str) -> str:
        return f'DROP {table_name}'

    def _rename_tables_statement(self, renames: Any, schemas: Any) -> str:
        return 'RENAME ' + ','.join(f'{old}>{new}' for old, new in renames)

    def _execute_waiting_for_locks(
        self, cmd: str, what: str, *, lock_wait_timeout_s: int, attempts: int
    ) -> None:
        self.calls.append(('waiting', cmd, what, lock_wait_timeout_s, attempts))
        self._run(cmd, failure=None, mutates=True)

    def _analyze_table_statement(self, table_name: str) -> str:
        return f'ANALYZE {table_name}'

    def _settle_table(self, table_name: str) -> None:
        self._run(f'SETTLE {table_name}', failure='settle', mutates=True)

    def _obs_general_type(self) -> str | None:
        return 'view'

    def create_obs_general_view(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append(('view',))

    def _insert_packet(self, table_name: str, column_names: Any, rows: Any) -> None:
        self.calls.append(('insert', table_name, tuple(column_names), len(rows)))
        self._run(f'INSERT {table_name} {len(rows)}', failure='insert', mutates=True)

    def _upsert_packet(self, table_name: str, key_name: str, column_names: Any, rows: Any) -> None:
        self.calls.append(('upsert', table_name, key_name, tuple(column_names), len(rows)))
        self._run(f'UPSERT {table_name} {len(rows)}', failure='upsert', mutates=True)

    def _update_matched_rows(self, cmd: str, params: Any, failure: str) -> int:
        self.calls.append(('matched', cmd, list(params)))
        return 3

    def _update_changed_rows(self, cmd: str, params: Any, failure: str) -> int:
        self.calls.append(('changed', cmd, list(params)))
        return 2

    def _counter_statement(self, table_name: str, column: str, key_column: str) -> str:
        return f'COUNT {table_name}.{column} BY {key_column}'

    def _advance_counter(self, cmd: str, table_name: str, key_column: str, key: Any) -> int:
        self.calls.append(('advance', cmd, key))
        return 42

    def _repoint_cart_statements(self, generation: int) -> list[tuple[str, list[Any]]]:
        return [('POINT', [generation]), ('UNPOINT', [generation])]

    def _counted_writes(self, statements: Any, failure: str) -> list[int]:
        self.calls.append(('counted', [cmd for cmd, _ in statements]))
        return [5, 6]

    def _load_chunk(
        self, table_name: str, column_names: Any, rows: Any, start: int, end: int
    ) -> None:
        self.calls.append(('load', start, end))
        if self.refuse_at == start:
            raise BulkLoadRefusedError('the stand-in refused it')
        self._run(f'LOAD {start}-{end}', failure='load', mutates=True)

    def _wait_for_named_lock(self, name: str) -> None:
        self.calls.append(('lock', name))

    def _free_named_lock(self, name: str) -> None:
        self.calls.append(('unlock', name))

    def _prepare_index_session(self, workers: int, server_tmpdir: str | None) -> None:
        self.calls.append(('prepare', workers))

    def _size_index_sort(self, sort_bytes: int, key_count: int) -> None:
        self.calls.append(('size', sort_bytes, key_count))

    def close(self) -> None:
        return None

    def socket_descriptor(self) -> int | None:
        return None


def _unused(name: str) -> Any:
    """Return a method standing for an operation no test here reaches."""

    def method(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f'{name} is not a flow of the base layers')

    method.__name__ = name
    return method


# Every operation a brand writes whole, which no flow here calls.
_StandIn = cast(
    'type[_Brand]',
    abc.ABCMeta(
        '_StandIn',
        (_Brand,),
        {name: _unused(name) for name in sorted(_Brand.__abstractmethods__)},
    ),
)


def _db(**kwargs: Any) -> _Brand:
    """Return a stand-in brand with no statement sent yet."""
    return _StandIn(**kwargs)


def _rows(count: int, **extra: Any) -> list[dict[str, Any]]:
    """Return rows of an ``id`` and a ``value``, plus any further columns."""
    return [{'value': f'v{n}', 'id': n, **extra} for n in range(count)]


# ---- The catalog ----


def test_table_names_are_read_once_named_logically_and_sorted() -> None:
    """One read; ``obs_general``'s base table is ``obs_general``; prefixes filter."""
    db = _db()

    assert db.table_names() == ['cart', 'mult_obs_general_planet_id', 'obs_general']
    assert db.table_names('mult_') == ['mult_obs_general_planet_id']
    assert db.table_names(['obs_', 'cart']) == ['cart', 'obs_general']
    assert db.table_exists('CART')
    assert db.calls == [('read_table_names',)]

    db.forget_table_names()
    assert db.calls == [('read_table_names',), ('read_table_names',)]


def test_a_tables_columns_are_read_once_until_a_definition_changes() -> None:
    """The cache is cleared by every statement that changes a table's definition."""
    db = _db()
    db.table_info('cart')
    db.table_info('cart')
    db.run_ddl('ALTER cart')
    db.table_info('cart')

    assert [call for call in db.calls if call[0] == 'read_columns'] == [
        ('read_columns', 'cart'),
        ('read_columns', 'cart'),
    ]
    assert 'ALTER cart' in db.events


def test_create_table_hands_the_brand_a_definition_and_the_declared_keys() -> None:
    """A table that keeps its keys is created with every key its schema declares."""
    db = _db()
    schema: list[dict[str, Any]] = [
        {'field_name': 'id', 'field_type': 'uint4', 'field_key': 'primary'},
        {'field_name': 'note', 'field_type': 'varchar40', 'field_charset': 'ascii'},
        {'constraint': 'CONSTRAINT both UNIQUE (id,note)'},
        {'pi_referred_slug': 'elsewhere'},
    ]

    assert db.create_table('search_results', schema) is True

    ((_, definition, keys, if_not_exists),) = [c for c in db.calls if c[0] == 'create']
    assert [entry.name for entry in definition.entries] == ['id', 'note', 'both']
    assert definition.entries[1] == ColumnDefinition('note', 'varchar40', charset='ascii')
    assert keys == [TableKey('primary', ('id',))]
    assert if_not_exists is True
    assert db.table_exists('search_results')
    assert db.events == ['CREATE search_results', 'commit']
    assert ('debug', 'Created table "search_results"') in db.log.messages


def test_an_observation_table_is_created_with_its_load_keys_only() -> None:
    """A key-filtered table is handed the keys a load needs, not its secondary keys."""
    db = _db()
    # What a brand's constructor does, before any table is created.
    db.table_names()
    schema: list[dict[str, Any]] = [
        {'field_name': 'obs_general_id', 'field_type': 'uint4', 'field_key': 'primary'},
        {'field_name': 'opus_id', 'field_type': 'varchar40', 'field_key': True},
    ]

    db.create_table('obs_pds', schema, ignore_if_exists=False)

    ((_, _, keys, if_not_exists),) = [c for c in db.calls if c[0] == 'create']
    assert keys == create_time_keys('obs_pds', schema)
    assert keys != declared_keys(schema)
    assert if_not_exists is False


def test_a_table_the_catalog_knows_is_left_alone() -> None:
    """Nothing is rendered or sent for a table the names cache holds."""
    db = _db()

    assert db.create_table('cart', [{'field_name': 'id', 'field_type': 'uint4'}]) is False

    assert [c for c in db.calls if c[0] == 'create'] == []
    assert db.events == []


def test_a_read_only_run_creates_drops_analyzes_and_settles_nothing_and_says_so() -> None:
    """Each statement is skipped and logged; the names cache never gains a table."""
    db = _db(read_only=True)
    db.log_sql = True

    db.create_table('new_table', [{'field_name': 'id', 'field_type': 'uint4'}])
    db.drop_table('cart')
    db.analyze_table('obs_general')
    db.settle_table('obs_general')

    assert db.events == []
    assert not db.table_exists('new_table')
    # As a real run's would, the cache loses the table the run dropped.
    assert not db.table_exists('cart')
    log = db.log.text()
    for line in (
        '[SIM] Created table "new_table"',
        '[SIM] Dropped table "cart"',
        '[SIM] Analyzed table "obs_general"',
        '[SIM] Settled table "obs_general"',
        '[SIM]  SQL COMMAND: CREATE new_table',
        '[SIM]  SQL COMMAND: DROP cart',
        '[SIM]  SQL COMMAND: ANALYZE obs_general',
        '[SIM]  SQL COMMAND: SETTLE obs_general',
    ):
        assert line in log


def test_the_finishing_step_settles_each_observation_and_mult_table_in_order() -> None:
    """Each in a unit of its own, by its logical name; no other table, and no ANALYZE."""
    db = _db()
    db.listed_tables = ['obs_pds', 'cart', 'mult', 'obs_general_rows', 'mult_field', 'partables']

    do_import_tables.analyze_all_tables(cast('ImportContext', SimpleNamespace(db=db)))

    assert db.events == [
        'SETTLE mult',
        'commit',
        'SETTLE mult_field',
        'commit',
        'SETTLE obs_general',
        'commit',
        'SETTLE obs_pds',
        'commit',
    ]


def test_a_table_is_settled_only_outside_a_transaction() -> None:
    """Refused before anything is sent: each brand's statements end or refuse one."""
    db = _db()

    with pytest.raises(ImportDBError, match='outside a transaction'), db.transaction():
        db.settle_table('obs_pds')

    assert db.events == ['rollback']


def test_a_rename_waits_for_its_locks_and_renames_the_cached_names() -> None:
    """The brand runs the statement with a bounded wait; the cache follows the renames."""
    db = _db()
    db.table_names()

    db.rename_tables_atomically(
        [('cart', 'cart_old')], schemas={}, lock_wait_timeout_s=5, attempts=2
    )

    assert ('waiting', 'RENAME cart>cart_old', 'RENAME TABLE', 5, 2) in db.calls
    assert db.table_exists('cart_old')
    assert not db.table_exists('cart')


def test_a_read_only_rename_sends_nothing_and_keeps_the_names() -> None:
    """The statement is logged, not sent, and no lock is waited for."""
    db = _db(read_only=True)
    db.table_names()

    db.rename_tables_atomically(
        [('cart', 'cart_old')], schemas={}, lock_wait_timeout_s=5, attempts=2
    )

    assert db.events == []
    assert [c for c in db.calls if c[0] == 'waiting'] == []
    assert db.table_exists('cart')
    assert '[SIM] Renamed tables: RENAME cart>cart_old' in db.log.text()


def test_a_rename_with_no_attempts_is_refused_before_anything_runs() -> None:
    """At least one attempt."""
    db = _db()
    with pytest.raises(ValueError, match='attempts'):
        db.rename_tables_atomically([('a', 'b')], schemas={}, lock_wait_timeout_s=1, attempts=0)
    assert db.events == []


# ---- Packets ----


def test_insert_rows_sends_packets_of_the_packet_size() -> None:
    """Two full packets and the rest, each over the sorted columns."""
    db = _db()

    db.insert_rows('t', _rows(2 * INSERT_PACKET_ROWS + 1))

    assert db.calls == [
        ('insert', 't', ('id', 'value'), INSERT_PACKET_ROWS),
        ('insert', 't', ('id', 'value'), INSERT_PACKET_ROWS),
        ('insert', 't', ('id', 'value'), 1),
    ]


def test_a_wide_tables_packets_are_the_packet_size_where_the_brand_sets_no_limit() -> None:
    """The layer's own packet size does not depend on how many columns a row has: the
    MySQL brand, which does not change it, sends the same rows a statement for any width."""
    db = _db()
    columns = [f'c{number:03}' for number in range(200)]
    db.insert_rows('t', [dict.fromkeys(columns, 1)] * (INSERT_PACKET_ROWS + 1))
    db.upsert_rows('t', 'c000', [dict.fromkeys(columns, 1)] * (INSERT_PACKET_ROWS + 1))
    assert [call[-1] for call in db.calls] == [INSERT_PACKET_ROWS, 1] * 2
    assert ImportDBMySQL._packet_rows is ImportDBRows._packet_rows


def test_insert_rows_writes_nothing_for_no_rows_and_refuses_mixed_columns() -> None:
    """No rows, no statement; every row of a batch carries the same columns."""
    db = _db()
    db.insert_rows('t', [])
    assert db.calls == []

    with pytest.raises(AssertionError):
        db.insert_rows('t', [{'id': 1}, {'id': 2, 'value': 'x'}])
    assert db.calls == []


def test_upsert_rows_groups_rows_by_their_columns_then_sends_packets() -> None:
    """Groups in the order first seen; each group in packets."""
    db = _db()
    rows = [*_rows(INSERT_PACKET_ROWS + 1), {'id': 9}, *_rows(1, extra=1)]

    db.upsert_rows('t', 'id', rows)

    assert db.calls == [
        ('upsert', 't', 'id', ('id', 'value'), INSERT_PACKET_ROWS),
        ('upsert', 't', 'id', ('id', 'value'), 1),
        ('upsert', 't', 'id', ('id',), 1),
        ('upsert', 't', 'id', ('extra', 'id', 'value'), 1),
    ]


# ---- Updates, counters and the cart ----


def test_an_update_assigns_sorted_columns_then_the_where_parameters() -> None:
    """The statement is rendered here and handed to the brand, which counts the matches."""
    db = _db()

    assert db.update_row('t', {'b': 2, 'a': 1}, '"id"=%s', [7]) == 3
    assert db.conditional_update('t', {'a': 1}, '"id"=%s', [7]) == 2

    assert db.calls == [
        ('matched', 'UPDATE "t" SET "a"=%s,"b"=%s WHERE "id"=%s', [1, 2, 7]),
        ('changed', 'UPDATE "t" SET "a"=%s WHERE "id"=%s', [1, 7]),
    ]


def test_a_read_only_update_sends_nothing_and_reports_no_rows() -> None:
    """0 rows matched, and -1 for a conditional update, whose outcome is unknown."""
    db = _db(read_only=True)
    db.log_sql = True

    assert db.update_row('t', {'a': 1}, '"id"=%s', [7]) == 0
    assert db.conditional_update('t', {'a': 1}, '"id"=%s', [7]) == -1

    assert db.events == []
    assert db.calls == []
    assert db.log.text().count('[SIM]  SQL COMMAND: UPDATE "t" SET "a"=%s WHERE "id"=%s') == 2


def test_a_counter_is_advanced_by_the_brand() -> None:
    """A live run takes the brand's value."""
    db = _db()
    assert db.increment_counter('mult_field', 'last_id', 'field_id', 4) == 42
    assert db.calls == [('advance', 'COUNT mult_field.last_id BY field_id', 4)]


def test_a_read_only_counter_reads_the_row_once_and_counts_on_from_it() -> None:
    """The stored value is read once; each later addition advances the run's copy."""
    db = _db(read_only=True)
    read = 'SELECT "last_id" FROM "mult_field" WHERE "field_id"=%s'
    db.driver.answers[read] = [(7,)]

    assert db.increment_counter('mult_field', 'last_id', 'field_id', 4) == 8
    assert db.increment_counter('mult_field', 'last_id', 'field_id', 4) == 9

    assert db.events == [f'{read} [4]', 'commit']
    assert db.calls == []


def test_a_read_only_counter_with_no_row_fails() -> None:
    """A counter row that is not there is an error, as it is in a live run."""
    db = _db(read_only=True)
    with pytest.raises(ImportDBError, match='no row whose field_id is 4'):
        db.increment_counter('mult_field', 'last_id', 'field_id', 4)


def test_repointing_the_cart_runs_both_statements_as_one_counted_unit() -> None:
    """A live run returns the brand's counts; a read-only one sends nothing and moves nothing."""
    db = _db()
    assert db.repoint_cart(3) == (5, 6)
    assert db.calls == [('counted', ['POINT', 'UNPOINT'])]

    simulated = _db(read_only=True)
    simulated.log_sql = True
    assert simulated.repoint_cart(3) == (0, 0)
    assert simulated.events == []
    assert simulated.calls == []
    assert '[SIM]  SQL COMMAND: POINT PARAMS: [3]' in simulated.log.text()


# ---- The bulk load ----


def test_without_a_fast_path_a_bulk_load_is_packets() -> None:
    """Rows go as ``insert_rows`` does, a commit per packet, whatever the transaction size."""
    db = _db(transaction_rows=3)
    assert db.bulk_load_path == BULK_LOAD_PATH_INSERT

    db.bulk_load_rows('t', _rows(4))

    assert db.calls == [('insert', 't', ('id', 'value'), 4)]
    assert db.events == ['INSERT t 4', 'commit']


def test_a_fast_bulk_load_goes_in_chunks_of_the_transaction_size() -> None:
    """Each chunk is one load and one commit."""
    db = _db(transaction_rows=3)
    db.bulk_load_path = _FAST_PATH

    db.bulk_load_rows('t', _rows(7))

    assert db.calls == [('load', 0, 3), ('load', 3, 6), ('load', 6, 7)]
    assert db.events == ['LOAD 0-3', 'commit', 'LOAD 3-6', 'commit', 'LOAD 6-7', 'commit']


def test_a_refused_chunk_and_every_later_one_go_as_packets() -> None:
    """The path switches for good, and the log says why."""
    db = _db(transaction_rows=3)
    db.bulk_load_path = _FAST_PATH
    db.refuse_at = 3

    db.bulk_load_rows('t', _rows(7))

    assert db.calls == [('load', 0, 3), ('load', 3, 6), ('insert', 't', ('id', 'value'), 4)]
    assert db.events == ['LOAD 0-3', 'commit', 'INSERT t 4', 'commit']
    assert db.bulk_load_path == BULK_LOAD_PATH_INSERT
    assert (
        'info',
        f'  {BULK_LOAD_PATH_PREFIX}{BULK_LOAD_PATH_INSERT} (the stand-in refused it)',
    ) in db.log.messages


class _Guard:
    """A guard recording its calls, refusing to confirm when told to."""

    def __init__(self, db: _Brand, refuse: bool = False) -> None:
        self.db = db
        self.refuse = refuse

    def begin(self, db: Any, table_name: str, row_count: int) -> None:
        db._run(f'GUARD {table_name} {row_count}', failure=None)

    def confirm(self, db: Any) -> None:
        self.db.events.append('confirm')
        if self.refuse:
            raise ImportDBError('lost the bundle')

    def committed(self) -> None:
        self.db.events.append('committed')


@pytest.mark.parametrize('path', [_FAST_PATH, BULK_LOAD_PATH_INSERT])
def test_a_guarded_chunk_is_one_transaction_on_either_path(path: str) -> None:
    """The guard's statements, the rows, the check, then a single commit, per chunk."""
    db = _db(transaction_rows=3)
    db.bulk_load_path = path

    db.bulk_load_rows('t', _rows(4), guard=_Guard(db))

    rows = ['LOAD 0-3', 'LOAD 3-4'] if path == _FAST_PATH else ['INSERT t 3', 'INSERT t 1']
    assert db.events == [
        'GUARD t 3',
        rows[0],
        'confirm',
        'commit',
        'committed',
        'GUARD t 1',
        rows[1],
        'confirm',
        'commit',
        'committed',
    ]


def test_a_chunk_its_guard_refuses_is_rolled_back() -> None:
    """Nothing commits, and the guard's refusal is raised."""
    db = _db(transaction_rows=3)
    db.bulk_load_path = _FAST_PATH

    with pytest.raises(ImportDBError, match='lost the bundle'):
        db.bulk_load_rows('t', _rows(2), guard=_Guard(db, refuse=True))

    assert db.events == ['GUARD t 2', 'LOAD 0-2', 'confirm', 'rollback']
    assert db._enter_stack == []


def test_a_refused_guarded_chunk_follows_as_packets_in_the_same_transaction() -> None:
    """The guard's statements stay in the transaction the packets then join."""
    db = _db(transaction_rows=3)
    db.bulk_load_path = _FAST_PATH
    db.refuse_at = 0

    db.bulk_load_rows('t', _rows(2), guard=_Guard(db))

    assert db.events == ['GUARD t 2', 'INSERT t 2', 'confirm', 'commit', 'committed']


# ---- Named locks ----


def test_a_named_lock_is_taken_and_freed_around_the_body() -> None:
    """Taken before the body, freed after it."""
    db = _db()
    with db.named_lock('opus:x'):
        db.calls.append(('body',))
    assert db.calls == [('lock', 'opus:x'), ('body',), ('unlock', 'opus:x')]


def test_a_failing_body_frees_its_named_lock_and_keeps_its_own_failure() -> None:
    """The body's failure is the one raised."""
    db = _db()
    with pytest.raises(RuntimeError, match='body'), db.named_lock('opus:x'):
        raise RuntimeError('body')
    assert db.calls == [('lock', 'opus:x'), ('unlock', 'opus:x')]


def test_a_read_only_run_takes_no_named_lock() -> None:
    """A run that writes nothing has nothing to serialize."""
    db = _db(read_only=True)
    with db.named_lock('opus:x'):
        pass
    assert db.calls == []


# ---- Index builds ----


def test_one_connection_builds_each_tables_statements_in_order() -> None:
    """Prepared once, each statement's sort sized before it runs, tables in name order."""
    db = _db()
    statements = {
        'b': [IndexStatement('ADD b1', 'b1', 10, 10, 1)],
        'a': [IndexStatement('ADD a1', 'a1', 0, 5, 2), IndexStatement('ADD a2', 'a2', 0, 0, 0)],
        'c': [],
    }

    built = db.build_indexes(statements)

    assert [call for call in db.calls if call[0] in ('prepare', 'size')] == [
        ('prepare', 1),
        ('size', 5, 2),
        ('size', 0, 0),
        ('size', 10, 1),
    ]
    assert [event for event in db.events if event != 'commit'] == ['ADD a1', 'ADD a2', 'ADD b1']
    assert sorted(built) == ['a', 'b']
    assert [label for label, _ in built['a']] == ['a1', 'a2']
