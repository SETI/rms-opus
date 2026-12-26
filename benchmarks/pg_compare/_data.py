"""Reduce a table's rows, in the server, to figures that do not depend on their order.

Each value is rendered as text by a rule of its type, the same text for the same stored
value. Two values render alike exactly when
the type's own equality holds between them, but for the floating-point types, which
render every bit, and ``json``, which has no equality and renders its text:

- an integer (``smallint``, ``integer``, ``bigint``) is its decimal digits;
- a ``real`` is widened to ``double precision`` and, as a ``double precision`` is, written
  as the hexadecimal of its eight IEEE 754 bytes (``float8send``), every bit of it: a
  negative zero is not a zero, and the infinities and NaN are their own bits;
- a ``numeric`` is its value without trailing zeros (``trim_scale``), so ``1.50`` and
  ``1.5`` render alike; ``NaN`` and the infinities are their names;
- text of any type and an enum's label are the text itself; a ``character(n)`` is its
  text without the trailing spaces its type ignores;
- ``bytea`` is the hexadecimal of its bytes;
- a ``timestamp with time zone`` is its UTC time, ``YYYY-MM-DD HH24:MI:SS.US`` and its era
  (``AD`` or ``BC``), and a ``timestamp`` the same as stored; a ``date`` is
  ``YYYY-MM-DD`` and its era; an infinite one of the three is ``infinity`` or
  ``-infinity``;
- ``jsonb`` is written again with each object's keys sorted by their bytes, each number by
  its value without trailing zeros, as ``jsonb``'s own equality takes ``1`` and ``1.0`` to
  be one number, and each string as ``jsonb`` quotes it (`CANONICAL_JSON_FUNCTION`, a
  function of the session's own temporary schema); a JSON ``null`` is ``null``;
- ``json`` is its text as stored, its keys' order, its repeated keys and its spacing
  among it;
- a ``boolean`` is ``true`` or ``false``.

A column of any other type is refused: an array, an ``interval``, a ``time`` or
``time with time zone``, any other. A rule of `benchmarks.pg_compare._rules` may render
a column through another table instead (an id as the key of the row it names).

A row is rendered as each of its digested columns in turn, ``N`` for NULL and ``V``, the
length, a colon and the text otherwise, so that no two rows render alike unless every
value does. Each rendered text is taken under the ``"C"`` collation, so that the texts of
columns of different collations join into one row.

The table's figures (`TableData`) are its row count, the sum of its rendered rows' MD5
digests, and for each column the count of its NULLs and the sum of its rendered
values' digests: sums, so that the order the rows are read in does not count, each digest
taken as two 64-bit halves summed apart as ``numeric``, so that no sum overflows.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from benchmarks.pg_compare._model import ColumnDigest, TableData
from opus_import.importdb.pg_layout.names import quote_identifier

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    import psycopg

#: The function that writes a ``jsonb`` value canonically, made in the session's
#: temporary schema before anything is read (`create_canonical_json`); its body
#: names it literally.
CANONICAL_JSON_FUNCTION = 'pg_temp.pg_compare_canonical_json'

_CANONICAL_JSON_BODY = """
CREATE OR REPLACE FUNCTION pg_temp.pg_compare_canonical_json(value jsonb) RETURNS text
LANGUAGE plpgsql IMMUTABLE AS $function$
BEGIN
    RETURN CASE jsonb_typeof(value)
        WHEN 'object' THEN '{' || coalesce((
            SELECT string_agg(
                to_jsonb(entry.key)::text || ':' || pg_temp.pg_compare_canonical_json(entry.value),
                ',' ORDER BY entry.key COLLATE "C")
            FROM jsonb_each(value) AS entry), '') || '}'
        WHEN 'array' THEN '[' || coalesce((
            SELECT string_agg(pg_temp.pg_compare_canonical_json(item.value), ',' ORDER BY item.position)
            FROM jsonb_array_elements(value) WITH ORDINALITY AS item(value, position)), '') || ']'
        WHEN 'number' THEN trim_scale(value::numeric)::text
        ELSE value::text
    END;
