"""PostgreSQL's form of each part of a step's own query that differs by brand.

`PostgreSQLQueries` implements the methods `opus_import.importdb.super.ImportDBSuper`
declares for a query a step writes itself. Its forms differ from MySQL's
(`opus_import.importdb.mysql_queries.MySQLQueries`) in these ways:

- A count of NULLs is ``COUNT(*) - COUNT(<column>)``: PostgreSQL does not sum a test.
- A number shown as text, or ``NULL``, is a ``real`` to 6 significant digits and a
  ``double precision`` with its shortest digits, through ``numeric``, which writes no
  exponent. MySQL writes the same digits, and an exponent past a range
  (`opus_import.importdb.super.ImportDBSuper.value_or_null_text`); there only the text
  differs. The text is under the collation ``"C"``, which orders a number's text as
  both brands do: punctuation, then digits, then letters.
- The null-safe equality, MySQL's ``<=>``, is ``IS NOT DISTINCT FROM``.
- A column holding one of a list of values is ``<column> = ANY(%s)``, the list bound as
  one array: a statement binds at most
  `opus_import.importdb.postgresql.connection.MAX_BOUND_PARAMETERS` parameters, which a
  placeholder per value would pass with a long list.
- Text compared without case is compared by ``upper()`` under ``"C"``. MySQL's schema
  collations ignore case; the application layout gives an ASCII column the collation
  ``"C"``, which does not, and any other text column a nondeterministic collation,
  which ``LIKE`` refuses. An ASCII column's value is ASCII and ends in no space
  (`opus_import.importdb.postgresql.writes.text_problem`), so ``upper()`` under ``"C"``
  equates, groups and orders it as MySQL's ``ascii_general_ci`` does. A free-text
  value, which may hold any character, is matched by its upper case byte by byte, so an
  accent counts where MySQL's ``utf8mb4_0900_ai_ci`` ignores it.
- An integer column's largest value is its type's in the PostgreSQL layout
  (`opus_import.importdb.pg_layout.column_types.INTEGER_LIMITS`), which is signed:
  ``mult.id`` holds up to 32,767 and ``obs_general.id`` up to 2,147,483,647.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opus_import.importdb.definition import packaged_table_definition
from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.pg_layout.column_types import INTEGER_LIMITS
from opus_import.importdb.pg_layout.model import LayoutModelError
from opus_import.importdb.pg_layout.schema_files import described_table_layout
from opus_import.importdb.postgresql.sessions import PostgreSQLSessions

if TYPE_CHECKING:
    from collections.abc import Sequence

#: The ``COLLATE`` clause text compared byte by byte takes.
_BYTEWISE = 'COLLATE "C"'

#: The text of a floating-point ``field_type``, without an exponent: a ``real4``'s 6
#: significant digits, which its cast to ``numeric`` keeps, and a ``real8``'s shortest
#: text. MySQL writes the same digits, with an exponent for the largest and smallest
#: values.
_NUMBER_TEXT = {
    'real4': 'CAST(CAST({} AS numeric) AS text)',
    'real8': 'CAST(CAST(CAST({} AS text) AS numeric) AS text)',
}


class PostgreSQLQueries(PostgreSQLSessions):
    """PostgreSQL's forms of the parts of a step's own query that differ by brand."""

    def _null_count(self, column: str) -> str:
        """Return ``COUNT(*) - COUNT(<column>)``: the rows less those with a value.

        Parameters:
            column: The column, quoted.

        Returns:
            The aggregate, 0 rather than NULL when no row is selected.
        """
        return f'COUNT(*) - COUNT({column})'

    def value_or_null_text(self, column: str, field_type: str) -> str:
        """Return the number's text, or ``NULL``, under ``"C"``.

        A ``real4`` is cast to ``numeric``, which takes 6 significant digits of it; a
        ``real8``'s shortest text is read as ``numeric``; ``numeric``'s text has no
        exponent. Any other type is cast to text as it is.

        Parameters:
            column: The column, quoted.
            field_type: Its type as its table schema names it.

        Returns:
            ``COALESCE(<text>, 'NULL') COLLATE "C"``.
        """
        text = _NUMBER_TEXT.get(field_type, 'CAST({} AS text)').format(column)
        return f"COALESCE({text}, 'NULL') {_BYTEWISE}"

    def null_safe_equal(self, column: str) -> str:
        """Return ``<column> IS NOT DISTINCT FROM %s``.

        Parameters:
            column: The column, quoted.

        Returns:
            The condition.
        """
        return f'{column} IS NOT DISTINCT FROM %s'

    def in_values_condition(self, column: str, values: Sequence[Any]) -> tuple[str, list[Any]]:
        """Return ``<column> = ANY(%s)``, its one parameter the list of values as an array.

        Parameters:
            column: The column, quoted.
            values: The values; at least one.

        Returns:
            The condition, and its one parameter.
        """
        return f'{column} = ANY(%s)', [list(values)]

    def like_ignoring_case(self, column: str) -> str:
        """Return ``upper(<column>) COLLATE "C" LIKE upper(%s)``.

        ``upper()`` leaves a backslash, ``%`` and ``_`` as they are, so the pattern's
        escapes keep their meaning.

        Parameters:
            column: The column, quoted.

        Returns:
            The condition.
        """
        return f'upper({column}) {_BYTEWISE} LIKE upper(%s)'

    def folded_text(self, column: str) -> str:
        """Return ``upper(<column>) COLLATE "C"``.

        Parameters:
            column: The column, quoted.

        Returns:
            The expression.
        """
        return f'upper({column}) {_BYTEWISE}'

    def repeated_values_query(self, column: str, source: str, condition: str) -> str:
        """Return the query grouping by the column's upper case, naming each group's least text.

        Parameters:
            column: The column, quoted and unqualified.
            source: The table, quoted, and its alias, if any.
            condition: The WHERE clause.

        Returns:
            ``SELECT MIN(<column>) AS <column> FROM <source> WHERE <condition> GROUP BY
            upper(<column>) COLLATE "C" HAVING COUNT(*) > 1``.
        """
        # Every part is the caller's quoted identifiers and placeholders.
        return (
            f'SELECT MIN({column}) AS {column} FROM {source} '  # nosec B608
            f'WHERE {condition} GROUP BY {self.folded_text(column)} HAVING COUNT(*) > 1'
        )

    def largest_integer(self, table_name: str, column_name: str) -> int:
        """Return the largest value of the column's type in the PostgreSQL layout.

        Parameters:
            table_name: A table whose schema the package ships.
            column_name: One of its integer columns.

        Returns:
            The largest value.

        Raises:
            ImportDBError: If no schema is packaged for the table, or it has no integer
                column of that name.
        """
        definition = packaged_table_definition(table_name)
        limit = None
        if definition is not None:
            try:
                column = described_table_layout(definition).column(column_name)
            except LayoutModelError:
                column = None
            if column is not None:
                limit = INTEGER_LIMITS.get(column.type)
        if limit is None:
            raise ImportDBError(
                f'No packaged schema gives "{table_name}" an integer column "{column_name}"'
            )
        return limit
