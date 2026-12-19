"""What the integration suites need to know about the database brand they run on.

The suites run against MySQL or PostgreSQL, whichever the configuration names. The
application asks the SQL dialect (`opus_app.apps.tools.sql_dialect`) for what differs;
the tests arrange state with raw SQL and sometimes assert the SQL text the application
emits, and this module is where those two things are made brand-neutral or skipped.

* `ON_MYSQL` lets a test keep an assertion of MySQL's SQL text, or of a MySQL server
  variable, to MySQL; PostgreSQL's text is pinned by the unit tests in `tests/`.
* `restart_user_searches_ids`, `utc_days_ago`, `lock_wait_setting`,
  `transaction_isolation`, `view_statement` and `stored_columns` do the work of arranging
  or reading state that a test does with brand-specific SQL, on either brand.
* `TimeLimitInterrupter` makes the server's time limit fire for a statement that carries
  one, on either brand.
* `quote` and `INSERT_SEARCH_RESULTS` let a test match a statement without assuming
  backticks.
"""

import datetime
from collections.abc import Callable, Sequence
from typing import Any

from django.db import OperationalError, connection

from opus_app.apps.tools import sql_dialect
from opus_app.apps.tools.sql_dialect import MYSQL_EXECUTION_TIME_EXCEEDED

#: True when the connection is MySQL's.
ON_MYSQL: bool = connection.vendor == 'mysql'


def quote(name: str) -> str:
    """Return an identifier in the connection's quotes."""
    return sql_dialect.current().quote_identifier(name)


#: The beginning of the statement that writes a search's results, as the connection runs it.
INSERT_SEARCH_RESULTS = f'INSERT INTO {quote("search_results")}'


def restart_user_searches_ids(cursor: Any) -> None:
    """Make the next stored search's id 1 again, as it is when the table is empty."""
    if ON_MYSQL:
        cursor.execute('ALTER TABLE user_searches AUTO_INCREMENT = 1')
    else:
        cursor.execute("SELECT setval(pg_get_serial_sequence('user_searches', 'id'), 1, false)")


def utc_days_ago(days: int) -> datetime.datetime:
    """Return the time `days` days ago, as a ``datetime`` column of the schema takes it.

    MySQL's columns hold UTC without a zone, so the value has none; PostgreSQL's are
    ``timestamptz``, so it carries UTC.
    """
    then = datetime.datetime.now(datetime.UTC).replace(microsecond=0) - datetime.timedelta(
        days=days
    )
    return then.replace(tzinfo=None) if ON_MYSQL else then


def lock_wait_setting(cursor: Any) -> int | str:
    """Return the connection's lock wait limit, in whatever form the brand reports it.

    MySQL's ``innodb_lock_wait_timeout`` is a number of seconds; PostgreSQL's
    ``lock_timeout`` is text such as ``0`` or ``5s``. Tests compare the value with itself
    before and after, so the form does not matter.
    """
    if ON_MYSQL:
        cursor.execute('SELECT @@SESSION.innodb_lock_wait_timeout')
        return int(cursor.fetchone()[0])
    cursor.execute('SHOW lock_timeout')
    return str(cursor.fetchone()[0])


def transaction_isolation(cursor: Any) -> str:
    """Return the connection's isolation level, spelled as MySQL does (``READ-COMMITTED``).

    MySQL's value is returned as the server gives it; PostgreSQL's (``read committed``) is
    converted to that spelling.
    """
    if ON_MYSQL:
        cursor.execute('SELECT @@transaction_isolation')
        return str(cursor.fetchone()[0])
    cursor.execute('SHOW transaction_isolation')
    return str(cursor.fetchone()[0]).upper().replace(' ', '-')


def view_statement(view: str, columns: Sequence[str], source: str, where: str | None) -> str:
    """Return the statement that creates or replaces a view of a table's columns.

    Parameters:
        view: The view.
        columns: The columns it shows, unquoted.
        source: The table it reads.
        where: Its condition, or None for every row.
    """
    shown = ', '.join(quote(name) for name in columns)
    if ON_MYSQL:
        create = f'CREATE OR REPLACE ALGORITHM=MERGE SQL SECURITY INVOKER VIEW {quote(view)}'
    else:
        create = f'CREATE OR REPLACE VIEW {quote(view)} WITH (security_invoker = true)'
    statement = f'{create} AS SELECT {shown} FROM {quote(source)}'  # nosec B608
    if where is not None:
        statement += f' WHERE {where}'
    return statement


def stored_columns(cursor: Any, table: str) -> list[str]:
    """Return a table's columns that take a value, in order (a generated one does not)."""
    if ON_MYSQL:
        cursor.execute(
            'SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() '
            "AND TABLE_NAME = %s AND EXTRA NOT LIKE '%%GENERATED%%' ORDER BY ORDINAL_POSITION",
            [table],
        )
    else:
        cursor.execute(
            'SELECT column_name FROM information_schema.columns WHERE table_schema = '
            "current_schema() AND table_name = %s AND is_generated = 'NEVER' "
            'ORDER BY ordinal_position',
            [table],
        )
    return [str(row[0]) for row in cursor.fetchall()]


class TimeLimitInterrupter:
    """An execute wrapper that interrupts the statement a time limit applies to.

    A real limit of a millisecond is beaten by any statement that runs in less, so whether
    it fired would depend on the machine's speed. This fails the statement with the error
    the server raises when a limit expires, which the application falls back on. On MySQL
    the statement is the one whose ``MAX_EXECUTION_TIME`` hint names the limit; on
    PostgreSQL it is the first one after the ``SET LOCAL statement_timeout`` that sets it.
    Every other statement runs as it is.

    Install it with ``connection.execute_wrapper(interrupter)``.
    """

    def __init__(self, milliseconds: int) -> None:
        """Start with no statement interrupted.

        Parameters:
            milliseconds: The limit the statement to interrupt carries.
        """
        self._hint = f'MAX_EXECUTION_TIME({milliseconds})'
        self._set = f'SET LOCAL statement_timeout = {milliseconds}'
        self._armed = False
        #: The statements interrupted, in order.
        self.interrupted: list[str] = []

    def __call__(
        self, execute: Callable[..., Any], sql: str, params: Any, many: bool, context: Any
    ) -> Any:
        """Run the statement, or fail it as the server does at its limit."""
        if ON_MYSQL:
            if self._hint in sql:
                self.interrupted.append(sql)
                raise OperationalError(
                    MYSQL_EXECUTION_TIME_EXCEEDED,
                    'Query execution was interrupted, maximum statement execution time exceeded',
                )
        elif self._armed:
            # Imported here because a MySQL-only install has no psycopg.
            import psycopg.errors

            self._armed = False
            self.interrupted.append(sql)
            raise OperationalError(
                'canceling statement due to statement timeout'
            ) from psycopg.errors.QueryCanceled('canceling statement due to statement timeout')
        else:
            self._armed = sql == self._set
        return execute(sql, params, many, context)
