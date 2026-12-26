"""The PostgreSQL layout's description of a table, read from the import's table schema.

`described_table` reads a packaged table schema, through
`opus_import.importdb.definition.table_definition`, into an
`opus_import.importdb.pg_layout.model.Table`, as the import creates the table before any
row exists:

- Each ``field_type`` is a kind and a size (`FIELD_TYPE_KINDS`, `VARCHAR_FIELD_TYPE`);
  a ``field_charset`` of ``ascii`` limits the text to ASCII; ``pi_form_type`` gives the
  column's search role (`opus_import.importdb.pg_layout.column_types.search_role`). An
  empty default is no default, on either brand.
- The keys are those the table has once the import has finished with it: every key the
  schema declares, each ``{"constraint": ...}`` entry as a unique key, and, for each
  foreign key whose columns lead no other key in order, a plain key on them, which the
  import adds to an observation or mult table and MySQL adds to any other.
- ``obs_general`` is the table ``obs_general_rows`` (`opus_import.generations`), and a
  foreign key onto it refers to that table; its view, ``obs_general``, lists every column
  but the generation columns (`described_view`).
- A foreign key cascades an update (`FOREIGN_KEY_ON_UPDATE`), and the view runs as its
  invoker (`VIEW_SECURITY_INVOKER`), on both brands.

The PostgreSQL brand lays out one table at a time, as the import creates, renames and
keys it: `described_table_layout` gives a table its place in the application layout, a
mult field's text column the type of the packaged ``mult.id``, and `key_indexes`,
`key_foreign_key` and `created_layout` say which of the layout's objects stand for the
keys `opus_import.table_keys` names, so that a table is created and keyed with exactly
the objects `described_schema_layout` lays out. `packaged_ascii_columns` names the columns
a table's packaged schema limits to ASCII, which the brand's writes hold to it.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import re
from typing import TYPE_CHECKING

from opus_import import generations
from opus_import.importdb.definition import (
    TABLE_SCHEMA_DIR,
    UniqueConstraint,
    packaged_table_definition,
    table_definition,
)
from opus_import.importdb.pg_layout.column_types import MULT_TABLE, search_role
from opus_import.importdb.pg_layout.layout import mult_id_type, schema_layout, table_layout
from opus_import.importdb.pg_layout.model import (
    Column,
    ForeignKey,
    Key,
    KeyPart,
    LayoutModelError,
    ReferentialAction,
    Table,
    ValueKind,
    View,
)
from opus_import.table_keys import TableKey

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from opus_import.importdb.definition import ColumnDefinition, TableDefinition
    from opus_import.importdb.pg_layout.layout import (
        ForeignKeyLayout,
        IndexLayout,
        SchemaLayout,
        TableLayout,
    )
    from opus_import.importdb.super import SchemaColumn

#: The kind and the width of each fixed ``field_type``.
FIELD_TYPE_KINDS: dict[str, tuple[ValueKind, int | None]] = {
    'int1': (ValueKind.INTEGER, 1),
    'int2': (ValueKind.INTEGER, 2),
    'int3': (ValueKind.INTEGER, 3),
    'int4': (ValueKind.INTEGER, 4),
    'int8': (ValueKind.INTEGER, 8),
    'uint1': (ValueKind.INTEGER, 1),
    'uint2': (ValueKind.INTEGER, 2),
    'uint3': (ValueKind.INTEGER, 3),
    'uint4': (ValueKind.INTEGER, 4),
    'uint8': (ValueKind.INTEGER, 8),
    # A flag and a mult index hold the id of a mult row, two bytes wide (mult.json).
    'flag_yesno': (ValueKind.INTEGER, 2),
    'flag_onoff': (ValueKind.INTEGER, 2),
    'mult_idx': (ValueKind.INTEGER, 2),
    'real4': (ValueKind.REAL, 4),
    'real8': (ValueKind.REAL, 8),
    'text': (ValueKind.TEXT, None),
    'mult_list': (ValueKind.JSON, None),
    'json': (ValueKind.JSON, None),
    'datetime': (ValueKind.DATETIME, None),
    'enum': (ValueKind.ENUM, None),
    'binary32': (ValueKind.BINARY, None),
}

#: A ``field_type`` of text with a largest length, such as ``varchar255``, whose one
#: group is the length.
VARCHAR_FIELD_TYPE = re.compile(r'varchar([1-9][0-9]*)')

#: The ``field_charset`` that limits a column's text to ASCII, the only one a schema gives.
ASCII_CHARSET = 'ascii'

#: What each ``on_delete`` of a schema's foreign key does.
ON_DELETE_ACTIONS = {'cascade': ReferentialAction.CASCADE, 'restrict': ReferentialAction.RESTRICT}

#: What every foreign key the import declares does on update.
FOREIGN_KEY_ON_UPDATE = ReferentialAction.CASCADE

#: Whether the ``obs_general`` view runs with its reader's privileges.
VIEW_SECURITY_INVOKER = True


def described_column(table_name: str, column: ColumnDefinition) -> Column:
    """Describe one column of a table schema.

    Parameters:
        table_name: The table, for the errors.
        column: The column, as `opus_import.importdb.definition` reads it.

    Returns:
        The column's description.

    Raises:
        LayoutModelError: For a ``field_type`` or a ``field_charset`` no rule maps.
    """
    field_type = column.field_type
    varchar = VARCHAR_FIELD_TYPE.fullmatch(field_type)
    length = None
    if varchar is not None:
        kind, width, length = ValueKind.TEXT, None, int(varchar[1])
    elif field_type in FIELD_TYPE_KINDS:
        kind, width = FIELD_TYPE_KINDS[field_type]
    else:
        raise LayoutModelError(f'{table_name}.{column.name}: no rule maps field_type {field_type}')
    if column.charset is not None and (
        kind is not ValueKind.TEXT or column.charset != ASCII_CHARSET
    ):
        raise LayoutModelError(
            f'{table_name}.{column.name}: no rule maps {field_type} {column.charset}'
        )
    return Column(
        name=column.name,
        kind=kind,
        not_null=column.not_null,
        width=width,
        length=length,
        enum_values=column.enum_values,
        default=None if column.default == '' else column.default,
        identity=column.auto_increment,
        ascii_only=column.charset == ASCII_CHARSET,
        search_role=search_role(column.form_type),
    )


def _leads(columns: tuple[str, ...], indexed: Sequence[tuple[str, ...]]) -> bool:
    """Return whether some index's leading columns are these, in order."""
    return any(index[: len(columns)] == columns for index in indexed)


