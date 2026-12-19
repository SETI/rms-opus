"""The PostgreSQL layout a description gives: every column, index, constraint and view.

`table_layout` applies the rules to one `opus_import.importdb.pg_layout.model.Table`:
each column's type, collation, class and default
(`opus_import.importdb.pg_layout.column_types`), the generated names
(`opus_import.importdb.pg_layout.names`), and the indexes. Every key is an index; one
over an ``upper()`` column is twinned: for each key holding a column of the twinned set
(the ``c_upper`` columns in the application layout), the primary key first, a plain
index on the same parts with each such column read as ``upper()`` of it. A part on a
nullable column puts NULLs where MySQL's order does, first ascending and last
descending; a prefix part reads ``left()`` of text or the leading bytes of binary.

`schema_layout` lays out every table and view of a schema at once, giving each mult
field's text column the type of ``mult.id``, and refuses two objects of one name.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from opus_import.importdb.pg_layout.column_types import (
    APPLICATION_STYLE,
    APPLICATION_TEXT_COLLATION,
    C_COLLATION,
    MULT_ID_COLUMN,
    MULT_TABLE,
    Collation,
    ColumnClass,
    TextStyle,
    base_type,
    column_class,
    default_literal,
    integer_type,
)
from opus_import.importdb.pg_layout.model import (
    KeyPart,
    LayoutModelError,
    ReferentialAction,
    ValueKind,
)
from opus_import.importdb.pg_layout.names import (
    foreign_key_name,
    index_parts,
    pg_name,
    primary_key_parts,
    quote_identifier,
    sequence_name,
    upper_twin_parts,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from opus_import.importdb.pg_layout.model import Column, Table, View


@dataclass(frozen=True)
class ColumnLayout:
    """One column as the layout creates it.

    Attributes:
        name: The column's name.
        type: Its type, without a collation; for an enum, the name of its enum type,
            which a statement qualifies by the schema.
        enum_values: For an enum, its type's values in order; empty otherwise.
        collation: The collation of a text column; None for any other.
        column_class: Its class in the application layout, or None.
        not_null: Whether it refuses NULL.
        default: The literal its ``DEFAULT`` clause writes, or None.
        identity_sequence: For an identity column, the name of its sequence; None
            otherwise.
    """

    name: str
    type: str
    enum_values: tuple[str, ...] = ()
    collation: Collation | None = None
    column_class: ColumnClass | None = None
    not_null: bool = False
    default: str | None = None
    identity_sequence: str | None = None


@dataclass(frozen=True)
class IndexPart:
    """What one position of an index reads.

    Attributes:
        column: The column.
        prefix: How many leading characters (bytes, for binary) are read, or None.
        binary: Whether the column is binary, whose prefix is counted in bytes.
        upper: Whether ``upper()`` of the value is read.
        descending: Whether the position sorts descending.
        nullable: Whether the column may hold NULL.
    """

    column: str
    prefix: int | None = None
    binary: bool = False
    upper: bool = False
    descending: bool = False
    nullable: bool = False

    def expression(self) -> str:
        """Return what the position indexes.

        Returns:
            The quoted column; for a prefix, ``left()`` of text or ``substring()`` of
            binary; for an ``upper()`` position, ``upper()`` of either.
        """
        expression = quote_identifier(self.column)
        if self.prefix is not None:
            if self.binary:
                expression = f'substring({expression} from 1 for {self.prefix})'
            else:
                expression = f'left({expression}, {self.prefix})'
        if self.upper:
            expression = f'upper({expression})'
        return expression

    def definition(self) -> str:
        """Return the position as ``CREATE INDEX`` writes it.

        Returns:
            The expression, parenthesized when it is not the bare column, then ``ASC``
            or ``DESC``, then for a nullable column ``NULLS FIRST`` ascending or ``NULLS
            LAST`` descending. A column that cannot be NULL keeps the default, since
            PostgreSQL reads an explicit ``NULLS FIRST`` order off an index declared so
            only.
        """
        expression = self.expression()
        if expression != quote_identifier(self.column):
            expression = f'({expression})'
        expression += ' DESC' if self.descending else ' ASC'
        if self.nullable:
            expression += ' NULLS LAST' if self.descending else ' NULLS FIRST'
        return expression


@dataclass(frozen=True)
class IndexLayout:
    """One index.

    Attributes:
        name: Its name.
        unique: Whether it enforces uniqueness.
        parts: What each position reads, in order.
        twin_of: For an ``upper()`` twin, the name of the index it twins (the primary
            key's for the primary key's twin); None otherwise.
    """

    name: str
    unique: bool
    parts: tuple[IndexPart, ...]
    twin_of: str | None = None


@dataclass(frozen=True)
class ForeignKeyLayout:
    """One foreign key.

    Attributes:
        name: Its constraint's name.
        columns: The referencing columns, in order.
        referenced_table: The table referred to.
        referenced_columns: Its columns referred to, in order.
        on_update: What updating a referenced row does.
        on_delete: What deleting a referenced row does.
    """

    name: str
    columns: tuple[str, ...]
    referenced_table: str
    referenced_columns: tuple[str, ...]
    on_update: ReferentialAction
    on_delete: ReferentialAction


@dataclass(frozen=True)
class TableLayout:
    """One table as the layout creates it.

    Attributes:
        name: The table's name.
        columns: Its columns, in order.
        primary_key_name: The name of its primary key's constraint and index.
        primary_key: The primary key's columns, in key order.
        indexes: An index per key, in the description's key order.
        upper_twins: The ``upper()`` twins, the primary key's first, then the keys' in
            their order.
        foreign_keys: Its foreign keys, in the description's order.
    """

    name: str
    columns: tuple[ColumnLayout, ...]
    primary_key_name: str
    primary_key: tuple[str, ...]
    indexes: tuple[IndexLayout, ...] = ()
    upper_twins: tuple[IndexLayout, ...] = ()
    foreign_keys: tuple[ForeignKeyLayout, ...] = ()

    def column(self, name: str) -> ColumnLayout:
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

    @property
    def identity(self) -> ColumnLayout | None:
        """The table's identity column, or None."""
        return next((c for c in self.columns if c.identity_sequence is not None), None)


