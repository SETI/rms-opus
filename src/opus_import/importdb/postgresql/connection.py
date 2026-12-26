"""How the PostgreSQL brand connects, what its session is, and which failures mean what.

`PostgreSQLConnection` connects with psycopg, the driver the ``postgresql`` extra
installs, outside autocommit, so that a statement run outside
`opus_import.importdb.connection.ImportDBConnection.transaction` commits itself, as the
layers expect, and one inside it waits for the transaction's commit. Everything the
session needs is given at connect, in the connection's ``options``
(`opus_support.libpq_options`), so that it holds from the first statement and no
rollback undoes it: the schema alone on the ``search_path``, the time zone UTC, the
``READ COMMITTED`` isolation level, a ``lock_timeout`` of 50 seconds (`LOCK_TIMEOUT_MS`),
and no ``statement_timeout`` (`STATEMENT_TIMEOUT_MS`). Loaders registered on the
connection alone give a ``real``, a JSON value and a ``timestamp with time zone`` the
Python forms MySQL's driver gives a ``FLOAT``, a ``JSON`` and a ``DATETIME``, so that the
layers above read the same values from either brand, and a dumper sends a `bool` as the
integer 1 or 0, which MySQL's driver sends too.

A failed statement outside a transaction is rolled back at once, because PostgreSQL
refuses every later statement of a transaction one has failed in, where MySQL goes on;
inside a transaction the transaction's own rollback does it. A driver's failure becomes
the import's `opus_import.importdb.errors.ImportDBError`, and its SQLSTATE says which of
them a retry may cure and which is a duplicate key, as MySQL's error numbers do there.

The driver is imported defensively, so that `opus_import` imports without it. Without
it the brand refuses to construct, naming the extra to install; it never simulates.
"""

from __future__ import annotations

import contextlib
import datetime
import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

try:
    import psycopg
    import psycopg.adapt
    import psycopg.pq
    from psycopg.postgres import types as postgres_types
    from psycopg.types.datetime import TimestamptzLoader

    PSYCOPG_AVAILABLE = True
except ImportError:
    PSYCOPG_AVAILABLE = False

from opus_config.config import DEFAULT_TRANSACTION_ROWS
from opus_import import generations, importdb
from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.pg_layout.names import PG_NAME_BYTES
from opus_import.importdb.pg_layout.names import quote_identifier as quoted_name
from opus_import.importdb.super import ImportDBSuper
from opus_support import libpq_options, mysql_float

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    import pdslogger
    from psycopg.abc import Buffer

    from opus_import.importdb.settings import ConnectionSettings

#: What a PostgreSQL brand constructed without its driver says, naming what to install.
NO_DRIVER_MESSAGE = (
    'The PostgreSQL brand needs the psycopg driver, which the "postgresql" extra '
    'installs: pip install "rms-opus[postgresql]"'
)

#: The oldest server the brand connects to, as ``server_version_num`` gives it: 16.0.
MIN_SERVER_VERSION = 160000

#: The session's time zone. A ``timestamp with time zone`` is read and written in it,
#: as a ``DATETIME`` holds the time in UTC.
SESSION_TIME_ZONE = 'UTC'

#: The session's isolation level. A locking read locks only the rows it returns, as
#: several import processes writing one schema need.
SESSION_ISOLATION = 'read committed'

#: The session's ``lock_timeout``, in milliseconds: 50 seconds, the default of MySQL's
#: ``innodb_lock_wait_timeout``, after which a wait for a row lock fails and a transaction
#: is run again. A wait for a named lock lifts it
#: (`opus_import.importdb.postgresql.locks.PostgreSQLLocks`).
LOCK_TIMEOUT_MS = 50_000

#: The session's ``statement_timeout``, in milliseconds: 0, none. A setting a connection
#: asks for as it connects outranks the account's and the database's own, so a limit set
#: there to bound the web application's searches does not stop an index build or a
#: ``COPY`` that takes longer.
STATEMENT_TIMEOUT_MS = 0

#: The most parameters one statement binds. The protocol's message that binds them
#: counts them in 16 bits, so a statement with more cannot be sent: the client library
#: refuses it.
MAX_BOUND_PARAMETERS = 65_535

