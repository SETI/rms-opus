################################################################################
#
# tools/sql_dialect/postgresql.py
#
# The SQL of PostgreSQL.
#
################################################################################

"""The dialect of PostgreSQL, whose text the unit suite pins.

`opus_app.apps.tools.sql_dialect` says how text is compared here and why.
"""

from __future__ import annotations

import logging
import unicodedata
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from typing import Any, ClassVar

from django.db import DatabaseError, transaction
from django.db.models import F, OrderBy, Q, Value
from django.db.models.functions import Collate, Upper
from django.db.models.lookups import Exact, In, Lookup

from opus_app.apps.tools import icu_regex
from opus_app.apps.tools.sql_dialect.base import (
    _PARAMETER_COLLATION,
    POSTGRESQL_DEADLOCK_DETECTED,
    POSTGRESQL_LOCK_NOT_AVAILABLE,
    POSTGRESQL_QUERY_CANCELED,
    POSTGRESQL_UNDEFINED_TABLE,
    SEPARATOR,
    Fragment,
    LockWaitLimit,
    SQLDialect,
    _checked_int,
    _literal_table_name,
    _postgresql_sqlstate,
)
from opus_app.apps.tools.sql_dialect.folding import (
    _ASCII_LOWER,
    _ASCII_UPPER,
    _IGNORED_CONTROLS,
    _UNMATCHED_CHARACTER,
    _ascii_form,
    ascii_comparable,
)
from opus_support import mysql_float

log = logging.getLogger(__name__)

#: How long, in milliseconds, `PostgreSQLDialect.refresh_planner_statistics` waits for
#: the table's lock before it skips the refresh. It stays well under PostgreSQL's default
#: ``deadlock_timeout`` of one second.
_STATISTICS_LOCK_TIMEOUT_MS = 200

#: The largest number of milliseconds ``statement_timeout`` and ``lock_timeout`` take: an
#: integer setting holds a 32-bit signed integer.
_MAX_TIMEOUT_MS = 2_147_483_647

#: How many steps through a column's ``upper()`` index `PostgreSQLDialect.distinct_values`
#: takes, for a match that is not a prefix, before it reads the rows the match leaves
#: instead. Each step is one index probe, and the stepping stops once it has found as many
#: values meeting the match as were asked for, so a column with fewer distinct values than
#: this is listed in at most that many probes however many rows hold them; a column with
#: more pays for these steps before its rows are read, unless the match was met often
#: enough first.
_DISTINCT_VALUES_STEP_CAP = 4_000

#: Whether an index of a table leads with ``upper(<column>)`` in the order a stepping
#: reads (`PostgreSQLDialect.column_leads_upper_index`). The parameters are the column,
#: the table, the ``indoption`` of the order, and the column twice. The index's first key
#: is compared as ``pg_get_indexdef`` prints it: ``upper(<column>::text)`` for a column
#: that is not ``text``, such as ``varchar``, and ``upper(<column>)`` for a ``text``
#: column, the column quoted by ``quote_ident`` as the printer quotes it.
_UPPER_INDEX_SQL = (
    'SELECT EXISTS (SELECT FROM pg_index AS x'
    ' JOIN pg_class AS i ON i.oid = x.indexrelid'
    ' JOIN pg_am AS am ON am.oid = i.relam'
    ' JOIN pg_opclass AS oc ON oc.oid = x.indclass[0]'
    ' JOIN pg_attribute AS a ON a.attrelid = x.indrelid AND a.attname = %s::name'
    ' WHERE x.indrelid = to_regclass(%s) AND x.indisvalid AND x.indpred IS NULL'
    " AND am.amname = 'btree' AND oc.opcdefault AND x.indcollation[0] = a.attcollation"
    ' AND x.indoption[0] = %s AND pg_get_indexdef(x.indexrelid, 1, true)'
    " IN ('upper(' || quote_ident(%s) || '::text)', 'upper(' || quote_ident(%s) || ')'))"
)

#: ``pg_index.indoption`` of an ascending key with NULL last, and with NULL first.
_ASCENDING_NULLS_LAST = 0
_ASCENDING_NULLS_FIRST = 2

#: `PostgreSQLDialect.column_leads_upper_index`'s answers, by the connection's alias, the
#: table, the column and the NULL placement asked for, kept for the life of the process.
_UPPER_INDEX_ANSWERS: dict[tuple[str, str, str, bool], bool] = {}


@contextmanager
def _transaction_setting(cursor: Any, name: str, value: int) -> Iterator[None]:
    """Run the context in a transaction that gives a setting a value for the context alone.

    The context is a `django.db.transaction.atomic` block, and the value is set by ``SET
    LOCAL <name> = <value>`` in it. Outside another atomic block that is the whole of it:
    the setting ends with the transaction. Inside one, the block is a savepoint, which
    keeps a ``SET LOCAL`` when it is released, so the setting's value is read first
    (``SELECT current_setting('<name>')``) and set back as the context ends without an
    error (``SELECT set_config('<name>', %s, true)``); a savepoint rolled back by an error
    takes the ``SET LOCAL`` with it.

    The ``SET LOCAL`` runs on the caller's cursor before any statement of the caller's.
    The read and the setting back run on a cursor of the same connection that the
    context opens and closes, so the caller's cursor keeps the result of its last
    statement after the context ends: a client-side cursor holds its own result, which
    another cursor's statement leaves alone.

    Parameters:
        cursor: The cursor the caller's statements run on.
        name: The setting, a constant of the caller's.
        value: Its value, an `int` already checked.
    """
    db_connection = transaction.get_connection()
    nested = db_connection.in_atomic_block
    with transaction.atomic():
        previous = None
        if nested:
            with db_connection.cursor() as own:
                # The name is the caller's constant, never a caller's data.
                own.execute(f"SELECT current_setting('{name}')")  # nosec B608
                (previous,) = own.fetchone()
        cursor.execute(f'SET LOCAL {name} = {value}')
        yield
        if nested:
            with db_connection.cursor() as own:
                own.execute(f"SELECT set_config('{name}', %s, true)", [previous])