@dataclass(frozen=True)
class ViewLayout:
    """One view of the plain columns of one table.

    Attributes:
        name: The view's name.
        table: The table it reads.
        columns: The columns it lists, each under its own name, in order.
        security_invoker: Whether it runs with the privileges of whoever reads it.
    """

    name: str
    table: str
    columns: tuple[str, ...]
    security_invoker: bool


@dataclass(frozen=True)
class SchemaLayout:
    """Every table and view of a schema as the layout creates them.

    Attributes:
        tables: The tables, in the description's order.
        views: The views, in the description's order.
    """

    tables: tuple[TableLayout, ...]
    views: tuple[ViewLayout, ...] = ()

    def table(self, name: str) -> TableLayout:
        """Return a table by its exact name.

        Parameters:
            name: The table's name.

        Returns:
            The table.

        Raises:
            LayoutModelError: If there is no such table.
        """
        for table in self.tables:
            if table.name == name:
                return table
        raise LayoutModelError(f'the layout has no table {name!r}')


def _column_layout(
    table: Table, column: Column, *, style: TextStyle, mult_id_type: str | None
) -> ColumnLayout:
    """Lay out one column (`table_layout`)."""
    found = column_class(column) if style.classed else None
    if found is ColumnClass.MULT_ID:
        if mult_id_type is None:
            raise LayoutModelError(
                f'{table.name}.{column.name} holds mult ids, and no {MULT_TABLE} table gives '
                'their type'
            )
        column_type = mult_id_type
    else:
        column_type = base_type(table.name, column, zoned=found is ColumnClass.TIMESTAMPTZ)
    collation: Collation | None = None
    if found is ColumnClass.C_UPPER:
        collation = C_COLLATION
    elif found is ColumnClass.ICU_LEVEL1:
        collation = APPLICATION_TEXT_COLLATION
    elif column.kind is ValueKind.TEXT and style.collation is not None:
        collation = style.collation
    return ColumnLayout(
        name=column.name,
        type=column_type,
        enum_values=column.enum_values,
        collation=collation,
        column_class=found,
        not_null=column.not_null,
        default=default_literal(table.name, column),
        identity_sequence=sequence_name(table.name, column.name) if column.identity else None,
    )


def _parts(
    table: Table, parts: Sequence[KeyPart], upper_columns: frozenset[str]
) -> tuple[IndexPart, ...]:
    """Return what each position of a key's index reads."""
    return tuple(
        IndexPart(
            column=part.column,
            prefix=part.prefix,
            binary=table.column(part.column).kind is ValueKind.BINARY,
            upper=part.column in upper_columns,
            descending=part.descending,
            nullable=not table.column(part.column).not_null,
        )
        for part in parts
    )


