"""What the PostgreSQL brand sends and decides, against a stand-in psycopg connection.

The stand-in (`tests.opus_import._pg_standin`) records every cursor, statement, fetch,
commit and rollback in one list, in the order they happen, answers a query from rows
given by the statement's prefix, and raises psycopg's own errors for a statement it is
told to refuse. Each test pins the statements of one operation -- connecting and the
schema, the idle timeouts, the catalog reads and the named locks -- with their
parameters, their order and their commits, or a decision: which SQLSTATE means what, the
key a lock name gives, which brand `get_db` opens, and that the brand implements every
member of the interface. The statements that create, rename and key tables are pinned in
``test_importdb_postgresql_ddl.py``, and those that write and read rows in
``test_importdb_postgresql_rows.py``.
"""

from __future__ import annotations

import datetime
import inspect
import os
import re
import subprocess
import sys
from typing import Any

import pytest

from opus_import import importdb
from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.postgresql import ImportDBPostgreSQL, catalog, connection, locks
from opus_import.importdb.settings import ConnectionSettings
from opus_import.importdb.super import ImportDBSuper

from ._pg_standin import (
    SCHEMA_QUERY,
    SOCKET_DESCRIPTOR,
    Connection,
    Logger,
    Server,
    open_brand,
    query_events,
    statement_events,
)

psycopg = pytest.importorskip('psycopg')

#: A program that imports the import pipeline with psycopg unimportable, then asks for
#: the PostgreSQL brand and prints what it raised.
_WITHOUT_PSYCOPG = """
import sys
sys.modules['psycopg'] = None
import opus_import.cli
from opus_import import importdb
try:
    importdb.get_db('PostgreSQL', 'host', 'db', 'opus_test', 'user', 'secret')
except importdb.ImportDBError as error:
    print(error)
"""

#: The options every connection of the schema ``opus_test`` opens with.
_OPTIONS = (
    '-c search_path="opus_test" -c TimeZone=UTC '
    r'-c default_transaction_isolation=read\ committed -c lock_timeout=50000 '
    '-c statement_timeout=0'
)


# Connecting


def test_a_connection_gives_its_session_settings_as_it_connects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Everything the session needs is in the connect call; the password is passed alone."""
    server = Server(Connection())
    monkeypatch.setattr(psycopg, 'connect', server.connect)
    ImportDBPostgreSQL(ConnectionSettings('/run/pg', 'opus_db', 'opus_test', 'u', 'pw'))
    assert server.calls == [
        {
            'host': '/run/pg',
            'dbname': 'opus_db',
            'user': 'u',
            'password': 'pw',
            'options': _OPTIONS,
            'client_encoding': 'UTF8',
            'application_name': 'opus_import',
        }
    ]


def test_a_connection_reads_the_schema_and_its_table_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """The schema is looked for, then the names are read and cached, each a committed unit."""
    conn = Connection({catalog.TABLE_NAMES_QUERY: [('obs_general_rows',), ('mult',)]})
    logger = Logger()
    monkeypatch.setattr(psycopg, 'connect', Server(conn).connect)
    db = ImportDBPostgreSQL(
        ConnectionSettings('host', 'opus_db', 'opus_test', 'user', 'secret'),
        logger=logger,
    )
    assert conn.events == [
        *query_events(SCHEMA_QUERY, ['opus_test']),
        *query_events(catalog.TABLE_NAMES_QUERY, ['opus_test']),
    ]
    assert db.table_names() == ['mult', 'obs_general']
    assert db.server_version == '16.16'
    assert logger.messages == [
        ('info', 'Connected to PostgreSQL server "host" as "user"'),
        ('info', '  PostgreSQL version: 16.16'),
        ('info', '  Using database "opus_db", schema "opus_test"'),
        ('info', '  Bulk load path: COPY FROM STDIN'),
    ]


#: The name of the lock that serializes the creation of the schema ``opus_test``.
_SCHEMA_LOCK = importdb.lock_name('opus_test', connection.CREATE_SCHEMA_LOCK)


def _lock_wait_events(key: int) -> list[str]:
    """Return the events of a named lock's wait, lifting a ``lock_timeout`` of 50 s."""
    return [
        'open',
        f'execute {locks.LOCK_TIMEOUT_QUERY} None',
        'fetchall',
        f"execute {locks.LOCAL_LOCK_TIMEOUT_STATEMENT} ['0']",
        f'execute SELECT pg_advisory_lock(%s::bigint) [{key}]',
        f"execute {locks.LOCAL_LOCK_TIMEOUT_STATEMENT} ['50s']",
        'close',
        'commit',
    ]


