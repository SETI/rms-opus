"""The text profile as a load reads it: each column's order class and nullability.

``profile`` measures the profile and writes it (`benchmarks.brand_copy._profile`); a
PostgreSQL load and ``verify`` read it back with `TextProfile`. In the layout of one text
collation, the columns it classes `ColumnOrder.UPPER` are the ones whose indexes get an
``upper()`` twin (`benchmarks.brand_copy._pg_layout.copy_layout`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


class ColumnOrder(StrEnum):
    """How a column's MySQL order compares with its order under ``COLLATE "C"``."""

    #: Neither text nor an enum: numbers and times order the same on both servers.
    NOT_TEXT = 'not_text'
    #: An ``enum``. The copy declares the members in MySQL's order, so both servers sort
    #: it by member position.
    ENUM = 'enum'
    #: The byte order of the stored values is MySQL's order.
    BYTES = 'bytes'
    #: The byte order of the stored values upper-cased is MySQL's order.
    UPPER = 'upper'
    #: Neither order is MySQL's (``utf8mb4_0900_ai_ci``, or JSON).
    DIFFERS = 'differs'
    #: A text column that held no value to measure.
    UNMEASURED = 'unmeasured'


@dataclass(frozen=True)
class ColumnProfile:
    """One column's order class and whether it can hold NULL.

    Attributes:
        order: Its order class.
        nullable: Whether it can be NULL.
    """

    order: ColumnOrder
    nullable: bool


@dataclass(frozen=True)
class TextProfile:
    """For every column of every table and view, its order class and nullability.

    The JSON form is::

        {"schema": NAME,
         "tables": {TABLE: {COLUMN: {"order": ORDER, "nullable": true|false}}}}

    with ORDER a `ColumnOrder` value. Every column of a table is listed, text or not.
    Table names match exactly; column names match without regard to case, as MySQL's
    do.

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
