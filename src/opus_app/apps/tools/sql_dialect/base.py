################################################################################
#
# tools/sql_dialect/base.py
#
# What every brand's dialect renders and recognizes, and the constants they share.
#
################################################################################

"""The abstract dialect each brand implements, and the constants and checks they share.

`SQLDialect` is what `opus_app.apps.tools.sql_builder` and the other callers ask for a
construct whose text depends on the brand; `LockWaitLimit` is what its
`SQLDialect.lock_wait_limit` returns. The brands' dialects are
`opus_app.apps.tools.sql_dialect.mysql.MySQLDialect` and
`opus_app.apps.tools.sql_dialect.postgresql.PostgreSQLDialect`.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Sequence
from contextlib import AbstractContextManager
from typing import Any, ClassVar

from django.db.models import OrderBy, Q
from django.db.models.lookups import Lookup

#: How the items of a list are separated, with no space. The suites assert the exact SQL
#: text of statements built here, so the separator is pinned rather than free.
SEPARATOR = ','

#: The join kinds a statement may use, which are an inner join, a left join, and an
#: inner join that reads the source it is hung on before the one it joins (MySQL's
#: ``STRAIGHT_JOIN``).
JOIN_KINDS = frozenset(['INNER', 'LEFT', 'STRAIGHT'])

#: The shape of a table name a dialect renders as a string literal, where the brand's
#: catalog is asked about the table by name.
_TABLE_NAME_RE = re.compile(r'\A[A-Za-z0-9_]+\Z')

#: MySQL's error number for a table that does not exist.
MYSQL_TABLE_NOT_EXISTS = 1146

#: MySQL's error number for a statement stopped by its ``MAX_EXECUTION_TIME`` hint.
MYSQL_EXECUTION_TIME_EXCEEDED = 3024

#: MySQL's error number for a row-lock wait longer than ``innodb_lock_wait_timeout``.
MYSQL_LOCK_WAIT_TIMEOUT = 1205

#: MySQL's error number for a transaction the server rolled back to break a deadlock.
MYSQL_DEADLOCK = 1213

#: PostgreSQL's SQLSTATE for a statement canceled, which is what ``statement_timeout``
#: raises (``query_canceled``).
POSTGRESQL_QUERY_CANCELED = '57014'

#: PostgreSQL's SQLSTATE for a lock wait longer than ``lock_timeout``
#: (``lock_not_available``).
POSTGRESQL_LOCK_NOT_AVAILABLE = '55P03'

#: PostgreSQL's SQLSTATE for a transaction rolled back to break a deadlock
#: (``deadlock_detected``).
POSTGRESQL_DEADLOCK_DETECTED = '40P01'

#: PostgreSQL's SQLSTATE for a table that does not exist (``undefined_table``).
POSTGRESQL_UNDEFINED_TABLE = '42P01'

#: The collation PostgreSQL's renderings give a caller's text, and a column's text form:
#: the searched columns' own, under which ``upper()`` and ``~*`` change ASCII letters
#: alone whatever the database's default collation is.
_PARAMETER_COLLATION = 'COLLATE "C"'


def _mysql_error_number(exc: BaseException) -> object:
    """Return the error number mysqlclient puts first in an exception's arguments, or None."""
    return exc.args[0] if exc.args else None


def _postgresql_sqlstate(exc: BaseException) -> object:
    """Return the SQLSTATE of the psycopg error Django raised an exception from, or None."""
    # Django raises its own DatabaseError from psycopg's, which carries the SQLSTATE; any
    # other cause, or none, has no such attribute.
    return getattr(exc.__cause__, 'sqlstate', None)


def _literal_table_name(table_name: str) -> str:
    """Return a table name checked to be safe inside a string literal.

    Raises:
        ValueError: If the name holds anything but ASCII letters, digits and underscores.
    """
    if not _TABLE_NAME_RE.match(table_name):
        raise ValueError(f'Unsafe table name: {table_name!r}')
    return table_name