def _term(fragment: Fragment | None) -> Fragment | None:
    """Return the fragment in parentheses, with its parameters, or None for None.

    A condition may be clauses joined by OR, which in parentheses is one term of the
    ``AND`` that joins it to another.
    """
    if fragment is None:
        return None
    return f'({fragment[0]})', fragment[1]


def _bindable(text: str) -> str:
    """Return a caller's text with each NUL as `_UNMATCHED_CHARACTER`.

    A NUL in a ``LIKE`` pattern, and in ``=`` with an ASCII column, matches no stored
    character on either brand. MySQL compares it as a character no stored value holds.
    PostgreSQL's text holds no NUL, and the driver refuses to bind one; the replacement
    character is in no stored value either.
    """
    return text.replace('\x00', _UNMATCHED_CHARACTER)


class _PostgreSQLLockWaitLimit(LockWaitLimit):
    """A ``lock_timeout`` set for one transaction, which needs nothing restored after it."""

    def __init__(self, cursor: Any, milliseconds: int) -> None:
        """Hold the cursor the transaction runs on and the limit in milliseconds."""
        self._cursor = cursor
        self._milliseconds = milliseconds

    def transaction(self) -> AbstractContextManager[None]:
        """Return a transaction that sets ``lock_timeout`` for its length."""
        return _transaction_setting(self._cursor, 'lock_timeout', self._milliseconds)

    def restore(self) -> None:
        """Do nothing: the transaction's ``lock_timeout`` ended with it."""