class _CreatedWhileWaiting(Connection):
    """A connection whose schema another connection creates while it waits for the lock."""

    def cursor(self, name: str | None = None) -> Any:
        if any(event.startswith('execute SELECT pg_advisory_lock(') for event in self.events):
            self.answers[SCHEMA_QUERY] = [(True,)]
        return super().cursor(name)


def test_an_absent_schema_is_created_under_its_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Looked for again holding the lock, still absent, it is created, then the lock freed."""
    conn = Connection({SCHEMA_QUERY: [(False,)], locks.LOCK_TIMEOUT_QUERY: [('50s',)]})
    logger = Logger()
    monkeypatch.setattr(psycopg, 'connect', Server(conn).connect)
    ImportDBPostgreSQL(
        ConnectionSettings('host', 'opus_db', 'opus_test', 'user', 'secret'),
        logger=logger,
    )
    key = locks.advisory_lock_key(_SCHEMA_LOCK)
    assert conn.events == [
        *query_events(SCHEMA_QUERY, ['opus_test']),
        *_lock_wait_events(key),
        *query_events(SCHEMA_QUERY, ['opus_test']),
        *statement_events('CREATE SCHEMA "opus_test"'),
        *query_events('SELECT pg_advisory_unlock(%s::bigint)', [key]),
        *query_events(catalog.TABLE_NAMES_QUERY, ['opus_test']),
    ]
    assert ('warning', '  Created new schema "opus_test"') in logger.messages


def test_a_schema_created_while_waiting_for_its_lock_is_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Found there once the lock is held, it is not created, and no creation is logged."""
    conn = _CreatedWhileWaiting({SCHEMA_QUERY: [(False,)], locks.LOCK_TIMEOUT_QUERY: [('50s',)]})
    logger = Logger()
    monkeypatch.setattr(psycopg, 'connect', Server(conn).connect)
    ImportDBPostgreSQL(
        ConnectionSettings('host', 'opus_db', 'opus_test', 'user', 'secret'),
        logger=logger,
    )
    key = locks.advisory_lock_key(_SCHEMA_LOCK)
    assert conn.events == [
        *query_events(SCHEMA_QUERY, ['opus_test']),
        *_lock_wait_events(key),
        *query_events(SCHEMA_QUERY, ['opus_test']),
        *query_events('SELECT pg_advisory_unlock(%s::bigint)', [key]),
        *query_events(catalog.TABLE_NAMES_QUERY, ['opus_test']),
    ]
    assert [message for level, message in logger.messages if level == 'warning'] == []


def test_a_schema_named_as_a_mapped_table_keeps_its_own_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the search path and in its creation, ``obs_general`` names no base table."""
    conn = Connection({SCHEMA_QUERY: [(False,)], locks.LOCK_TIMEOUT_QUERY: [('50s',)]})
    server = Server(conn)
    monkeypatch.setattr(psycopg, 'connect', server.connect)
    ImportDBPostgreSQL(ConnectionSettings('host', 'opus_db', 'obs_general', 'user', 'secret'))
    assert server.calls[0]['options'].startswith('-c search_path="obs_general" ')
    assert 'CREATE SCHEMA "obs_general"' in conn.statements()


def test_a_read_only_connection_refuses_an_absent_schema_and_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing is created, and the connection is closed before the error is raised."""
    conn = Connection({SCHEMA_QUERY: [(False,)]})
    monkeypatch.setattr(psycopg, 'connect', Server(conn).connect)
    with pytest.raises(ImportDBError, match='"opus_test" does not exist, and a read-only run'):
        ImportDBPostgreSQL(
            ConnectionSettings('host', 'opus_db', 'opus_test', 'user', 'secret'),
            read_only=True,
        )
    assert conn.events == [*query_events(SCHEMA_QUERY, ['opus_test']), 'disconnect']