def table_layout(
    table: Table,
    *,
    style: TextStyle = APPLICATION_STYLE,
    mult_id_type: str | None = None,
    upper_columns: frozenset[str] | None = None,
) -> TableLayout:
    """Lay out one table.

    Parameters:
        table: The table's description.
        style: How text and times are typed (`TextStyle`).
        mult_id_type: The type of ``mult.id``, which a mult field's text column takes in
            the application layout; None where there is none.
        upper_columns: The columns whose indexes are twinned on ``upper()``; None for the
            style's own (the ``c_upper`` columns, or none with one collation).

    Returns:
        The table's layout.

    Raises:
        LayoutModelError: If a mult field's text column has no ``mult_id_type`` to take,
            or a default has no rule (`opus_import.importdb.pg_layout.column_types.
            default_literal`).
    """
    columns = tuple(
        _column_layout(table, column, style=style, mult_id_type=mult_id_type)
        for column in table.columns
    )
    if upper_columns is None:
        upper_columns = frozenset(
            column.name for column in columns if column.column_class is ColumnClass.C_UPPER
        )
    primary_parts = tuple(KeyPart(name) for name in table.primary_key)
    primary_name = pg_name(*primary_key_parts(table.name))
    indexes = []
    twins = []
    primary_twin = _parts(table, primary_parts, upper_columns)
    if any(part.upper for part in primary_twin):
        name = pg_name(*upper_twin_parts(primary_key_parts(table.name)))
        twins.append(IndexLayout(name, False, primary_twin, twin_of=primary_name))
    for key in table.keys:
        parts = index_parts(table.name, key.columns, unique=key.unique)
        index = IndexLayout(pg_name(*parts), key.unique, _parts(table, key.parts, frozenset()))
        indexes.append(index)
        twin = _parts(table, key.parts, upper_columns)
        if any(part.upper for part in twin):
            twins.append(
                IndexLayout(pg_name(*upper_twin_parts(parts)), False, twin, twin_of=index.name)
            )
    foreign_keys = tuple(
        ForeignKeyLayout(
            name=foreign_key_name(table.name, foreign.columns),
            columns=foreign.columns,
            referenced_table=foreign.referenced_table,
            referenced_columns=foreign.referenced_columns,
            on_update=foreign.on_update,
            on_delete=foreign.on_delete,
        )
        for foreign in table.foreign_keys
    )
    return TableLayout(
        name=table.name,
        columns=columns,
        primary_key_name=primary_name,
        primary_key=table.primary_key,
        indexes=tuple(indexes),
        upper_twins=tuple(twins),
        foreign_keys=foreign_keys,
    )


def view_layout(view: View) -> ViewLayout:
    """Lay out one view.

    Parameters:
        view: The view's description.

    Returns:
        The view's layout.
    """
    return ViewLayout(view.name, view.table, view.columns, view.security_invoker)


def mult_id_type(tables: Sequence[Table]) -> str | None:
    """Return the type a mult field's text column takes: that of ``mult.id``.

    Parameters:
        tables: The schema's tables.

    Returns:
        The integer type the layout gives ``mult.id``, or None when there is no ``mult``
        table.
    """
    mult = next((table for table in tables if table.name == MULT_TABLE), None)
    if mult is None:
        return None
    return integer_type(mult.name, mult.column(MULT_ID_COLUMN))


def _relation_names(table: TableLayout) -> list[str]:
    """Return the names a table puts in its schema's namespace of relations."""
    names = [table.name, table.primary_key_name]
    names += [index.name for index in (*table.indexes, *table.upper_twins)]
    names += [c.identity_sequence for c in table.columns if c.identity_sequence is not None]
    return names


def _type_names(table: TableLayout) -> list[str]:
    """Return the names a table puts in its schema's namespace of types."""
    return [table.name, *(column.type for column in table.columns if column.enum_values)]


def _duplicates(names: Sequence[str]) -> list[str]:
    """Return the names given more than once, sorted."""
    seen: set[str] = set()
    repeated: set[str] = set()
    for name in names:
        (repeated if name in seen else seen).add(name)
    return sorted(repeated)


def schema_layout(
    tables: Sequence[Table],
    views: Sequence[View] = (),
    *,
    style: TextStyle = APPLICATION_STYLE,
    upper_columns: Mapping[str, frozenset[str]] | None = None,
) -> SchemaLayout:
    """Lay out every table and view of a schema.

    Parameters:
        tables: The tables' descriptions.
        views: The views' descriptions.
        style: How text and times are typed.
        upper_columns: For each table, by name, the columns whose indexes are twinned;
            None for the style's own in every table, and a table not named twins none.

    Returns:
        The schema's layout, the tables and views in the order given.

    Raises:
        LayoutModelError: As `table_layout` raises it, or if two tables, views, indexes
            or sequences, or two types (an enum type and a table's row type), share a
            name, naming them.
    """
    mult_type = mult_id_type(tables)
    laid_out = tuple(
        table_layout(
            table,
            style=style,
            mult_id_type=mult_type,
            upper_columns=None
            if upper_columns is None
            else upper_columns.get(table.name, frozenset()),
        )
        for table in tables
    )
    view_layouts = tuple(view_layout(view) for view in views)
    relations = [name for table in laid_out for name in _relation_names(table)]
    relations += [view.name for view in view_layouts]
    types = [name for table in laid_out for name in _type_names(table)]
    types += [view.name for view in view_layouts]
    shared = sorted({*_duplicates(relations), *_duplicates(types)})
    if len(shared) > 0:
        raise LayoutModelError(f'the layout gives two objects each of these names: {shared}')
    return SchemaLayout(tables=laid_out, views=view_layouts)
