"""The copy's PostgreSQL indexes, ``upper()`` twins, foreign keys, views and identities.

Index and constraint names are unique per schema in PostgreSQL, so each is the table's
name and the MySQL name joined by ``__``
(`benchmarks.brand_copy._pg_types.pg_name`).
"""

from __future__ import annotations

from benchmarks.brand_copy._definition import (
    CopyError,
    Key,
    KeyPart,
    Table,
    View,
)
from benchmarks.brand_copy._layout import ApplicationLayout
from benchmarks.brand_copy._pg_types import PRIMARY, pg_name, qualified
from benchmarks.pg_dialect import (
    ColumnOrder,
    RefusedError,
    TextProfile,
    Token,
    TokenKind,
    quote_identifier,
    tokenize,
)

#: The suffix naming an index's twin on ``upper()`` of its text columns.
UPPER_TWIN_SUFFIX = 'upper'


def index_name(table: Table, key: Key, *, upper: bool = False) -> str:
    """Return the PostgreSQL name of a key's index, or of its ``upper()`` twin.

    Parameters:
        table: The table.
        key: The key.
        upper: Whether the twin's name is wanted.

    Returns:
        The name (`pg_name`).
    """
    if upper:
        return pg_name(table.name, key.name, UPPER_TWIN_SUFFIX)
    return pg_name(table.name, key.name)


def key_expression(
    table: Table, part: KeyPart, *, upper_columns: frozenset[str] = frozenset()
) -> str:
    """Return what one part of a key's index indexes.

    Parameters:
        table: The table.
        part: The key's part.
        upper_columns: Columns indexed as ``upper(column)``.

    Returns:
        The quoted column; for a prefix part, ``left()`` of the text or the leading bytes
        of binary; and for a column of `upper_columns`, ``upper()`` of either.
    """
    column = table.column(part.column)
    expression = quote_identifier(column.name)
    if part.prefix is not None:
        if column.kind == 'binary':
            expression = f'substring({expression} from 1 for {part.prefix})'
        else:
            expression = f'left({expression}, {part.prefix})'
    if column.name in upper_columns:
        expression = f'upper({expression})'
    return expression


def index_statement(
    schema: str, table: Table, key: Key, *, upper_columns: frozenset[str] = frozenset()
) -> str:
    """Return the statement that builds a key's index.

    Each part ascends or descends as in MySQL. A part on a nullable column puts NULLs
    where MySQL does (``NULLS FIRST`` ascending, ``NULLS LAST`` descending); a part on a
    column that cannot be NULL keeps the default, since PostgreSQL reads an explicit
    ``NULLS FIRST`` order off an index declared that way only. A prefix part indexes
    ``left()`` of the text, or the leading bytes of binary.

    Parameters:
        schema: The PostgreSQL schema.
        table: The table.
        key: The key.
        upper_columns: Columns to index as ``upper(column)``; when any is given, the
            statement builds the key's non-unique twin under its twin name.

    Returns:
        The ``CREATE INDEX`` statement.
    """
    parts = []
    for part in key.parts:
        column = table.column(part.column)
        expression = key_expression(table, part, upper_columns=upper_columns)
        if expression != quote_identifier(column.name):
            expression = f'({expression})'
        expression += ' DESC' if part.descending else ' ASC'
        if column.nullable:
            expression += ' NULLS LAST' if part.descending else ' NULLS FIRST'
        parts.append(expression)
    twin = len(upper_columns) > 0
    unique = 'UNIQUE ' if key.unique and not twin else ''
    name = index_name(table, key, upper=twin)
    return (
        f'CREATE {unique}INDEX {quote_identifier(name)} ON {qualified(schema, table.name)} '
        f'({", ".join(parts)})'
    )


def foreign_key_statement(schema: str, table: Table) -> str | None:
    """Return the statement that adds a table's foreign keys without checking the rows.

    They are added ``NOT VALID``, as MySQL adds them with ``foreign_key_checks`` off;
    `validate_statements` checks them.

    Parameters:
        schema: The PostgreSQL schema.
        table: The table.

    Returns:
        One ``ALTER TABLE``, or None for a table without foreign keys.
    """
    if len(table.foreign_keys) == 0:
        return None
    clauses = [
        f'ADD CONSTRAINT {quote_identifier(pg_name(fk.name))} FOREIGN KEY ('
        + ', '.join(quote_identifier(name) for name in fk.columns)
        + f') REFERENCES {qualified(schema, fk.referenced_table)} ('
        + ', '.join(quote_identifier(name) for name in fk.referenced_columns)
        + f') ON UPDATE {fk.on_update} ON DELETE {fk.on_delete} NOT VALID'
        for fk in table.foreign_keys
    ]
    return f'ALTER TABLE {qualified(schema, table.name)} ' + ', '.join(clauses)


def validate_statements(schema: str, table: Table) -> list[str]:
    """Return the statements that check a table's foreign keys against its rows.

    Parameters:
        schema: The PostgreSQL schema.
        table: The table.

    Returns:
        One ``VALIDATE CONSTRAINT`` per foreign key.
    """
    return [
        f'ALTER TABLE {qualified(schema, table.name)} VALIDATE CONSTRAINT '
        f'{quote_identifier(pg_name(fk.name))}'
        for fk in table.foreign_keys
    ]


