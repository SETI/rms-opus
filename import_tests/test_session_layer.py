"""The database layer's session, catalog reads, failures and locks, on a real server.

Each test runs on the brand the suite's credentials name
(`import_tests.tools.db_credentials`): MySQL unless ``OPUS_TEST_DB_BRAND`` or the
configuration file's ``[database] brand`` says ``PostgreSQL``, when
``OPUS_TEST_DB_DATABASE`` or ``[database] database`` names the database the tests create
their schema in. A test of something one brand alone has skips on the other. Every other
module of the suite reads the brand from the same credentials, so the whole suite runs on
either brand.

What is checked is what a unit test against a stand-in cannot say: that the server takes
the statements, that the session is what the connection asks for, that a failure the
layer classifies is the one the server raises, that the catalog reads what plain SQL
created, and that a named lock is held, waited for and freed across connections as the
import's processes rely on.

Rows are written and read here through `run_ddl` and the statement layer's own query,
which every brand implements, rather than the row operations a brand may not yet have.
Every test works in a schema of its own, created by the connection it opens and dropped
on the way out.
"""

from __future__ import annotations

import datetime
import functools
import logging
import os
import signal
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pdslogger
import pytest

from import_tests.tools import fixture_layout, golden_io
from opus_import import importdb
from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.postgresql.locks import advisory_lock_key

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from import_tests.tools.golden_io import DatabaseCredentials
    from opus_import.importdb.super import ImportDBSuper

#: The suffix of the schema this module's tests create.
_CASE = 'session'

#: How long a test waits for the server to notice something, in seconds.
_PATIENCE_S = 15.0

#: How long a test lets a statement run before interrupting it, and how long that
#: statement would otherwise take, in seconds.
_INTERRUPT_AFTER_S = 1.0
_INTERRUPTED_SLEEP_S = 10

#: The value of every kind the loaders read, as one row of plain SQL inserts it.
_VALUES_ROW = '(0.118000016, \'{"b": 1, "a": [1, 2]}\', \'2024-01-02 03:04:05\')'

#: What each brand gives that row back as.
_VALUES_READ = (0.118, '{"a": [1, 2], "b": 1}', datetime.datetime(2024, 1, 2, 3, 4, 5))

#: The columns a table of every type the layout gives reads back as: name, ``field_type``,
#: ``field_notnull`` and ``field_default``.
_PLAIN_COLUMNS = [
    ('i2', 'int2', True, '-1'),
    ('i4', 'int4', False, '7'),
    ('i8', 'int8', True, None),
    ('r4', 'real4', False, '0.5'),
    ('r8', 'real8', False, None),
    ('v', 'varchar40', False, "it's"),
    ('t', 'text', False, None),
    ('j', 'json', False, None),
    ('b', 'binary32', False, None),
    ('d', 'datetime', False, None),
    ('e', 'enum', False, 'b'),
]


@dataclass(frozen=True)
class _Brand:
    """What a test sends a brand, and reads back, where the two brands differ.

    Attributes:
        name: The brand's name.
        server_id: The query for the connection's id, as a lock's holder is given.
        end_session: The statement that ends another connection's session, its id the
            parameter.
        short_lock_wait: The statement that makes a row lock's wait fail after a second.
        lock_wait: The query that reads that limit back, and what it reads.
        idle_year: The query that reads the idle timeout back, and what it reads after a
            year's timeout is set.
        codes: The driver's code for each failure the layer classifies.
        plain_tables: The statements that create a table of every type, two views and
            ``obs_general``'s table behind its view.
        values_table: The statement that creates a table of a ``real``, JSON and a date
            and time.
    """

    name: str
    server_id: str
    end_session: str
    short_lock_wait: str
    lock_wait: tuple[str, list[tuple[Any, ...]]]
    idle_year: tuple[str, list[tuple[Any, ...]]]
    codes: dict[str, object]
    plain_tables: tuple[str, ...]
    values_table: str
    session: Callable[[str], dict[str, list[tuple[Any, ...]]]] = field(repr=False)


