"""What the PostgreSQL brand sends and decides, against a stand-in psycopg connection.

The stand-in records every cursor, statement, fetch, commit and rollback in one list, in
the order they happen, answers a query from rows given by the statement's prefix, and
raises psycopg's own errors for a statement it is told to refuse. Each test pins the
statements of one operation -- connecting and the schema, the idle timeouts, the catalog
reads and the named locks -- with their parameters, their order and their commits, or a
decision: which SQLSTATE means what, the key a lock name gives, which brand `get_db`
opens, and what every member the brand does not implement raises.
"""

from __future__ import annotations

import datetime
import inspect
import re
import subprocess
import sys
from typing import TYPE_CHECKING, Any

import pytest

from opus_import import importdb
from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.postgresql import ImportDBPostgreSQL, catalog, connection, locks
from opus_import.importdb.postgresql.unwritten import PostgreSQLUnwritten
from opus_import.importdb.settings import ConnectionSettings
from opus_import.importdb.super import ImportDBSuper

if TYPE_CHECKING:
    from collections.abc import Callable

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

_SCHEMA_QUERY = 'SELECT EXISTS (SELECT FROM pg_namespace WHERE nspname = %s)'

#: The options every connection of the schema ``opus_test`` opens with.
_OPTIONS = (
    '-c search_path="opus_test" -c TimeZone=UTC '
    r'-c default_transaction_isolation=read\ committed -c lock_timeout=50000'
)


class _Info:
    """A connection's information: the server's version, as a number and as text."""

    def __init__(self, version: int, text: str) -> None:
        self.server_version = version
        self._text = text

    def parameter_status(self, name: str) -> str | None:
        return self._text if name == 'server_version' else None


class _Cursor:
    """A cursor recording into its connection's event list."""

    def __init__(self, conn: _Connection) -> None:
        self._conn = conn
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> _Cursor:
        self._conn.events.append('open')
        return self

    def __exit__(self, *exc: object) -> None:
        self._conn.events.append('close')

    def execute(self, cmd: str, param_list: Any = None) -> None:
        self._conn.events.append(f'execute {cmd} {param_list}')
        for prefix, error in self._conn.refusals.items():
            if cmd.startswith(prefix):
                raise error
        self._rows = next(
            (rows for prefix, rows in self._conn.answers.items() if cmd.startswith(prefix)), []
        )

    def fetchall(self) -> list[tuple[Any, ...]]:
        self._conn.events.append('fetchall')
        return self._rows


class _Connection:
    """A psycopg connection's stand-in, answering and refusing statements by prefix."""

    def __init__(
        self,
        answers: dict[str, list[tuple[Any, ...]]] | None = None,
        refusals: dict[str, Exception] | None = None,
        version: int = 160016,
    ) -> None:
        self.answers = {_SCHEMA_QUERY: [(True,)], **(answers or {})}
        self.refusals = refusals or {}
        self.events: list[str] = []
        self.info = _Info(version, f'{version // 10000}.{version % 100}')
        self.adapters = psycopg.adapt.AdaptersMap(psycopg.adapters)
        self.closed = False

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def commit(self) -> None:
        self.events.append('commit')

    def rollback(self) -> None:
        self.events.append('rollback')

    def close(self) -> None:
        self.events.append('disconnect')
        self.closed = True

    @staticmethod
    def fileno() -> int:
        return 7


