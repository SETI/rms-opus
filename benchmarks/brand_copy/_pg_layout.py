"""The copy's PostgreSQL layout: a dump's MySQL catalog described for the import's layout rules.

The rules that decide what a PostgreSQL OPUS table looks like are the import's
(`opus_import.importdb.pg_layout`), which read a neutral description of a table. This
module is the adapter from the copy's MySQL catalog (`benchmarks.brand_copy._definition`)
to that description:

- A column's MySQL type is a kind and a size (`described_column`): an integer type its
  bytes, whatever its sign; ``float`` and ``double`` a floating-point number of 4 and 8
  bytes; ``char(N)`` and ``varchar(N)`` text of at most N characters and the other text
  types text without a limit; ``datetime`` and ``timestamp`` a date and time of their
  precision. A column of character set ``ascii`` is text limited to ASCII, and the
  dump's ``param_info`` rows give a column its search role
  (`benchmarks.brand_copy._layout.ApplicationLayout`).
- Every key is described with its parts named as the table spells its columns, a
  foreign key with MySQL's update and delete rules, and a view, whose ``SELECT`` MySQL
  prints as text, as the plain columns of one table it must be (`described_view`).

The layout's names are the import's, so a load labels what it times and measures by
the MySQL key each index comes from (`index_labels`), and the reload's figures and
PostgreSQL's stay comparable. What is the copy's own stays here: the refusal of a stored
value the layout's integer type cannot hold (`integer_problems`) and the restart of an
identity past the dump's ids (`restart_value`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from benchmarks.brand_copy._definition import CopyError
from benchmarks.brand_copy._text_profile import ColumnOrder
from opus_import.importdb.pg_layout import model
from opus_import.importdb.pg_layout.column_types import C_COLLATION, INTEGER_LIMITS, TextStyle
from opus_import.importdb.pg_layout.layout import schema_layout
from opus_import.importdb.pg_layout.names import (
    index_parts,
    pg_name,
    primary_key_parts,
    upper_twin_parts,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from benchmarks.brand_copy._definition import Column, SchemaDefinition, Table, View
    from benchmarks.brand_copy._text_profile import TextProfile
    from opus_import.importdb.pg_layout.column_types import Collation
    from opus_import.importdb.pg_layout.layout import SchemaLayout

#: The bytes of each MySQL integer type.
INTEGER_BYTES = {'tinyint': 1, 'smallint': 2, 'mediumint': 3, 'int': 4, 'bigint': 8}

#: The bytes of each MySQL floating-point type.
REAL_BYTES = {'float': 4, 'double': 8}

#: The MySQL types of text with a largest length.
LENGTH_TEXT_TYPES = frozenset({'char', 'varchar'})

#: The MySQL character set whose columns are text limited to ASCII.
ASCII_CHARSET = 'ascii'

#: The name MySQL gives every primary key, which labels its index and twin.
PRIMARY = 'PRIMARY'

#: The label of a key's ``upper()`` twin follows the key's after this.
UPPER_LABEL_SUFFIX = 'upper'

#: The kind of each of the copy's kinds (`benchmarks.brand_copy._definition.Column.kind`).
_KINDS = {
    'integer': model.ValueKind.INTEGER,
    'float': model.ValueKind.REAL,
    'double': model.ValueKind.REAL,
    'decimal': model.ValueKind.DECIMAL,
    'text': model.ValueKind.TEXT,
    'enum': model.ValueKind.ENUM,
    'binary': model.ValueKind.BINARY,
    'datetime': model.ValueKind.DATETIME,
    'date': model.ValueKind.DATE,
    'json': model.ValueKind.JSON,
}


def described_column(column: Column, role: model.SearchRole | None = None) -> model.Column:
    """Describe one column of the catalog.

    Parameters:
        column: The column.
        role: The role of the search field it is, or None.

    Returns:
        The column's description (see the module's description).

    Raises:
        CopyError: For a type no rule copies.
    """
    kind = column.kind
    width = None
    if kind == 'integer':
        width = INTEGER_BYTES[column.data_type]
    elif kind in REAL_BYTES:
        width = REAL_BYTES[kind]
    return model.Column(
        name=column.name,
        kind=_KINDS[kind],
        not_null=not column.nullable,
        width=width,
        length=column.length if column.data_type in LENGTH_TEXT_TYPES else None,
        digits=column.decimal_digits if kind == 'decimal' else None,
        fraction_digits=column.datetime_precision or 0,
        enum_values=column.enum_values,
        default=column.default,
        identity=column.auto_increment,
        ascii_only=kind == 'text' and column.charset == ASCII_CHARSET,
        search_role=role,
    )


def described_table(table: Table, roles: Mapping[str, model.SearchRole]) -> model.Table:
    """Describe one base table of the catalog.

    Parameters:
        table: The table.
        roles: The search role of each of its columns that has one, by column name.

    Returns:
        The table's description: its keys in the catalog's order, each part named as the
        table spells the column.

    Raises:
        CopyError: For a type no rule copies, or a key naming a column the table lacks.
    """
    try:
        return model.Table(
            name=table.name,
            columns=tuple(
                described_column(column, roles.get(column.name)) for column in table.columns
            ),
            primary_key=tuple(table.column(name).name for name in table.primary_key),
            keys=tuple(
                model.Key(
                    key.unique,
                    tuple(
                        model.KeyPart(table.column(part.column).name, part.prefix, part.descending)
                        for part in key.parts
                    ),
                )
                for key in table.keys
            ),
            foreign_keys=tuple(
                model.ForeignKey(
                    columns=tuple(table.column(name).name for name in foreign.columns),
                    referenced_table=foreign.referenced_table,
                    referenced_columns=foreign.referenced_columns,
                    on_update=model.ReferentialAction(foreign.on_update),
                    on_delete=model.ReferentialAction(foreign.on_delete),
                )
                for foreign in table.foreign_keys
            ),
        )
    except model.LayoutModelError as error:
        raise CopyError(str(error)) from error


class ViewTokenKind(StrEnum):
    """What a token of a view's ``SELECT`` is."""

    SPACE = 'space'
    IDENTIFIER = 'identifier'
    WORD = 'word'
    OTHER = 'other'