def _mysql_session(schema: str) -> dict[str, list[tuple[Any, ...]]]:
    """Return what a MySQL import session reads back of its settings."""
    return {
        'SELECT DATABASE()': [(schema,)],
        'SELECT @@SESSION.transaction_isolation': [('READ-COMMITTED',)],
    }


def _postgresql_session(schema: str) -> dict[str, list[tuple[Any, ...]]]:
    """Return what a PostgreSQL import session reads back of its settings."""
    return {
        'SELECT current_schema()': [(schema,)],
        'SHOW search_path': [(f'"{schema}"',)],
        'SHOW TimeZone': [('UTC',)],
        'SHOW default_transaction_isolation': [('read committed',)],
        'SHOW transaction_isolation': [('read committed',)],
        'SHOW lock_timeout': [('50s',)],
        'SHOW statement_timeout': [('0',)],
        'SHOW client_encoding': [('UTF8',)],
        'SHOW application_name': [('opus_import',)],
    }


_BRANDS = {
    'MYSQL': _Brand(
        name='MySQL',
        server_id='SELECT CONNECTION_ID()',
        end_session='KILL %s',
        short_lock_wait='SET SESSION innodb_lock_wait_timeout = 1',
        lock_wait=('SELECT @@SESSION.innodb_lock_wait_timeout', [(1,)]),
        idle_year=('SELECT @@SESSION.wait_timeout', [(31_536_000,)]),
        codes={'duplicate': 1062, 'lock_wait': 1205, 'deadlock': 1213},
        plain_tables=(
            'CREATE TABLE plain (i2 SMALLINT NOT NULL DEFAULT -1, i4 INT DEFAULT 7, '
            "i8 BIGINT NOT NULL, r4 FLOAT DEFAULT 0.5, r8 DOUBLE, v VARCHAR(40) DEFAULT 'it''s', "
            "t TEXT, j JSON, b BINARY(32), d DATETIME, e ENUM('a', 'b') DEFAULT 'b')",
            'CREATE VIEW plain_view AS SELECT i2 FROM plain',
            'CREATE TABLE obs_general_rows (id INT NOT NULL)',
            'CREATE VIEW obs_general AS SELECT id FROM obs_general_rows',
        ),
        values_table='CREATE TABLE vals (r FLOAT, j JSON, d DATETIME)',
        session=_mysql_session,
    ),
    'POSTGRESQL': _Brand(
        name='PostgreSQL',
        server_id='SELECT pg_backend_pid()',
        end_session='SELECT pg_terminate_backend(%s)',
        short_lock_wait="SET lock_timeout = '1s'",
        lock_wait=('SHOW lock_timeout', [('1s',)]),
        idle_year=(
            'SELECT current_setting(%s), current_setting(%s)',
            [('0', '0')],
        ),
        codes={'duplicate': '23505', 'lock_wait': '55P03', 'deadlock': '40P01'},
        plain_tables=(
            "CREATE TYPE kinds AS ENUM ('a', 'b')",
            'CREATE TABLE plain (i2 smallint NOT NULL DEFAULT -1, i4 integer DEFAULT 7, '
            'i8 bigint NOT NULL, r4 real DEFAULT 0.5, r8 double precision, '
            "v varchar(40) DEFAULT 'it''s', t text, j jsonb, b bytea, "
            "d timestamp with time zone, e kinds DEFAULT 'b')",
            'CREATE VIEW plain_view AS SELECT i2 FROM plain',
            'CREATE TABLE obs_general_rows (id integer NOT NULL)',
            'CREATE VIEW obs_general AS SELECT id FROM obs_general_rows',
        ),
        values_table='CREATE TABLE vals (r real, j jsonb, d timestamp with time zone)',
        session=_postgresql_session,
    ),
}


@functools.cache
def _logger() -> pdslogger.PdsLogger:
    """Return a quiet logger, created once: a `pdslogger.PdsLogger` name is one a process."""
    logger = pdslogger.PdsLogger('opus_import.import_tests.session_layer')
    logger.set_level(logging.CRITICAL)
    return logger


