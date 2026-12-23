"""One import connection's settings and session state, whatever the brand.

`ImportDBConnection` is the lowest of the layers `opus_import.importdb.super.ImportDBSuper`
is built from, above `opus_import.importdb.statements.StatementRunner`. It holds what
every operation shares: the connection's settings and options, the transaction a body
runs in (`ImportDBConnection.transaction`), the Python warnings an operation collects and
reports with its statements (`ImportDBConnection._operation`), and the state the layers
above keep, which it initializes so that one constructor makes the whole object.

It also keeps a weak record of every instance the process creates, so that a forked pool
worker can let go of the connections it inherited (`close_inherited_connections`).
"""

from __future__ import annotations

import abc
import contextlib
import os
import warnings
import weakref
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from opus_config.config import DEFAULT_TRANSACTION_ROWS
from opus_import.importdb.errors import ImportDBError, RollbackError
from opus_import.importdb.statements import StatementRunner

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from typing import TextIO

    import pdslogger

    from opus_import.importdb.settings import ConnectionSettings
    from opus_import.importdb.super import ImportDBSuper, SchemaColumn

WarningHandler = Callable[..., None]
"""Anything installable as `warnings.showwarning`.

The parameter list is left open because the two sides of that assignment disagree about
it: the warnings machinery always passes six arguments, while the standard library's own
handler makes the last two optional. Naming either shape would reject the other.
"""

#: Every instance this process has created, so a forked pool worker can let go of the
#: connections it inherited (`close_inherited_connections`).
_OPEN_DATABASES: weakref.WeakSet[ImportDBConnection] = weakref.WeakSet()

#: The instances a pool worker inherited, kept referenced for the worker's life so that
#: no driver destructor ever runs in it.
_INHERITED_DATABASES: list[ImportDBConnection] = []


def close_inherited_connections() -> None:
    """Let a forked pool worker go of every database connection it inherited.

    Each connection's socket descriptor is closed with `os.close`, which sends nothing on
    the socket, so the session the import's process holds is untouched; and the instance
    is kept referenced for the rest of the worker's life, so the driver never sends its
    quit message on a descriptor number the worker may since have reused. A worker that
    kept the socket would keep the session alive after the import's process died.
    """
    for database in list(_OPEN_DATABASES):
        descriptor = database.socket_descriptor()
        if descriptor is not None:
            with contextlib.suppress(OSError):
                os.close(descriptor)
        _INHERITED_DATABASES.append(database)


