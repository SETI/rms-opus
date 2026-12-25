"""The text profile: how each column's sort order is reproduced on PostgreSQL."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


class ColumnOrder(StrEnum):
    """How a column's ``ORDER BY`` is reproduced on PostgreSQL under ``COLLATE "C"``."""

    #: Neither text nor an enum: numbers and times order the same on both servers.
    NOT_TEXT = 'not_text'
    #: An ``enum``. Both servers sort it by member position, the copy declaring the
    #: members in MySQL's order, so the key is left. MySQL compares it by its string in
    #: ``MIN``, ``MAX``, ``<``, ``<=``, ``>``, ``>=`` and ``BETWEEN``, and PostgreSQL by
    #: position, so a statement using it so is refused.
    ENUM = 'enum'
    #: Byte order equals MySQL's order for the stored values; the key is left.
    BYTES = 'bytes'
    #: ``upper(column)`` equals MySQL's order for the stored values.
    UPPER = 'upper'
    #: Nothing reproduces MySQL's order (``utf8mb4_0900_ai_ci``, or JSON); the key is
    #: left and the statement is flagged.
    DIFFERS = 'differs'
    #: A text column that held no value to measure; the key is left and the statement
    #: is flagged.
    UNMEASURED = 'unmeasured'


@dataclass(frozen=True)
class ColumnProfile:
    """One column's sort order and whether it can hold NULL.

    Attributes:
        order: How its order is reproduced.
        nullable: Whether it can be NULL: in its table, or, for a column a statement
            reads, also through an outer join or an expression.
    """

    order: ColumnOrder
    nullable: bool


@dataclass(frozen=True)
class TextProfile:
    """For every column of every table and view, its sort order and nullability.

    The JSON form is::

        {"schema": NAME,
         "tables": {TABLE: {COLUMN: {"order": ORDER, "nullable": true|false}}}}

    with ORDER a `ColumnOrder` value. Every column of a table is listed, text or not,
    so a sort key on a column the profile does not list is refused rather than guessed.
    Table names match exactly; column names match without regard to case, as MySQL's
    do. Nullability decides whether a sort key needs ``NULLS FIRST`` or ``NULLS LAST``:
    on a column that cannot be NULL the clause changes nothing but would stop
    PostgreSQL from reading the order off an index declared without it.

    Attributes:
        schema: The MySQL schema the rows came from; the PostgreSQL schema has its name.
        tables: For each table, each column's lower-cased name and its profile.
    """

    schema: str
    tables: dict[str, dict[str, ColumnProfile]] = field(default_factory=dict)

    @classmethod
    def from_json(cls, text: str) -> TextProfile:
        """Read a profile from its JSON form.

        Parameters:
            text: The JSON.

        Returns:
            The profile.

        Raises:
            ValueError: The JSON lacks a non-empty schema name or the tables mapping, or
                a column's entry is not an object with a `ColumnOrder` value as
                ``order`` and a boolean as ``nullable``; the message names the column.
        """
        data = json.loads(text)
        if not isinstance(data, dict) or not isinstance(data.get('schema'), str):
            raise ValueError('text profile: "schema" must be a string')
        if data['schema'] == '' or not isinstance(data.get('tables'), dict):
            raise ValueError('text profile: needs a non-empty "schema" and a "tables" object')
        valid = {order.value for order in ColumnOrder}
        tables: dict[str, dict[str, ColumnProfile]] = {}
        for table, columns in data['tables'].items():
            if not isinstance(columns, dict):
                raise ValueError(f'text profile: table {table!r} must be an object')
            tables[table] = {}
            for column, entry in columns.items():
                if not (
                    isinstance(entry, dict)
                    and isinstance(entry.get('order'), str)
                    and entry['order'] in valid
                    and isinstance(entry.get('nullable'), bool)
                ):
                    raise ValueError(f'text profile: bad entry for {table}.{column}: {entry!r}')
                tables[table][column.lower()] = ColumnProfile(
                    ColumnOrder(entry['order']), entry['nullable']
                )
        return cls(schema=data['schema'], tables=tables)

    @classmethod
    def load(cls, path: Path) -> TextProfile:
        """Read a profile from a JSON file (`from_json`).

        Parameters:
            path: The file.

        Returns:
            The profile.
        """
        return cls.from_json(path.read_text(encoding='utf-8'))

    def column(self, table: str, column: str) -> ColumnProfile | None:
        """Return a column's profile, or None when the profile does not list it.

        Parameters:
            table: The table's exact name.
            column: The column's name, in any case.

        Returns:
            The column's profile, or None.
        """
        if table not in self.tables:
            return None
        return self.tables[table].get(column.lower())


def quote_identifier(name: str) -> str:
    """Render an identifier for PostgreSQL: double-quoted, in its exact case.

    Parameters:
        name: The identifier.

    Returns:
        The quoted identifier, with any ``"`` in it doubled.
    """
    return '"' + name.replace('"', '""') + '"'


def session_settings(schema: str) -> tuple[str, ...]:
    """Return the statements a PostgreSQL session runs before any translated statement.

    The search path selects the schema that holds the copied tables under the MySQL
    schema's name, so a statement that names its tables without a schema finds them.
    String literals are rendered for ``standard_conforming_strings``. The time zone is
    UTC, the zone in which the MySQL side stores its ``datetime`` values and in which a
    captured ``datetime`` literal is written.

    Parameters:
        schema: The schema's name.

    Returns:
        The statements, in order.
    """
    return (
        f'SET search_path TO {quote_identifier(schema)}',
        'SET standard_conforming_strings TO on',
        "SET TIME ZONE 'UTC'",
    )