@pytest.fixture
def brand(db_credentials: DatabaseCredentials) -> _Brand:
    """Return the brand the credentials name, skipping when it cannot be reached.

    Returns:
        Its facts.
    """
    chosen = _BRANDS.get(db_credentials.brand.upper())
    if chosen is None:
        pytest.skip(f'No session tests for the brand {db_credentials.brand!r}')
    if chosen.name == 'PostgreSQL':
        pytest.importorskip('psycopg')
        if not db_credentials.database:
            pytest.skip('The PostgreSQL credentials name no database to create a schema in')
    return chosen


def _only_on(brand: _Brand, name: str) -> None:
    """Skip the test unless it runs on the brand named."""
    if brand.name != name:
        pytest.skip(f'Only {name} has this; the run is on {brand.name}')


def _admin(credentials: DatabaseCredentials, statement: str, params: Any = None) -> list[Any]:
    """Run one statement outside the layer, in a connection of its own, and return its rows.

    Parameters:
        credentials: How to reach the server.
        statement: The statement.
        params: Its parameters, or None.

    Returns:
        The rows of a query; an empty list for any other statement.
    """
    if credentials.brand.upper() == 'POSTGRESQL':
        import psycopg

        with (
            psycopg.connect(
                host=credentials.host,
                dbname=credentials.database,
                user=credentials.user,
                password=credentials.password,
                autocommit=True,
            ) as conn,
            conn.cursor() as cur,
        ):
            cur.execute(statement, params)
            return list(cur.fetchall()) if cur.description else []
    return golden_io.query(credentials, None, statement, params or ())


def _schema_exists(credentials: DatabaseCredentials, schema: str) -> bool:
    """Return whether the server has a schema."""
    if credentials.brand.upper() == 'POSTGRESQL':
        cmd = 'SELECT count(*) FROM pg_namespace WHERE nspname = %s'
    else:
        cmd = 'SELECT COUNT(*) FROM information_schema.schemata WHERE schema_name = %s'
    return bool(_admin(credentials, cmd, [schema])[0][0])


def _drop_schema(credentials: DatabaseCredentials, schema: str) -> None:
    """Drop a schema and everything in it, if the server has it."""
    if credentials.brand.upper() == 'POSTGRESQL':
        _admin(credentials, f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    else:
        golden_io.execute(credentials, None, f'DROP DATABASE IF EXISTS `{schema}`')


@pytest.fixture
def schema(db_credentials: DatabaseCredentials, brand: _Brand) -> Iterator[str]:
    """Yield the name of this test's schema, absent on the way in and dropped on the way out.

    Yields:
        The name.
    """
    name = fixture_layout.schema_name(os.getpid(), _CASE)
    _drop_schema(db_credentials, name)
    yield name
    _drop_schema(db_credentials, name)


def _open(credentials: DatabaseCredentials, schema: str, **kwargs: Any) -> ImportDBSuper:
    """Open the layer on the credentials' brand, as the pipeline opens it."""
    return importdb.get_db(
        credentials.brand,
        credentials.host,
        credentials.database,
        schema,
        credentials.user,
        credentials.password,
        logger=_logger(),
        **kwargs,
    )


@pytest.fixture
def db(db_credentials: DatabaseCredentials, schema: str) -> Iterator[ImportDBSuper]:
    """Yield the layer connected to this test's schema, which it creates.

    Yields:
        The connection, closed on the way out.
    """
    connection = _open(db_credentials, schema)
    yield connection
    connection.close()


@pytest.fixture
def siblings(db: ImportDBSuper) -> Iterator[list[ImportDBSuper]]:
    """Yield two more connections to the schema, each its own session.

    Yields:
        The two, closed on the way out.
    """
    opened = [db.open_sibling_connection(), db.open_sibling_connection()]
    yield opened
    for connection in opened:
        connection.close()


def _rows(db: ImportDBSuper, cmd: str, params: Any = None) -> list[tuple[Any, ...]]:
    """Return the rows of one query, sent as the layer sends its own."""
    return [tuple(row) for row in db._execute_and_fetchall(cmd, 'session_layer', params)]


def _code(error: BaseException) -> object:
    """Return the driver's code of the failure an `ImportDBError` was raised from."""
    cause = error.__cause__
    return getattr(cause, 'sqlstate', None) or (cause.args[0] if cause and cause.args else None)


def _eventually(check: Callable[[], bool]) -> bool:
    """Return whether a check passes within `_PATIENCE_S`, trying it every tenth second."""
    deadline = time.monotonic() + _PATIENCE_S
    while not check():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)
    return True


