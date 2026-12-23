################################################################################
#
# tools/sql_dialect/mysql.py
#
# The SQL of MySQL.
#
################################################################################

"""The dialect of MySQL, whose text the unit and integration suites pin."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from typing import Any, ClassVar

from django.db import transaction
from django.db.models import OrderBy, Q
from django.db.models.lookups import Lookup

from opus_app.apps.tools.sql_dialect.base import (
    MYSQL_DEADLOCK,
    MYSQL_EXECUTION_TIME_EXCEEDED,
    MYSQL_LOCK_WAIT_TIMEOUT,
    MYSQL_TABLE_NOT_EXISTS,
    SEPARATOR,
    Fragment,
    LockWaitLimit,
    SQLDialect,
    _checked_int,
    _literal_table_name,
    _mysql_error_number,
)


class _MySQLLockWaitLimit(LockWaitLimit):
    """The session's raised ``innodb_lock_wait_timeout``, and the wait it replaced."""

    def __init__(self, cursor: Any, previous_wait: Any) -> None:
        """Hold the cursor the wait was set on and the wait it replaced."""
        self._cursor = cursor
        self._previous_wait = previous_wait

    def transaction(self) -> AbstractContextManager[None]:
        """Return `django.db.transaction.atomic`'s block: the session's wait applies in it."""
        return transaction.atomic()

    def restore(self) -> None:
        """Run ``SET SESSION innodb_lock_wait_timeout = %s`` with the wait replaced."""
        self._cursor.execute('SET SESSION innodb_lock_wait_timeout = %s', [self._previous_wait])