class ImportDBConnection(StatementRunner):
    """One import connection: its settings, its transactions and its warnings.

    Attributes:
        settings: Where and as whom this connection was made, as one frozen object.
        bulk_load: Whether a bulk load may take the brand's fast path, as the
            configuration's ``[import] bulk_load`` says. A brand that finds the server
            refusing it writes ``INSERT`` statements instead.
        scratch_dir: The directory MySQL's bulk load writes its scratch files in, or None
            for the system temporary directory. PostgreSQL's writes none.
        transaction_rows: The most rows one bulk load writes in one transaction.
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
        """Record what a connection needs, without opening one.

        Parameters:
            settings: The server, the schema and the account to connect as.
            mult_form_types: The ``param_info`` form types whose columns hold mult ids,
                or None for none of them.
            logger: Where to report progress, statements and warnings, or None to report
                nothing. With None, the Python-warning collection below is also skipped,
                since there would be nowhere to report the warnings.
            read_only: True to log every mutating statement instead of executing it.
                Reads still run.
            bulk_load: Whether a bulk load may take the brand's fast path.
            scratch_dir: The directory MySQL's bulk load writes its scratch files in, or
                None for the system temporary directory.
            transaction_rows: The most rows one bulk load writes in one transaction; at
                least 1.

        Raises:
            ValueError: If `transaction_rows` is less than 1, which would make every bulk
                load write nothing.
        """
        if transaction_rows < 1:
            raise ValueError(f'transaction_rows must be at least 1, not {transaction_rows}')
        _OPEN_DATABASES.add(self)
        super().__init__(logger, read_only)

        self.settings = settings
        self._mult_form_types = [] if mult_form_types is None else mult_form_types
        self.bulk_load = bulk_load
        self.scratch_dir = scratch_dir
        self.transaction_rows = transaction_rows

        # The names of the schema's tables, read once (`ImportDBCatalog.table_names`); None
        # until then.
        self._table_names: set[str] | None = None
        # Each table's columns as the server defines them, read once per table
        # (`ImportDBCatalog.table_info`) and forgotten whenever a definition changes.
        self._table_info_cache: dict[str, list[SchemaColumn]] = {}

        # A read-only run's counters, keyed by table, column and row key, holding each
        # value as the run's additions would have left it (`ImportDBRows._simulated_count`).
        self._simulated_counters: dict[tuple[str, str, Any], int] = {}

        self._enter_stack: list[str] = []

        # Where Python warnings will be written
        self._warning_list: list[str] = []
        self._old_warning_handler: WarningHandler | None = None
        # True only while our handler is installed, so _exit() restores exactly
        # when _enter() installed. A separate flag is needed because
        # _old_warning_handler is reset to None on restore, so it cannot serve
        # as both the sentinel and the saved value.
        self._warning_handler_installed = False

    @property
    def db_hostname(self) -> str:
        """The database server's host name, from `settings`."""
        return self.settings.hostname

    @property
    def db_schema(self) -> str:
        """The schema holding the OPUS tables, from `settings`.

        On MySQL it is a database; on PostgreSQL, a schema of the configured database.
        """
        return self.settings.schema

    def open_sibling_connection(self) -> ImportDBSuper:
        """Open a second connection to the same schema, configured as this one is.

        The sibling has no logger: `_enter` and `_exit` swap the process-wide
        `warnings.showwarning`, which is not safe to do from several threads at once, so
        a sibling reports nothing and its caller logs on its behalf.

        Returns:
            A new instance of this brand, connected.

        Raises:
            ImportDBError: If the connection fails.
        """
        sibling = type(self)(
            self.settings,
            mult_form_types=self._mult_form_types,
            logger=None,
            read_only=self.read_only,
            bulk_load=self.bulk_load,
            scratch_dir=self.scratch_dir,
            transaction_rows=self.transaction_rows,
        )
        # A class that can be instantiated is a brand, which is an ImportDBSuper.
        return cast('ImportDBSuper', sibling)

    @contextlib.contextmanager
    def failures_expected(self) -> Iterator[None]:
        """Keep the write methods from logging a failure the caller handles itself.

        A duplicate key the caller reads back, or a deadlock
        `opus_import.importdb.super.ImportDBSuper.retrying` runs again, is not a failure
        of the import; the caller logs what it decides is one.

        Yields:
            Nothing; the body runs with fatal logging of failed statements off.
        """
        before = self._failures_expected
        self._failures_expected = True
        try:
            yield
        finally:
            self._failures_expected = before

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        """Run the body as one transaction: committed if it returns, rolled back if not.

        Every statement the body runs through this instance's methods joins the
        transaction instead of committing itself. A bulk load, which commits each chunk
        itself, does not belong in one. Transactions do not nest.

        Yields:
            Nothing; the body runs inside the transaction.

        Raises:
            ImportDBError: If a transaction is already open.
            RollbackError: If the body failed and rolling it back failed too; the
                body's failure is the one it is raised from.
        """
        if self._in_transaction:
            raise ImportDBError('A transaction is already open on this connection')
        self._in_transaction = True
        try:
            yield
        except BaseException as failure:
            self._in_transaction = False
            try:
                self._rollback()
            except Exception as rollback_failure:
                raise RollbackError(
                    f'Rolling back a failed transaction failed ({rollback_failure}); the '
                    f'transaction failed with: {failure}'
                ) from failure
            raise
        self._in_transaction = False
        self._commit()

    @abc.abstractmethod
    def quote_identifier(self, s: str) -> str:
        """Return a name quoted for use as an identifier in a statement.

        Parameters:
            s: The table, column or schema name.

        Returns:
            The quoted name.
        """

    @staticmethod
    def _make_warning_handler(warning_list: list[str]) -> WarningHandler:
        """Return a `warnings.showwarning` that appends each warning to a list.

        Parameters:
            warning_list: The list to append each warning's text to.

        Returns:
            A handler with `warnings.showwarning`'s signature, which records the message
            alone and discards the category, location and formatted line.
        """

        def _warning_handler(
            message: Warning | str,
            category: type[Warning],
            filename: str,
            lineno: int,
            file: TextIO | None,
            line: str | None,
        ) -> None:
            """Append one warning's text to the captured list.

            Parameters:
                message: The warning, or its text.
                category: The warning class. Not recorded.
                filename: Where the warning was raised. Not recorded.
                lineno: The line it was raised on. Not recorded.
                file: Where the standard handler would have written it. Unused.
                line: The source line, if the caller supplied one. Not recorded.
            """
            warning_list.append(str(message))

        return _warning_handler

    @contextlib.contextmanager
    def _operation(self, func_name: str) -> Iterator[None]:
        """Run the body of a database operation between `_enter` and `_exit`.

        `_exit` runs however the body ends, so an operation that raises still pops the
        nesting stack and puts back the warning handler `_enter` installed.

        Parameters:
            func_name: The calling method's name.

        Yields:
            Nothing; the body runs inside.
        """
        self._enter(func_name)
        try:
            yield
        finally:
            self._exit()

    def _enter(self, func_name: str) -> None:
        """Begin a database operation, starting warning collection at the outermost one.

        Calls nest: only the outermost `_enter` clears the accumulated statements and
        warnings and installs the warning handler, so an operation implemented in terms
        of others still reports as one.

        Parameters:
            func_name: The calling method's name, pushed on the nesting stack.
        """
        self._enter_stack.append(func_name)
        if len(self._enter_stack) == 1:
            self._cmds_executed = []
            self._warning_list = []
            # Not only a log call: a connection given no logger, such as a sibling
            # building indexes on another thread, must leave the process-wide handler
            # alone.
            if self._has_logger():
                self._old_warning_handler = warnings.showwarning
                self._warning_handler_installed = True
                warnings.showwarning = self._make_warning_handler(self._warning_list)

    def _exit(self) -> None:
        """End a database operation, reporting its warnings at the outermost one.

        The outermost `_exit` logs every warning the operation produced, each preceded by
        every statement it ran, and restores the warning handler `_enter` replaced.
        """
        self._enter_stack.pop()
        if len(self._enter_stack) == 0:
            if len(self._warning_list) > 0:
                self.logger.log('warning', 'Warnings found during database operation:')
                for cmd in self._cmds_executed:
                    self.logger.log('warning', '  ' + cmd)
                for w in self._warning_list:
                    self.logger.log('warning', '  ' + w)
            # Restore only if we installed (i.e. only when a logger was given);
            # restoring unconditionally would assign None to
            # warnings.showwarning, and the next warnings.warn() would then
            # raise TypeError.
            if self._warning_handler_installed:
                # The flag is set only where the handler was saved, which is what makes
                # this true; the checker cannot follow the pairing across two methods.
                assert self._old_warning_handler is not None
                warnings.showwarning = self._old_warning_handler
                self._old_warning_handler = None
                self._warning_handler_installed = False

    #: Whether the server goes on checking each statement's rows against the foreign keys
    #: inside `foreign_keys_unchecked`, which cannot turn its checks off. A load of
    #: related tables then writes a parent's rows before any of a table that references
    #: it.
    keeps_foreign_keys_checked: bool = False

    @contextlib.contextmanager
    def foreign_keys_unchecked(self) -> Iterator[None]:
        """Turn this connection's foreign key checks off while the body runs, where it can.

        The checks are turned back on however the body ends. With them off a write is not
        checked against the foreign keys, and a delete cascades nothing. A server that
        cannot turn them off says so (`keeps_foreign_keys_checked`), and its checks go on.

        Yields:
            Nothing; the body runs with the checks off.
        """
        self._set_foreign_key_checks(False)
        with self._restoring(lambda: self._set_foreign_key_checks(True)):
            yield

    @contextlib.contextmanager
    def _restoring(self, restore: Callable[[], None]) -> Iterator[None]:
        """Run the body, then put back what it changed, keeping the body's own failure.

        When the body fails and the restore fails too, the body's failure is raised, with
        the restore's noted on it, rather than replaced by it: what went wrong first is
        what the caller and its retry need to see.

        Parameters:
            restore: What puts the session back.

        Yields:
            Nothing; the body runs before the restore.

        Raises:
            ImportDBError: If the body succeeded and the restore failed.
        """
        try:
            yield
        except BaseException as failure:
            try:
                restore()
            except Exception as restore_failure:
                failure.add_note(f'Putting the session back afterwards failed: {restore_failure}')
            raise
        restore()

    @abc.abstractmethod
    def _set_foreign_key_checks(self, enabled: bool) -> None:
        """Turn this connection's foreign key checks on or off.

        Parameters:
            enabled: True to check foreign keys, False not to.
        """

    @abc.abstractmethod
    def close(self) -> None:
        """Close the connection."""

    @abc.abstractmethod
    def socket_descriptor(self) -> int | None:
        """Return the file descriptor of the connection's socket.

        Returns:
            The descriptor, or None when there is no open connection.
        """