def _pair_table(db: ImportDBSuper) -> None:
    """Create a table of two rows, ids 1 and 2, each counting from 0."""
    db.run_ddl('CREATE TABLE pair (id INTEGER PRIMARY KEY, n INTEGER NOT NULL)')
    db.run_ddl('INSERT INTO pair VALUES (1, 0), (2, 0)')


# Connecting and the session


def test_an_absent_schema_is_created_by_the_connection(
    db_credentials: DatabaseCredentials, schema: str
) -> None:
    """The schema is there, empty, once the connection is open."""
    db = _open(db_credentials, schema)
    try:
        assert db.table_names() == []
    finally:
        db.close()
    assert _schema_exists(db_credentials, schema)


def test_a_read_only_connection_does_not_create_the_schema(
    db_credentials: DatabaseCredentials, schema: str
) -> None:
    """It fails instead."""
    with pytest.raises(ImportDBError):
        _open(db_credentials, schema, read_only=True)
    assert not _schema_exists(db_credentials, schema)


def test_the_session_is_what_the_connection_asks_for(
    db: ImportDBSuper, brand: _Brand, schema: str
) -> None:
    """The schema, the isolation level, and on PostgreSQL the rest of its options."""
    for query, expected in brand.session(schema).items():
        assert _rows(db, query) == expected, query


def test_values_are_read_as_mysqls_driver_gives_them(db: ImportDBSuper, brand: _Brand) -> None:
    """A single-precision number to 6 digits, JSON as its text, a time without a zone."""
    db.run_ddl(brand.values_table)
    db.run_ddl(f'INSERT INTO vals VALUES {_VALUES_ROW}')
    assert _rows(db, 'SELECT r, j, d FROM vals') == [_VALUES_READ]


def test_postgresql_refuses_a_database_it_lacks(
    db_credentials: DatabaseCredentials, brand: _Brand, schema: str
) -> None:
    """The database is never created, so naming one the server lacks fails the connection."""
    _only_on(brand, 'PostgreSQL')
    with pytest.raises(ImportDBError, match='does not exist'):
        importdb.get_db(
            brand.name,
            db_credentials.host,
            f'{db_credentials.database}_absent',
            schema,
            db_credentials.user,
            db_credentials.password,
        )


#: The query for the ``statement_timeout`` the database itself gives its sessions, from
#: ``ALTER DATABASE ... SET``: one row, its value as the setting holds it, or NULL for
#: none.
_DATABASE_STATEMENT_TIMEOUT = (
    "SELECT (SELECT substr(entry, length('statement_timeout=') + 1) "
    'FROM pg_db_role_setting s CROSS JOIN LATERAL unnest(s.setconfig) AS entry '
    'WHERE s.setdatabase = (SELECT oid FROM pg_database WHERE datname = current_database()) '
    "AND s.setrole = 0 AND entry LIKE 'statement\\_timeout=%')"
)


