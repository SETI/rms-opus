"""The PostgreSQL layout's description of a table, read from the import's table schema.

`described_table` reads a packaged table schema, through
`opus_import.importdb.definition.table_definition`, into an
`opus_import.importdb.pg_layout.model.Table`, as the import creates the table before any
row exists:

- Each ``field_type`` is a kind and a size (`FIELD_TYPE_KINDS`, `VARCHAR_FIELD_TYPE`);
  a ``field_charset`` of ``ascii`` limits the text to ASCII; ``pi_form_type`` gives the
  column's search role (`opus_import.importdb.pg_layout.column_types.search_role`). An
  empty default is no default, as the import creates its MySQL tables.
- The keys are those the table has once the import has finished with it: every key the
  schema declares, each ``{"constraint": ...}`` entry as a unique key, and, for each
  foreign key whose columns lead no other key in order, a plain key on them, which the
  import adds to an observation or mult table and MySQL adds to any other.
- ``obs_general`` is the table ``obs_general_rows`` (`opus_import.generations`), and a
  foreign key onto it refers to that table; its view, ``obs_general``, lists every column
  but the generation columns (`described_view`).
- A foreign key cascades an update (`FOREIGN_KEY_ON_UPDATE`), and the view runs as its
  invoker (`VIEW_SECURITY_INVOKER`), as the import's tables and view do on MySQL.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from opus_import import generations
from opus_import.importdb.definition import UniqueConstraint, table_definition
from opus_import.importdb.pg_layout.column_types import search_role
from opus_import.importdb.pg_layout.layout import schema_layout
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

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from opus_import.importdb.definition import ColumnDefinition
    from opus_import.importdb.pg_layout.layout import SchemaLayout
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
    definition = table_definition(table_name, schema)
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
        assert key.references is not None
        referenced_table, referenced_columns = key.references
        foreign_keys.append(
            ForeignKey(
                columns=key.columns,
                referenced_table=generations.physical_table_name(referenced_table),
                referenced_columns=referenced_columns,
                on_update=FOREIGN_KEY_ON_UPDATE,
                on_delete=ON_DELETE_ACTIONS[key.on_delete],
            )
        )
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