@dataclass(frozen=True)
class ViewToken:
    """One token of a view's ``SELECT``.

    Attributes:
        kind: What it is.
        text: Its text in the ``SELECT``.
        value: A backquoted identifier's name, its doubled backquotes made one; or else
            the text.
    """

    kind: ViewTokenKind
    text: str
    value: str


#: A token of a view's ``SELECT`` as MySQL prints it: white space, a backquoted
#: identifier, a bare word (a keyword, a number or an unquoted name, of the characters
#: MySQL allows in one), or any other single character.
_VIEW_TOKEN = re.compile(
    r'(?P<space>\s+)|`(?P<identifier>(?:[^`]|``)*)`|(?P<word>[0-9A-Za-z_$\x80-\U0010ffff]+)'
    r'|(?P<other>.)',
    re.DOTALL,
)


def view_tokens(select: str) -> list[ViewToken]:
    """Split a view's ``SELECT``, as MySQL prints it, into tokens.

    Every character is in a token, so the tokens' texts joined are the ``SELECT``. A
    backquote that is not closed is a token of kind `ViewTokenKind.OTHER`, as is any
    character that is neither white space nor part of a word or a backquoted identifier:
    punctuation, an operator, a quote opening a string.

    Parameters:
        select: The ``SELECT``.

    Returns:
        The tokens, in order.
    """
    tokens = []
    for match in _VIEW_TOKEN.finditer(select):
        # Each alternative is a named group and the last matches any character, so every
        # match names the group it is.
        assert match.lastgroup is not None
        kind = ViewTokenKind(match.lastgroup)
        value = match.group()
        if kind is ViewTokenKind.IDENTIFIER:
            value = match.group('identifier').replace('``', '`')
        tokens.append(ViewToken(kind, match.group(), value))
    return tokens