def test_postgresql_runs_a_statement_past_the_databases_own_limit(
    db_credentials: DatabaseCredentials, brand: _Brand, request: pytest.FixtureRequest
) -> None:
    """A ``statement_timeout`` the database gives its sessions does not reach the import's:
    the connection asks for none as it connects, which outranks the database's setting, so
    a statement longer than the database's limit completes there, and is cut off in a
    connection that asks for nothing. Skips for an account that may not change the
    database's settings, which only its owner or a superuser may. The database's own
    setting, if it has one, is put back afterwards, and none is left if it had none. The
    schema is asked for once the brand is known, so that on MySQL the test sends
    nothing."""
    _only_on(brand, 'PostgreSQL')
    import psycopg

    schema = request.getfixturevalue('schema')

    database = '"' + db_credentials.database.replace('"', '""') + '"'
    (before,) = _admin(db_credentials, _DATABASE_STATEMENT_TIMEOUT)
    restore = (
        f'ALTER DATABASE {database} RESET statement_timeout'
        if before[0] is None
        else f"ALTER DATABASE {database} SET statement_timeout = '{before[0]}'"
    )
    try:
        _admin(db_credentials, f"ALTER DATABASE {database} SET statement_timeout = '200ms'")
    except psycopg.errors.InsufficientPrivilege:
        pytest.skip(f'{db_credentials.user} may not change the settings of {database}')
    try:
        db = _open(db_credentials, schema)
        try:
            assert _rows(db, 'SHOW statement_timeout') == [('0',)]
            assert _rows(db, 'SELECT 1 FROM pg_sleep(1)') == [(1,)]
        finally:
            db.close()
        with pytest.raises(psycopg.errors.QueryCanceled):
            _admin(db_credentials, 'SELECT pg_sleep(1)')
    finally:
        _admin(db_credentials, restore)
    assert _admin(db_credentials, _DATABASE_STATEMENT_TIMEOUT) == [before]


# Failures


def test_a_duplicate_key_is_classified_and_the_connection_goes_on(
    db: ImportDBSuper, brand: _Brand
) -> None:
    """Outside a transaction a failed statement leaves the connection usable."""
    db.run_ddl('CREATE TABLE single (id INTEGER PRIMARY KEY)')
    db.run_ddl('INSERT INTO single VALUES (1)')
    with pytest.raises(ImportDBError) as raised, db.failures_expected():
        db.run_ddl('INSERT INTO single VALUES (1)')
    assert _code(raised.value) == brand.codes['duplicate']
    assert db.is_duplicate_key_error(raised.value)
    assert not db.is_retryable_error(raised.value)
    db.run_ddl('INSERT INTO single VALUES (2)')
    assert _rows(db, 'SELECT id FROM single ORDER BY id') == [(1,), (2,)]


def test_a_failure_inside_a_transaction_undoes_the_transaction(db: ImportDBSuper) -> None:
    """The statements before it are rolled back with it, and the connection goes on."""
    db.run_ddl('CREATE TABLE single (id INTEGER PRIMARY KEY)')
    db.run_ddl('INSERT INTO single VALUES (1)')

    def insert_a_new_key_then_a_duplicate() -> None:
        with db.failures_expected(), db.transaction():
            db.run_ddl('INSERT INTO single VALUES (3)')
            db.run_ddl('INSERT INTO single VALUES (1)')

    with pytest.raises(ImportDBError):
        insert_a_new_key_then_a_duplicate()
    assert _rows(db, 'SELECT id FROM single') == [(1,)]


def test_a_lock_wait_that_runs_out_is_retryable(
    db: ImportDBSuper, siblings: list[ImportDBSuper], brand: _Brand
) -> None:
    """The waiter fails after its limit, and goes on once the holder commits."""
    waiter = siblings[0]
    _pair_table(db)
    waiter.run_ddl(brand.short_lock_wait)
    with db.transaction():
        db.run_ddl('UPDATE pair SET n = 1 WHERE id = 1')
        with pytest.raises(ImportDBError) as raised, waiter.failures_expected():
            waiter.run_ddl('UPDATE pair SET n = 2 WHERE id = 1')
    assert _code(raised.value) == brand.codes['lock_wait']
    assert waiter.is_retryable_error(raised.value)
    assert not waiter.is_duplicate_key_error(raised.value)
    assert _rows(waiter, 'SELECT n FROM pair WHERE id = 1') == [(1,)]


