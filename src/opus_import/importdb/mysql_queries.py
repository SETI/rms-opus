"""MySQL's form of each part of a step's own query that differs by brand.

`MySQLQueries` is the base of `opus_import.importdb.mysql.ImportDBMySQL`. It implements
the methods `opus_import.importdb.super.ImportDBSuper` declares for a query a step writes
itself (`opus_import.importdb.super.ImportDBSuper.count_nulls` and those after it): MySQL
compares text in the schema's case-insensitive collations, sums a test as a number, and
types every integer column by its ``field_type``'s width, signed or not.
"""

from __future__ import annotations

import re

from opus_import.importdb.definition import packaged_table_definition
from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.super import ImportDBSuper

#: An integer ``field_type``: ``u`` for unsigned, then ``int`` and its width in bytes.
_INTEGER_FIELD_TYPE = re.compile(r'(u?)int([1-48])')

#: The ``field_type`` of a column holding a ``mult`` row's id, and its width in bytes,
#: unsigned (`opus_import.importdb.mysql.MYSQL_FIELD_TYPE_SQL`).
_MULT_ID_FIELD_TYPES = {'mult_idx': 2, 'flag_yesno': 2, 'flag_onoff': 2}


def integer_field_type_limit(field_type: str) -> int | None:
    """Return the largest value MySQL stores in a column of a ``field_type``.

    Parameters:
        field_type: The type as a table schema names it, such as ``uint4``.

    Returns:
        The largest value of the type's width, signed or not; None for a type that is
        no integer.
    """
    if field_type in _MULT_ID_FIELD_TYPES:
        return (1 << 8 * _MULT_ID_FIELD_TYPES[field_type]) - 1
    match = _INTEGER_FIELD_TYPE.fullmatch(field_type)
    if match is None:
        return None
    bits = 8 * int(match.group(2))
    return (1 << bits) - 1 if match.group(1) else (1 << bits - 1) - 1


class MySQLQueries(ImportDBSuper):
    """MySQL's forms of the parts of a step's own query that differ by brand.

    Each form depends on nothing of a connection, so each is a static method.
    """

    @staticmethod
    def _null_count(column: str) -> str:
        """Return ``SUM(<column> IS NULL)``, the test summed as 1 or 0.

        Parameters:
            column: The column, quoted.

        Returns:
            The aggregate.
        """
        return f'SUM({column} IS NULL)'

    @staticmethod
    def value_or_null_text(column: str, field_type: str) -> str:
        """Return ``IFNULL(<column>, 'NULL')``, which the text makes text.

        Parameters:
            column: The column, quoted.
            field_type: Its type, which the server already knows.

        Returns:
            The expression.
        """
        return f"IFNULL({column}, 'NULL')"

    @staticmethod
    def null_safe_equal(column: str) -> str:
        """Return ``<column> <=> %s``.

        Parameters:
            column: The column, quoted.

        Returns:
            The condition.
        """
        return f'{column} <=> %s'

    @staticmethod
    def like_ignoring_case(column: str) -> str:
        """Return ``<column> LIKE %s``, whose collation ignores case.

        Parameters:
            column: The column, quoted.

        Returns:
            The condition.
        """
        return f'{column} LIKE %s'

    @staticmethod
    def folded_text(column: str) -> str:
        """Return the column as it is: its collation ignores case.

        Parameters:
            column: The column, quoted.

        Returns:
            The column.
        """
        return column

    @staticmethod
    def repeated_values_query(column: str, source: str, condition: str) -> str:
        """Return the query grouping by the column, whose collation ignores case.

        Parameters:
            column: The column, quoted and unqualified.
            source: The table, quoted, and its alias, if any.
            condition: The WHERE clause.

        Returns:
            ``SELECT <column> FROM <source> WHERE <condition> GROUP BY <column> HAVING
            COUNT(*) > 1``.
        """
        # Every part is the caller's quoted identifiers and placeholders.
        return (
            f'SELECT {column} FROM {source} WHERE {condition} '  # nosec B608
            f'GROUP BY {column} HAVING COUNT(*) > 1'
        )

    @staticmethod
    def largest_integer(table_name: str, column_name: str) -> int:
        """Return the largest value of the column's ``field_type`` (`integer_field_type_limit`).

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
        column = None if definition is None else definition.column(column_name)
        limit = None if column is None else integer_field_type_limit(column.field_type)
        if limit is None:
            raise ImportDBError(
                f'No packaged schema gives "{table_name}" an integer column "{column_name}"'
            )
        return limit