def _view_reference(tokens: list[Token], position: int) -> tuple[tuple[str, ...], int]:
    """Read a dotted name of one to three identifiers; return it and the position after it."""
    names = []
    while True:
        if position >= len(tokens) or tokens[position].kind is not TokenKind.IDENTIFIER:
            raise CopyError('a name expected')
        names.append(tokens[position].value)
        position += 1
        if position >= len(tokens) or tokens[position].text != '.' or len(names) == 3:
            return tuple(names), position
        position += 1


def _expect_word(tokens: list[Token], position: int, word: str) -> int:
    """Require a keyword at a position; return the position after it."""
    if (
        position >= len(tokens)
        or tokens[position].kind is not TokenKind.WORD
        or tokens[position].value.upper() != word
    ):
        raise CopyError(f'{word} expected')
    return position + 1


def view_select(view: View, schema: str) -> str:
    """Rewrite a MySQL view's ``SELECT`` for PostgreSQL.

    The copy carries a view only when its ``SELECT``, as MySQL prints it, is plain
    columns of one table, each under its own name (``select `t`.`a` AS `a`, ... from
    `t```, names qualified or not), since that is the one form whose meaning is the same
    on both servers once its identifiers are requoted, and in which each of the view's
    columns is the table's column of the same name, as the text profile takes it. The
    table must be the copied schema's own, and is named qualified by that schema, so that
    no search path decides which table the view reads.

    Parameters:
        view: The view.
        schema: The copied schema, which is the copy's PostgreSQL schema too.

    Returns:
        The ``SELECT``, every identifier double-quoted, the table qualified by the schema.

    Raises:
        CopyError: If the ``SELECT`` has any other form, or reads a table of another
            schema, naming the view and what was found.
    """
    try:
        tokens = [token for token in tokenize(view.select) if token.kind is not TokenKind.SPACE]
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
    except (CopyError, RefusedError) as error:
        raise CopyError(
            f'view {view.name}: its SELECT is not plain columns of one table under their own '
            f'names, the one form the copy carries ({error})'
        ) from error

    def dotted(names: tuple[str, ...]) -> str:
        """Write a dotted name double-quoted."""
        return '.'.join(quote_identifier(name) for name in names)

    columns = ', '.join(f'{dotted(column)} AS {dotted(alias)}' for column, alias in items)
    return f'select {columns} from {dotted((schema, table[-1]))}'  # nosec B608 - quoted identifiers


def view_statement(schema: str, view: View) -> str:
    """Return the statement that creates a view.

    Parameters:
        schema: The PostgreSQL schema, which holds the tables under their MySQL names.
        view: The view.

    Returns:
        ``CREATE VIEW``, with ``security_invoker`` where MySQL's view runs as its invoker.
    """
    options = ' WITH (security_invoker = true)' if view.security_invoker else ''
    return f'CREATE VIEW {qualified(schema, view.name)}{options} AS {view_select(view, schema)}'


def sequence_statement(schema: str, table: Table) -> str | None:
    """Return the statement that restarts a table's identity past its stored ids.

    Parameters:
        schema: The PostgreSQL schema.
        table: The table.

    Returns:
        ``ALTER TABLE ... RESTART WITH`` MySQL's next ``AUTO_INCREMENT`` value, or the
        largest id plus one if that is larger; None for a table without such a column.
    """
    columns = [column for column in table.columns if column.auto_increment]
    if len(columns) == 0:
        return None
    column = columns[0]
    largest = table.integer_maxima.get(column.name)
    restart = max(table.auto_increment or 1, (largest or 0) + 1)
    return (
        f'ALTER TABLE {qualified(schema, table.name)} ALTER COLUMN '
        f'{quote_identifier(column.name)} RESTART WITH {restart}'
    )


def upper_columns(profile: TextProfile, table: Table, key: Key) -> frozenset[str]:
    """Return the key's columns whose sort the translation turns into ``upper()``.

    Parameters:
        profile: The text profile.
        table: The table.
        key: The key.

    Returns:
        The key's columns the profile marks `ColumnOrder.UPPER`.
    """
    marked = set()
    for part in key.parts:
        entry = profile.column(table.name, part.column)
        if entry is not None and entry.order is ColumnOrder.UPPER:
            marked.add(table.column(part.column).name)
    return frozenset(marked)


def primary_key(table: Table) -> Key:
    """Return a table's primary key as a key of its own name.

    Parameters:
        table: The table.

    Returns:
        A unique key named `PRIMARY` over the primary key's columns.
    """
    return Key(PRIMARY, True, tuple(KeyPart(column) for column in table.primary_key))


def upper_twins(
    profile: TextProfile, table: Table, layout: ApplicationLayout | None = None
) -> list[tuple[Key, frozenset[str]]]:
    """Return the keys of a table that get an ``upper()`` twin, with the columns it upper-cases.

    Parameters:
        profile: The text profile.
        table: The table.
        layout: The application layout, whose ``c_upper`` columns are twinned in place
            of those the profile marks; None to follow the profile.

    Returns:
        The primary key (`primary_key`) and then each secondary or unique key that holds
        a column the profile marks `ColumnOrder.UPPER` (`upper_columns`), or with a
        layout a ``c_upper`` column (`ApplicationLayout.upper_columns`), in that order.
    """
    twins = []
    marked = None if layout is None else layout.upper_columns(table)
    for key in (primary_key(table), *table.keys):
        if marked is None:
            columns = upper_columns(profile, table, key)
        else:
            columns = frozenset(
                table.column(part.column).name
                for part in key.parts
                if table.column(part.column).name in marked
            )
        if len(columns) > 0:
            twins.append((key, columns))
    return twins