def _view_reference(tokens: list[ViewToken], position: int) -> tuple[tuple[str, ...], int]:
    """Read a dotted name of one to three identifiers; return it and the position after it."""
    names = []
    while True:
        if position >= len(tokens) or tokens[position].kind is not ViewTokenKind.IDENTIFIER:
            raise CopyError('a name expected')
        names.append(tokens[position].value)
        position += 1
        if position >= len(tokens) or tokens[position].text != '.' or len(names) == 3:
            return tuple(names), position
        position += 1


def _expect_word(tokens: list[ViewToken], position: int, word: str) -> int:
    """Require a keyword at a position; return the position after it."""
    if (
        position >= len(tokens)
        or tokens[position].kind is not ViewTokenKind.WORD
        or tokens[position].value.upper() != word
    ):
        raise CopyError(f'{word} expected')
    return position + 1


def described_view(view: View, schema: str) -> model.View:
    """Describe a MySQL view, which the copy carries only as plain columns of one table.

    The ``SELECT``, as MySQL prints it, must be plain columns of one table, each under its
    own name (``select `t`.`a` AS `a`, ... from `t```, names qualified or not), since
    that is the one form whose meaning is the same on both servers, and in which each of
    the view's columns is the table's column of the same name, as the text profile takes
    it. The table must be the copied schema's own.

    Parameters:
        view: The view.
        schema: The copied schema, which is the copy's PostgreSQL schema too.

    Returns:
        The view's description: its table, its columns in order, and whether it runs as
        its invoker.

    Raises:
        CopyError: If the ``SELECT`` has any other form, or reads a table of another
            schema, naming the view and what was found.
    """
    try:
        tokens = [
            token for token in view_tokens(view.select) if token.kind is not ViewTokenKind.SPACE
        ]
        position = _expect_word(tokens, 0, 'SELECT')
        items = []
        while True:
            column, position = _view_reference(tokens, position)
            position = _expect_word(tokens, position, 'AS')
            alias, position = _view_reference(tokens, position)
            items.append((column, alias))
            if position >= len(tokens) or tokens[position].text != ',':
                break
            position += 1
        table, position = _view_reference(tokens, _expect_word(tokens, position, 'FROM'))
        if position != len(tokens):
            raise CopyError(f'{tokens[position].text} after the table')
        if table[:-1] not in ((), (schema,)):
            raise CopyError(f'{".".join(table)} is not a table of schema {schema}')
        for column, alias in items:
            if alias != column[-1:]:
                raise CopyError(f'{".".join(column)} renamed {".".join(alias)}')
            if column[:-1] not in ((), table, table[-1:]):
                raise CopyError(f'{".".join(column)} is not a column of {".".join(table)}')
    except CopyError as error:
        raise CopyError(
            f'view {view.name}: its SELECT is not plain columns of one table under their own '
            f'names, the one form the copy carries ({error})'
        ) from error
    return model.View(
        name=view.name,
        table=table[-1],
        columns=tuple(column[-1] for column, _ in items),
        security_invoker=view.security_invoker,
    )


def profile_upper_columns(profile: TextProfile, table: Table) -> frozenset[str]:
    """Return the columns of a table the text profile sorts by ``upper()``.

    Parameters:
        profile: The text profile.
        table: The table.

    Returns:
        The names of its columns the profile marks `ColumnOrder.UPPER`.
    """
    return frozenset(
        column.name
        for column in table.columns
        if (entry := profile.column(table.name, column.name)) is not None
        and entry.order is ColumnOrder.UPPER
    )


