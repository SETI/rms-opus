"""A table as an OPUS table schema declares it, in terms no database brand owns.

A packaged ``table_schemas`` file lists a table's columns and its table-level entries as
JSON objects, some of whose values are text a brand would otherwise have to read as SQL:
an ``enum`` column's options, and a ``{"constraint": ...}`` entry. `table_definition`
reads such a schema once into a `TableDefinition`: its columns (`ColumnDefinition`), its
named unique constraints (`UniqueConstraint`), in the order the schema lists them, and
the keys it declares (`opus_import.table_keys.TableKey`). A brand renders its
``CREATE TABLE`` from that and from nothing else of the schema.

Types are named as the schema names them (``uint4``, ``real8``, ``mult_idx``,
``varchar50``, ...), which is the import's own vocabulary; mapping them to a server's
types, character sets and collations is the brand's.
"""

from __future__ import annotations

import functools
import json
import re
from dataclasses import dataclass
from importlib.resources import files
from typing import TYPE_CHECKING

from opus_import.table_keys import TableKey, declared_keys

if TYPE_CHECKING:
    from collections.abc import Sequence

    from opus_import.importdb.super import SchemaColumn

#: Where the JSON schemas that define every OPUS table ship inside the package, located
#: through importlib.resources so that they are found in an installed wheel too.
TABLE_SCHEMA_DIR = files('opus_import') / 'table_schemas'

#: The ``field_type`` whose values a column lists in ``field_enum_options``.
ENUM_FIELD_TYPE = 'enum'

#: A schema's ``field_enum_options``: each value single-quoted, separated by commas alone.
_ENUM_OPTIONS = re.compile(r"'[^']*'(,'[^']*')*")

#: One value of an ``enum`` option list.
_ENUM_OPTION = re.compile(r"'([^']*)'")

#: The one form a ``{"constraint": ...}`` entry may take: a named unique constraint over
#: columns separated by commas alone.
_UNIQUE_CONSTRAINT = re.compile(
    r'CONSTRAINT ([A-Za-z0-9_]+) UNIQUE \(([A-Za-z0-9_]+(?:,[A-Za-z0-9_]+)*)\)'
)

#: How a schema may spell a NULL default, besides leaving it out or writing null.
_NULL_DEFAULT = 'NULL'


@dataclass(frozen=True)
class ColumnDefinition:
    """One column of a table, as its schema declares it.

    Attributes:
        name: The column's name.
        field_type: Its type as the schema names it, such as ``uint4`` or ``varchar50``.
        not_null: Whether it refuses NULL.
        default: Its default as the schema writes it, or None when the schema gives none,
            or gives null.
        auto_increment: Whether the table numbers its rows in it.
        charset: The character repertoire its text is limited to, such as ``ascii``, or
            None for the schema's own.
        enum_values: The values an ``enum`` column may hold, in order; empty for any
            other type.
        form_type: The ``param_info`` form type of the search field the column is, such
            as ``GROUP`` or ``RANGE%.3f``, or None when it is no search field.
    """

    name: str
    field_type: str
    not_null: bool = False
    default: str | None = None
    auto_increment: bool = False
    charset: str | None = None
    enum_values: tuple[str, ...] = ()
    form_type: str | None = None


@dataclass(frozen=True)
class UniqueConstraint:
    """A named unique constraint, from a schema's ``{"constraint": ...}`` entry.

    Attributes:
        name: The constraint's name, as the entry gives it.
        columns: Its columns, in order.
    """

    name: str
    columns: tuple[str, ...]


@dataclass(frozen=True)
class TableDefinition:
    """One table, as its schema declares it.

    Attributes:
        name: The table's name.
        entries: Its columns and named constraints, in the order the schema lists them.
        keys: Every key the schema declares (`opus_import.table_keys.declared_keys`), in
            the order of its entries; a named constraint is not among them.
    """

    name: str
    entries: tuple[ColumnDefinition | UniqueConstraint, ...]
    keys: tuple[TableKey, ...]

    @property
    def columns(self) -> tuple[ColumnDefinition, ...]:
        """The table's columns, in order."""
        return tuple(entry for entry in self.entries if isinstance(entry, ColumnDefinition))

    @property
    def primary_key(self) -> TableKey | None:
        """The first primary key the schema declares, or None for none."""
        return next((key for key in self.keys if key.kind == 'primary'), None)

    def column(self, name: str) -> ColumnDefinition | None:
        """Return a column by its name.

        Parameters:
            name: The column's name, matched exactly.

        Returns:
            The column, or None when the table has none of that name.
        """
        return next((column for column in self.columns if column.name == name), None)