#: The query for whether the database has a schema; the parameter is the schema's name.
SCHEMA_EXISTS_QUERY = 'SELECT EXISTS (SELECT FROM pg_namespace WHERE nspname = %s)'

#: What `opus_import.importdb.lock_name` is given, beside the schema, for the named lock
#: that serializes the schema's creation.
CREATE_SCHEMA_LOCK = 'create_schema'

#: The text encoding the client sends and reads.
CLIENT_ENCODING = 'UTF8'

#: The name the server shows for the import's connections, as in ``pg_stat_activity``.
APPLICATION_NAME = 'opus_import'

#: The largest timeout PostgreSQL accepts in milliseconds, about 24.8 days.
MAX_TIMEOUT_MS = 2**31 - 1

#: The statement that sets both idle timeouts for the session, outside a transaction
#: and inside one (`PostgreSQLConnection.set_idle_timeout`).
IDLE_TIMEOUT_STATEMENT = (
    "SELECT set_config('idle_session_timeout', %s, false), "
    "set_config('idle_in_transaction_session_timeout', %s, false)"
)

#: The SQLSTATE of a duplicate primary or unique key, MySQL's error 1062.
SQLSTATE_UNIQUE_VIOLATION = '23505'

#: The SQLSTATE of a lock wait that ran past ``lock_timeout``, MySQL's error 1205.
SQLSTATE_LOCK_NOT_AVAILABLE = '55P03'

#: The SQLSTATE of a deadlock, MySQL's error 1213.
SQLSTATE_DEADLOCK_DETECTED = '40P01'

#: The SQLSTATE of a transaction that could not be serialized, the one MySQL's error
#: 1213 carries as its own.
SQLSTATE_SERIALIZATION_FAILURE = '40001'

#: The SQLSTATEs after which a transaction may succeed if it is run again.
RETRYABLE_SQLSTATES = frozenset(
    {SQLSTATE_DEADLOCK_DETECTED, SQLSTATE_SERIALIZATION_FAILURE, SQLSTATE_LOCK_NOT_AVAILABLE}
)

# The only identifier shape OPUS uses: table, column and schema names come from the
# checked-in table schemas, from the configuration, and from bundle ids.
_IDENTIFIER_RE = re.compile(r'\A[A-Za-z0-9_]+\Z')


def _quoted_identifier(name: str) -> str:
    """Return a name double-quoted for use as an identifier, as it is.

    Parameters:
        name: The name.

    Returns:
        The name in double quotes, in its exact case.

    Raises:
        ImportDBError: If the name is not made up solely of ASCII letters, digits and
            underscores, or is longer than the `PG_NAME_BYTES` PostgreSQL keeps of an
            identifier, which it would otherwise cut to name another object.
    """
    if not isinstance(name, str) or not _IDENTIFIER_RE.match(name):
        raise ImportDBError(f'Unsafe SQL identifier: {name!r}')
    if len(name) > PG_NAME_BYTES:
        raise ImportDBError(
            f"SQL identifier longer than PostgreSQL's {PG_NAME_BYTES} bytes: {name!r}"
        )
    return quoted_name(name)


if PSYCOPG_AVAILABLE:

    class _MySQLFloatLoader(psycopg.adapt.Loader):
        """Loads a ``real`` as MySQL's driver gives a ``FLOAT`` (`opus_support.mysql_float`)."""

        def load(self, data: Buffer) -> float:
            """Return the value MySQL's client would read for the text.

            Parameters:
                data: The ``real``'s text.

            Returns:
                The value, to 6 significant digits.
            """
            return mysql_float(data)

    class _JSONTextLoader(psycopg.adapt.Loader):
        """Loads a JSON value as its text, as MySQL's driver gives a ``JSON``."""

        def load(self, data: Buffer) -> str:
            """Return the value's text, unparsed.

            Parameters:
                data: The value as the server writes it.

            Returns:
                The text.
            """
            return bytes(data).decode('utf-8')

    class _NaiveUTCLoader(TimestamptzLoader):
        """Loads a ``timestamp with time zone`` as MySQL's driver gives a ``DATETIME``."""

        def load(self, data: Buffer) -> datetime.datetime:
            """Return the time in UTC, without a zone.

            Parameters:
                data: The value as the server writes it.

            Returns:
                The time in UTC, as a naive `datetime.datetime`.
            """
            return super().load(data).astimezone(datetime.UTC).replace(tzinfo=None)

    class _BoolAsSmallintDumper(psycopg.adapt.Dumper):
        """Dumps a `bool` as the ``smallint`` 1 or 0, as MySQL's driver sends one."""

        oid = postgres_types['int2'].oid

        def dump(self, obj: bool) -> bytes:
            """Return the integer's text.

            Parameters:
                obj: The value.

            Returns:
                ``1`` for True, ``0`` for False.
            """
            return b'1' if obj else b'0'