def index_labels(definition: SchemaDefinition) -> dict[str, tuple[str, bool]]:
    """Map each index name the layout can give a dump to the MySQL key it comes from.

    Parameters:
        definition: The dump's definition.

    Returns:
        For the primary key's index, each key's, and the ``upper()`` twin each could
        have, by the layout's name for it: the MySQL key's name (`PRIMARY` for the
        primary key) and whether the index is the twin.
    """
    labels: dict[str, tuple[str, bool]] = {}
    for table in definition.tables:
        primary = primary_key_parts(table.name)
        labels[pg_name(*primary)] = (PRIMARY, False)
        labels[pg_name(*upper_twin_parts(primary))] = (PRIMARY, True)
        for key in table.keys:
            columns = [table.column(part.column).name for part in key.parts]
            parts = index_parts(table.name, columns, unique=key.unique)
            labels[pg_name(*parts)] = (key.name, False)
            labels[pg_name(*upper_twin_parts(parts))] = (key.name, True)
    return labels


def copy_layout(
    definition: SchemaDefinition,
    *,
    roles: Mapping[str, Mapping[str, model.SearchRole]] | None,
    profile: TextProfile,
    text_collation: Collation = C_COLLATION,
) -> SchemaLayout:
    """Lay out a dump for PostgreSQL by the import's rules.

    Parameters:
        definition: The dump's definition.
        roles: In the application layout, each table's columns' search roles, by table
            and column name; None for the layout of one text collation, whose ``upper()``
            twins are the columns the profile sorts by ``upper()``
            (`profile_upper_columns`).
        profile: The text profile.
        text_collation: Without the application layout, the collation of every text
            column; no name, index or key depends on it.

    Returns:
        The layout.

    Raises:
        CopyError: For a type, a key, a view or a default no rule copies, or two objects
            the layout would give one name.
    """
    tables = [
        described_table(table, {} if roles is None else roles.get(table.name, {}))
        for table in definition.tables
    ]
    views = [described_view(view, definition.schema) for view in definition.views]
    try:
        if roles is None:
            layout = schema_layout(
                tables,
                views,
                style=TextStyle(text_collation),
                upper_columns={
                    table.name: profile_upper_columns(profile, table) for table in definition.tables
                },
            )
        else:
            layout = schema_layout(tables, views)
    except model.LayoutModelError as error:
        raise CopyError(str(error)) from error
    return layout


def restart_value(table: Table) -> int:
    """Return where a table's identity restarts: past MySQL's counter and every stored id.

    Parameters:
        table: The table, with its dump's maxima.

    Returns:
        MySQL's next ``AUTO_INCREMENT`` value, or the largest id plus one if that is
        larger; 1 for a table without an identity.
    """
    column = next((column for column in table.columns if column.auto_increment), None)
    largest = None if column is None else table.integer_maxima.get(column.name)
    return max(table.auto_increment or 1, (largest or 0) + 1)


def integer_problems(definition: SchemaDefinition, layout: SchemaLayout) -> list[str]:
    """Name each integer column whose stored values its layout type cannot hold.

    Parameters:
        definition: The dump's definition, with each integer column's largest value.
        layout: The dump's layout.

    Returns:
        One line per integer column whose largest value, or for an identity the value it
        restarts at, passes the largest of its type (`INTEGER_LIMITS`); empty when every
        value fits.
    """
    problems = []
    for table in definition.tables:
        laid_out = layout.table(table.name)
        for column in table.columns:
            limit = INTEGER_LIMITS.get(laid_out.column(column.name).type)
            if limit is None or column.kind != 'integer':
                continue
            largest = table.integer_maxima.get(column.name)
            if column.auto_increment:
                largest = max(largest or 0, restart_value(table))
            if largest is not None and largest > limit:
                problems.append(
                    f'{table.name}.{column.name}: needs {largest}, past the largest '
                    f'{laid_out.column(column.name).type} ({limit})'
                )
    return problems