class _Logger:
    """A logger keeping every message by level."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def log(self, level: str, message: str) -> None:
        self.messages.append((level, message))


class _Server:
    """What `psycopg.connect` is replaced with: it hands out stand-in connections."""

    def __init__(self, *conns: _Connection) -> None:
        self._conns = list(conns)
        self.calls: list[dict[str, Any]] = []

    def connect(self, **kwargs: Any) -> _Connection:
        self.calls.append(kwargs)
        return self._conns.pop(0)


def _open(
    monkeypatch: pytest.MonkeyPatch,
    conn: _Connection | None = None,
    *,
    read_only: bool = False,
    logger: _Logger | None = None,
) -> tuple[ImportDBPostgreSQL, _Connection]:
    """Construct the brand over a stand-in connection, its events cleared."""
    conn = _Connection() if conn is None else conn
    monkeypatch.setattr(psycopg, 'connect', _Server(conn).connect)
    db = ImportDBPostgreSQL(
        ConnectionSettings('host', 'opus_db', 'opus_test', 'user', 'secret'),
        logger=logger,
        read_only=read_only,
    )
    conn.events.clear()
    return db, conn


def _query(cmd: str, params: Any = None) -> list[str]:
    """Return the events of one query whose rows are read, outside a transaction."""
    return ['open', f'execute {cmd} {params}', 'fetchall', 'close', 'commit']


def _statement(cmd: str, params: Any = None) -> list[str]:
    """Return the events of one statement run outside a transaction."""
    return ['open', f'execute {cmd} {params}', 'commit', 'close']


# Connecting


def test_a_connection_gives_its_session_settings_as_it_connects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Everything the session needs is in the connect call; the password is passed alone."""
    server = _Server(_Connection())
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
    conn = _Connection({catalog.TABLE_NAMES_QUERY: [('obs_general_rows',), ('mult',)]})
    logger = _Logger()
    monkeypatch.setattr(psycopg, 'connect', _Server(conn).connect)
    db = ImportDBPostgreSQL(
        ConnectionSettings('host', 'opus_db', 'opus_test', 'user', 'secret'),
        logger=logger,
    )
    assert conn.events == [
        *_query(_SCHEMA_QUERY, ['opus_test']),
        *_query(catalog.TABLE_NAMES_QUERY, ['opus_test']),
    ]
    assert db.table_names() == ['mult', 'obs_general']
    assert db.server_version == '16.16'
    assert logger.messages == [
        ('info', 'Connected to PostgreSQL server "host" as "user"'),
        ('info', '  PostgreSQL version: 16.16'),
        ('info', '  Using database "opus_db", schema "opus_test"'),
    ]


def test_an_absent_schema_is_created(monkeypatch: pytest.MonkeyPatch) -> None:
    """``CREATE SCHEMA`` runs as a unit of its own, committed, before the names are read."""
    conn = _Connection({_SCHEMA_QUERY: [(False,)]})
    logger = _Logger()
    monkeypatch.setattr(psycopg, 'connect', _Server(conn).connect)
    ImportDBPostgreSQL(
        ConnectionSettings('host', 'opus_db', 'opus_test', 'user', 'secret'),
        logger=logger,
    )
    assert conn.events == [
        *_query(_SCHEMA_QUERY, ['opus_test']),
        *_statement('CREATE SCHEMA "opus_test"'),
        *_query(catalog.TABLE_NAMES_QUERY, ['opus_test']),
    ]
    assert ('warning', '  Created new schema "opus_test"') in logger.messages


