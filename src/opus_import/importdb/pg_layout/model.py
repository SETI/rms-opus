"""A table and a view as the PostgreSQL layout reads them, in terms no database brand owns.

A `Table` describes what its values are (`Column`: a kind of value and its size, whether
it may be NULL, its default, whether the table numbers its rows in it, whether its text
is limited to ASCII, and the role its search field plays), its primary key, its other
keys (`Key`, each part a `KeyPart`) and its foreign keys (`ForeignKey`). A `View` is the
plain columns of one table under their own names. An adapter builds these from what it
reads (a table schema, a catalog); the layout rules read nothing else.

Every name is the name as the table has it: a key part, a primary key column and a
foreign key column each name one of the table's columns exactly, which the table checks.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass


class LayoutModelError(ValueError):
    """Raised when a description is not one the layout can be built from."""


class ValueKind(enum.StrEnum):
    """The kind of value a column holds."""

    INTEGER = 'integer'
    REAL = 'real'
    DECIMAL = 'decimal'
    TEXT = 'text'
    ENUM = 'enum'
    BINARY = 'binary'
    DATETIME = 'datetime'
    DATE = 'date'
    JSON = 'json'


class SearchRole(enum.StrEnum):
    """What a column's search field does with it, for a column that is one.

    ``STRING``: the field is searched by text. ``MULT``: the field's values are rows of
    the ``mult`` table, and the column holds their ids.
    """

    STRING = 'string'
    MULT = 'mult'


class ReferentialAction(enum.StrEnum):
    """What a foreign key does when the row it references is updated or deleted."""

    CASCADE = 'CASCADE'
    RESTRICT = 'RESTRICT'
    SET_NULL = 'SET NULL'
    SET_DEFAULT = 'SET DEFAULT'
    NO_ACTION = 'NO ACTION'


#: The byte widths an integer column may be declared in.
INTEGER_WIDTHS = frozenset({1, 2, 3, 4, 8})

#: The byte widths a floating-point column may be declared in.
REAL_WIDTHS = frozenset({4, 8})


@dataclass(frozen=True)
class Column:
    """One column of a table.

    Attributes:
        name: The column's name.
        kind: The kind of value it holds.
        not_null: Whether it refuses NULL.
        width: For an integer, the bytes it is declared in (one of `INTEGER_WIDTHS`); for
            a floating-point number, 4 or 8; None for any other kind.
        length: For text, the most characters a value may have, or None for no limit.
        digits: For a decimal, its precision and scale.
        fraction_digits: For a date and time, the digits of a second's fraction it keeps.
        enum_values: For an enum, the values it may hold, in their order.
        default: The value a row takes when it gives none, written as text, or None for
            no default.
        identity: Whether the table numbers its rows in it.
        ascii_only: For text, whether every value is limited to ASCII.
        search_role: The role of the search field the column is, or None when it is no
            search field (or one whose role the layout does not read).

    Raises:
        LayoutModelError: If an integer or floating-point column has no width the kind
            allows, a decimal has no digits, or an enum has no values.
    """

    name: str
    kind: ValueKind
    not_null: bool = False
    width: int | None = None
    length: int | None = None
    digits: tuple[int, int] | None = None
    fraction_digits: int = 0
    enum_values: tuple[str, ...] = ()
    default: str | None = None
    identity: bool = False
    ascii_only: bool = False
    search_role: SearchRole | None = None

    def __post_init__(self) -> None:
        """Refuse a column whose kind lacks what the layout needs to type it."""
        if self.kind is ValueKind.INTEGER and self.width not in INTEGER_WIDTHS:
            raise LayoutModelError(f'{self.name}: an integer is 1, 2, 3, 4 or 8 bytes wide')
        if self.kind is ValueKind.REAL and self.width not in REAL_WIDTHS:
            raise LayoutModelError(f'{self.name}: a floating-point number is 4 or 8 bytes wide')
        if self.kind is ValueKind.DECIMAL and self.digits is None:
            raise LayoutModelError(f'{self.name}: a decimal states its precision and scale')
        if self.kind is ValueKind.ENUM and len(self.enum_values) == 0:
            raise LayoutModelError(f'{self.name}: an enum lists its values')


@dataclass(frozen=True)
class KeyPart:
    """One column of a key.

    Attributes:
        column: The column.
        prefix: How many leading characters (bytes, for binary) are indexed, or None for
            the whole value.
        descending: Whether the part sorts in descending order.
    """

    column: str
    prefix: int | None = None
    descending: bool = False


@dataclass(frozen=True)
class Key:
    """A key other than the primary key.

    Attributes:
        unique: Whether no two rows may share its values.
        parts: Its columns, in key order.
    """

    unique: bool
    parts: tuple[KeyPart, ...]

    @property
    def columns(self) -> tuple[str, ...]:
        """The key's columns, in key order."""
        return tuple(part.column for part in self.parts)


@dataclass(frozen=True)
class ForeignKey:
    """A foreign key onto a table of the same schema.

    Attributes:
        columns: The referencing columns, in order.
        referenced_table: The table referred to.
        referenced_columns: Its columns referred to, in the same order.
        on_update: What updating a referenced row does.
        on_delete: What deleting a referenced row does.
    """

    columns: tuple[str, ...]
    referenced_table: str
    referenced_columns: tuple[str, ...]
    on_update: ReferentialAction
    on_delete: ReferentialAction


@dataclass(frozen=True)
class Table:
    """A base table.

    Attributes:
        name: The table's name.
        columns: Its columns, in order.
        primary_key: Its primary key's columns, in key order.
        keys: Its other keys, in the order they are built.
        foreign_keys: Its foreign keys, in the order they are added.

    Raises:
        LayoutModelError: If the table has no primary key, two columns of one name, or a
            key, a primary key or a foreign key naming a column it does not have.
    """

    name: str
    columns: tuple[Column, ...]
    primary_key: tuple[str, ...]
    keys: tuple[Key, ...] = ()
    foreign_keys: tuple[ForeignKey, ...] = ()

    def __post_init__(self) -> None:
        """Refuse a table whose keys name columns it lacks."""
        names = [column.name for column in self.columns]
        if len(set(names)) != len(names):
            raise LayoutModelError(f'{self.name}: two columns share a name')
        if len(self.primary_key) == 0:
            raise LayoutModelError(f'{self.name}: a table has a primary key')
        named = [
            *self.primary_key,
            *(column for key in self.keys for column in key.columns),
            *(column for foreign in self.foreign_keys for column in foreign.columns),
        ]
        missing = sorted({column for column in named if column not in names})
        if len(missing) > 0:
            raise LayoutModelError(f'{self.name}: its keys name no column {", ".join(missing)}')

    def column(self, name: str) -> Column:
        """Return a column by its exact name.

        Parameters:
            name: The column's name.

        Returns:
            The column.

        Raises:
            LayoutModelError: If the table has no column of that name.
        """
        for column in self.columns:
            if column.name == name:
                return column
        raise LayoutModelError(f'{self.name} has no column {name!r}')


@dataclass(frozen=True)
class View:
    """A view of the plain columns of one table, each under its own name.

    Attributes:
        name: The view's name.
        table: The table it reads, in the same schema.
        columns: The table's columns it lists, in order.
        security_invoker: Whether it runs with the privileges of whoever reads it.
    """

    name: str
    table: str
    columns: tuple[str, ...]
    security_invoker: bool