END
$function$
"""

#: How a value of each type is rendered, ``{}`` standing for the column's expression.
_RENDERINGS = {
    'smallint': '({})::text',
    'integer': '({})::text',
    'bigint': '({})::text',
    'real': "encode(float8send(({})::double precision), 'hex')",
    'double precision': "encode(float8send({}), 'hex')",
    'numeric': 'trim_scale({})::text',
    'text': '({})::text',
    'character varying': '({})::text',
    'character': '({})::text',
    'bytea': "encode({}, 'hex')",
    'timestamp with time zone': (
        "CASE WHEN isfinite({0}) THEN to_char(({0}) AT TIME ZONE 'UTC', "
        "'YYYY-MM-DD HH24:MI:SS.US BC') ELSE ({0})::text END"
    ),
    'timestamp without time zone': (
        "CASE WHEN isfinite({0}) THEN to_char({0}, 'YYYY-MM-DD HH24:MI:SS.US BC') "
        'ELSE ({0})::text END'
    ),
    'date': "CASE WHEN isfinite({0}) THEN to_char({0}, 'YYYY-MM-DD BC') ELSE ({0})::text END",
    'jsonb': f'{CANONICAL_JSON_FUNCTION}({{}})',
    'json': '({})::text',
    'boolean': '({})::text',
}

#: A type modifier ``format_type`` writes after a type's name, and the precision a
#: timestamp's takes inside its name.
_MODIFIER = re.compile(r'\(\d+(,-?\d+)?\)')


def base_type(type_: str) -> str:
    """Return a column's type without its modifier.

    Parameters:
        type_: The type as ``format_type`` writes it: ``character varying(20)``,
            ``timestamp(0) with time zone``, ``numeric(9,3)``.

    Returns:
        The type's name: ``character varying``, ``timestamp with time zone``,
        ``numeric``.
    """
    return ' '.join(_MODIFIER.sub('', type_).split())


#: A type's name as ``format_type`` writes one that needs quoting: in double quotes, each
#: quote in it doubled.
_QUOTED_NAME = re.compile(r'"((?:[^"]|"")*)"')


def render(expression: str, type_: str, enums: Collection[str]) -> str:
    """Return the text a value is digested as.

    Parameters:
        expression: The SQL giving the value.
        type_: Its type, as ``format_type`` writes it: a type of the schema, which is on
            the search path, without the schema, and quoted where its name needs it
            (``"State"``).
        enums: The enum types of the schema, by their names as the catalog holds them
            (``State``), which render as their labels.

    Returns:
        The SQL giving the rendered text.

    Raises:
        ValueError: For a type no rule renders.
    """
    name = base_type(type_)
    quoted = _QUOTED_NAME.fullmatch(type_)
    if (name if quoted is None else quoted.group(1).replace('""', '"')) in enums:
        return f'({expression})::text'
    if name not in _RENDERINGS:
        raise ValueError(f'no rule renders a value of type {type_}')
    return _RENDERINGS[name].format(expression)


#: The characters a key of an unordered list's path may hold, so that it is written
#: into a path literal as it is.
_PATH_KEY = re.compile(r'[a-z_]+')


def render_unordered(expression: str, type_: str, path: Sequence[str]) -> str:
    """Return the text a JSON value is digested as, the list at a path sorted.

    The list's entries are sorted by their own canonical text and the whole is then
    written canonically, as any JSON value is; a value whose path does not lead to a list
    is written as it is. Only the one list is sorted: lists inside its entries, and every
    other list of the value, keep their order.

    Parameters:
        expression: The SQL giving the value.
        type_: Its type, ``jsonb`` or ``json``.
        path: The object keys leading from the value's top to the list.

    Returns:
        The SQL giving the rendered text.

    Raises:
        ValueError: For a column not of a JSON type, or a path key that is not plain
            lowercase letters and underscores.
    """
    name = base_type(type_)
    if name not in ('jsonb', 'json'):
        raise ValueError(f'an unordered list is read from a JSON column, not one of {type_}')
    if len(path) == 0 or not all(_PATH_KEY.fullmatch(key) for key in path):
        raise ValueError(f"an unordered list's path is plain keys, not {list(path)}")
    value = f'({expression})::jsonb'
    literal = "'{" + ','.join(path) + "}'"
    entries = (
        f'(SELECT coalesce(jsonb_agg(entry.value ORDER BY {CANONICAL_JSON_FUNCTION}'  # nosec B608 - fixed names, checked path
        f'(entry.value) COLLATE "C"), \'[]\'::jsonb) '
        f'FROM jsonb_array_elements({value} #> {literal}) AS entry)'
    )
    sorted_value = (
        f"CASE WHEN jsonb_typeof({value} #> {literal}) = 'array' "
        f'THEN jsonb_set({value}, {literal}, {entries}) ELSE {value} END'
    )
    return f'{CANONICAL_JSON_FUNCTION}({sorted_value})'


@dataclass(frozen=True)
class DigestedColumn:
    """One column as the digest reads it.

    Attributes:
        name: The column.
        rendered: The SQL giving its rendered text, over the table aliased ``t``.
    """

    name: str
    rendered: str


def _halves(text: str) -> tuple[str, str]:
    """Return the SQL summing the two 64-bit halves of an MD5 digest of some text."""
    return (
        f"sum(('x' || substr(md5({text}), 1, 16))::bit(64)::bigint)",
        f"sum(('x' || substr(md5({text}), 17, 16))::bit(64)::bigint)",
    )


def digest_statement(
    schema: str, table: str, columns: Sequence[DigestedColumn], identities: Sequence[str]
) -> str:
    """Return the statement that reduces a table's rows.

    Parameters:
        schema: The schema.
        table: The table.
        columns: The columns digested, in order.
        identities: The identity columns whose largest value is read.

    Returns:
        One ``SELECT`` giving the row count, the two halves of the rows' digest sum, then
        per column its NULL count and the two halves of its digest sum, then each
        identity column's largest value. Every name the inner selects expose is one it
        makes (``r<n>`` for a rendered column, ``i<n>`` for an identity, ``row_text``), so
        no column's own name can collide with one.
    """
    aliases = [f'r{position}' for position in range(len(columns))]
    identity_aliases = [f'i{position}' for position in range(len(identities))]
    pieces = [f"coalesce('V' || length({alias}) || ':' || {alias}, 'N')" for alias in aliases]
    row_text = ' || '.join(pieces) if len(pieces) > 0 else "''"
    selected = ['count(*)', *_halves('row_text')]
    for alias in aliases:
        selected += [f'count(*) - count({alias})', *_halves(alias)]
    selected += [f'max({alias})' for alias in identity_aliases]
    inner = ', '.join(
        [
            *(
                f'({column.rendered}) COLLATE "C" AS {alias}'
                for column, alias in zip(columns, aliases, strict=True)
            ),
            *(
                f't.{quote_identifier(name)} AS {alias}'
                for name, alias in zip(identities, identity_aliases, strict=True)
            ),
        ]
    )
    source = f'{quote_identifier(schema)}.{quote_identifier(table)}'
    rendered = f'SELECT {inner or "1"} FROM {source} AS t'  # nosec B608 - quoted identifiers
    return (
        f'SELECT {", ".join(selected)} FROM '  # nosec B608 - quoted identifiers
        f'(SELECT {row_text} AS row_text, * FROM ({rendered}) AS rendered) AS rows'
    )


def _sum_text(high: Any, low: Any) -> str:
    """Write a digest sum's two halves as one text."""
    return f'{0 if high is None else int(high)}:{0 if low is None else int(low)}'