def test_a_server_older_than_16_is_refused_and_the_connection_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No statement is sent to it."""
    conn = Connection(version=150004)
    monkeypatch.setattr(psycopg, 'connect', Server(conn).connect)
    with pytest.raises(ImportDBError, match=r'PostgreSQL 15\.4 is older than 16'):
        ImportDBPostgreSQL(ConnectionSettings('host', 'opus_db', 'opus_test', 'user', 'secret'))
    assert conn.events == ['disconnect']


def test_a_connection_the_server_refuses_is_logged_and_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The driver's error is the cause; the fatal line names the server."""
    refusal = psycopg.OperationalError('connection refused')

    def refuse(**kwargs: Any) -> None:
        raise refusal

    monkeypatch.setattr(psycopg, 'connect', refuse)
    logger = Logger()
    with pytest.raises(ImportDBError, match='connection refused') as raised:
        ImportDBPostgreSQL(
            ConnectionSettings('host', 'opus_db', 'opus_test', 'user', 'secret'),
            logger=logger,
        )
    assert raised.value.__cause__ is refusal
    assert logger.messages == [
        ('fatal', 'Unable to connect to PostgreSQL server "host": connection refused')
    ]


def test_an_unsafe_schema_name_is_refused_before_connecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The name goes into the connection's options, so it is checked first."""
    server = Server()
    monkeypatch.setattr(psycopg, 'connect', server.connect)
    with pytest.raises(ImportDBError, match='Unsafe SQL identifier'):
        ImportDBPostgreSQL(ConnectionSettings('host', 'db', 'a b', 'user', 'secret'))
    assert server.calls == []