def test_a_deadlock_is_retryable(
    db: ImportDBSuper, siblings: list[ImportDBSuper], brand: _Brand
) -> None:
    """Two transactions each waiting for the other's row: one fails, the other commits."""
    _pair_table(db)
    barrier = threading.Barrier(2)
    failures: list[tuple[ImportDBSuper, ImportDBError]] = []

    def cross(connection: ImportDBSuper, first: int, second: int) -> None:
        try:
            with connection.failures_expected(), connection.transaction():
                connection.run_ddl(f'UPDATE pair SET n = n + 1 WHERE id = {first}')
                barrier.wait(timeout=_PATIENCE_S)
                connection.run_ddl(f'UPDATE pair SET n = n + 1 WHERE id = {second}')
        except ImportDBError as error:
            failures.append((connection, error))

    threads = [
        threading.Thread(target=cross, args=(siblings[0], 1, 2)),
        threading.Thread(target=cross, args=(siblings[1], 2, 1)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(_PATIENCE_S * 4)
    assert len(failures) == 1
    connection, error = failures[0]
    assert _code(error) == brand.codes['deadlock']
    assert connection.is_retryable_error(error)
    assert _rows(db, 'SELECT n FROM pair ORDER BY id') == [(1,), (1,)]


def test_a_failed_serialization_is_retryable(
    db: ImportDBSuper, siblings: list[ImportDBSuper], brand: _Brand
) -> None:
    """A repeatable-read transaction updating a row another committed since it began."""
    _only_on(brand, 'PostgreSQL')
    other = siblings[0]
    _pair_table(db)

    def update_a_row_changed_since_the_snapshot() -> None:
        with other.failures_expected(), other.transaction():
            other.run_ddl('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            _rows(other, 'SELECT n FROM pair WHERE id = 1')
            db.run_ddl('UPDATE pair SET n = 5 WHERE id = 1')
            other.run_ddl('UPDATE pair SET n = 6 WHERE id = 1')

    with pytest.raises(ImportDBError) as raised:
        update_a_row_changed_since_the_snapshot()
    assert _code(raised.value) == '40001'
    assert other.is_retryable_error(raised.value)


# The catalog


def test_the_catalog_reads_tables_plain_sql_created(db: ImportDBSuper, brand: _Brand) -> None:
    """Base tables only, each type as the field type it maps back to, defaults as text."""
    for statement in brand.plain_tables:
        db.run_ddl(statement)
    db.forget_table_names()
    assert db.table_names() == ['obs_general', 'plain']
    assert db._obs_general_type() == 'VIEW'
    columns = [
        (c['field_name'], c['field_type'], c['field_notnull'], c['field_default'])
        for c in db.table_info('plain')
    ]
    assert columns == _PLAIN_COLUMNS
    assert [c['field_name'] for c in db.table_info('obs_general')] == ['id']
    assert db.table_info('absent') == []


def test_postgresql_columns_carry_no_character_set(db: ImportDBSuper, brand: _Brand) -> None:
    """The database has one character set, so no column names its own."""
    _only_on(brand, 'PostgreSQL')
    for statement in brand.plain_tables:
        db.run_ddl(statement)
    assert all('field_charset' not in column for column in db.table_info('plain'))


# Named locks


def test_a_lock_is_one_connections_until_it_frees_it(
    siblings: list[ImportDBSuper], brand: _Brand, schema: str
) -> None:
    """A try by another fails; the holder is the server's id for the holding connection."""
    holder, other = siblings
    name = importdb.lock_name(schema, 'held')
    assert holder.try_named_lock(name)
    assert not other.try_named_lock(name)
    assert holder.holds_named_lock(name)
    assert not other.holds_named_lock(name)
    assert other.named_lock_holder(name) == _rows(holder, brand.server_id)[0][0]
    holder.release_named_lock(name)
    assert other.named_lock_holder(name) is None
    assert other.try_named_lock(name)
    other.release_named_lock(name)


def test_a_lock_is_reentrant_and_outlives_a_rollback(
    siblings: list[ImportDBSuper], schema: str
) -> None:
    """Taken twice it is freed twice; a rolled-back transaction leaves it held."""
    holder, other = siblings
    name = importdb.lock_name(schema, 'twice')
    assert holder.try_named_lock(name)
    assert holder.try_named_lock(name)

    def roll_back() -> None:
        with holder.transaction():
            _rows(holder, 'SELECT 1')
            raise RuntimeError

    with pytest.raises(RuntimeError):
        roll_back()
    assert holder.holds_named_lock(name)
    holder.release_named_lock(name)
    assert not other.try_named_lock(name)
    holder.release_named_lock(name)
    assert other.try_named_lock(name)
    other.release_named_lock(name)


def test_a_lock_whose_key_has_the_high_bit_is_found_by_its_holder(
    siblings: list[ImportDBSuper], brand: _Brand, schema: str
) -> None:
    """A negative key, as PostgreSQL's catalog splits it, is read back whole."""
    holder, other = siblings
    name = next(
        candidate
        for candidate in (importdb.lock_name(schema, 'high', n) for n in range(64))
        if advisory_lock_key(candidate) < 0
    )
    assert holder.try_named_lock(name)
    assert holder.holds_named_lock(name)
    assert other.named_lock_holder(name) == _rows(holder, brand.server_id)[0][0]
    holder.release_named_lock(name)


def test_a_wait_for_a_lock_outlasts_the_row_lock_limit(
    siblings: list[ImportDBSuper], brand: _Brand, schema: str
) -> None:
    """`named_lock` waits as long as the holder holds, then leaves the limit as it was."""
    holder, waiter = siblings
    name = importdb.lock_name(schema, 'wait')
    waiter.run_ddl(brand.short_lock_wait)
    assert holder.try_named_lock(name)
    entered = threading.Event()
    failures: list[BaseException] = []

    def wait() -> None:
        try:
            with waiter.named_lock(name):
                entered.set()
        except ImportDBError as error:
            failures.append(error)

    thread = threading.Thread(target=wait)
    thread.start()
    assert not entered.wait(2.5)
    holder.release_named_lock(name)
    assert entered.wait(_PATIENCE_S)
    thread.join(_PATIENCE_S)
    assert failures == []
    query, expected = brand.lock_wait
    assert _rows(waiter, query) == expected
    assert _is_free(holder, name)


def _is_free(connection: ImportDBSuper, name: str) -> bool:
    """Return whether a connection can take a lock and free it, nobody else holding it."""
    if not connection.try_named_lock(name):
        return False
    connection.release_named_lock(name)
    return True


def test_a_lock_is_freed_when_its_connection_closes(
    db: ImportDBSuper, siblings: list[ImportDBSuper], schema: str
) -> None:
    """The server frees it with the session."""
    holder, other = siblings
    name = importdb.lock_name(schema, 'close')
    assert holder.try_named_lock(name)
    holder.close()
    assert _eventually(lambda: other.named_lock_holder(name) is None)
    assert _is_free(db, name)


def test_a_lock_is_freed_when_the_server_ends_its_session(
    db: ImportDBSuper, siblings: list[ImportDBSuper], brand: _Brand, schema: str
) -> None:
    """Ended by another connection, as a recovery ends a stuck holder's."""
    holder, other = siblings
    name = importdb.lock_name(schema, 'ended')
    assert holder.try_named_lock(name)
    holder_id = other.named_lock_holder(name)
    _rows(other, brand.end_session, [holder_id])
    assert _eventually(lambda: other.named_lock_holder(name) is None)
    assert _is_free(db, name)
    with pytest.raises(ImportDBError):
        holder.holds_named_lock(name)


def test_a_lock_is_freed_when_a_body_fails_inside_a_transaction(
    siblings: list[ImportDBSuper], schema: str
) -> None:
    """`named_lock` frees the lock even when its body's failure ends the caller's transaction."""
    holder, other = siblings
    name = importdb.lock_name(schema, 'failed_body')

    def fail_holding() -> None:
        with holder.transaction(), holder.named_lock(name):
            _rows(holder, f'SELECT 1 FROM {holder.quote_identifier("no_such_table")}')

    with pytest.raises(ImportDBError):
        fail_holding()
    assert other.named_lock_holder(name) is None
    assert _is_free(other, name)


def test_postgresql_a_lock_is_read_and_freed_after_an_interrupted_statement(
    siblings: list[ImportDBSuper], brand: _Brand, schema: str
) -> None:
    """An interrupt in a statement leaves the connection usable: the lock reads held, then frees."""
    _only_on(brand, 'PostgreSQL')
    holder, other = siblings
    name = importdb.lock_name(schema, 'interrupted')
    assert holder.try_named_lock(name)
    timer = threading.Timer(_INTERRUPT_AFTER_S, os.kill, [os.getpid(), signal.SIGINT])
    timer.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            _rows(holder, 'SELECT pg_sleep(%s)', [_INTERRUPTED_SLEEP_S])
    finally:
        timer.cancel()
    assert holder.holds_named_lock(name)
    holder.release_named_lock(name)
    assert other.named_lock_holder(name) is None


def test_postgresql_a_lock_is_freed_inside_an_aborted_transaction(
    siblings: list[ImportDBSuper], brand: _Brand, schema: str
) -> None:
    """A release after a failed statement in a caller's transaction frees the lock."""
    _only_on(brand, 'PostgreSQL')
    holder, other = siblings
    name = importdb.lock_name(schema, 'aborted')
    assert holder.try_named_lock(name)
    freed: list[bool] = []

    def fail_then_release() -> None:
        with holder.transaction():
            with pytest.raises(ImportDBError):
                _rows(holder, 'SELECT 1/0')
            holder.release_named_lock(name)
            freed.append(other.named_lock_holder(name) is None)

    fail_then_release()
    assert freed == [True]
    assert _is_free(other, name)


# The idle timeout


def test_an_idle_connection_is_ended_after_its_timeout(siblings: list[ImportDBSuper]) -> None:
    """Outside a transaction, the next statement after the timeout fails."""
    idle = siblings[0]
    idle.set_idle_timeout(1)
    time.sleep(3)
    with pytest.raises(ImportDBError):
        _rows(idle, 'SELECT 1')


def test_a_connection_idle_in_a_transaction_is_ended_after_its_timeout(
    siblings: list[ImportDBSuper],
) -> None:
    """Inside one too, where a recovery's lock holder idles."""
    idle = siblings[0]
    idle.set_idle_timeout(1)

    def idle_in_a_transaction() -> None:
        with idle.transaction():
            _rows(idle, 'SELECT 1')
            time.sleep(3)
            _rows(idle, 'SELECT 1')

    with pytest.raises(ImportDBError):
        idle_in_a_transaction()


def test_a_years_idle_timeout_is_the_longest_the_server_keeps(
    db: ImportDBSuper, brand: _Brand
) -> None:
    """MySQL keeps a year; PostgreSQL, whose limit is shorter, keeps without a limit."""
    db.set_idle_timeout(31_536_000)
    query, expected = brand.idle_year
    params = (
        ['idle_session_timeout', 'idle_in_transaction_session_timeout']
        if brand.name == 'PostgreSQL'
        else None
    )
    assert _rows(db, query, params) == expected


def test_postgresql_takes_the_longest_idle_timeout_it_has(db: ImportDBSuper, brand: _Brand) -> None:
    """The largest whole second under PostgreSQL's limit is set as it is, both timeouts."""
    _only_on(brand, 'PostgreSQL')
    db.set_idle_timeout(2_147_483)
    rows = _rows(
        db,
        'SELECT name, setting FROM pg_settings WHERE name IN (%s, %s) ORDER BY name',
        ['idle_in_transaction_session_timeout', 'idle_session_timeout'],
    )
    assert rows == [
        ('idle_in_transaction_session_timeout', '2147483000'),
        ('idle_session_timeout', '2147483000'),
    ]
