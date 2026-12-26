"""What the PostgreSQL brand reads of the schema's tables from the server's catalog.

`PostgreSQLCatalog` answers the catalog's reads: the names of the schema's base tables,
a table's columns in the shape a packaged table schema has, and what ``obs_general`` is.
The names and ``obs_general``'s kind come from ``information_schema``, on both brands; the
columns from ``pg_catalog``, which tells an enum from another type a schema did not
define and gives a column's default as an expression.

A column's PostgreSQL type maps back to the ``field_type`` the PostgreSQL layout
(`opus_import.importdb.pg_layout.column_types`) gives that type: an integer the signed
``field_type`` of the widest width the layout types it from, a floating-point number by
its width, text with a largest length ``varchar<length>``, other text ``text``, JSON
``json``, binary ``binary32``, a date and time ``datetime``, and an enum ``enum``. A
schema's unsigned, flag and mult-index types therefore read back as signed integers of
their width, and a mult field's text column as the integer type of ``mult.id`` that the
layout gives it. Every column is in the database's one character set, so none carries a
``field_charset``.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from opus_import import generations
from opus_import.importdb.pg_layout.column_types import INTEGER_TYPE_BY_WIDTH, REAL_TYPE_BY_WIDTH
from opus_import.importdb.postgresql.connection import PostgreSQLConnection

if TYPE_CHECKING:
    from opus_import.importdb.super import SchemaColumn

#: The query `PostgreSQLCatalog._read_table_names` sends: the schema's base tables.
TABLE_NAMES_QUERY = (
    'SELECT table_name FROM information_schema.tables '
    "WHERE table_type = 'BASE TABLE' AND table_schema = %s"
)

#: The query `PostgreSQLCatalog._obs_general_type` sends: what a name is in the schema.
TABLE_TYPE_QUERY = (
    'SELECT table_type FROM information_schema.tables WHERE table_schema = %s AND table_name = %s'
)

#: The query `PostgreSQLCatalog._read_columns` sends: each column of a table or view of
#: the schema, in order, with its default's expression, its nullability, its type with
#: its modifier, and its type's kind (``e`` for an enum).
COLUMNS_QUERY = (
    'SELECT a.attname, pg_get_expr(d.adbin, d.adrelid), a.attnotnull, '
    'format_type(a.atttypid, a.atttypmod), t.typtype '
    'FROM pg_attribute AS a '
    'JOIN pg_class AS c ON c.oid = a.attrelid '
    'JOIN pg_namespace AS n ON n.oid = c.relnamespace '
    'JOIN pg_type AS t ON t.oid = a.atttypid '
    'LEFT JOIN pg_attrdef AS d ON d.adrelid = a.attrelid AND d.adnum = a.attnum '
    "WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('r', 'p', 'v') "
    'AND a.attnum > 0 AND NOT a.attisdropped '
    'ORDER BY a.attnum'
)

#: ``pg_type.typtype`` of an enum type.
_ENUM_TYPTYPE = 'e'

#: The ``field_type`` each PostgreSQL type the layout gives maps back to, but text with a
#: largest length and a date and time, whose types carry a modifier. Of the widths the
#: layout gives one integer type, the widest names it.
_FIELD_TYPES: dict[str, str] = {
    **{pg_type: f'int{width}' for width, pg_type in sorted(INTEGER_TYPE_BY_WIDTH.items())},
    **{pg_type: f'real{width}' for width, pg_type in REAL_TYPE_BY_WIDTH.items()},
    'text': 'text',
    'jsonb': 'json',
    'bytea': 'binary32',
}

#: Text with a largest length, as ``format_type`` writes it; the group is the length.
_VARCHAR_TYPE = re.compile(r'character varying\(([1-9][0-9]*)\)')

#: A date and time, with or without a zone and fraction digits, as ``format_type``
#: writes it.
_DATETIME_TYPE = re.compile(r'timestamp(\([0-6]\))? with(out)? time zone')

#: A default that is a literal cast to the column's type, as ``pg_get_expr`` writes a
#: string, an enum label, a negative number or a date; the group is the literal's text,
#: each quote in it doubled.
_CAST_LITERAL = re.compile(r"'((?:[^']|'')*)'::[^']+")

#: A null default, bare or cast to the column's type.
_NULL_DEFAULT = re.compile(r'NULL(::.+)?')


def field_type(pg_type: str, typtype: str) -> str:
    """Return the ``field_type`` a column of a PostgreSQL type maps back to.

    Parameters:
        pg_type: The type with its modifier, as ``format_type`` writes it, such as
            ``character varying(40)`` or ``smallint``.
        typtype: ``pg_type.typtype`` of the type: ``e`` for an enum.

    Returns:
        The ``field_type`` (see the module's description).

    Raises:
        NotImplementedError: If no ``field_type`` maps to the type.
    """
    if typtype == _ENUM_TYPTYPE:
        return 'enum'
    varchar = _VARCHAR_TYPE.fullmatch(pg_type)
    if varchar is not None:
        return f'varchar{varchar[1]}'
    if _DATETIME_TYPE.fullmatch(pg_type) is not None:
        return 'datetime'
    if pg_type in _FIELD_TYPES:
        return _FIELD_TYPES[pg_type]
    raise NotImplementedError(pg_type)


def default_value(expression: str | None) -> str | None:
    """Return a column's default as MySQL's catalog gives it, from PostgreSQL's expression.

    Parameters:
        expression: The default as ``pg_get_expr`` writes it, or None for none.

    Returns:
        None for no default or a null one; a literal cast to the column's type as the
        literal's text, each doubled quote made one; any other expression, such as a
        number, as it is written.
    """
    if expression is None or _NULL_DEFAULT.fullmatch(expression) is not None:
        return None
    literal = _CAST_LITERAL.fullmatch(expression)
    if literal is not None:
        return literal[1].replace("''", "'")
    return expression


class PostgreSQLCatalog(PostgreSQLConnection):
    """The schema's tables as the PostgreSQL brand reads them from the server's catalog."""

    def _read_table_names(self) -> list[str]:
        """Return the names of the schema's base tables, from ``information_schema``.

        Returns:
            The names, in whatever order the server returns them; views are not tables
            here.

        Raises:
            ImportDBError: If the server rejects the query.
        """
        rows = self._execute_and_fetchall(TABLE_NAMES_QUERY, 'table_names', [self.db_schema])
        return [str(row[0]) for row in rows]

    def _read_columns(self, table_name: str) -> list[SchemaColumn]:
        """Return a table's columns from ``pg_catalog``.

        Parameters:
            table_name: The table; ``obs_general`` is read as ``obs_general_rows``
                (`opus_import.generations.physical_table_name`).

        Returns:
            One dictionary per column, in the table's column order, each carrying
            ``field_name``, ``field_default`` (`default_value`), ``field_notnull`` and the
            ``field_type`` the column's type maps back to (`field_type`). A table the
            schema does not have produces no columns.

        Raises:
            ImportDBError: If the server rejects the query.
            NotImplementedError: If a column has a type no ``field_type`` maps to.
        """
        rows = self._execute_and_fetchall(
            COLUMNS_QUERY,
            'table_info',
            [self.db_schema, generations.physical_table_name(table_name)],
        )
        return [
            {
                'field_name': name,
                'field_default': default_value(default),
                'field_notnull': bool(not_null),
                'field_type': field_type(pg_type, typtype),
            }
            for name, default, not_null, pg_type, typtype in rows
        ]

    def _obs_general_type(self) -> str | None:
        """Return what ``obs_general`` is: ``VIEW``, ``BASE TABLE``, or None when absent.

        Raises:
            ImportDBError: If the server rejects the query.
        """
        rows = self._execute_and_fetchall(
            TABLE_TYPE_QUERY, 'obs_general_type', [self.db_schema, generations.OBS_GENERAL_VIEW]
        )
        return None if not rows else str(rows[0][0])