def _checked_int(value: object, what: str, *, minimum: int, maximum: int | None = None) -> int:
    """Return a number to be rendered literally, checked to be an int in the server's range.

    Parameters:
        value: The number.
        what: What it is, for the message.
        minimum: The least value the server takes for it.
        maximum: The greatest value the server takes for it, or None for no bound.

    Raises:
        ValueError: If the value is not an `int`, is a `bool`, is below the minimum, or is
            above the maximum.
    """
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ValueError(f'{what} must be an int of at least {minimum}: {value!r}')
    if maximum is not None and value > maximum:
        raise ValueError(f'{what} must be at most {maximum}: {value!r}')
    return value


#: A pair of rendered SQL text and the parameters its placeholders consume, in order.
#: `opus_app.apps.tools.sql_builder.Expr` is one.
Fragment = tuple[str, list[Any]]


class LockWaitLimit(ABC):
    """A limit on how long one transaction waits for another transaction's row lock.

    `SQLDialect.lock_wait_limit` returns one. The caller runs its statements in
    `transaction` and calls `restore` once the transaction has ended, however it ended.
    """

    @abstractmethod
    def transaction(self) -> AbstractContextManager[None]:
        """Return the transaction the limit applies to.

        It is a `django.db.transaction.atomic` block, committed when the context ends and
        rolled back when an error leaves it. A statement in it that waits for another
        transaction's lock longer than the limit raises `django.db.DatabaseError`, for
        which `SQLDialect.is_lock_timeout_error` is true. The cursor the limit was set up
        with keeps the result of the caller's last statement in the transaction after the
        context ends.

        Returns:
            A context manager.
        """

    @abstractmethod
    def restore(self) -> None:
        """Give the connection back the lock wait it had before the limit was set up.

        Raises:
            django.db.DatabaseError: If the statement restoring it fails, as it does on a
                connection that failed in the transaction.
        """