def test_a_read_only_connection_refuses_an_absent_schema_and_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing is created, and the connection is closed before the error is raised."""
    conn = _Connection({_SCHEMA_QUERY: [(False,)]})
    monkeypatch.setattr(psycopg, 'connect', _Server(conn).connect)
    with pytest.raises(ImportDBError, match='"opus_test" does not exist, and a read-only run'):
        ImportDBPostgreSQL(
            ConnectionSettings('host', 'opus_db', 'opus_test', 'user', 'secret'),
            read_only=True,
        )
    assert conn.events == [*_query(_SCHEMA_QUERY, ['opus_test']), 'disconnect']


def test_a_server_older_than_16_is_refused_and_the_connection_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No statement is sent to it."""
    conn = _Connection(version=150004)
    monkeypatch.setattr(psycopg, 'connect', _Server(conn).connect)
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
    logger = _Logger()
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
    server = _Server()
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
    logger = _Logger()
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
    server = _Server(_Connection(), _Connection())
    monkeypatch.setattr(psycopg, 'connect', server.connect)
    db = ImportDBPostgreSQL(
        ConnectionSettings('host', 'opus_db', 'opus_test', 'user', 'secret'),
        logger=_Logger(),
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
    _db, conn = _open(monkeypatch)
    oid = psycopg.adapters.types[type_name].oid
    loader = conn.adapters.get_loader(oid, psycopg.pq.Format.TEXT)
    assert loader is not None
    assert loader(oid).load(text) == expected


def test_the_loaders_are_the_connections_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """psycopg's global adapters keep their own loaders."""
    _db, conn = _open(monkeypatch)
    oid = psycopg.adapters.types['float4'].oid
    assert conn.adapters.get_loader(oid, psycopg.pq.Format.TEXT) is not (
        psycopg.adapters.get_loader(oid, psycopg.pq.Format.TEXT)
    )


# Statements and their failures


def test_a_failed_statement_outside_a_transaction_is_rolled_back_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The connection then takes the next statement, as a MySQL one does."""
    db, conn = _open(monkeypatch)
    conn.refusals = {'BAD': psycopg.errors.SyntaxError('syntax error')}
    with pytest.raises(ImportDBError, match='syntax error'):
        db.run_ddl('BAD')
    assert conn.events == ['open', 'execute BAD None', 'rollback', 'close']


def test_a_failed_statement_inside_a_transaction_is_left_to_the_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The transaction's rollback is the one rollback."""
    db, conn = _open(monkeypatch)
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
    db, _conn = _open(monkeypatch)
    translated = ImportDBError(str(error))
    translated.__cause__ = error
    assert db.is_retryable_error(error) is retryable
    assert db.is_retryable_error(translated) is retryable
    assert db.is_duplicate_key_error(error) is duplicate
    assert db.is_duplicate_key_error(translated) is duplicate


def test_only_the_drivers_errors_are_translated(monkeypatch: pytest.MonkeyPatch) -> None:
    """A psycopg error becomes the import's, with its text; anything else is left alone."""
    db, _conn = _open(monkeypatch)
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
    db, _conn = _open(monkeypatch)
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
    db, _conn = _open(monkeypatch)
    with pytest.raises(ImportDBError, match=message):
        db.quote_identifier(name)


def test_the_socket_is_the_connections_until_it_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its descriptor, then nothing once closed."""
    db, conn = _open(monkeypatch)
    assert db.socket_descriptor() == 7
    db.close()
    assert db.socket_descriptor() is None
    assert conn.events == ['disconnect']


def test_a_connection_the_server_ended_has_no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    """psycopg reports a connection it lost as closed."""
    db, conn = _open(monkeypatch)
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
    db, conn = _open(monkeypatch)
    db.set_idle_timeout(seconds)
    assert conn.events == _statement(connection.IDLE_TIMEOUT_STATEMENT, [setting, setting])


def test_the_idle_timeouts_set_in_a_transaction_wait_for_its_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The statement sends no commit of its own."""
    db, conn = _open(monkeypatch)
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
    db, conn = _open(monkeypatch)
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
    db, conn = _open(monkeypatch, _Connection({catalog.COLUMNS_QUERY: rows}))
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
    assert conn.events == _query(catalog.COLUMNS_QUERY, ['opus_test', 'obs_general_rows'])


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
    db, conn = _open(monkeypatch, _Connection({catalog.TABLE_TYPE_QUERY: [('VIEW',)]}))
    assert db._obs_general_type() == 'VIEW'
    conn.answers[catalog.TABLE_TYPE_QUERY] = []
    assert db._obs_general_type() is None
    assert conn.events == 2 * _query(catalog.TABLE_TYPE_QUERY, ['opus_test', 'obs_general'])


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
    db, conn = _open(monkeypatch, _Connection({locks.LOCK_TIMEOUT_QUERY: [('50s',)]}))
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
        *_query('SELECT pg_advisory_unlock(%s::bigint)', [_KEY]),
    ]