class PostgreSQLDialect(SQLDialect):
    """The SQL of PostgreSQL, through Django's ``postgresql`` backend and psycopg 3."""

    vendor = 'postgresql'

    #: PostgreSQL has no hint that fixes the join order, so ``STRAIGHT`` is a plain inner
    #: join, which selects the same rows.
    _join_keywords: ClassVar[dict[str, str]] = {
        'INNER': 'INNER JOIN',
        'LEFT': 'LEFT JOIN',
        'STRAIGHT': 'INNER JOIN',
    }

    #: The operators whose PostgreSQL form depends on how text is compared.
    _TEXT_OPERATORS = frozenset(['LIKE', 'NOT LIKE', 'RLIKE'])

    def quote_identifier(self, name: str) -> str:
        """Return the name in double quotes."""
        return f'"{name}"'

    def ignore_index_for_group_by(self, quoted_keys: str) -> str:
        """Return the empty string: PostgreSQL has no index hints."""
        return ''

    def execution_time_hint(self, milliseconds: int) -> str:
        """Return the empty string: the limit is set by `time_limit`."""
        return ''

    @contextmanager
    def time_limit(self, cursor: Any, milliseconds: int) -> Iterator[None]:
        """Run the context in a transaction that sets ``statement_timeout`` for its length.

        ``SET LOCAL statement_timeout = <milliseconds>`` applies to the context's
        statements alone (`_transaction_setting`). A statement that runs out of time aborts
        the transaction, which is rolled back as the error leaves the context.

        Raises:
            ValueError: If the limit is not an `int` of at least 1, or is more than
                ``statement_timeout`` takes (`_MAX_TIMEOUT_MS`): ``SET`` takes no
                parameter, so it is rendered literally, and 0 would be no limit.
        """
        checked = _checked_int(
            milliseconds, 'The time limit in milliseconds', minimum=1, maximum=_MAX_TIMEOUT_MS
        )
        with _transaction_setting(cursor, 'statement_timeout', checked):
            yield

    def prepare_connection(self, db_connection: Any) -> None:
        """Have the connection read a ``real`` to 6 significant digits (`mysql_float`).

        The loader is psycopg's for the ``float4`` type in text, the format Django reads
        in; it is registered on this connection alone.
        """
        # psycopg is the postgresql extra's, so a MySQL installation need not have it.
        from psycopg.adapt import Loader

        class MySQLFloatLoader(Loader):
            """Loads a ``real`` as `mysql_float` gives it."""

            def load(self, data: Any) -> float:
                """Return the value `mysql_float` gives the text."""
                return mysql_float(data)

        db_connection.connection.adapters.register_loader('float4', MySQLFloatLoader)

    def is_time_limit_error(self, exc: BaseException) -> bool:
        """Return whether the driver's error under the exception has SQLSTATE 57014."""
        return _postgresql_sqlstate(exc) == POSTGRESQL_QUERY_CANCELED

    def lock_wait_limit(self, cursor: Any, seconds: int) -> LockWaitLimit:
        """Return a limit whose transaction sets ``lock_timeout`` for its length.

        No statement runs here. The transaction runs ``SET LOCAL lock_timeout =
        <milliseconds>``, which applies to it alone (`_transaction_setting`), so the
        connection's own limit needs no restoring.

        Raises:
            ValueError: If the limit is not an `int` of at least 1, or its milliseconds are
                more than ``lock_timeout`` takes (`_MAX_TIMEOUT_MS`): ``SET`` takes no
                parameter, so it is rendered literally, and 0 would be no limit.
        """
        checked = _checked_int(
            seconds,
            'The lock wait limit in seconds',
            minimum=1,
            maximum=_MAX_TIMEOUT_MS // 1000,
        )
        return _PostgreSQLLockWaitLimit(cursor, checked * 1000)

    def is_lock_timeout_error(self, exc: BaseException) -> bool:
        """Return whether the driver's error under the exception has SQLSTATE 55P03."""
        return _postgresql_sqlstate(exc) == POSTGRESQL_LOCK_NOT_AVAILABLE

    def is_deadlock_error(self, exc: BaseException) -> bool:
        """Return whether the driver's error under the exception has SQLSTATE 40P01."""
        return _postgresql_sqlstate(exc) == POSTGRESQL_DEADLOCK_DETECTED

    def is_missing_table_error(self, exc: BaseException) -> bool:
        """Return whether the driver's error under the exception has SQLSTATE 42P01."""
        return _postgresql_sqlstate(exc) == POSTGRESQL_UNDEFINED_TABLE

    def refresh_planner_statistics(self, cursor: Any, table_name: str, column_name: str) -> None:
        """Run ``ANALYZE <table> (<column>)`` in a transaction that waits briefly for its lock.

        The planner reads a column's statistics from what ``ANALYZE`` last sampled, so a
        value written since, such as a search just built, is expected to have almost no
        rows; this samples the one column afresh. The transaction sets ``lock_timeout`` to
        `_STATISTICS_LOCK_TIMEOUT_MS` (`_transaction_setting`).

        ``ANALYZE`` takes a lock on the table that another ``ANALYZE`` or a vacuum of the
        table holds while it runs. The wait for it stays well under the server's
        ``deadlock_timeout``: a session that waits that long for a lock an autovacuum
        worker holds makes the worker cancel itself, so waiting longer after every large
        build could keep the table from being vacuumed. A wait that runs out (SQLSTATE
        55P03) skips the refresh, logged at debug level; any other database error is
        logged as an error and skipped too. A role the server does not allow to analyze
        the table, which on PostgreSQL 16 is any role but the table's owner, the
        database's owner or a superuser, gets the warning ``permission denied to analyze
        "<table>", skipping it``: the statement succeeds and nothing is analyzed. The
        permission is checked before the lock is asked for, so such a role never waits.

        Raises:
            ValueError: If a name holds anything but ASCII letters, digits and underscores.
        """
        table = self.quote_identifier(_literal_table_name(table_name))
        column = self.quote_identifier(_literal_table_name(column_name))
        try:
            with _transaction_setting(cursor, 'lock_timeout', _STATISTICS_LOCK_TIMEOUT_MS):
                cursor.execute(f'ANALYZE {table} ({column})')
        except DatabaseError as exc:
            if self.is_lock_timeout_error(exc):
                log.debug(
                    'refresh_planner_statistics: skipped %s (%s): its lock is held', table, column
                )
            else:
                log.exception('refresh_planner_statistics: ANALYZE %s (%s) failed', table, column)

    def column_leads_upper_index(
        self, db_connection: Any, table_name: str, column_name: str, *, nulls_first: bool
    ) -> bool:
        """Return whether an index of the table reads ``upper(<column>)`` ascending, first.

        The answer is the catalog's (`_UPPER_INDEX_SQL`): true when a valid B-tree index
        of the table that ``to_regclass`` finds through the connection's ``search_path``
        covers all its rows (no ``WHERE``), and its first key is ``upper(<column>)`` in
        the column's own collation and the type's default operator class, ascending with
        NULL first when ``nulls_first`` is true and last when it is false. That is the
        index whose order an ``ORDER BY upper(<column>)`` with that NULL placement reads.
        A view, a table that does not exist and a column that does not exist have no such
        index, so the answer for each is false.

        The first answer for a connection alias, table, column and NULL placement is kept
        for the life of the process; later calls send no statement.
        """
        key = (
            db_connection.alias,
            _literal_table_name(table_name),
            _literal_table_name(column_name),
            nulls_first,
        )
        answer = _UPPER_INDEX_ANSWERS.get(key)
        if answer is None:
            option = _ASCENDING_NULLS_FIRST if nulls_first else _ASCENDING_NULLS_LAST
            with db_connection.cursor() as cursor:
                cursor.execute(
                    _UPPER_INDEX_SQL, [column_name, table_name, option, column_name, column_name]
                )
                (answer,) = cursor.fetchone()
            _UPPER_INDEX_ANSWERS[key] = answer
        return answer

    def table_size(self, table_name: str) -> str:
        """Return ``pg_table_size`` and ``pg_indexes_size`` of the table.

        The name is resolved through the connection's ``search_path``, as an unqualified
        name in a statement is. ``pg_table_size`` counts the table's heap with its TOAST
        data and its maps, as ``DATA_LENGTH`` counts InnoDB's clustered index.
        """
        name = _literal_table_name(table_name)
        return f"SELECT pg_table_size('{name}'), pg_indexes_size('{name}')"

    def operator(self, operator: str) -> str:
        """Return the operator unchanged, refusing the ones that compare text by pattern.

        Raises:
            NotImplementedError: For ``LIKE``, ``NOT LIKE`` and ``RLIKE``.
        """
        if operator in self._TEXT_OPERATORS:
            raise NotImplementedError(f'The PostgreSQL dialect does not render {operator}')
        return operator

    def in_sequence(self, expr_sql: str, values: Sequence[Any]) -> Fragment:
        """Return ``<expr> = ANY(%s)`` and the sequence as a list.

        psycopg 3 binds a list as an array, and an empty one matches nothing; it binds a
        tuple as neither a list for ``IN`` nor an array, so the sequence is always passed
        on as a list.
        """
        return f'{expr_sql} = ANY(%s)', [list(values)]

    def search_comparable(self, text: str, *, equality: bool) -> str:
        """Return the ASCII text the collation ``utf8mb4_0900_ai_ci`` finds the caller's equal to.

        The column holds ASCII text alone, so each character of the caller's text either
        has an ASCII form the collation calls equal to it or matches no stored
        character; such a character becomes `_UNMATCHED_CHARACTER`, which is not ASCII and
        so is in no stored value. Case is left as it is: the comparison ignores it.

        For ``=`` (the collation compares whole strings by their weights) a character
        is decomposed by compatibility (NFKD), its combining marks dropped, and each
        remaining character outside ASCII mapped by `_ASCII_LETTERS` (the Latin letters
        the collation weighs as ASCII letters that Unicode does not decompose, such as
        ``ø`` as ``o`` and ``æ`` as ``ae``) or else by its case folding (``ß`` as ``ss``).
        A combining mark, a format character and a control character the collation ignores
        (`_IGNORED_CONTROLS`) are dropped; a space separator is a space; a character whose
        decomposition is a space and marks alone, such as the acute accent U+00B4, has no
        ASCII form.

        For a ``LIKE`` pattern (``LIKE`` under the collation compares one character with
        one character, so nothing expands) a character keeps an ASCII form only when it is
        a single ASCII character that is not a space: ``ü`` is ``u`` and ``ø`` is ``o``,
        but ``ß``, ``æ`` and a combining mark have none. A space separator is a space.
        """
        folded = []
        for char in text:
            if char.isascii():
                if not (equality and char in _IGNORED_CONTROLS):
                    folded.append(char)
                continue
            category = unicodedata.category(char)
            if category == 'Zs':
                folded.append(' ')
            elif category[0] == 'M' or category in ('Cf', 'Cc'):
                if not equality:
                    folded.append(_UNMATCHED_CHARACTER)
            else:
                folded.append(_ascii_form(char, expand=equality))
        return ''.join(folded)

    def text_equal(self, column_sql: str, text: str | None, *, pad_space: bool) -> Fragment:
        """Return ``upper(<column>) = upper(%s COLLATE "C")``, its trailing spaces dropped if padded.

        The stored values hold no trailing space, so dropping the text's ignores trailing
        spaces, as the comparison of an ASCII column does; ``upper()`` on both sides, under
        ``COLLATE "C"`` (`_PARAMETER_COLLATION`), ignores the case of ASCII letters, which
        is all the text holds. The ``upper(<column>)`` index serves the condition. A NUL
        in the text is bound as the replacement character (`_bindable`).
        """
        if text is not None:
            text = _bindable(text.rstrip(' ') if pad_space else text)
        return f'upper({column_sql}) = upper(%s {_PARAMETER_COLLATION})', [text]

    def text_in(self, column_sql: str, texts: Sequence[str]) -> Fragment:
        """Return ``upper(<column>) = ANY(%s)`` and the texts' upper case, without trailing spaces.

        The texts are put in upper case here, ASCII letters alone, as ``upper()`` under
        ``COLLATE "C"`` does, since an array parameter takes no ``upper()``; the
        comparison takes the column's collation, so the database's default plays no part.
        A NUL in a text is bound as the replacement character (`_bindable`).
        """
        return (
            f'upper({column_sql}) = ANY(%s)',
            [[_bindable(text.rstrip(' ').translate(_ASCII_UPPER)) for text in texts]],
        )

    def text_like(self, column_sql: str, pattern: str, *, negated: bool) -> Fragment:
        """Return ``upper(<column>) LIKE upper(%s COLLATE "C")``, or ``NOT LIKE``, and the pattern.

        ``upper()`` under ``COLLATE "C"`` (`_PARAMETER_COLLATION`) changes ASCII letters
        alone, so the pattern's escapes keep their meaning; the ``upper(<column>)`` index
        serves a pattern that begins with a literal prefix. A NUL in the pattern is bound as
        the replacement character (`_bindable`).
        """
        operator = 'NOT LIKE' if negated else 'LIKE'
        return f'upper({column_sql}) {operator} upper(%s {_PARAMETER_COLLATION})', [
            _bindable(pattern)
        ]

    def regex_match(self, column_sql: str, pattern: str) -> Fragment:
        """Return ``<column> ~* %s``, PostgreSQL's case-insensitive match, and the pattern.

        The match takes the column's collation, ``"C"``, over the parameter's.
        """
        return f'{column_sql} ~* %s', [pattern]

    def text_form(self, column_sql: str) -> str:
        """Return ``CAST(<column> AS text) COLLATE "C"``.

        A number's text is its digits, as MySQL writes an integer; a ``jsonb`` value's is
        its JSON text; a mult field's text column, which PostgreSQL holds as an integer,
        gives back the digits MySQL holds.
        """
        return f'CAST({column_sql} AS text) {_PARAMETER_COLLATION}'

    def regular_expression(self, text: str, *, ascii_column: bool) -> str:
        """Return the pattern translated by `opus_app.apps.tools.icu_regex.to_postgresql`.

        For an ASCII column the text is folded first, as a search folds it
        (`ascii_comparable` without compatibility decomposition), so the same pattern is
        accepted whether or not the caller folded it already; folding is idempotent.
        """
        if ascii_column:
            text = ascii_comparable(text, compatibility=False)
        return icu_regex.to_postgresql(text)

    def check_regular_expression(self, cursor: Any, pattern: str) -> None:
        """Run ``SELECT 'x' ~* %s COLLATE "C"`` in a savepoint, or a transaction when none is open.

        The literal is not NULL, since ``~*`` with a NULL operand returns NULL without
        compiling the pattern, and the match is under ``"C"`` (`_PARAMETER_COLLATION`), as
        a search's is. A pattern the server refuses raises SQLSTATE 2201B
        (``invalid_regular_expression``), and the savepoint keeps that from aborting a
        transaction the caller has open.
        """
        with transaction.atomic():
            cursor.execute(f"SELECT 'x' ~* %s {_PARAMETER_COLLATION}", (pattern,))

    def text_columns_identical(self, left_sql: str, right_sql: str) -> str:
        """Return ``<left> = <right> COLLATE "C"``, a byte comparison.

        PostgreSQL refuses to compare columns of two different collations without one
        named, and ``"C"`` compares their bytes.
        """
        return f'{left_sql} = {right_sql} COLLATE "C"'

    def session_key(self, session_id: str) -> str:
        """Return the session id without trailing spaces, its letters in lower case.

        The cart's comparisons find two session ids equal when they differ only in the case
        of their letters and in trailing spaces (`text_equal`, `orm_text_equal`), while its
        unique key, and the byte comparison with Django's session table, compare the bytes:
        one spelling for every such id makes the three agree. A NUL, which the table cannot
        hold, is the replacement character, as the comparisons bind it (`_bindable`).
        Django's own session keys, lower-case letters and digits, are left as they are.
        """
        return _bindable(session_id.rstrip(' ').translate(_ASCII_LOWER))

    def text_sort_keys(self, column_sql: str) -> list[str]:
        """Return ``upper(<column>)`` and the column, which breaks the ties of case.

        Under the column's ``COLLATE "C"`` that is the ASCII order of the upper case, as
        `SQLDialect.text_sort_keys` describes.
        """
        return [f'upper({column_sql})', column_sql]

    def orm_text_equal(self, field: str, text: str | None) -> Q | Lookup[Any]:
        """Return ``UPPER(<column>) = UPPER(%s COLLATE "C")`` as `text_equal` renders it.

        The text loses its trailing spaces and binds a NUL as the replacement character, as
        there; None is ``<column> IS NULL``.
        """
        if text is None:
            return Q(**{field: None})
        return Exact(Upper(F(field)), Upper(Collate(Value(_bindable(text.rstrip(' '))), 'C')))

    def orm_text_in(self, field: str, texts: Sequence[str]) -> Q | Lookup[Any]:
        """Return the filter ``UPPER(<column>) IN (%s,...)``, the texts in upper case.

        The texts lose their trailing spaces, their ASCII letters are put in upper case and
        a NUL is bound as the replacement character here, as `text_in` does.
        """
        return In(
            Upper(F(field)),
            [_bindable(text.rstrip(' ').translate(_ASCII_UPPER)) for text in texts],
        )

    def orm_text_order(self, field: str) -> list[str | OrderBy]:
        """Return ``UPPER(<column>)`` and the column, each ascending with NULL first."""
        return [Upper(F(field)).asc(nulls_first=True), F(field).asc(nulls_first=True)]

    groups_every_selected_column = True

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
        """Return the distinct values, sorted, reading as few rows as it can.

        Each ``ORDER BY`` term puts NULL first where the column is nullable and leaves the
        default where it is not, as the column's indexes are declared, so an index can
        give the order. A text column's values come in the order of `text_sort_keys`,
        which is the same on both brands for an ASCII column; another column's in its
        type's order. The conditions and the match are each in parentheses,
        ``(<conditions>)`` and ``(<match>)``, wherever they meet another term, since either
        may be clauses joined by OR.

        A column that is not text: ``SELECT DISTINCT <column> ... ORDER BY <column> LIMIT
        <limit>``; for one whose model field is text, a mult field's column PostgreSQL
        holds as an integer, ``SELECT DISTINCT <text> ... ORDER BY <text> LIMIT <limit>``
        with `text_form` as ``<text>``, so that the values are strings sorted as MySQL
        sorts their digits.

        A text column over a joined source, over a table where ``upper_indexed`` is false,
        or with a match where ``match_ignores_case`` is false: ``SELECT DISTINCT ON
        (upper(<column>)) <column> ... ORDER BY upper(<column>), <column> LIMIT
        <limit>``, which reads every row the conditions and the match leave, as MySQL's
        statement does. It keeps the least spelling, in
        byte order, of the values ``upper()`` finds equal. With no match and a nullable
        column, NULL comes first when a row holds it, as from the stepping below.

        The forms below step through the column's ``upper()`` index, so they are used only
        where ``upper_indexed`` says an index gives that order
        (`column_leads_upper_index`); without one, each step would read the table.

        A text column over one table, with a match that is not a prefix: a recursion that
        steps through the index under the conditions alone, as the one below does, each
        row also carrying ``"step"``, its place in the stepping counted from 1, and
        ``"found"``, how many of the values stepped through so far meet the match. It
        stops after `_DISTINCT_VALUES_STEP_CAP` steps, or once ``"found"`` reaches
        ``<limit>``:

        ``WITH RECURSIVE "distinct_values"("value","step","found") AS ((SELECT
        <column>,1,CASE WHEN (<match>) THEN 1 ELSE 0 END FROM <source> WHERE
        upper(<column>) IS NOT NULL AND (<conditions>) ORDER BY upper(<column>) LIMIT 1)
        UNION ALL SELECT <alias>.<column>,"distinct_values"."step" +
        1,"distinct_values"."found" + CASE WHEN (<match>) THEN 1 ELSE 0 END FROM
        "distinct_values" CROSS JOIN LATERAL (SELECT <column> AS <column> FROM <source>
        WHERE upper(<column>) > upper("distinct_values"."value") AND (<conditions>) ORDER
        BY upper(<column>) LIMIT 1) AS <alias> WHERE "distinct_values"."value" IS NOT NULL
        AND "distinct_values"."step" < <cap> AND "distinct_values"."found" < <limit>)``.

        Each step's row is the lateral subquery's, under the source's own alias, so
        ``(<match>)`` is the caller's clause as it is, and the subquery's ``LIMIT`` keeps
        PostgreSQL from merging it into the step, which would probe the index once for
        each time the step names the value. A step that finds no row adds none, and the
        stepping ends there.

        Two branches joined by ``UNION ALL`` follow. When the stepping ran out of values
        or found ``<limit>`` within the cap, the values it found that meet the match, in
        stepping order: ``(SELECT <alias>.<column> FROM (SELECT "value" AS
        <column>,"step" FROM "distinct_values" WHERE "value" IS NOT NULL) AS <alias> WHERE
        (<match>) AND NOT <cut off> ORDER BY <alias>."step" LIMIT <limit>)``. When the cap
        cut it off, the ``SELECT DISTINCT ON`` above, its WHERE clause ``(<conditions>)
        AND (<match>) AND <cut off>``. ``<cut off>`` is ``EXISTS (SELECT FROM
        "distinct_values" WHERE "distinct_values"."step" = <cap> AND
        "distinct_values"."value" IS NOT NULL AND "distinct_values"."found" < <limit>)``:
        the last step the cap allows found a value, and fewer than ``<limit>`` values met
        the match. It names no column of the branch's own source, so PostgreSQL evaluates
        it once, before the branch, and runs only the branch whose condition holds. The
        stepping costs one index probe for each value it steps through, whether or not the
        value meets the match, up to the step that finds the ``<limit>``-th value meeting
        it: a match met early in index order stops after few probes, and one met rarely or
        not at all steps through every value up to the cap. A column with fewer values
        than the cap is listed in at most that many probes however many rows hold them,
        and one with more pays for the cap's probes before its rows are read, unless the
        match was met often enough first. A match never meets NULL, and the stepping
        passes over it. The stepped values keep the spelling of the row the index gives
        first, as with a prefix, which for values ``upper()`` finds equal may differ from
        the one ``SELECT DISTINCT ON`` keeps. The match is tested on that one spelling,
        which is why a match that may tell spellings apart reads the rows instead.

        A text column over one table, with no match or a prefix: a recursive statement
        that steps through the ``upper(<column>)`` index from one distinct value to the
        next, reading one row of each, so the statement costs one index probe for each
        value it returns however many rows hold them:

        ``WITH RECURSIVE "distinct_values"("value","step") AS ((SELECT <column>,1 FROM
        <source> WHERE upper(<column>) IS NOT NULL AND (<conditions>) AND (<prefix>) ORDER
        BY upper(<column>) LIMIT 1) UNION ALL SELECT (SELECT <column> FROM <source> WHERE
        upper(<column>) > upper("distinct_values"."value") AND (<conditions>) AND
        (<prefix>) ORDER BY upper(<column>) LIMIT 1),"distinct_values"."step" + 1 FROM
        "distinct_values" WHERE "distinct_values"."value" IS NOT NULL AND
        "distinct_values"."step" < <limit>) SELECT <alias>.<column> FROM (SELECT "value" AS
        <column>,"step" FROM "distinct_values" WHERE "value" IS NOT NULL) AS <alias> ORDER
        BY <alias>."step" LIMIT <limit>``.

        Each value carries ``"step"``, its place in index order counted from 1, and the
        outer statement orders by it; the recursion stops after ``<limit>`` steps, so that
        order costs no more than the values returned. A prefix is a range of the index,
        where the recursion starts and ends. The first step's ``upper(<column>) IS NOT
        NULL`` holds for exactly the rows ``<column> IS NOT NULL`` does, and is a bound of
        the index, so the step seeks past the index's NULL entries rather than reading
        them. With no match, when the column is nullable and a row holds NULL, the statement
        first gives NULL, where an ascending sort puts it: ``(SELECT NULL AS <column>,0 AS
        "step" WHERE EXISTS (SELECT 1 FROM <source> WHERE <column> IS NULL AND
        (<conditions>))) UNION ALL (...)`` in place of the values' subquery.

        The time limit is `time_limit`'s, around the statement.
        """
        limit = _checked_int(limit, 'The row limit', minimum=0)
        alias, name = column
        column_sql = f'{self.quote_identifier(alias)}.{self.quote_identifier(name)}'
        source_sql, source_params = source
        nulls = ' NULLS FIRST' if nullable else ''
        conditions, match = _term(conditions), _term(match)
        if (
            not text
            or joined
            or not upper_indexed
            or (match is not None and not match_ignores_case)
        ):
            return self._distinct_rows(
                column_sql,
                source,
                conditions,
                match,
                limit=limit,
                text=text,
                declared_text=declared_text,
                nulls=nulls,
            )
        if match is not None and not prefix:
            return self._distinct_values_stepped_or_read(
                column, source, conditions, match, limit, nulls
            )

        inner = [fragment for fragment in (conditions, match) if fragment is not None]
        quoted = self.quote_identifier(name)
        values = '"distinct_values"'
        recursion, params = self._stepping(column, source, inner, nulls, cap=limit)
        found = f'SELECT "value" AS {quoted},"step" FROM {values} WHERE "value" IS NOT NULL'  # nosec B608
        if match is None and nullable:
            null_conditions = f' AND {conditions[0]}' if conditions else ''
            found = (
                f'(SELECT NULL AS {quoted},0 AS "step" WHERE EXISTS (SELECT 1 FROM {source_sql}'  # nosec B608
                f' WHERE {column_sql} IS NULL{null_conditions})) UNION ALL ({found})'
            )
            params += [*source_params, *(conditions[1] if conditions else [])]
        quoted_alias = self.quote_identifier(alias)
        sql = (
            f'{recursion} SELECT {column_sql} FROM ({found}) AS {quoted_alias}'  # nosec B608
            f' ORDER BY {quoted_alias}."step"'
        )
        return f'{sql} LIMIT {limit}', params

    def _distinct_rows(
        self,
        column_sql: str,
        source: Fragment,
        conditions: Fragment | None,
        match: Fragment | None,
        *,
        limit: int,
        text: bool,
        declared_text: bool,
        nulls: str,
    ) -> Fragment:
        """Return the ``SELECT DISTINCT`` that reads every row the conditions and the match leave.

        `distinct_values` describes the statement; ``nulls`` is the ``ORDER BY`` terms'
        NULL placement, empty or ``' NULLS FIRST'``.
        """
        source_sql, source_params = source
        where = [fragment for fragment in (conditions, match) if fragment is not None]
        if text:
            selected = f'DISTINCT ON (upper({column_sql})) {column_sql}'
            order = f'upper({column_sql}){nulls},{column_sql}{nulls}'
        else:
            value_sql = self.text_form(column_sql) if declared_text else column_sql
            selected = f'DISTINCT {value_sql}'
            order = f'{value_sql}{nulls}'
        sql = f'SELECT {selected} FROM {source_sql}'  # nosec B608
        if where:
            sql += ' WHERE ' + ' AND '.join(fragment[0] for fragment in where)
        sql += f' ORDER BY {order} LIMIT {limit}'
        return sql, [*source_params, *(p for fragment in where for p in fragment[1])]

    def _stepping(
        self,
        column: tuple[str, str],
        source: Fragment,
        inner: list[Fragment],
        nulls: str,
        *,
        cap: int,
        counting: tuple[Fragment, int] | None = None,
    ) -> Fragment:
        """Return the ``WITH RECURSIVE "distinct_values"`` clause that steps through the index.

        Each step reads the first row past the last value in the ``upper(<column>)``
        index among the rows that meet every fragment of ``inner``. Each row carries
        ``"step"``, its place in the stepping counted from 1, and the stepping stops once
        it has taken ``cap`` steps. With ``counting``, a match and a number, each row also
        carries ``"found"``, how many of the values stepped through so far meet the match,
        and the stepping stops as well once that many have. `distinct_values` describes
        the statement.
        """
        alias, name = column
        quoted_alias = self.quote_identifier(alias)
        quoted = self.quote_identifier(name)
        column_sql = f'{quoted_alias}.{quoted}'
        source_sql, source_params = source
        inner_sql = ''.join(f' AND {fragment[0]}' for fragment in inner)
        inner_params = [p for fragment in inner for p in fragment[1]]
        values = '"distinct_values"'
        more = f' AND {values}."step" < {cap}'
        # Every interpolation is a quoted identifier, a clause rendered from them, or the cap
        # or the number wanted, ints of the dialect's, and the clauses' values are %s
        # placeholders. ``past`` reads the first row past the last value in index order.
        past = (
            f' FROM {source_sql}'  # nosec B608
            f' WHERE upper({column_sql}) > upper({values}."value"){inner_sql}'
            f' ORDER BY upper({column_sql}){nulls} LIMIT 1'
        )
        first_where = (
            f' FROM {source_sql} WHERE upper({column_sql}) IS NOT NULL{inner_sql}'  # nosec B608
            f' ORDER BY upper({column_sql}){nulls} LIMIT 1)'
        )
        if counting is None:
            columns = '"value","step"'
            first = f'(SELECT {column_sql},1{first_where}'
            following = (
                f'SELECT (SELECT {column_sql}{past}),{values}."step" + 1'  # nosec B608
                f' FROM {values} WHERE {values}."value" IS NOT NULL{more}'
            )
            params = [*source_params, *inner_params, *source_params, *inner_params]
        else:
            (match_sql, match_params), wanted = counting
            columns = '"value","step","found"'
            met = f'CASE WHEN {match_sql} THEN 1 ELSE 0 END'
            first = f'(SELECT {column_sql},1,{met}{first_where}'
            # The step's row is a lateral subquery under the source's alias, which its LIMIT
            # keeps from being merged into the step, so the index is probed once however many
            # times the step names the value.
            following = (
                f'SELECT {column_sql},{values}."step" + 1,{values}."found" + {met}'  # nosec B608
                f' FROM {values} CROSS JOIN LATERAL (SELECT {column_sql} AS {quoted}{past})'
                f' AS {quoted_alias}'
                f' WHERE {values}."value" IS NOT NULL{more} AND {values}."found" < {wanted}'
            )
            params = [
                *match_params,
                *source_params,
                *inner_params,
                *match_params,
                *source_params,
                *inner_params,
            ]
        return f'WITH RECURSIVE {values}({columns}) AS ({first} UNION ALL {following})', params

    def _distinct_values_stepped_or_read(
        self,
        column: tuple[str, str],
        source: Fragment,
        conditions: Fragment | None,
        match: Fragment,
        limit: int,
        nulls: str,
    ) -> Fragment:
        """Return the statement for a text column over one table with a match that is no prefix.

        `distinct_values` describes it: the stepping, capped at `_DISTINCT_VALUES_STEP_CAP`
        steps and stopping once ``limit`` of its values meet the match, then one of two
        branches, each gated by whether the cap cut the stepping off.
        """
        alias, name = column
        quoted_alias = self.quote_identifier(alias)
        column_sql = f'{quoted_alias}.{self.quote_identifier(name)}'
        cap = _DISTINCT_VALUES_STEP_CAP
        values = '"distinct_values"'
        inner = [conditions] if conditions is not None else []
        recursion, params = self._stepping(
            column, source, inner, nulls, cap=cap, counting=(match, limit)
        )
        cut_off = (
            f'EXISTS (SELECT FROM {values}'  # nosec B608
            f' WHERE {values}."step" = {cap} AND {values}."value" IS NOT NULL'
            f' AND {values}."found" < {limit})'
        )
        match_sql, match_params = match
        quoted = self.quote_identifier(name)
        # Every interpolation is a quoted identifier, a clause rendered from them or the cap,
        # and the clauses' values are %s placeholders.
        stepped = (
            f'(SELECT {column_sql} FROM (SELECT "value" AS {quoted},"step"'  # nosec B608
            f' FROM {values} WHERE "value" IS NOT NULL) AS {quoted_alias}'
            f' WHERE {match_sql} AND NOT {cut_off}'
            f' ORDER BY {quoted_alias}."step" LIMIT {limit})'
        )
        read_sql, read_params = self._distinct_rows(
            column_sql,
            source,
            conditions,
            (f'{match_sql} AND {cut_off}', match_params),
            limit=limit,
            text=True,
            declared_text=False,
            nulls=nulls,
        )
        return (
            f'{recursion} {stepped} UNION ALL ({read_sql})',
            [*params, *match_params, *read_params],
        )

    def json_first_element(self, expr_sql: str) -> str:
        """Return ``(<expr>->>0)::integer``, the first element of a ``jsonb`` list as an integer.

        ``->>`` gives the element as text, so the cast is what makes it compare with an
        integer column as a number.
        """
        return f'({expr_sql}->>0)::integer'

    def angular_separation(self, longitude_column: Fragment, target_longitude: float) -> Fragment:
        """Return ``ABS(MOD(x, 360) - 180)`` with its ``MOD`` written out in ``double precision``.

        PostgreSQL has no ``mod`` of ``double precision``, and ``numeric`` would round
        differently, so ``MOD(x, 360)`` is ``x - 360 * FLOOR(x / 360)``, where ``x`` is
        ``CAST(%s AS double precision) - <column> + 540``. For the ``x`` of longitudes in
        [0, 360], which lies in [180, 900], that is the C library's ``fmod``, which MySQL
        computes, value for value. ``x`` appears twice, so the target and the column's
        parameters are bound twice.
        """
        column_sql, column_params = longitude_column
        shifted = f'(CAST(%s AS double precision) - {column_sql} + 540)'
        return (
            f'ABS({shifted} - 360 * FLOOR({shifted} / 360) - 180)',
            [target_longitude, *column_params, target_longitude, *column_params],
        )

    def order_direction(self, descending: bool | None, *, nullable: bool = True) -> str:
        """Return the direction with NULL first in ascending order and last in descending.

        PostgreSQL sorts NULL after every value in ascending order, so ascending terms
        carry ``NULLS FIRST`` and descending ones ``NULLS LAST``. A term that cannot be
        NULL carries neither: the clause would keep an index in PostgreSQL's own NULL
        placement from giving the order.
        """
        if not nullable:
            return super().order_direction(descending)
        if descending is None:
            return ' NULLS FIRST'
        return ' DESC NULLS LAST' if descending else ' ASC NULLS FIRST'

    def delete_joined(
        self, target_sql: str, from_sql: str, where_sql: str, *, alias_sql: str | None = None
    ) -> str:
        """Return a DELETE of the target's rows whose row ids the join selects.

        ``DELETE FROM <target> WHERE <target>.ctid IN (SELECT <alias or target>.ctid FROM
        <from> WHERE <where>)``: the subquery is the join as written, so it deletes the rows
        MySQL's ``DELETE <alias or target> FROM ...`` deletes.
        """
        selected = target_sql if alias_sql is None else alias_sql
        # Every interpolation is a quoted identifier or a clause rendered from them, and
        # the clauses' values are %s placeholders.
        return (
            f'DELETE FROM {target_sql} WHERE {target_sql}.ctid IN'  # nosec B608
            f' (SELECT {selected}.ctid FROM {from_sql} WHERE {where_sql})'
        )

    def delete_limited(self, target_sql: str, where_sql: str) -> str:
        """Return a DELETE of the rows whose row ids a limited SELECT gives.

        ``DELETE FROM <target> WHERE ctid IN (SELECT ctid FROM <target> WHERE <where> LIMIT
        %s)``: PostgreSQL's DELETE takes no LIMIT.
        """
        # The interpolations are an identifier and a clause rendered from them, and the
        # clause's values are %s placeholders.
        return (
            f'DELETE FROM {target_sql} WHERE ctid IN'  # nosec B608
            f' (SELECT ctid FROM {target_sql} WHERE {where_sql} LIMIT %s)'
        )

    def replace_into(
        self,
        table_sql: str,
        quoted_columns: Sequence[str],
        source_sql: str,
        quoted_unique_key: Sequence[str],
    ) -> str:
        """Return ``INSERT ... ON CONFLICT (<key>) DO UPDATE SET <column>=EXCLUDED.<column>,...``.

        Every column outside the key takes the new row's value, as REPLACE gives it. The
        replaced row keeps the columns the statement does not write, such as an
        auto-increment id, which REPLACE would give a new value. When every column is in
        the key the statement is ``ON CONFLICT (<key>) DO NOTHING``.

        Raises:
            ValueError: If no unique key is named: PostgreSQL names the key it conflicts on.
        """
        if not quoted_unique_key:
            raise ValueError(f'Replacing rows of {table_sql} needs the unique key they replace on')
        assignments = [
            f'{name}=EXCLUDED.{name}' for name in quoted_columns if name not in quoted_unique_key
        ]
        # Every interpolation is a quoted identifier or a clause rendered from them, and
        # the source's values are %s placeholders.
        action = 'NOTHING'
        if assignments:
            action = f'UPDATE SET {SEPARATOR.join(assignments)}'  # nosec B608
        return (
            f'INSERT INTO {table_sql} ({SEPARATOR.join(quoted_columns)}) {source_sql}'
            f' ON CONFLICT ({SEPARATOR.join(quoted_unique_key)}) DO {action}'
        )

    def utc_timestamp(self) -> str:
        """Return ``date_trunc('second', statement_timestamp())``.

        ``statement_timestamp()`` is the time the statement began, as ``UTC_TIMESTAMP()``
        is, where ``now()`` would be the time the transaction began. It carries
        microseconds, which ``UTC_TIMESTAMP()`` does not, so it is cut to the second; a
        column rounding it to its own precision would otherwise store the next second as
        often as not. It is a ``timestamp with time zone``, which the application's
        ``timestamptz`` columns store as the instant it is, whatever the session's zone.
        """
        return "date_trunc('second', statement_timestamp())"