class SQLDialect(ABC):
    """The brand-specific SQL of one database brand.

    Every method returns text for `opus_app.apps.tools.sql_builder` to place in a
    statement, or tells a caller how to do something the brands do differently. Names
    reach a dialect already validated by `opus_app.apps.tools.sql_builder.quote_identifier`
    and text reaches it already rendered, so a dialect formats no caller's data into SQL;
    the numbers it renders literally, time limits, lock wait limits and row limits, are
    checked to be an `int` that is not a `bool` and is in the range the server takes
    (`_checked_int`), and the table names it renders as string literals are checked to be
    identifiers.
    """

    #: The value of Django's ``connection.vendor`` for this brand.
    vendor: ClassVar[str]

    #: The SQL each join kind in `JOIN_KINDS` renders as.
    _join_keywords: ClassVar[dict[str, str]]

    @abstractmethod
    def quote_identifier(self, name: str) -> str:
        """Return a validated name quoted as an identifier.

        Parameters:
            name: A table, column, alias or key name made up solely of ASCII letters,
                digits and underscores.

        Returns:
            The name in the brand's identifier quotes.
        """

    def join_keyword(self, kind: str) -> str:
        """Return the keyword that joins a source of one kind.

        Parameters:
            kind: One of `JOIN_KINDS`.

        Returns:
            The keyword, such as ``LEFT JOIN``.

        Raises:
            ValueError: If the kind is not one of `JOIN_KINDS`.
        """
        if kind not in JOIN_KINDS:
            raise ValueError(f'Unsupported join kind: {kind!r}')
        return self._join_keywords[kind]

    @abstractmethod
    def ignore_index_for_group_by(self, quoted_keys: str) -> str:
        """Return what follows an aliased table to keep its keys out of a statement's grouping.

        Parameters:
            quoted_keys: The keys' quoted names, separated by `SEPARATOR`.

        Returns:
            The text to append after the table's alias, beginning with a space, or the
            empty string when the brand has no such hint.
        """

    @abstractmethod
    def execution_time_hint(self, milliseconds: int) -> str:
        """Return the hint that follows ``SELECT`` to limit how long the statement runs.

        Parameters:
            milliseconds: The limit.

        Returns:
            The hint followed by a space, or the empty string when the brand limits a
            statement's time through `time_limit` instead.

        Raises:
            ValueError: If the limit is not an `int` of at least 0 on a brand that renders
                it.
        """

    @abstractmethod
    def time_limit(self, cursor: Any, milliseconds: int) -> AbstractContextManager[None]:
        """Return a context that limits how long the statements run in it may take.

        A statement that runs out of time raises `django.db.DatabaseError`, for which
        `is_time_limit_error` is true, out of the context. The limit ends with the
        context, inside a `django.db.transaction.atomic` block as outside one. A brand
        that limits a ``SELECT`` through `execution_time_hint` does nothing here, so a
        caller that wants the limit on that brand too also builds the ``SELECT`` with the
        same limit as its ``max_execution_time``. The cursor keeps the result of the
        caller's last statement in the context after the context ends, so the caller may
        fetch it then.

        Parameters:
            cursor: The cursor the statements run on.
            milliseconds: The limit.

        Returns:
            A context manager.

        Raises:
            ValueError: If the limit is not an `int` of at least 1 on a brand that renders
                it.
        """

    @abstractmethod
    def prepare_connection(self, db_connection: Any) -> None:
        """Make a new connection return each value in the same form on either brand.

        `opus_app.apps.tools.apps.ToolsConfig` calls it as Django opens each connection.

        Parameters:
            db_connection: Django's wrapper of the connection.
        """

    @abstractmethod
    def is_time_limit_error(self, exc: BaseException) -> bool:
        """Return whether a database exception is a statement that ran out of time.

        Parameters:
            exc: The exception, as Django raises it.

        Returns:
            True when the server stopped the statement for exceeding the limit
            `time_limit` or `execution_time_hint` set.
        """

    @abstractmethod
    def lock_wait_limit(self, cursor: Any, seconds: int) -> LockWaitLimit:
        """Set up a limit on how long one transaction waits for another's row lock.

        Whatever the brand sets on the connection before the transaction is set here,
        and a `django.db.DatabaseError` from it leaves this call. The caller runs its
        statements in the returned object's `LockWaitLimit.transaction` and then calls its
        `LockWaitLimit.restore`, however the transaction ended.

        Parameters:
            cursor: The cursor the statements run on.
            seconds: The limit.

        Returns:
            The limit, to run the transaction under.

        Raises:
            ValueError: If the limit is not an `int` of at least 1 on a brand that renders
                it.
            django.db.DatabaseError: If a statement setting the limit up fails.
        """

    @abstractmethod
    def is_lock_timeout_error(self, exc: BaseException) -> bool:
        """Return whether a database exception is a lock wait that timed out.

        Parameters:
            exc: The exception, as Django raises it.

        Returns:
            True when the server gave up waiting for another transaction's lock.
        """

    @abstractmethod
    def is_deadlock_error(self, exc: BaseException) -> bool:
        """Return whether a database exception is a deadlock the server broke.

        Parameters:
            exc: The exception, as Django raises it.

        Returns:
            True when the server rolled the transaction back to break a deadlock.
        """

    @abstractmethod
    def is_missing_table_error(self, exc: BaseException) -> bool:
        """Return whether a database exception is a statement naming a table that does not exist.

        Parameters:
            exc: The exception, as Django raises it.

        Returns:
            True when the server found no table of a name the statement gives.
        """

    @abstractmethod
    def refresh_planner_statistics(self, cursor: Any, table_name: str, column_name: str) -> None:
        """Have the server's planner learn a column's values afresh, after many rows were written.

        The caller calls it once the transaction that wrote the rows has committed. No
        `django.db.DatabaseError` leaves it: a refresh that fails, or that would have to
        wait for a lock, is skipped, and the statistics stay as they were.

        Parameters:
            cursor: The cursor the statements run on.
            table_name: The table, in the schema the connection uses, made up solely of
                ASCII letters, digits and underscores.
            column_name: The column, made up the same way.

        Raises:
            ValueError: If a name holds any other character, on a brand that renders it.
        """

    @abstractmethod
    def column_leads_upper_index(
        self, db_connection: Any, table_name: str, column_name: str, *, nulls_first: bool
    ) -> bool:
        """Return whether an index of the table reads ``upper(<column>)`` in order, first.

        `distinct_values` steps through such an index from one value to the next on a
        brand whose statement does; false is always safe, as the statement then reads the
        rows instead.

        Parameters:
            db_connection: Django's connection the table is read through.
            table_name: The table, in the schema the connection uses, made up solely of
                ASCII letters, digits and underscores.
            column_name: The column, made up the same way.
            nulls_first: Whether the order puts NULL first, as for a nullable column.

        Returns:
            Whether such an index exists.

        Raises:
            ValueError: If a name holds any other character, on a brand that checks it.
        """

    @abstractmethod
    def table_size(self, table_name: str) -> str:
        """Return a statement reading a table's bytes of data and of indexes, from the catalog.

        Parameters:
            table_name: The table, in the schema the connection uses, made up solely of
                ASCII letters, digits and underscores; it is rendered as a string literal.

        Returns:
            A statement with no placeholder, whose one row holds the data bytes and then
            the index bytes.

        Raises:
            ValueError: If the name holds any other character.
        """

    def order_direction(self, descending: bool | None, *, nullable: bool = True) -> str:
        """Return what follows one ``ORDER BY`` term to give its direction.

        NULL sorts before every value in ascending order and after every value in
        descending order, on both brands.

        Parameters:
            descending: True for descending, False for ascending, or None for no
                direction keyword, which is ascending.
            nullable: Whether the term may be NULL. A brand that places NULL with a
                clause of its own leaves the clause off a term that cannot be, whose
                index can then give the order.

        Returns:
            The text to append to the term, beginning with a space, or the empty string.
        """
        if descending is None:
            return ''
        return ' DESC' if descending else ' ASC'

    def operator(self, operator: str) -> str:
        """Return the brand's spelling of an operator between two expressions.

        Parameters:
            operator: An operator `opus_app.apps.tools.sql_builder.binary_op` accepts.

        Returns:
            The operator as the brand writes it.
        """
        return operator

    @abstractmethod
    def in_sequence(self, expr_sql: str, values: Sequence[Any]) -> Fragment:
        """Return the condition that an expression is one of a sequence bound as one parameter.

        Parameters:
            expr_sql: The rendered expression.
            values: The sequence, which may be empty.

        Returns:
            The condition, holding one placeholder after the expression's own, and the one
            parameter it consumes: the sequence in the form the brand's driver binds.
        """

    @abstractmethod
    def search_comparable(self, text: str, *, equality: bool) -> str:
        """Return a caller's text as a string search compares it with a column not in ASCII.

        Parameters:
            text: The text the caller gave, before any escaping.
            equality: True for ``=``; False for a ``LIKE`` pattern's text.

        Returns:
            The text to escape and bind.
        """

    @abstractmethod
    def text_equal(self, column_sql: str, text: str | None, *, pad_space: bool) -> Fragment:
        """Return the condition that a text column equals a caller's text, ignoring case.

        Parameters:
            column_sql: The rendered column, an ASCII column or a string-search column.
            text: The text, bound as a parameter; None matches nothing.
            pad_space: True for an ASCII column, whose comparison ignores trailing spaces;
                False for a column that is not ASCII, whose comparison keeps them.

        Returns:
            The condition, holding one placeholder, and its parameter.
        """

    @abstractmethod
    def text_in(self, column_sql: str, texts: Sequence[str]) -> Fragment:
        """Return the condition that an ASCII column equals one of a sequence of texts.

        Parameters:
            column_sql: The rendered column.
            texts: The texts, which may be none, bound as one parameter.

        Returns:
            The condition, holding one placeholder, and its parameter.
        """

    @abstractmethod
    def text_like(self, column_sql: str, pattern: str, *, negated: bool) -> Fragment:
        """Return the condition that a text column matches a ``LIKE`` pattern, ignoring case.

        Parameters:
            column_sql: The rendered column, a string-search column.
            pattern: The pattern, its literal ``%``, ``_`` and backslashes escaped with a
                backslash, bound as a parameter.
            negated: True for ``NOT LIKE``.

        Returns:
            The condition, holding one placeholder, and its parameter.
        """

    @abstractmethod
    def regex_match(self, column_sql: str, pattern: str) -> Fragment:
        """Return the condition that a text column matches a regular expression, ignoring case.

        Parameters:
            column_sql: The rendered column, a string-search column.
            pattern: The pattern `regular_expression` returned, bound as a parameter.

        Returns:
            The condition, holding one placeholder, and its parameter.
        """

    @abstractmethod
    def text_form(self, column_sql: str) -> str:
        """Return a column that is neither an ASCII nor a string-search column as text.

        A number, a JSON value or a mult field's text column is compared with a pattern
        through its text; `text_like`, `text_equal` and `regex_match` take what this
        returns where they take a string-search column, so that it matches alike on both
        brands.

        Parameters:
            column_sql: The rendered column.

        Returns:
            The expression.
        """

    @abstractmethod
    def regular_expression(self, text: str, *, ascii_column: bool) -> str:
        """Return a caller's regular expression, in ICU's syntax, as the brand's server reads it.

        Parameters:
            text: The pattern as the caller gave it, or as it was folded for an ASCII
                column (`ascii_comparable` without compatibility decomposition).
            ascii_column: True when the pattern is compared with an ASCII column.

        Returns:
            The pattern to check with `check_regular_expression` and to bind.

        Raises:
            opus_app.apps.tools.icu_regex.UnsupportedPatternError: If the brand's engine would
                read the pattern differently from ICU's, which is the caller's invalid
                pattern.
        """

    @abstractmethod
    def check_regular_expression(self, cursor: Any, pattern: str) -> None:
        """Have the server compile a regular expression, raising if it refuses.

        Parameters:
            cursor: The cursor the statement runs on.
            pattern: The pattern `regular_expression` returned.

        Raises:
            django.db.DatabaseError: If the server refused the pattern.
        """

    @abstractmethod
    def text_columns_identical(self, left_sql: str, right_sql: str) -> str:
        """Return the condition that two text columns hold the same text, byte for byte.

        The columns may have different collations, as an ASCII column and a column of
        another table do.

        Parameters:
            left_sql: One rendered column.
            right_sql: The other.

        Returns:
            The condition.
        """

    @abstractmethod
    def session_key(self, session_id: str) -> str:
        """Return the spelling of a session id the cart stores and compares.

        Any two session ids that the cart's comparisons find equal (`text_equal` with
        ``pad_space``, `orm_text_equal`, `text_columns_identical` against Django's session
        table) have one spelling, so a session's cart rows share one value in the cart's
        unique key on ``(session_id, obs_general_id)``. A session key Django issues, lower-case
        ASCII letters and digits, is its own spelling.

        Parameters:
            session_id: The session id, ASCII.

        Returns:
            The spelling to bind.
        """

    @abstractmethod
    def text_sort_keys(self, column_sql: str) -> list[str]:
        """Return the ``ORDER BY`` terms that sort an ASCII or string-search column.

        An ASCII column sorts with a letter weighed by its upper case and every other
        character by its code: on MySQL by its collation, ``ascii_general_ci``, and on
        PostgreSQL by ``upper()`` of the column under ``COLLATE "C"``. The two
        string-search columns that are not ASCII sort on MySQL by ``utf8mb4_0900_ai_ci``,
        which puts punctuation, symbols and digits in an order of its own; the PostgreSQL
        terms give them the ASCII order, which differs from MySQL's where two values differ
        first in such a character.

        Parameters:
            column_sql: The rendered column.

        Returns:
            The terms, most significant first, each to take the sort's direction.
        """

    @abstractmethod
    def orm_text_equal(self, field: str, text: str | None) -> Q | Lookup[Any]:
        """Return the ORM filter that an ASCII column equals a caller's text, ignoring case.

        Parameters:
            field: The field, or a path to it such as ``obs_general__opus_id``.
            text: The text, already folded (`ascii_comparable`), or None for a NULL.

        Returns:
            A filter for ``QuerySet.filter`` or ``QuerySet.get``.
        """

    @abstractmethod
    def orm_text_in(self, field: str, texts: Sequence[str]) -> Q | Lookup[Any]:
        """Return the ORM filter that an ASCII column equals one of some texts.

        Parameters:
            field: The field, or a path to it.
            texts: The texts, already folded (`ascii_comparable`).

        Returns:
            A filter for ``QuerySet.filter``.
        """

    @abstractmethod
    def orm_text_order(self, field: str) -> list[str | OrderBy]:
        """Return the ``QuerySet.order_by`` terms sorting an ASCII column ascending, ignoring case.

        Parameters:
            field: The field.

        Returns:
            The terms, most significant first.
        """

    #: Whether a grouped statement must group every column it selects that is not an
    #: aggregate, even one that has one value in each group: PostgreSQL refuses a column
    #: it cannot prove is, where MySQL reads it.
    groups_every_selected_column: ClassVar[bool]

    @abstractmethod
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
        """Return a statement listing a column's distinct values, in a column's sort order.

        It is `opus_app.apps.tools.sql_text.distinct_values`'s statement; that function
        documents it.

        Parameters:
            column: The alias the source gives the column's table, and the column's name.
            source: The rendered FROM clause, without the keyword, and its parameters.
            conditions: The rendered conditions every row read must meet, joined by AND,
                and their parameters, or None.
            match: The rendered condition a value must meet, which names the column as
                ``<alias>.<column>``, and its parameters, or None.
            joined: Whether the source joins the table to another.
            prefix: Whether the match is a pattern a value must begin with.
            limit: How many values the statement returns at most.
            max_execution_time: The statement's time limit in milliseconds.
            text: Whether the column is an ASCII or string-search column
                (`opus_app.apps.tools.db_utils.is_text_search_column`).
            declared_text: Whether the column's model field is text, whose values are
                strings.
            nullable: Whether the column may hold NULL.
            upper_indexed: Whether an index of the table leads with the column in the
                order a brand's statement may step through (`column_leads_upper_index`);
                false, the default, is always safe.
            match_ignores_case: Whether the match gives the same answer for every
                spelling of a value that the brand's text comparison finds equal, so that
                a brand may test it on one spelling; false, the default, is always safe.

        Returns:
            The statement and its parameters, in placeholder order.

        Raises:
            ValueError: If the limit is not an `int` of at least 0, or the time limit is
                not an `int` of at least 0 on a brand that renders it.
        """

    @abstractmethod
    def json_first_element(self, expr_sql: str) -> str:
        """Return the first element of a JSON list of integers, as an integer.

        Parameters:
            expr_sql: The rendered expression holding the list.

        Returns:
            An expression that is the list's first element, compared as an integer, or
            NULL for an empty list.
        """

    @abstractmethod
    def angular_separation(self, longitude_column: Fragment, target_longitude: float) -> Fragment:
        """Return the angular distance in degrees, in [0, 180], from a column to a longitude.

        Parameters:
            longitude_column: The rendered column, and its parameters.
            target_longitude: The longitude, in degrees, bound as a parameter.

        Returns:
            The expression and its parameters, in placeholder order.
        """

    @abstractmethod
    def delete_joined(
        self, target_sql: str, from_sql: str, where_sql: str, *, alias_sql: str | None = None
    ) -> str:
        """Return a DELETE of the rows of one table that a join selects.

        Parameters:
            target_sql: The table whose rows are deleted, as the statement names it.
            from_sql: The rendered FROM clause, without the keyword, which names the
                target under its own name or under ``alias_sql``.
            where_sql: The rendered WHERE condition.
            alias_sql: The alias ``from_sql`` gives the target, or None when it names the
                target under its own name.

        Returns:
            The statement, whose placeholders are those of ``from_sql`` followed by those
            of ``where_sql``.
        """

    @abstractmethod
    def delete_limited(self, target_sql: str, where_sql: str) -> str:
        """Return a DELETE of at most a given number of a table's rows meeting a condition.

        Which of the rows meeting the condition are deleted, when there are more, is the
        server's choice.

        Parameters:
            target_sql: The table whose rows are deleted, as the statement names it.
            where_sql: The rendered WHERE condition.

        Returns:
            The statement, whose placeholders are those of ``where_sql`` followed by one
            for the number of rows, an `int`.
        """

    @abstractmethod
    def replace_into(
        self,
        table_sql: str,
        quoted_columns: Sequence[str],
        source_sql: str,
        quoted_unique_key: Sequence[str],
    ) -> str:
        """Return a write that replaces a row holding the same unique key as a new one.

        Parameters:
            table_sql: The quoted table.
            quoted_columns: The quoted columns the source supplies, in order.
            source_sql: ``VALUES (...)`` or a rendered ``SELECT``.
            quoted_unique_key: The quoted columns of the unique key a new row replaces an
                existing row on, all of them among `quoted_columns`; empty when the
                caller names none.

        Returns:
            The statement, whose placeholders are those of ``source_sql``.
        """

    @abstractmethod
    def utc_timestamp(self) -> str:
        """Return the expression for the time the statement began, to the whole second.

        Written to a datetime column of the application's, it stores that time in UTC.
        """