def test_the_pipeline_imports_without_the_driver() -> None:
    """In a process that cannot import psycopg, asking for the brand names the extra."""
    result = subprocess.run(
        [sys.executable, '-c', _WITHOUT_PSYCOPG],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == connection.NO_DRIVER_MESSAGE + '\n'


def test_without_the_driver_the_brand_names_the_extra_to_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It refuses rather than simulating, and connects to nothing."""
    monkeypatch.setattr(connection, 'PSYCOPG_AVAILABLE', False)
    logger = Logger()
    with pytest.raises(ImportDBError, match=r'pip install "rms-opus\[postgresql\]"'):
        importdb.get_db(
            'PostgreSQL',
            'host',
            'db',
            'opus_test',
            'user',
            'secret',
            logger=logger,
        )
    assert logger.messages == [('fatal', connection.NO_DRIVER_MESSAGE)]


def test_a_sibling_connects_as_its_parent_did_without_a_logger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same settings, the same options, and no logger."""
    server = Server(Connection(), Connection())
    monkeypatch.setattr(psycopg, 'connect', server.connect)
    db = ImportDBPostgreSQL(
        ConnectionSettings('host', 'opus_db', 'opus_test', 'user', 'secret'),
        logger=Logger(),
    )
    sibling = db.open_sibling_connection()
    assert isinstance(sibling, ImportDBPostgreSQL)
    assert server.calls[1] == server.calls[0]
    assert sibling.settings == db.settings
    assert sibling.logger is not db.logger


# The loaders


@pytest.mark.parametrize(
    ('type_name', 'text', 'expected'),
    [
        ('float4', b'0.118000016', 0.118),
        ('json', b'{"b": 1, "a": [1, 2]}', '{"b": 1, "a": [1, 2]}'),
        ('jsonb', b'{"a": [1, 2], "b": 1}', '{"a": [1, 2], "b": 1}'),
        (
            'timestamptz',
            b'2024-01-02 03:04:05.5+00',
            datetime.datetime(2024, 1, 2, 3, 4, 5, 500000),
        ),
        (
            'timestamptz',
            b'2024-01-02 03:04:05+02',
            datetime.datetime(2024, 1, 2, 1, 4, 5),
        ),
    ],
    ids=['real', 'json', 'jsonb', 'timestamptz', 'timestamptz-in-another-zone'],
)
def test_the_connection_reads_values_as_mysqls_driver_gives_them(
    monkeypatch: pytest.MonkeyPatch, type_name: str, text: bytes, expected: object
) -> None:
    """A ``real`` to 6 digits, JSON as its text, a time in UTC without its zone."""
    _db, conn = open_brand(monkeypatch)
    oid = psycopg.adapters.types[type_name].oid
    loader = conn.adapters.get_loader(oid, psycopg.pq.Format.TEXT)
    assert loader is not None
    assert loader(oid).load(text) == expected


def test_the_loaders_are_the_connections_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """psycopg's global adapters keep their own loaders."""
    _db, conn = open_brand(monkeypatch)
    oid = psycopg.adapters.types['float4'].oid
    assert conn.adapters.get_loader(oid, psycopg.pq.Format.TEXT) is not (
        psycopg.adapters.get_loader(oid, psycopg.pq.Format.TEXT)
    )


# Statements and their failures


def test_a_failed_statement_outside_a_transaction_is_rolled_back_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The connection then takes the next statement, as a MySQL one does."""
    db, conn = open_brand(monkeypatch)
    conn.refusals = {'BAD': psycopg.errors.SyntaxError('syntax error')}
    with pytest.raises(ImportDBError, match='syntax error'):
        db.run_ddl('BAD')
    assert conn.events == ['open', 'execute BAD None', 'rollback', 'close']


def test_an_interrupted_statement_outside_a_transaction_is_rolled_back_and_reraised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupt leaves the connection idle and reaches the caller unchanged."""
    db, conn = open_brand(monkeypatch)
    interrupt = KeyboardInterrupt()
    conn.refusals = {'SLOW': interrupt}
    with pytest.raises(KeyboardInterrupt) as raised:
        db.run_ddl('SLOW')
    assert raised.value is interrupt
    assert conn.events == ['open', 'execute SLOW None', 'rollback', 'close']


def test_a_failed_statement_inside_a_transaction_is_left_to_the_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The transaction's rollback is the one rollback."""
    db, conn = open_brand(monkeypatch)
    conn.refusals = {'BAD': psycopg.errors.SyntaxError('syntax error')}
    with pytest.raises(ImportDBError, match='syntax error'), db.transaction():
        db.run_ddl('BAD')
    assert conn.events == ['open', 'execute BAD None', 'close', 'rollback']


@pytest.mark.parametrize(
    ('error', 'retryable', 'duplicate'),
    [
        (psycopg.errors.DeadlockDetected('deadlock'), True, False),
        (psycopg.errors.SerializationFailure('serialization'), True, False),
        (psycopg.errors.LockNotAvailable('lock timeout'), True, False),
        (psycopg.errors.UniqueViolation('duplicate'), False, True),
        (psycopg.errors.ForeignKeyViolation('foreign key'), False, False),
        (psycopg.errors.QueryCanceled('statement timeout'), False, False),
        (psycopg.OperationalError('no SQLSTATE'), False, False),
        (RuntimeError('not the driver'), False, False),
    ],
    ids=['40P01', '40001', '55P03', '23505', '23503', '57014', 'none', 'other'],
)
def test_a_failure_is_classified_by_its_sqlstate(
    monkeypatch: pytest.MonkeyPatch, error: Exception, retryable: bool, duplicate: bool
) -> None:
    """The driver's error and the import's error raised from it are classified alike."""
    db, _conn = open_brand(monkeypatch)
    translated = ImportDBError(str(error))
    translated.__cause__ = error
    assert db.is_retryable_error(error) is retryable
    assert db.is_retryable_error(translated) is retryable
    assert db.is_duplicate_key_error(error) is duplicate
    assert db.is_duplicate_key_error(translated) is duplicate


def test_only_the_drivers_errors_are_translated(monkeypatch: pytest.MonkeyPatch) -> None:
    """A psycopg error becomes the import's, with its text; anything else is left alone."""
    db, _conn = open_brand(monkeypatch)
    translated = db._translate_error(psycopg.errors.UniqueViolation('duplicate key'))
    assert isinstance(translated, ImportDBError)
    assert str(translated) == 'duplicate key'
    assert db._translate_error(RuntimeError('mine')) is None


@pytest.mark.parametrize(
    ('name', 'quoted'),
    [('opus_id', '"opus_id"'), ('obs_general', '"obs_general_rows"'), ('A' * 63, f'"{"A" * 63}"')],
    ids=['column', 'obs-general', 'longest'],
)
def test_an_identifier_is_double_quoted(
    monkeypatch: pytest.MonkeyPatch, name: str, quoted: str
) -> None:
    """In its exact case; ``obs_general`` is its base table."""
    db, _conn = open_brand(monkeypatch)
    assert db.quote_identifier(name) == quoted


@pytest.mark.parametrize(
    ('name', 'message'),
    [
        ('a"b', 'Unsafe SQL identifier'),
        ('', 'Unsafe SQL identifier'),
        ('A' * 64, "longer than PostgreSQL's 63 bytes"),
    ],
    ids=['quote', 'empty', 'too-long'],
)
def test_an_identifier_outside_opus_shapes_is_refused(
    monkeypatch: pytest.MonkeyPatch, name: str, message: str
) -> None:
    """Rather than quoted, or cut short by the server to name another object."""
    db, _conn = open_brand(monkeypatch)
    with pytest.raises(ImportDBError, match=message):
        db.quote_identifier(name)


def test_the_socket_is_the_connections_until_it_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its descriptor, then nothing once closed."""
    db, conn = open_brand(monkeypatch)
    assert db.socket_descriptor() == SOCKET_DESCRIPTOR
    db.close()
    assert db.socket_descriptor() is None
    assert conn.events == ['disconnect']


def test_the_stand_ins_socket_is_a_descriptor_no_process_holds() -> None:
    """So a pool forked while a stand-in is alive has none of its own descriptors closed."""
    with pytest.raises(OSError, match='Bad file descriptor'):
        os.fstat(SOCKET_DESCRIPTOR)


def test_a_connection_the_server_ended_has_no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    """psycopg reports a connection it lost as closed."""
    db, conn = open_brand(monkeypatch)
    conn.closed = True
    assert db.socket_descriptor() is None


# The idle timeouts


@pytest.mark.parametrize(
    ('seconds', 'setting'),
    [(1, '1000'), (600, '600000'), (2_147_483, '2147483000'), (2_147_484, '0'), (31_536_000, '0')],
    ids=['one-second', 'ten-minutes', 'largest', 'past-largest', 'a-year'],
)
def test_the_idle_timeouts_are_set_in_milliseconds_and_committed(
    monkeypatch: pytest.MonkeyPatch, seconds: int, setting: str
) -> None:
    """Both timeouts in one statement; past PostgreSQL's largest, no limit."""
    db, conn = open_brand(monkeypatch)
    db.set_idle_timeout(seconds)
    assert conn.events == statement_events(connection.IDLE_TIMEOUT_STATEMENT, [setting, setting])


def test_the_idle_timeouts_set_in_a_transaction_wait_for_its_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The statement sends no commit of its own."""
    db, conn = open_brand(monkeypatch)
    with db.transaction():
        db.set_idle_timeout(5)
    assert conn.events == [
        'open',
        f"execute {connection.IDLE_TIMEOUT_STATEMENT} ['5000', '5000']",
        'close',
        'commit',
    ]


def test_an_idle_timeout_of_no_time_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """PostgreSQL would read 0 as no limit."""
    db, conn = open_brand(monkeypatch)
    with pytest.raises(ValueError, match='at least 1 second, not 0'):
        db.set_idle_timeout(0)
    assert conn.events == []


# The catalog


def test_the_columns_of_a_table_are_read_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """``obs_general`` is read as its base table; each type maps back to a field type."""
    rows = [
        ('id', None, True, 'integer', 'b'),
        ('opus_id', None, True, 'character varying(80)', 'b'),
        ('time1', None, False, 'timestamp(6) with time zone', 'b'),
        ('target_class', "'PLANET'::obs_general__target_class", False, 'x', 'e'),
    ]
    db, conn = open_brand(monkeypatch, Connection({catalog.COLUMNS_QUERY: rows}))
    assert db.table_info('obs_general') == [
        {'field_name': 'id', 'field_default': None, 'field_notnull': True, 'field_type': 'int4'},
        {
            'field_name': 'opus_id',
            'field_default': None,
            'field_notnull': True,
            'field_type': 'varchar80',
        },
        {
            'field_name': 'time1',
            'field_default': None,
            'field_notnull': False,
            'field_type': 'datetime',
        },
        {
            'field_name': 'target_class',
            'field_default': 'PLANET',
            'field_notnull': False,
            'field_type': 'enum',
        },
    ]
    assert conn.events == query_events(catalog.COLUMNS_QUERY, ['opus_test', 'obs_general_rows'])


@pytest.mark.parametrize(
    ('pg_type', 'typtype', 'expected'),
    [
        ('smallint', 'b', 'int2'),
        ('integer', 'b', 'int4'),
        ('bigint', 'b', 'int8'),
        ('real', 'b', 'real4'),
        ('double precision', 'b', 'real8'),
        ('character varying(255)', 'b', 'varchar255'),
        ('text', 'b', 'text'),
        ('jsonb', 'b', 'json'),
        ('bytea', 'b', 'binary32'),
        ('timestamp with time zone', 'b', 'datetime'),
        ('timestamp(0) without time zone', 'b', 'datetime'),
        ('obs_general__target_class', 'e', 'enum'),
    ],
)
def test_a_type_maps_back_to_the_field_type_the_layout_gives_it(
    pg_type: str, typtype: str, expected: str
) -> None:
    """An integer by the widest width the layout gives its type, a real by its width."""
    assert catalog.field_type(pg_type, typtype) == expected


@pytest.mark.parametrize(
    ('pg_type', 'typtype'),
    [('numeric(10,2)', 'b'), ('date', 'b'), ('boolean', 'b'), ('character varying', 'b')],
)
def test_a_type_no_field_type_maps_to_is_refused(pg_type: str, typtype: str) -> None:
    """Rather than guessed at."""
    with pytest.raises(NotImplementedError, match=r'\A' + re.escape(pg_type) + r'\Z'):
        catalog.field_type(pg_type, typtype)


@pytest.mark.parametrize(
    ('expression', 'expected'),
    [
        (None, None),
        ('NULL', None),
        ('NULL::character varying', None),
        ('0', '0'),
        ('0.5', '0.5'),
        ("'-1'::integer", '-1'),
        ("''::character varying", ''),
        ("'it''s'::text", "it's"),
        ("'2000-01-01 00:00:00+00'::timestamp with time zone", '2000-01-01 00:00:00+00'),
        ("nextval('t_id_seq'::regclass)", "nextval('t_id_seq'::regclass)"),
    ],
)
def test_a_default_is_given_as_mysqls_catalog_gives_it(
    expression: str | None, expected: str | None
) -> None:
    """A cast literal as its text; a number or any other expression as it is written."""
    assert catalog.default_value(expression) == expected


def test_obs_generals_kind_is_read_from_information_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A view, a base table, or nothing."""
    db, conn = open_brand(monkeypatch, Connection({catalog.TABLE_TYPE_QUERY: [('VIEW',)]}))
    assert db._obs_general_type() == 'VIEW'
    conn.answers[catalog.TABLE_TYPE_QUERY] = []
    assert db._obs_general_type() is None
    assert conn.events == 2 * query_events(catalog.TABLE_TYPE_QUERY, ['opus_test', 'obs_general'])


# Named locks


@pytest.mark.parametrize(
    ('digest', 'key'),
    [
        ('0' * 40, 0),
        ('7fffffffffffffff' + '0' * 24, 2**63 - 1),
        ('8000000000000000' + 'f' * 24, -(2**63)),
        ('ffffffffffffffff' + '1' * 24, -1),
    ],
    ids=['zero', 'largest', 'smallest', 'minus-one'],
)
def test_a_lock_key_is_the_digests_first_64_bits_signed(digest: str, key: int) -> None:
    """Read as two's complement, so that every key fits ``bigint``."""
    assert locks.advisory_lock_key(importdb.LOCK_NAME_PREFIX + digest) == key


def test_a_lock_name_gives_its_own_digest_as_the_key() -> None:
    """The key is read from the digest `lock_name` writes, so two schemas' keys differ."""
    name = importdb.lock_name('opus_test', 'register')
    digest = int(name.removeprefix(importdb.LOCK_NAME_PREFIX)[:16], 16)
    assert locks.advisory_lock_key(name) % 2**64 == digest
    assert locks.advisory_lock_key(name) != locks.advisory_lock_key(
        importdb.lock_name('opus_other', 'register')
    )


@pytest.mark.parametrize('name', ['opus:abc', 'register', 'opus:' + 'A' * 40])
def test_a_name_not_from_lock_name_has_no_key(name: str) -> None:
    """It is refused, not hashed some other way."""
    with pytest.raises(ValueError, match='is not a lock name'):
        locks.advisory_lock_key(name)


_LOCK = importdb.lock_name('opus_test', 'register')
_KEY = locks.advisory_lock_key(_LOCK)


def test_a_named_lock_lifts_the_lock_timeout_for_its_wait_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wait is one committed unit that sets the timeout back; the release is another."""
    db, conn = open_brand(monkeypatch, Connection({locks.LOCK_TIMEOUT_QUERY: [('50s',)]}))
    with db.named_lock(_LOCK):
        conn.events.append('body')
    assert conn.events == [
        'open',
        f'execute {locks.LOCK_TIMEOUT_QUERY} None',
        'fetchall',
        f"execute {locks.LOCAL_LOCK_TIMEOUT_STATEMENT} ['0']",
        f'execute SELECT pg_advisory_lock(%s::bigint) [{_KEY}]',
        f"execute {locks.LOCAL_LOCK_TIMEOUT_STATEMENT} ['50s']",
        'close',
        'commit',
        'body',
        *query_events('SELECT pg_advisory_unlock(%s::bigint)', [_KEY]),
    ]


def test_a_named_lock_the_server_does_not_grant_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deadlocked wait fails, logged, the body never runs, and the wait is rolled back."""
    conn = Connection(
        {locks.LOCK_TIMEOUT_QUERY: [('50s',)]},
        {'SELECT pg_advisory_lock': psycopg.errors.DeadlockDetected('deadlock detected')},
    )
    logger = Logger()
    db, conn = open_brand(monkeypatch, conn, logger=logger)
    with pytest.raises(ImportDBError, match='deadlock detected'), db.named_lock(_LOCK):
        pytest.fail('the body ran')
    assert conn.events[-3:] == [
        f'execute SELECT pg_advisory_lock(%s::bigint) [{_KEY}]',
        'rollback',
        'close',
    ]
    assert logger.messages[-1] == (
        'fatal',
        f'The server did not grant the lock "{_LOCK}": deadlock detected',
    )


@pytest.mark.parametrize(('answer', 'granted'), [([(True,)], True), ([(False,)], False)])
def test_a_try_takes_the_lock_without_waiting(
    monkeypatch: pytest.MonkeyPatch, answer: list[tuple[Any, ...]], granted: bool
) -> None:
    """``pg_try_advisory_lock`` on the key, and whether it was granted."""
    db, conn = open_brand(monkeypatch, Connection({'SELECT pg_try_advisory_lock': answer}))
    assert db.try_named_lock(_LOCK) is granted
    assert conn.events == query_events('SELECT pg_try_advisory_lock(%s::bigint)', [_KEY])


def test_a_release_frees_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """``pg_advisory_unlock`` on the key."""
    db, conn = open_brand(monkeypatch)
    db.release_named_lock(_LOCK)
    assert conn.events == query_events('SELECT pg_advisory_unlock(%s::bigint)', [_KEY])


@pytest.mark.parametrize(
    ('method', 'query'),
    [
        ('release_named_lock', 'SELECT pg_advisory_unlock(%s::bigint)'),
        ('_free_named_lock', 'SELECT pg_advisory_unlock(%s::bigint)'),
        ('holds_named_lock', locks.HOLDS_QUERY),
    ],
    ids=['release', 'free', 'holds'],
)
def test_a_lock_is_reached_past_an_aborted_transaction(
    monkeypatch: pytest.MonkeyPatch, method: str, query: str
) -> None:
    """A transaction the server aborted is rolled back before the lock's query."""
    db, conn = open_brand(monkeypatch)
    conn.info.transaction_status = psycopg.pq.TransactionStatus.INERROR
    getattr(db, method)(_LOCK)
    assert conn.events == ['rollback', *query_events(query, [_KEY])]


def test_a_lock_in_a_live_transaction_is_reached_without_a_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only an aborted transaction is rolled back: an open one is left to its caller, the
    lock freed inside it and the caller's transaction the one commit."""
    db, conn = open_brand(monkeypatch)
    conn.info.transaction_status = psycopg.pq.TransactionStatus.INTRANS
    with db.transaction():
        db.release_named_lock(_LOCK)
        assert conn.events == [
            'open',
            f'execute SELECT pg_advisory_unlock(%s::bigint) {[_KEY]}',
            'fetchall',
            'close',
        ]
    assert conn.events[4:] == ['commit']


@pytest.mark.parametrize(('answer', 'held'), [([(True,)], True), ([(False,)], False)])
def test_whether_this_connection_holds_a_lock_is_read_from_pg_locks(
    monkeypatch: pytest.MonkeyPatch, answer: list[tuple[Any, ...]], held: bool
) -> None:
    """Granted to this backend, in this database, on the key."""
    db, conn = open_brand(monkeypatch, Connection({locks.HOLDS_QUERY: answer}))
    assert db.holds_named_lock(_LOCK) is held
    assert conn.events == query_events(locks.HOLDS_QUERY, [_KEY])


@pytest.mark.parametrize(('answer', 'holder'), [([(4242,)], 4242), ([], None)])
def test_a_locks_holder_is_its_backends_process_id(
    monkeypatch: pytest.MonkeyPatch, answer: list[tuple[Any, ...]], holder: int | None
) -> None:
    """The process id ``pg_locks`` shows the lock granted to, or None when it is free."""
    db, conn = open_brand(monkeypatch, Connection({locks.HOLDER_QUERY: answer}))
    assert db.named_lock_holder(_LOCK) == holder
    assert conn.events == query_events(locks.HOLDER_QUERY, [_KEY])


def test_the_lock_queries_read_a_64_bit_key_from_pg_locks_halves() -> None:
    """The high half in ``classid``, the low in ``objid``, ``objsubid`` 1, this database."""
    condition = (
        "locktype = 'advisory' AND database = (SELECT oid FROM pg_database WHERE datname = "
        'current_database()) AND objsubid = 1 AND ((classid::bigint << 32) | '
        'objid::bigint) = %s::bigint AND granted'
    )
    assert f'SELECT pid FROM pg_locks WHERE {condition}' == locks.HOLDER_QUERY
    assert (
        f'SELECT EXISTS (SELECT FROM pg_locks WHERE {condition} AND pid = pg_backend_pid())'
    ) == locks.HOLDS_QUERY


# get_db


@pytest.mark.parametrize('brand', ['PostgreSQL', 'postgresql', 'POSTGRESQL'])
def test_get_db_opens_the_postgresql_brand(monkeypatch: pytest.MonkeyPatch, brand: str) -> None:
    """Matched without regard to case, with the settings it was given."""
    monkeypatch.setattr(psycopg, 'connect', Server(Connection()).connect)
    db = importdb.get_db(brand, 'host', 'opus_db', 'opus_test', 'user', 'secret')
    assert isinstance(db, ImportDBPostgreSQL)
    assert db.settings == ConnectionSettings('host', 'opus_db', 'opus_test', 'user', 'secret')


def test_get_db_opens_the_mysql_brand(monkeypatch: pytest.MonkeyPatch) -> None:
    """The MySQL brand's class is given the same arguments."""
    opened: list[tuple[Any, ...]] = []

    def recorder(*args: Any, **kwargs: Any) -> str:
        opened.append((args, kwargs))
        return 'mysql'

    monkeypatch.setitem(importdb._BRANDS, 'MYSQL', recorder)
    assert importdb.get_db('mysql', 'host', '', 'opus_test', 'user', 'secret') == 'mysql'  # type: ignore[comparison-overlap]
    assert opened[0][0] == (ConnectionSettings('host', '', 'opus_test', 'user', 'secret'),)


def test_get_db_refuses_another_brand() -> None:
    """Naming it."""
    with pytest.raises(ImportDBError, match='Unknown database brand Oracle'):
        importdb.get_db('Oracle', 'host', 'db', 'opus_test', 'user', 'secret')


# The whole interface


def test_the_brand_implements_every_member_of_the_interface() -> None:
    """No abstract member is left, and no member of the brand's own layers is a stub."""
    assert ImportDBPostgreSQL.__abstractmethods__ == frozenset()
    layers = ImportDBPostgreSQL.__mro__[: ImportDBPostgreSQL.__mro__.index(ImportDBSuper)]
    for layer in layers:
        for name, member in vars(layer).items():
            if inspect.isfunction(member):
                assert 'raise NotImplementedError' not in inspect.getsource(member), name
