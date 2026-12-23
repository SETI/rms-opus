"""Identifier quoting and the name of everything the PostgreSQL layout creates.

PostgreSQL keeps an index, a sequence and a table in one namespace per schema, and does
not rename a table's indexes, constraints or identity sequence with the table. So every
name the layout gives is generated from the table's name and, for an index or a foreign
key, its columns, by one function (`pg_name`): the parts joined by ``__``, and, past
PostgreSQL's 63 bytes, cut and given a digest of the whole so that two long names stay
apart. A renamed table's objects can be renamed to the names the new table name gives.

The suffix says what an object is, as PostgreSQL's own generated names do: ``pkey`` the
primary key, ``key`` a unique index, ``idx`` a plain one, ``fkey`` a foreign key, ``seq``
an identity's sequence, and ``upper`` after an index's own name its ``upper()`` twin.
An enum type is the table's and column's names joined.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

#: The longest identifier PostgreSQL keeps whole, in bytes.
PG_NAME_BYTES = 63

#: The hexadecimal digits of the digest that keeps a shortened name unique.
NAME_DIGEST_DIGITS = 8

#: What joins the parts of a generated name.
NAME_SEPARATOR = '__'

#: The suffixes of the generated names (see the module's description).
PRIMARY_KEY_SUFFIX = 'pkey'
UNIQUE_INDEX_SUFFIX = 'key'
PLAIN_INDEX_SUFFIX = 'idx'
FOREIGN_KEY_SUFFIX = 'fkey'
SEQUENCE_SUFFIX = 'seq'
UPPER_TWIN_SUFFIX = 'upper'


def pg_name(*parts: str) -> str:
    """Join name parts with ``__`` into one PostgreSQL identifier.

    Parameters:
        parts: The parts, such as a table's and a column's names.

    Returns:
        The joined name; one longer than `PG_NAME_BYTES` is cut, at a character's
        boundary, and given ``_`` and the first `NAME_DIGEST_DIGITS` hexadecimal digits
        of the whole name's SHA-256, so that it is exactly `PG_NAME_BYTES` long or less.
    """
    name = NAME_SEPARATOR.join(parts)
    encoded = name.encode('utf-8')
    if len(encoded) <= PG_NAME_BYTES:
        return name
    digest = hashlib.sha256(encoded).hexdigest()[:NAME_DIGEST_DIGITS]
    kept = encoded[: PG_NAME_BYTES - NAME_DIGEST_DIGITS - 1].decode('utf-8', 'ignore')
    return f'{kept}_{digest}'


def primary_key_parts(table: str) -> tuple[str, ...]:
    """Return the parts a table's primary key is named from.

    Parameters:
        table: The table's name.

    Returns:
        The table's name and `PRIMARY_KEY_SUFFIX`.
    """
    return (table, PRIMARY_KEY_SUFFIX)


def index_parts(table: str, columns: Sequence[str], *, unique: bool) -> tuple[str, ...]:
    """Return the parts an index is named from.

    Parameters:
        table: The table's name.
        columns: The index's columns, in key order.
        unique: Whether the index is unique.

    Returns:
        The table's name, the columns', and `UNIQUE_INDEX_SUFFIX` or `PLAIN_INDEX_SUFFIX`.
    """
    return (table, *columns, UNIQUE_INDEX_SUFFIX if unique else PLAIN_INDEX_SUFFIX)


def upper_twin_parts(index: Sequence[str]) -> tuple[str, ...]:
    """Return the parts an index's ``upper()`` twin is named from.

    Parameters:
        index: The parts the index itself is named from.

    Returns:
        Those parts and `UPPER_TWIN_SUFFIX`.
    """
    return (*index, UPPER_TWIN_SUFFIX)


def foreign_key_name(table: str, columns: Sequence[str]) -> str:
    """Return a foreign key's name.

    Parameters:
        table: The referencing table's name.
        columns: The referencing columns, in order.

    Returns:
        `pg_name` of the table, the columns and `FOREIGN_KEY_SUFFIX`.
    """
    return pg_name(table, *columns, FOREIGN_KEY_SUFFIX)


def sequence_name(table: str, column: str) -> str:
    """Return the name of an identity column's sequence.

    Parameters:
        table: The table's name.
        column: The identity column's name.

    Returns:
        `pg_name` of the table, the column and `SEQUENCE_SUFFIX`.
    """
    return pg_name(table, column, SEQUENCE_SUFFIX)


def enum_type_name(table: str, column: str) -> str:
    """Return the name of the enum type made for a column.

    Parameters:
        table: The table's name.
        column: The column's name.

    Returns:
        `pg_name` of the two.
    """
    return pg_name(table, column)


def quote_identifier(name: str) -> str:
    """Render an identifier for PostgreSQL: double-quoted, in its exact case.

    Parameters:
        name: The identifier.

    Returns:
        The quoted identifier, with any ``"`` in it doubled.
    """
    return '"' + name.replace('"', '""') + '"'


def qualified(schema: str, name: str) -> str:
    """Return a schema-qualified PostgreSQL name.

    Parameters:
        schema: The schema.
        name: The table, view, type, sequence or collation.

    Returns:
        Both, quoted, joined by a dot.
    """
    return f'{quote_identifier(schema)}.{quote_identifier(name)}'


def quote_literal(text: str) -> str:
    """Quote a string literal for a session with ``standard_conforming_strings`` on.

    Parameters:
        text: The text.

    Returns:
        The literal, each single quote doubled.
    """
    return "'" + text.replace("'", "''") + "'"