def table_data(
    row: Sequence[Any], columns: Sequence[DigestedColumn], identities: Sequence[str]
) -> TableData:
    """Read the figures of a table from the row `digest_statement` returned.

    Parameters:
        row: The row.
        columns: The columns digested, in order.
        identities: The identity columns read.

    Returns:
        The table's figures.
    """
    count, high, low = row[0], row[1], row[2]
    digests = {}
    for position, column in enumerate(columns):
        nulls, column_high, column_low = row[3 + 3 * position : 6 + 3 * position]
        digests[column.name] = ColumnDigest(
            nulls=int(nulls), digest=_sum_text(column_high, column_low)
        )
    largest = row[3 + 3 * len(columns) :]
    return TableData(
        rows=int(count),
        digest=_sum_text(high, low),
        columns=digests,
        largest_ids={
            name: None if value is None else int(value)
            for name, value in zip(identities, largest, strict=True)
        },
    )


def create_canonical_json(connection: psycopg.Connection[Any]) -> None:
    """Make `CANONICAL_JSON_FUNCTION` in the session's temporary schema.

    Parameters:
        connection: The connection the digests are read on, outside any read-only
            transaction.
    """
    connection.execute(_CANONICAL_JSON_BODY)


def read_table_data(
    connection: psycopg.Connection[Any],
    schema: str,
    table: str,
    columns: Sequence[DigestedColumn],
    identities: Sequence[str],
) -> TableData:
    """Reduce one table's rows on the server.

    Parameters:
        connection: A connection on which `create_canonical_json` has run.
        schema: The schema.
        table: The table.
        columns: The columns digested, in order.
        identities: The identity columns whose largest value is read.

    Returns:
        The table's figures.
    """
    row = connection.execute(digest_statement(schema, table, columns, identities)).fetchone()
    assert row is not None
    return table_data(row, columns, identities)