class CopyRows(Sequence[tuple[Any, ...]]):
    """The rows a ``COPY ... FROM STDIN`` writes, given to the statement runner as its data.

    `PostgreSQLConnection._run_statement` writes them through psycopg's copy API when a
    statement is given these in place of its parameters. Each is a tuple of a row's values
    in the statement's column order, read from the rows as it is written.
    """

    def __init__(self, rows: Sequence[Mapping[str, Any]], column_names: Sequence[str]) -> None:
        """Take the rows and the columns the statement names.

        Parameters:
            rows: The rows, each keyed by column name.
            column_names: The columns, in the order the statement names them.
        """
        self._rows = rows
        self._column_names = tuple(column_names)

    def __len__(self) -> int:
        """Return how many rows there are."""
        return len(self._rows)

    def __getitem__(self, index: Any) -> Any:
        """Return one row's values in the statement's column order, or a slice of rows' values."""
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        row = self._rows[index]
        return tuple(row[name] for name in self._column_names)

    def __iter__(self) -> Iterator[tuple[Any, ...]]:
        """Yield each row's values in the statement's column order."""
        for row in self._rows:
            yield tuple(row[name] for name in self._column_names)

    def __repr__(self) -> str:
        """Return how many rows of which columns, which is what a logged statement shows."""
        return f'<{len(self)} rows of {", ".join(self._column_names)}>'


def register_mysql_forms(connection: Any) -> None:
    """Have one psycopg connection read and send values in the forms either brand gives.

    A ``real`` is read to 6 significant digits (`opus_support.mysql_float`), a ``json`` or
    ``jsonb`` value as its text, and a ``timestamp with time zone`` as a naive
    `datetime.datetime` in UTC, as MySQL's driver gives a ``FLOAT``, a ``JSON`` and a
    ``DATETIME``; each loader reads the text format, which the brand's cursors read in. A
    `bool` is sent as the ``smallint`` 1 or 0, as a statement's parameter and in a copy's
    text: the layout has no ``boolean`` column, and PostgreSQL would refuse a ``boolean``
    for an integer one. Every other type is read and sent as psycopg does.

    Parameters:
        connection: The open `psycopg.Connection`; only its own adapters change.
    """
    adapters = connection.adapters
    adapters.register_loader('float4', _MySQLFloatLoader)
    adapters.register_loader('json', _JSONTextLoader)
    adapters.register_loader('jsonb', _JSONTextLoader)
    adapters.register_loader('timestamptz', _NaiveUTCLoader)
    adapters.register_dumper(bool, _BoolAsSmallintDumper)