def test_a_named_lock_the_server_does_not_grant_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deadlocked wait fails, logged, the body never runs, and the wait is rolled back."""
    conn = _Connection(
        {locks.LOCK_TIMEOUT_QUERY: [('50s',)]},
        {'SELECT pg_advisory_lock': psycopg.errors.DeadlockDetected('deadlock detected')},
    )
    logger = _Logger()
    db, conn = _open(monkeypatch, conn, logger=logger)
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
    db, conn = _open(monkeypatch, _Connection({'SELECT pg_try_advisory_lock': answer}))
    assert db.try_named_lock(_LOCK) is granted
    assert conn.events == _query('SELECT pg_try_advisory_lock(%s::bigint)', [_KEY])


def test_a_release_frees_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """``pg_advisory_unlock`` on the key."""
    db, conn = _open(monkeypatch)
    db.release_named_lock(_LOCK)
    assert conn.events == _query('SELECT pg_advisory_unlock(%s::bigint)', [_KEY])


@pytest.mark.parametrize(('answer', 'held'), [([(True,)], True), ([(False,)], False)])
def test_whether_this_connection_holds_a_lock_is_read_from_pg_locks(
    monkeypatch: pytest.MonkeyPatch, answer: list[tuple[Any, ...]], held: bool
) -> None:
    """Granted to this backend, in this database, on the key."""
    db, conn = _open(monkeypatch, _Connection({locks.HOLDS_QUERY: answer}))
    assert db.holds_named_lock(_LOCK) is held
    assert conn.events == _query(locks.HOLDS_QUERY, [_KEY])


@pytest.mark.parametrize(('answer', 'holder'), [([(4242,)], 4242), ([], None)])
def test_a_locks_holder_is_its_backends_process_id(
    monkeypatch: pytest.MonkeyPatch, answer: list[tuple[Any, ...]], holder: int | None
) -> None:
    """The process id ``pg_locks`` shows the lock granted to, or None when it is free."""
    db, conn = _open(monkeypatch, _Connection({locks.HOLDER_QUERY: answer}))
    assert db.named_lock_holder(_LOCK) == holder
    assert conn.events == _query(locks.HOLDER_QUERY, [_KEY])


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
    monkeypatch.setattr(psycopg, 'connect', _Server(_Connection()).connect)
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


# What the brand does not implement


def _unwritten_members() -> list[str]:
    """Return the members `PostgreSQLUnwritten` gives a body that raises."""
    return sorted(
        name
        for name, member in vars(PostgreSQLUnwritten).items()
        if inspect.isfunction(member) and name in ImportDBSuper.__abstractmethods__
    )


@pytest.mark.parametrize('name', _unwritten_members())
def test_a_member_the_brand_lacks_raises_naming_itself(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """At the call, with the member's name, and before anything is sent."""
    db, conn = _open(monkeypatch)
    member: Callable[..., Any] = getattr(db, name)
    parameters = inspect.signature(member).parameters.values()
    args = [None for p in parameters if p.kind is p.POSITIONAL_OR_KEYWORD and p.default is p.empty]
    kwargs = {p.name: None for p in parameters if p.kind is p.KEYWORD_ONLY and p.default is p.empty}
    with pytest.raises(NotImplementedError, match=f'does not implement {name}$'):
        member(*args, **kwargs)
    assert conn.events == []


def test_no_member_the_brand_implements_is_also_left_unwritten() -> None:
    """A layer above that implements a member takes its body out of the unwritten layer."""
    implemented = {
        name
        for layer in ImportDBPostgreSQL.__mro__[
            : ImportDBPostgreSQL.__mro__.index(PostgreSQLUnwritten)
        ]
        for name in vars(layer)
    }
    assert implemented & set(_unwritten_members()) == set()


def test_every_abstract_member_is_implemented_or_left_unwritten() -> None:
    """The brand can be constructed, and the unwritten layer only holds abstract members."""
    assert ImportDBPostgreSQL.__abstractmethods__ == frozenset()
    own = {name for name, member in vars(PostgreSQLUnwritten).items() if inspect.isfunction(member)}
    assert own == set(_unwritten_members())
