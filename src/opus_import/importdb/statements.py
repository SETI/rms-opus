"""How the import's database layer sends a statement, whatever the brand.

`StatementRunner` is the part of `opus_import.importdb.super.ImportDBSuper` that puts
statements on a connection. It owns the control flow every statement shares: logging the
statement when asked to, skipping a mutating one in a read-only run, committing what ran
outside a transaction, turning the driver's failure into the import's own error, logging
that failure, and rolling a unit of statements back when it fails. A brand supplies the
two things that are its driver's: `StatementRunner._run_statement`, how the driver runs
one statement on a cursor, and `StatementRunner._translate_error`, which of the driver's
errors become the import's.

Every statement a brand sends goes through one of two helpers. `StatementRunner._run`
sends one statement; `StatementRunner._statements` wraps a unit of several, or of one
whose cursor the caller reads, in the same handling. A connection given no logger
gets `NULL_LOGGER`, so no caller tests for one before logging.
"""

from __future__ import annotations

import abc
import contextlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    import pdslogger

    from opus_import.importdb.errors import ImportDBError
    from opus_import.importdb.super import ResultRow


class NullLogger:
    """A logger that discards every message, for a connection given none."""

    def log(self, level: str, message: str) -> None:
        """Discard one message.

        Parameters:
            level: The message's level, unused.
            message: The message, unused.
        """


#: The logger of every connection constructed without one.
NULL_LOGGER = NullLogger()

#: The most characters of a statement `StatementRunner._execute` logs.
LOGGED_STATEMENT_CHARS = 10000