class PostgreSQLConnection(ImportDBSuper):
    """The PostgreSQL brand's connection, session, quoting and failures.

    Attributes:
        server_version: The server's version, as it reports it.
    """

    def __init__(
        self,
        settings: ConnectionSettings,
        mult_form_types: Sequence[str] | None = None,
        logger: pdslogger.PdsLogger | None = None,
        read_only: bool = False,
        bulk_load: bool = True,
        scratch_dir: str | None = None,
        transaction_rows: int = DEFAULT_TRANSACTION_ROWS,
    ) -> None:
        """Connect to a PostgreSQL database, creating the schema in it if it is absent.

        A read-only connection never creates the schema: an absent one is an error. The
        database itself is never created. The session is set up as the connection opens
        (`_session_options`), and the connection reads a ``real``, a JSON value and a
        ``timestamp with time zone`` in the forms either brand gives
        (`register_mysql_forms`). The cache of the schema's table names is filled before
        the constructor returns.

        Parameters:
            settings: The server's host -- a host name, an address, or the directory of
                its Unix socket, as libpq reads one, whose port libpq takes from its
                environment when the host does not name one --, the database to connect
                to, the schema in it holding the OPUS tables, and the account.
            mult_form_types: The ``param_info`` form types whose columns hold mult ids,
                or None for none of them.
            logger: Where to report progress, statements and warnings, or None to report
                nothing.
            read_only: True to log every mutating statement instead of executing it.
            bulk_load: Whether a bulk load may take the brand's fast path.
            scratch_dir: Unused: the brand writes no scratch file.
            transaction_rows: The most rows one bulk load writes in one transaction.

        Raises:
            ImportDBError: If psycopg is not installed, the schema's name is not an OPUS
                identifier, the server cannot be reached or is older than PostgreSQL 16,
                or the schema can be neither found nor created, or is absent on a
                read-only connection. The connection is closed first.
            ValueError: If `transaction_rows` is less than 1, before anything connects.
        """
        super().__init__(
            settings,
            mult_form_types=mult_form_types,
            logger=logger,
            read_only=read_only,
            bulk_load=bulk_load,
            scratch_dir=scratch_dir,
            transaction_rows=transaction_rows,
        )
        self.conn = None
        self.server_version = ''
        with self._operation('__init__'):
            if not PSYCOPG_AVAILABLE:
                self._log_failure(NO_DRIVER_MESSAGE)
                raise ImportDBError(NO_DRIVER_MESSAGE)
            options = self._session_options()
            try:
                self._connect(options)
                self._use_schema()
                # The table names are cached (`table_names`); fill the cache now.
                self.table_names()
            except BaseException:
                self.close()
                raise

    def _session_options(self) -> str:
        """Return the ``options`` the connection opens with, which set up its session.

        Returns:
            ``search_path`` set to the schema alone, quoted; ``TimeZone``
            `SESSION_TIME_ZONE`; ``default_transaction_isolation`` `SESSION_ISOLATION`;
            ``lock_timeout`` `LOCK_TIMEOUT_MS`; and ``statement_timeout``
            `STATEMENT_TIMEOUT_MS`; as `opus_support.libpq_options` writes them.

        Raises:
            ImportDBError: If the schema's name is not an OPUS identifier.
        """
        return libpq_options(
            {
                'search_path': self._quote_schema(self.db_schema),
                'TimeZone': SESSION_TIME_ZONE,
                'default_transaction_isolation': SESSION_ISOLATION,
                'lock_timeout': str(LOCK_TIMEOUT_MS),
                'statement_timeout': str(STATEMENT_TIMEOUT_MS),
            }
        )

    def _connect(self, options: str) -> None:
        """Open the connection, register its adapters, and refuse a server older than 16.

        Parameters:
            options: The session's settings (`_session_options`).

        Raises:
            ImportDBError: If the server cannot be reached, or is older than
                `MIN_SERVER_VERSION`.
        """
        host = self.db_hostname
        with self._statements(f'Unable to connect to PostgreSQL server "{host}"', commit=False):
            self.conn = psycopg.connect(
                host=host,
                dbname=self.settings.name,
                user=self.settings.user,
                password=self.settings.password,
                options=options,
                client_encoding=CLIENT_ENCODING,
                application_name=APPLICATION_NAME,
            )
        register_mysql_forms(self.conn)
        self.server_version = str(self.conn.info.parameter_status('server_version'))
        self.logger.log(
            'info', f'Connected to PostgreSQL server "{host}" as "{self.settings.user}"'
        )
        self.logger.log('info', f'  PostgreSQL version: {self.server_version}')
        if self.conn.info.server_version < MIN_SERVER_VERSION:
            message = (
                f'PostgreSQL {self.server_version} is older than 16, the oldest the import supports'
            )
            self._log_failure(message)
            raise ImportDBError(message)

    def _use_schema(self) -> None:
        """Create the schema if the database lacks it; the ``search_path`` already names it.

        A read-only connection never creates it: an absent schema is an error. A schema
        found absent is looked for again, and created only if still absent, while the
        connection holds `CREATE_SCHEMA_LOCK`'s named lock for the schema, so that of
        several connections finding it absent at once one creates it and the others find
        it there.

        Raises:
            ImportDBError: If the schema can be neither found nor created, or is absent
                on a read-only connection.
        """
        schema = self.db_schema
        if not self._schema_exists():
            if self.read_only:
                message = (
                    f'Schema "{schema}" does not exist, and a read-only run does not create it'
                )
                self._log_failure(message)
                raise ImportDBError(message)
            with self.named_lock(importdb.lock_name(schema, CREATE_SCHEMA_LOCK)):
                if not self._schema_exists():
                    self._run(
                        f'CREATE SCHEMA {self._quote_schema(schema)}',
                        failure=f'Unable to create new schema "{schema}"',
                    )
                    self.logger.log('warning', f'  Created new schema "{schema}"')
        self.logger.log('info', f'  Using database "{self.settings.name}", schema "{schema}"')

    def _schema_exists(self) -> bool:
        """Return whether the database has the connection's schema (`SCHEMA_EXISTS_QUERY`)."""
        found = self._execute_and_fetchall(SCHEMA_EXISTS_QUERY, '__init__', [self.db_schema])
        return bool(found[0][0])

    def _run_statement(self, cur: Any, cmd: str, param_list: Sequence[Any] | None) -> None:
        """Run one statement on a psycopg cursor, rolling a failed one back outside a transaction.

        PostgreSQL refuses every statement after a failed one until the transaction ends,
        so a statement that fails outside `transaction` ends the transaction psycopg
        opened for it at once: on both brands a failed statement outside a transaction
        leaves the connection ready for the next. That holds for whatever leaves the
        statement, the server's error or an interrupt such as `KeyboardInterrupt`, which
        psycopg meets by canceling the statement on the server: the failure is raised
        unchanged once the transaction is rolled back. Inside `transaction` the
        transaction's own rollback ends it.

        A ``COPY ... FROM STDIN`` given `CopyRows` in place of its parameters writes
        them through psycopg's copy API, each value dumped by the connection's adapters
        in the copy's text format.

        Parameters:
            cur: An open cursor.
            cmd: The statement, its values `%s` placeholders.
            param_list: The parameters its placeholders consume, or None; or, for a
                ``COPY ... FROM STDIN``, the rows it writes.

        Raises:
            psycopg.Error: If the server rejects it.
            BaseException: Whatever else ends the statement, as it was raised.
        """
        try:
            if isinstance(param_list, CopyRows):
                with cur.copy(cmd) as copy:
                    for row in param_list:
                        copy.write_row(row)
            else:
                cur.execute(cmd, param_list)
        except BaseException:
            if not self._in_transaction:
                # The statement's failure is the one to report; a connection too broken
                # to roll back reports it on the next statement.
                with contextlib.suppress(psycopg.Error):
                    self.conn.rollback()
            raise

    def _end_aborted_transaction(self) -> None:
        """Roll back the session's transaction if the server has aborted it.

        A transaction a statement failed in can only end in a rollback, and until it does
        the server refuses every statement, a session's own such as freeing an advisory
        lock among them. What the session holds beyond the transaction, its advisory locks,
        is untouched. A connection in any other state is left as it is.

        Raises:
            ImportDBError: If the server does not roll it back.
        """
        if self.conn is not None and (
            self.conn.info.transaction_status == psycopg.pq.TransactionStatus.INERROR
        ):
            self._rollback()

    def _translate_error(self, error: Exception) -> ImportDBError | None:
        """Return an `ImportDBError` for a psycopg error, which it is raised from.

        Parameters:
            error: A failure raised while statements ran.

        Returns:
            The import's error, whose text is the driver's, for a `psycopg.Error`; None
            for any other failure.
        """
        if PSYCOPG_AVAILABLE and isinstance(error, psycopg.Error):
            return ImportDBError(error)
        return None

    @staticmethod
    def _sqlstate(exc: BaseException) -> str | None:
        """Return the SQLSTATE behind a failure, or None.

        Parameters:
            exc: The driver's error, or an `ImportDBError` raised from one.

        Returns:
            The code, read from the driver's error or the one the failure was raised
            from; None when neither is a driver error or the driver's carries no code.
        """
        for candidate in (exc, exc.__cause__):
            if PSYCOPG_AVAILABLE and isinstance(candidate, psycopg.Error):
                sqlstate: str | None = candidate.sqlstate
                return sqlstate
        return None

    def is_retryable_error(self, exc: BaseException) -> bool:
        """Return whether a failure is a deadlock, a failed serialization or a lock timeout.

        Parameters:
            exc: The driver's error, or an `ImportDBError` raised from one.

        Returns:
            True for SQLSTATE 40P01, 40001 or 55P03 (`RETRYABLE_SQLSTATES`).
        """
        return self._sqlstate(exc) in RETRYABLE_SQLSTATES

    def is_duplicate_key_error(self, exc: BaseException) -> bool:
        """Return whether a failure is a duplicate primary or unique key (SQLSTATE 23505).

        Parameters:
            exc: The driver's error, or an `ImportDBError` raised from one.

        Returns:
            True for that error.
        """
        return self._sqlstate(exc) == SQLSTATE_UNIQUE_VIOLATION

    def quote_identifier(self, s: str) -> str:
        """Return `s` double-quoted for use as an identifier.

        The import reads and writes ``obs_general``'s base table, so the name
        ``obs_general`` is rendered as ``obs_general_rows``
        (`opus_import.generations.physical_table_name`); no column has that name, and a
        schema's name is quoted by `_quote_schema`, which renders every name as it is.

        Parameters:
            s: The table or column name.

        Returns:
            The name in double quotes, in its exact case.

        Raises:
            ImportDBError: If the name is not an OPUS identifier (`_quoted_identifier`).
        """
        return _quoted_identifier(generations.physical_table_name(s))

    def _quote_schema(self, schema: str) -> str:
        """Return a schema's name double-quoted for use as an identifier, as it is.

        Parameters:
            schema: The schema's name, which no table's name replaces.

        Returns:
            The name in double quotes, in its exact case.

        Raises:
            ImportDBError: If the name is not an OPUS identifier (`_quoted_identifier`).
        """
        return _quoted_identifier(schema)

    def close(self) -> None:
        """Close the connection, if it is open."""
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def socket_descriptor(self) -> int | None:
        """Return the file descriptor of the connection's socket.

        Returns:
            The descriptor, or None when there is no open connection.
        """
        if self.conn is None or self.conn.closed:
            return None
        descriptor: int = self.conn.fileno()
        return descriptor

    def set_idle_timeout(self, seconds: int) -> None:
        """Set how long the server keeps the connection while it sends nothing.

        PostgreSQL has a timeout for a connection idle outside a transaction,
        ``idle_session_timeout``, and one for a connection idle inside one,
        ``idle_in_transaction_session_timeout``; both are set, since the connection may
        sit idle in either state. MySQL has one ``wait_timeout`` for both. A timeout past
        the largest PostgreSQL takes (`MAX_TIMEOUT_MS`) is set to 0, which PostgreSQL
        reads as no limit at all: the longest a connection can be kept. Outside a
        transaction the setting is committed at once, so no later rollback undoes it;
        inside one it lasts if the transaction commits.

        Parameters:
            seconds: The idle time after which the server closes the connection.

        Raises:
            ImportDBError: If the server rejects the statement.
            ValueError: If `seconds` is less than 1, which PostgreSQL would read as no
                limit.
        """
        if seconds < 1:
            raise ValueError(f'An idle timeout is at least 1 second, not {seconds}')
        milliseconds = seconds * 1000
        setting = str(0 if milliseconds > MAX_TIMEOUT_MS else milliseconds)
        with self._operation('set_idle_timeout'):
            self._run(
                IDLE_TIMEOUT_STATEMENT,
                [setting, setting],
                failure='Failed to set the idle timeouts',
            )