def described_table(table_name: str, schema: Sequence[SchemaColumn]) -> Table:
    """Describe a table as the import leaves it, from its schema.

    Parameters:
        table_name: The table's name as the import names it (``obs_general`` for
            ``obs_general_rows``).
        schema: Its schema, as `opus_import.import_util` reads it.

    Returns:
        The table's description (see the module's description).

    Raises:
        ValueError: If the schema cannot be read as a definition
            (`opus_import.importdb.definition.table_definition`).
        LayoutModelError: For a column no rule maps, a table without a primary key, or a
            key naming a column the table lacks.
    """
    return described_definition(table_definition(table_name, schema))


def described_foreign_key(key: TableKey) -> ForeignKey:
    """Describe one foreign key a table schema declares.

    Parameters:
        key: The foreign key, as `opus_import.table_keys` reads it.

    Returns:
        The key's description, in which a reference to ``obs_general`` is one to
        ``obs_general_rows``, an update cascades (`FOREIGN_KEY_ON_UPDATE`), and a delete
        does what the schema says.

    Raises:
        LayoutModelError: If the key is not a foreign key, or is over more than one
            column, which the layout does not key.
    """
    if key.kind != 'foreign' or key.references is None:
        raise LayoutModelError(f'{key.describe()} is not a foreign key')
    if len(key.columns) > 1:
        raise LayoutModelError(
            f'{key.describe()}: a foreign key over more than one column is not supported on '
            'PostgreSQL'
        )
    referenced_table, referenced_columns = key.references
    return ForeignKey(
        columns=key.columns,
        referenced_table=generations.physical_table_name(referenced_table),
        referenced_columns=referenced_columns,
        on_update=FOREIGN_KEY_ON_UPDATE,
        on_delete=ON_DELETE_ACTIONS[key.on_delete],
    )