def _enum_values(table_name: str, entry: SchemaColumn) -> tuple[str, ...]:
    """Return the values of an ``enum`` column's ``field_enum_options``.

    Parameters:
        table_name: The table, for the error.
        entry: The column's schema entry.

    Returns:
        The values, in order.

    Raises:
        ValueError: If the column has no options, or they are not single-quoted values
            separated by commas alone.
    """
    options = entry.get('field_enum_options')
    if not isinstance(options, str) or _ENUM_OPTIONS.fullmatch(options) is None:
        raise ValueError(
            f'{table_name}.{entry["field_name"]}: an enum lists its values as '
            f"'a','b',... in field_enum_options, not {options!r}"
        )
    return tuple(_ENUM_OPTION.findall(options))


def _unique_constraint(table_name: str, text: object) -> UniqueConstraint:
    """Return the named unique constraint a ``{"constraint": ...}`` entry declares.

    Parameters:
        table_name: The table, for the error.
        text: The entry's value.

    Returns:
        The constraint.

    Raises:
        ValueError: If the text is not ``CONSTRAINT <name> UNIQUE (<column>,...)``, with
            the columns separated by commas alone.
    """
    match = _UNIQUE_CONSTRAINT.fullmatch(text) if isinstance(text, str) else None
    if match is None:
        raise ValueError(
            f'{table_name}: a constraint entry is "CONSTRAINT <name> UNIQUE (<column>,...)", '
            f'not {text!r}'
        )
    return UniqueConstraint(match[1], tuple(match[2].split(',')))


def _column_definition(table_name: str, entry: SchemaColumn) -> ColumnDefinition:
    """Return the column a schema entry declares.

    Parameters:
        table_name: The table, for the errors.
        entry: An entry carrying ``field_name``.

    Returns:
        The column.

    Raises:
        ValueError: If an ``enum`` column's options cannot be read, or the entry names a
            referenced column (``field_key_foreign``) without being a foreign key.
    """
    if entry.get('field_key_foreign') and entry.get('field_key') != 'foreign':
        raise ValueError(
            f'{table_name}.{entry["field_name"]}: field_key_foreign belongs to a foreign key'
        )
    field_type = entry['field_type']
    default = entry.get('field_default')
    return ColumnDefinition(
        name=entry['field_name'],
        field_type=field_type,
        not_null=bool(entry.get('field_notnull', False)),
        default=None if default == _NULL_DEFAULT else default,
        auto_increment=bool(entry.get('field_autoincrement', False)),
        charset=entry.get('field_charset'),
        enum_values=_enum_values(table_name, entry) if field_type == ENUM_FIELD_TYPE else (),
        form_type=entry.get('pi_form_type'),
    )


def table_definition(table_name: str, schema: Sequence[SchemaColumn]) -> TableDefinition:
    """Read a table schema as a `TableDefinition`.

    An entry carrying ``pi_referred_slug`` describes another table's ``param_info`` row
    and declares nothing here; an entry carrying neither ``field_name`` nor
    ``constraint`` is a table-level key, which `TableDefinition.keys` holds.

    Parameters:
        table_name: The table's name.
        schema: Its schema, as `opus_import.import_util` reads it.

    Returns:
        The definition.

    Raises:
        ValueError: If an ``enum`` column's options, a constraint or a key cannot be
            read.
    """
    entries: list[ColumnDefinition | UniqueConstraint] = []
    for entry in schema:
        if 'pi_referred_slug' in entry:
            continue
        if 'constraint' in entry:
            entries.append(_unique_constraint(table_name, entry['constraint']))
        elif 'field_name' in entry:
            entries.append(_column_definition(table_name, entry))
    return TableDefinition(table_name, tuple(entries), tuple(declared_keys(schema)))


@functools.cache
def packaged_table_definition(table_name: str) -> TableDefinition | None:
    """Return the definition of a table the package ships a schema for.

    Parameters:
        table_name: The table, whose schema is ``<table_name>.json`` in
            `TABLE_SCHEMA_DIR`.

    Returns:
        Its definition (`table_definition`), or None when no such schema is packaged.
    """
    path = TABLE_SCHEMA_DIR / f'{table_name}.json'
    if not path.is_file():
        return None
    return table_definition(table_name, json.loads(path.read_text(encoding='utf-8')))