class MySQLDialect(SQLDialect):
    """The SQL of MySQL, the brand the import writes and the application was written for."""

    vendor = 'mysql'

    _join_keywords: ClassVar[dict[str, str]] = {
        'INNER': 'INNER JOIN',
        'LEFT': 'LEFT JOIN',
        'STRAIGHT': 'STRAIGHT_JOIN',
    }

    def quote_identifier(self, name: str) -> str:
        """Return the name in backticks."""
        return f'`{name}`'

    def ignore_index_for_group_by(self, quoted_keys: str) -> str:
        """Return a space and ``IGNORE INDEX FOR GROUP BY (<keys>)``."""
        return f' IGNORE INDEX FOR GROUP BY ({quoted_keys})'

    def execution_time_hint(self, milliseconds: int) -> str:
        """Return ``/*+ MAX_EXECUTION_TIME(<milliseconds>) */`` and a space.

        A hint is a comment, and the server never scans a comment for placeholders, so the
        limit is rendered literally, checked to be an `int` of at least 0 (0 is no limit).
        """
        checked = _checked_int(milliseconds, 'The time limit in milliseconds', minimum=0)
        return f'/*+ MAX_EXECUTION_TIME({checked}) */ '

    @contextmanager
    def time_limit(self, cursor: Any, milliseconds: int) -> Iterator[None]:
        """Run the context's statements as they are: the SELECT's hint carries the limit."""
        yield

    def prepare_connection(self, db_connection: Any) -> None:
        """Leave the connection as it is."""

    def is_time_limit_error(self, exc: BaseException) -> bool:
        """Return whether the exception carries MySQL's error 3024 as its first argument."""
        return _mysql_error_number(exc) == MYSQL_EXECUTION_TIME_EXCEEDED

    def lock_wait_limit(self, cursor: Any, seconds: int) -> LockWaitLimit:
        """Raise the session's ``innodb_lock_wait_timeout`` for the transaction.

        The session's wait is read (``SELECT @@SESSION.innodb_lock_wait_timeout``) and set
        to the limit (``SET SESSION innodb_lock_wait_timeout = %s``) here, before the
        transaction; `LockWaitLimit.restore` sets it back
        (``SET SESSION innodb_lock_wait_timeout = %s``, the wait read).
        """
        cursor.execute('SELECT @@SESSION.innodb_lock_wait_timeout')
        (previous_wait,) = cursor.fetchone()
        cursor.execute('SET SESSION innodb_lock_wait_timeout = %s', [seconds])
        return _MySQLLockWaitLimit(cursor, previous_wait)

    def is_lock_timeout_error(self, exc: BaseException) -> bool:
        """Return whether the exception carries MySQL's error 1205 as its first argument."""
        return _mysql_error_number(exc) == MYSQL_LOCK_WAIT_TIMEOUT

    def is_deadlock_error(self, exc: BaseException) -> bool:
        """Return whether the exception carries MySQL's error 1213 as its first argument."""
        return _mysql_error_number(exc) == MYSQL_DEADLOCK

    def is_missing_table_error(self, exc: BaseException) -> bool:
        """Return whether the exception carries MySQL's error 1146 as its first argument."""
        return _mysql_error_number(exc) == MYSQL_TABLE_NOT_EXISTS

    def refresh_planner_statistics(self, cursor: Any, table_name: str, column_name: str) -> None:
        """Do nothing, sending no statement: InnoDB estimates a key's rows from the index.

        MySQL asks the index how many rows a key's value has as it plans a statement, so
        rows just written are counted without any refresh.
        """

    def column_leads_upper_index(
        self, db_connection: Any, table_name: str, column_name: str, *, nulls_first: bool
    ) -> bool:
        """Return False, sending no statement: MySQL's `distinct_values` asks for no such index."""
        return False

    def table_size(self, table_name: str) -> str:
        """Return ``DATA_LENGTH`` and ``INDEX_LENGTH`` from ``information_schema.TABLES``.

        The row is the table's in the connection's own database (``DATABASE()``).
        """
        name = _literal_table_name(table_name)
        # The name is checked to be made of letters, digits and underscores alone.
        return (
            'SELECT DATA_LENGTH, INDEX_LENGTH FROM information_schema.TABLES '  # nosec B608
            f"WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = '{name}'"
        )

    def in_sequence(self, expr_sql: str, values: Sequence[Any]) -> Fragment:
        """Return ``<expr> IN %s`` and the sequence as given.

        mysqlclient expands a list or tuple parameter into a parenthesized list.
        """
        return f'{expr_sql} IN %s', [values]

    def search_comparable(self, text: str, *, equality: bool) -> str:
        """Return the text unchanged: the column's collation ignores its accents and case."""
        return text

    def text_equal(self, column_sql: str, text: str | None, *, pad_space: bool) -> Fragment:
        """Return ``<column> = %s`` and the text: the column's collation ignores its case."""
        return f'{column_sql} = %s', [text]

    def text_in(self, column_sql: str, texts: Sequence[str]) -> Fragment:
        """Return ``<column> IN %s`` and the texts as given (`in_sequence`)."""
        return self.in_sequence(column_sql, texts)

    def text_like(self, column_sql: str, pattern: str, *, negated: bool) -> Fragment:
        """Return ``<column> LIKE %s``, or ``NOT LIKE``, and the pattern."""
        operator = 'NOT LIKE' if negated else 'LIKE'
        return f'{column_sql} {operator} %s', [pattern]

    def regex_match(self, column_sql: str, pattern: str) -> Fragment:
        """Return ``<column> RLIKE %s`` and the pattern."""
        return f'{column_sql} RLIKE %s', [pattern]

    def text_form(self, column_sql: str) -> str:
        """Return the column: MySQL converts it to text where a pattern is compared with it."""
        return column_sql

    def regular_expression(self, text: str, *, ascii_column: bool) -> str:
        """Return the text unchanged: MySQL's engine is ICU's."""
        return text

    def check_regular_expression(self, cursor: Any, pattern: str) -> None:
        """Run ``SELECT REGEXP_LIKE("x", %s)``, which compiles the pattern."""
        cursor.execute('SELECT REGEXP_LIKE("x", %s)', (pattern,))

    def text_columns_identical(self, left_sql: str, right_sql: str) -> str:
        """Return ``<left> = <right>``, compared in the collation MySQL coerces both to.

        That collation ignores case; the one pair compared, session keys, are Django's,
        lower-case letters and digits, which it compares as bytes.
        """
        return f'{left_sql} = {right_sql}'

    def session_key(self, session_id: str) -> str:
        """Return the session id unchanged.

        The cart's column has a collation that ignores case and trailing spaces, in its
        unique key as in every comparison, so every spelling of a session id is one key.
        """
        return session_id

    def text_sort_keys(self, column_sql: str) -> list[str]:
        """Return the column alone: its collation sorts it without regard to case."""
        return [column_sql]

    def orm_text_equal(self, field: str, text: str | None) -> Q | Lookup[Any]:
        """Return ``Q(<field>=<text>)``: the column's collation ignores case."""
        return Q(**{field: text})

    def orm_text_in(self, field: str, texts: Sequence[str]) -> Q | Lookup[Any]:
        """Return ``Q(<field>__in=<texts>)``."""
        return Q(**{f'{field}__in': texts})

    def orm_text_order(self, field: str) -> list[str | OrderBy]:
        """Return the field's name: the column's collation sorts it without regard to case."""
        return [field]

    groups_every_selected_column = False

    def distinct_values(
        self,
        column: tuple[str, str],
        source: Fragment,
        conditions: Fragment | None,
        match: Fragment | None,
        *,
        joined: bool,
        prefix: bool,
        limit: int,
        max_execution_time: int,
        text: bool,
        declared_text: bool,
        nullable: bool,
        upper_indexed: bool = False,
        match_ignores_case: bool = False,
    ) -> Fragment:
        """Return ``SELECT DISTINCT <column> ... ORDER BY <column> LIMIT <limit>``.

        The statement carries `execution_time_hint`; MySQL reads the column's distinct
        values by skipping through its index, sorts them by the column's own type and
        collation, and sorts NULL first, whatever the column.
        """
        checked_limit = _checked_int(limit, 'The row limit', minimum=0)
        column_sql = f'{self.quote_identifier(column[0])}.{self.quote_identifier(column[1])}'
        source_sql, params = source
        where = [fragment for fragment in (conditions, match) if fragment is not None]
        sql = (
            f'SELECT {self.execution_time_hint(max_execution_time)}DISTINCT {column_sql}'  # nosec B608
            f' FROM {source_sql}'
        )
        if where:
            sql += ' WHERE ' + ' AND '.join(fragment[0] for fragment in where)
        sql += f' ORDER BY {column_sql} LIMIT {checked_limit}'
        return sql, [*params, *(param for fragment in where for param in fragment[1])]

    def json_first_element(self, expr_sql: str) -> str:
        """Return ``JSON_EXTRACT(<expr>, "$[0]")``, a JSON integer, which compares as a number."""
        return f'JSON_EXTRACT({expr_sql}, "$[0]")'

    def angular_separation(self, longitude_column: Fragment, target_longitude: float) -> Fragment:
        """Return ``ABS(MOD(%s - <column> + 540., 360.) - 180.)``, the target bound first."""
        column_sql, column_params = longitude_column
        return (
            f'ABS(MOD(%s - {column_sql} + 540., 360.) - 180.)',
            [target_longitude, *column_params],
        )

    def delete_joined(
        self, target_sql: str, from_sql: str, where_sql: str, *, alias_sql: str | None = None
    ) -> str:
        """Return ``DELETE <alias or target> FROM <from> WHERE <where>``."""
        deleted = target_sql if alias_sql is None else alias_sql
        # Every interpolation is a quoted identifier or a clause rendered from them, and
        # the clauses' values are %s placeholders.
        return f'DELETE {deleted} FROM {from_sql} WHERE {where_sql}'  # nosec B608

    def delete_limited(self, target_sql: str, where_sql: str) -> str:
        """Return ``DELETE FROM <target> WHERE <where> LIMIT %s``."""
        # The interpolations are an identifier and a clause rendered from them, and the
        # clause's values are %s placeholders.
        return f'DELETE FROM {target_sql} WHERE {where_sql} LIMIT %s'  # nosec B608

    def replace_into(
        self,
        table_sql: str,
        quoted_columns: Sequence[str],
        source_sql: str,
        quoted_unique_key: Sequence[str],
    ) -> str:
        """Return ``REPLACE INTO <table> (<columns>) <source>``.

        REPLACE finds a conflicting row through every unique key of the table, so the key
        is not named.
        """
        return f'REPLACE INTO {table_sql} ({SEPARATOR.join(quoted_columns)}) {source_sql}'

    def utc_timestamp(self) -> str:
        """Return ``UTC_TIMESTAMP()``."""
        return 'UTC_TIMESTAMP()'