def described_definition(definition: TableDefinition) -> Table:
    """Describe a table as the import leaves it, from its definition.

    Parameters:
        definition: The table's definition (`opus_import.importdb.definition`), named as
            the import names it.

    Returns:
        The table's description (`described_table`).

    Raises:
        LayoutModelError: For a column no rule maps, a table without a primary key, or a
            key naming a column the table lacks.
    """
    table_name = definition.name
    primary = definition.primary_key
    if primary is None:
        raise LayoutModelError(f'{table_name}: its schema declares no primary key')
    keys = [
        Key(key.kind == 'unique', tuple(KeyPart(column) for column in key.columns))
        for key in definition.keys
        if key.kind in ('unique', 'key')
    ]
    keys += [
        Key(True, tuple(KeyPart(column) for column in entry.columns))
        for entry in definition.entries
        if isinstance(entry, UniqueConstraint)
    ]
    foreign_keys = []
    for key in definition.keys:
        if key.kind != 'foreign':
            continue
        foreign_keys.append(described_foreign_key(key))
        indexed = [primary.columns, *(found.columns for found in keys)]
        if not _leads(key.columns, indexed):
            keys.append(Key(False, tuple(KeyPart(column) for column in key.columns)))
    return Table(
        name=generations.physical_table_name(table_name),
        columns=tuple(described_column(table_name, column) for column in definition.columns),
        primary_key=primary.columns,
        keys=tuple(keys),
        foreign_keys=tuple(foreign_keys),
    )


def described_view(table_name: str, schema: Sequence[SchemaColumn]) -> View | None:
    """Describe the view the import makes of a table, if it makes one.

    Parameters:
        table_name: The table's name as the import names it.
        schema: Its schema.

    Returns:
        For ``obs_general``, the view ``obs_general`` of ``obs_general_rows``, listing
        every column but the generation columns (`opus_import.generations.view_columns`);
        None for any other table.
    """
    if table_name != generations.OBS_GENERAL_VIEW:
        return None
    return View(
        name=generations.OBS_GENERAL_VIEW,
        table=generations.OBS_GENERAL_ROWS,
        columns=tuple(generations.view_columns(schema)),
        security_invoker=VIEW_SECURITY_INVOKER,
    )


def described_schema_layout(schemas: Mapping[str, Sequence[SchemaColumn]]) -> SchemaLayout:
    """Lay out a set of tables from their schemas, with the views the import makes of them.

    Parameters:
        schemas: Each table's schema, by its name as the import names it, in the order
            the layout lists the tables.

    Returns:
        The application layout (`opus_import.importdb.pg_layout.layout.schema_layout`);
        a mult field's text column takes the type of ``mult.id`` when ``mult`` is among
        the tables.

    Raises:
        ValueError: As `described_table` raises it.
        LayoutModelError: As `described_table` or
            `opus_import.importdb.pg_layout.layout.schema_layout` raises it.
    """
    tables = [described_table(name, schema) for name, schema in schemas.items()]
    views = [
        view
        for name, schema in schemas.items()
        if (view := described_view(name, schema)) is not None
    ]
    return schema_layout(tables, views)


@functools.cache
def packaged_mult_id_type() -> str | None:
    """Return the type the layout gives ``mult.id``, from the packaged ``mult`` schema.

    Returns:
        The integer type a mult field's text column takes in every table the import
        creates (`opus_import.importdb.pg_layout.layout.mult_id_type`); None when no
        ``mult`` schema is packaged.

    Raises:
        LayoutModelError: If the packaged ``mult`` schema has no integer ``id``.
    """
    path = TABLE_SCHEMA_DIR / f'{MULT_TABLE}.json'
    if not path.is_file():
        return None
    mult_schema = json.loads(path.read_text(encoding='utf-8'))
    return mult_id_type([described_table(MULT_TABLE, mult_schema)])


@functools.cache
def packaged_ascii_columns(table_name: str) -> frozenset[str] | None:
    """Return the columns the packaged schema of a table limits to ASCII.

    Parameters:
        table_name: The table, as the import names it (``obs_general`` for
            ``obs_general_rows``).

    Returns:
        The names of the text columns whose ``field_charset`` is `ASCII_CHARSET`; None
        when the package ships no schema of that name.

    Raises:
        LayoutModelError: For a ``field_type`` or a ``field_charset`` no rule maps
            (`described_column`).
    """
    definition = packaged_table_definition(table_name)
    if definition is None:
        return None
    return frozenset(
        column.name
        for column in definition.columns
        if described_column(table_name, column).ascii_only
    )