class StatementRunner(abc.ABC):
    """Sends statements on one DB-API connection, and turns their failures into the import's.

    Attributes:
        conn: The open DB-API connection the brand created. It is declared but not
            assigned here, because opening it is the brand's job and there is no
            connection before that.
        logger: Where to report progress, statements and failures; `NULL_LOGGER` when the
            connection was given none.
        read_only: True to log every mutating statement instead of executing it.
        log_sql: True to log every statement and its parameters at debug level.
    """

    # Any DB-API 2.0 connection; this class uses only `cursor()`, `commit()` and
    # `rollback()`, and cannot name a brand's own connection type without depending on
    # that brand.
    conn: Any

    def __init__(self, logger: pdslogger.PdsLogger | None, read_only: bool) -> None:
        """Start outside any transaction, with nothing run.

        Parameters:
            logger: Where to report, or None to report nothing.
            read_only: True to log every mutating statement instead of executing it.
        """
        self.logger: pdslogger.PdsLogger | NullLogger = NULL_LOGGER if logger is None else logger
        self.read_only = read_only
        self.log_sql = False
        # True while `transaction` holds one open, so a statement does not commit itself.
        self._in_transaction = False
        # True while a failure is expected and handled by the caller, so a failed
        # statement is not logged as fatal (`_log_failure`).
        self._failures_expected = False
        self._cmds_executed: list[str] = []

    def _has_logger(self) -> bool:
        """Return whether the connection was given a logger, rather than `NULL_LOGGER`."""
        return self.logger is not NULL_LOGGER

    @abc.abstractmethod
    def _run_statement(self, cur: Any, cmd: str, param_list: Sequence[Any] | None) -> None:
        """Run one statement on a cursor of this brand's driver.

        Parameters:
            cur: An open cursor of `conn`.
            cmd: The statement, parameterized as `_execute` requires.
            param_list: The parameters its placeholders consume, or None.

        Raises:
            Exception: The driver's own error, which `_statements` hands to
                `_translate_error`.
        """

    @abc.abstractmethod
    def _translate_error(self, error: Exception) -> ImportDBError | None:
        """Return the import's error for a failure of this brand's driver.

        Parameters:
            error: A failure raised while statements ran.

        Returns:
            The error to raise from ``error`` when it is the driver's own, or None for
            any other failure, which is raised as it is.
        """

    def _execute(
        self,
        cmd: str,
        param_list: Sequence[Any] | None = None,
        cur: Any = None,
        mutates: bool = False,
    ) -> None:
        """Execute one statement, or log it and skip it in a read-only run.

        Inside `transaction` a statement run without a cursor does not commit; the
        transaction does. The driver's failure is raised as it is: `_run` and
        `_statements` translate it.

        Parameters:
            cmd: The statement. Any value it compares against or writes must be a `%s`
                placeholder, never text.
            param_list: The parameters those placeholders consume, or None when there
                are none. An empty sequence is not the same as None: MySQLdb interprets
                the statement as a format string whenever parameters are given.
            cur: An open cursor to run on, or None to open one and commit afterwards.
            mutates: True if the statement changes the database, which is what a
                read-only run refuses to execute.
        """
        if self.log_sql:
            pretty_cmd = cmd.strip()
            if pretty_cmd.find('\n') >= 0:
                pretty_cmd = '\n' + pretty_cmd
            else:
                pretty_cmd = ' ' + pretty_cmd
            sim_str = ''
            if self.read_only and mutates:
                sim_str = '[SIM] '
            self.logger.log(
                'debug',
                f'{sim_str} SQL COMMAND:'
                + pretty_cmd[:LOGGED_STATEMENT_CHARS]
                + f' PARAMS: {param_list}',
            )
        self._cmds_executed.append(cmd)
        if self.read_only and mutates:
            return
        if cur is not None:
            self._run_statement(cur, cmd, param_list)
            return
        with self.conn.cursor() as cursor:
            self._run_statement(cursor, cmd, param_list)
            self._commit_outside_transaction()

    def _commit_outside_transaction(self) -> None:
        """Commit what the statements just run did, unless `transaction` holds them."""
        if not self._in_transaction:
            self.conn.commit()

    @contextlib.contextmanager
    def _statements(
        self, failure: str | None, *, commit: bool = True, rollback: bool = False
    ) -> Iterator[None]:
        """Run the body's statements as one unit, translating the driver's failure.

        The body runs its statements through `_execute` on cursors it opens itself, and
        reads what it needs from them. When it returns, the unit is committed unless
        `transaction` holds it. When it raises, the unit is rolled back first if
        ``rollback`` asks for it and no transaction holds it; then a failure of the driver
        is logged and raised as the import's error (`_translate_error`), and any other is
        raised as it is, unlogged.

        Parameters:
            failure: What failed, for the fatal line ``<failure>: <driver's error>``; None
                when the caller handles the failure and logs what it decides to.
            commit: False for a unit that must not commit, such as a session setting
                that would otherwise end a transaction the caller holds open, or a unit
                that commits a statement itself.
            rollback: True to roll the unit back when it fails outside a transaction, as
                a unit whose statements must not stay half applied does.

        Yields:
            Nothing; the body runs inside.

        Raises:
            ImportDBError: The driver's failure, translated; or the rollback's, which
                replaces the unit's.
        """
        try:
            yield
            if commit:
                self._commit_outside_transaction()
        except Exception as error:
            if rollback and not self._in_transaction:
                self._rollback()
            translated = self._translate_error(error)
            if translated is None:
                raise
            if failure is not None:
                self._log_failure(f'{failure}: {error}')
            raise translated from error

    def _run(
        self,
        cmd: str,
        param_list: Sequence[Any] | None = None,
        *,
        failure: str | None,
        mutates: bool = False,
        commit: bool = True,
    ) -> None:
        """Execute one statement as a unit of its own (`_statements`).

        Parameters:
            cmd: The statement, parameterized as `_execute` requires.
            param_list: The parameters its placeholders consume, or None.
            failure: What failed, for the fatal line, or None when the caller handles the
                failure.
            mutates: True if the statement changes the database.
            commit: False to run it without a commit, even outside a transaction.

        Raises:
            ImportDBError: If the server rejects the statement.
        """
        # A statement run on a cursor of its own commits itself (`_execute`).
        with self._statements(failure, commit=False):
            if commit:
                self._execute(cmd, param_list, mutates=mutates)
                return
            with self.conn.cursor() as cur:
                self._execute(cmd, param_list, cur=cur, mutates=mutates)

    def _execute_and_fetchall(
        self, cmd: str, func_name: str, param_list: Sequence[Any] | None = None
    ) -> Sequence[ResultRow]:
        """Execute one query and return every row of its result.

        The rows are read before the query is committed.

        Parameters:
            cmd: The query, parameterized as `_execute` requires.
            func_name: The calling method's name, used in the failure message.
            param_list: The parameters the query's placeholders consume, or None.

        Returns:
            The result rows, in the order the server returned them.

        Raises:
            ImportDBError: If the server rejects the query.
        """
        with self._statements(f'Failed in {func_name}'), self.conn.cursor() as cur:
            self._execute(cmd, param_list, cur=cur)
            rows: Sequence[ResultRow] = cur.fetchall()
        return rows

    def _log_failure(self, message: str) -> None:
        """Log a failed statement as fatal, unless the caller expects and handles it.

        Parameters:
            message: What failed, and the server's error.
        """
        if not self._failures_expected:
            self.logger.log('fatal', message)

    def _commit(self) -> None:
        """Commit the connection's open transaction.

        Raises:
            ImportDBError: If the server does not commit it, raised from the driver's
                error, so that `ImportDBSuper.retrying` reads its code.
        """
        with self._statements('Failed committing a transaction', commit=False):
            self.conn.commit()

    def _rollback(self) -> None:
        """Roll back the connection's open transaction.

        Raises:
            ImportDBError: If the server does not roll it back, raised from the driver's
                error and not logged: the caller reports the transaction's failure.
        """
        with self._statements(None, commit=False):
            self.conn.rollback()