def described_table_layout(definition: TableDefinition) -> TableLayout:
    """Lay out one table as the import creates it, in the application layout.

    Parameters:
        definition: The table's definition, named as the import names it.

    Returns:
        The layout `described_schema_layout` gives the table, a mult field's text column
        taking the type of the packaged ``mult.id`` (`packaged_mult_id_type`).

    Raises:
        LayoutModelError: As `described_definition` and
            `opus_import.importdb.pg_layout.layout.table_layout` raise it.
    """
    return table_layout(described_definition(definition), mult_id_type=packaged_mult_id_type())


def _key_index(layout: TableLayout, *, unique: bool, columns: tuple[str, ...]) -> IndexLayout:
    """Return the index the layout gives a key of these columns, or raise."""
    for index in layout.indexes:
        if index.unique == unique and tuple(part.column for part in index.parts) == columns:
            return index
    kind = 'unique key' if unique else 'key'
    raise LayoutModelError(f'{layout.name} has no {kind} on {", ".join(columns)}')


def _twins(layout: TableLayout, index_name: str) -> tuple[IndexLayout, ...]:
    """Return the ``upper()`` twins the layout gives an index, by the index's name."""
    return tuple(twin for twin in layout.upper_twins if twin.twin_of == index_name)


def key_indexes(layout: TableLayout, key: TableKey) -> tuple[IndexLayout, ...]:
    """Return the indexes the layout builds for one key a table schema declares.

    Parameters:
        layout: The table's layout (`described_table_layout`).
        key: The key, as `opus_import.table_keys` reads it, or a ``{"constraint": ...}``
            entry read as a unique key.

    Returns:
        For the primary key, its ``upper()`` twin if it has one (``CREATE TABLE`` builds
        the key's own index); for a unique or plain key, its index and then its twin;
        for a foreign key, the plain index the layout gives its columns where no other
        index leads with them, and that index's twin, or nothing where one does.

    Raises:
        LayoutModelError: If the layout has no index for a primary, unique or plain key.
    """
    if key.kind == 'primary':
        if key.columns != layout.primary_key:
            raise LayoutModelError(f'{layout.name} has no primary key on {key.columns}')
        return _twins(layout, layout.primary_key_name)
    if key.kind == 'foreign':
        supporting = [
            index
            for index in layout.indexes
            if not index.unique and tuple(part.column for part in index.parts) == key.columns
        ]
        if len(supporting) == 0:
            return ()
        return (supporting[0], *_twins(layout, supporting[0].name))
    index = _key_index(layout, unique=key.kind == 'unique', columns=key.columns)
    return (index, *_twins(layout, index.name))


def key_foreign_key(layout: TableLayout, key: TableKey) -> ForeignKeyLayout:
    """Return the foreign key the layout gives one a table schema declares.

    Parameters:
        layout: The table's layout.
        key: The foreign key.

    Returns:
        The layout's foreign key on the same columns.

    Raises:
        LayoutModelError: If the layout has none.
    """
    for foreign in layout.foreign_keys:
        if foreign.columns == key.columns:
            return foreign
    raise LayoutModelError(f'{layout.name} has no {key.describe()}')


def created_layout(
    layout: TableLayout, definition: TableDefinition, keys: Sequence[TableKey]
) -> TableLayout:
    """Return the part of a table's layout the import creates it with.

    Parameters:
        layout: The table's layout (`described_table_layout`).
        definition: Its definition, whose ``{"constraint": ...}`` entries a table is always
            created with.
        keys: The keys it is created with (`opus_import.table_keys.create_time_keys`, or
            every key it declares).

    Returns:
        The layout with its columns and primary key, and of its indexes, ``upper()`` twins
        and foreign keys only those of the keys (`key_indexes`, `key_foreign_key`) and of
        the constraint entries, each in the layout's order.

    Raises:
        LayoutModelError: If the layout has no object for one of the keys.
    """
    constraint_keys = [
        TableKey('unique', entry.columns)
        for entry in definition.entries
        if isinstance(entry, UniqueConstraint)
    ]
    chosen = {index.name for key in (*keys, *constraint_keys) for index in key_indexes(layout, key)}
    foreign = {key_foreign_key(layout, key).name for key in keys if key.kind == 'foreign'}
    return dataclasses.replace(
        layout,
        indexes=tuple(index for index in layout.indexes if index.name in chosen),
        upper_twins=tuple(twin for twin in layout.upper_twins if twin.name in chosen),
        foreign_keys=tuple(fk for fk in layout.foreign_keys if fk.name in foreign),
    )
