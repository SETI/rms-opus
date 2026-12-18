"""How a value is written to a row file, read back, and reduced to bytes for a checksum.

A row file holds one row a line and one field a tab, in the text form that both MySQL's
``LOAD DATA`` (``FIELDS TERMINATED BY '\\t' ESCAPED BY '\\\\'``) and PostgreSQL's ``COPY``
(its text format) read the same way: NULL is ``\\N``; in a value, a backslash, tab,
newline and carriage return are written ``\\\\``, ``\\t``, ``\\n`` and ``\\r``, the escapes
the two readers share; every other character is written as itself, in UTF-8.

Each kind of value is written so that both servers parse it back to the stored value:

- an integer in decimal, which neither server rounds;
- a ``double`` as Python's shortest round-trip form, from the value the driver parsed;
- a ``float`` read as ``CAST(column AS DOUBLE)``, which widens the 32-bit value exactly,
  and written the same way: the decimal text names that 32-bit value, so either server
  rounds it back to the same bits (MySQL's own text for a ``FLOAT`` has about six digits
  and does not);
- a ``datetime`` with as many fractional digits as the column keeps;
- binary as ``\\\\x`` and hexadecimal digits, which ``COPY`` reads as ``bytea`` and
  ``LOAD DATA`` reads into a variable that ``UNHEX`` turns back into the bytes;
- JSON as MySQL prints it, which both servers parse.

A NUL character cannot be held by a PostgreSQL text value, so a text value holding one is
refused, as is a JSON value holding the escape for one.

`TableDigest` reduces streamed rows to counts and checksums that do not depend on either
server's formatting: each value is first made canonical (`canonical_value`): an integer's
decimal digits, a number's IEEE 754 double bytes, text's UTF-8, binary's bytes, a time's
ISO form with microseconds (a time with a zone, as PostgreSQL returns a ``timestamptz``,
as its UTC time, which is how the copy reads a MySQL date and time), and JSON parsed and
written again with sorted keys and every number normalized. The checksums are sums of
128-bit BLAKE2b digests, so they do not depend on the order the rows arrive in.
"""

from __future__ import annotations

import datetime
import decimal
import hashlib
import json
import re
import struct
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from benchmarks.brand_copy._definition import Column, CopyError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

#: How a NULL is written in a row file.
NULL_FIELD = '\\N'

#: The prefix of a binary value in a row file: an escaped backslash, then ``x``.
BINARY_PREFIX = '\\\\x'

_ESCAPES = str.maketrans({'\\': '\\\\', '\t': '\\t', '\n': '\\n', '\r': '\\r'})
_UNESCAPES = {'\\': '\\', 't': '\t', 'n': '\n', 'r': '\r'}
_ESCAPE = re.compile(r'\\(.)', re.DOTALL)

#: The JSON escape for a NUL character, which PostgreSQL's ``jsonb`` refuses.
_JSON_NUL = '\\u0000'


def escape_text(value: str, where: str) -> str:
    """Write a text value for a row file.

    Parameters:
        value: The text.
        where: The table and column, for an error.

    Returns:
        The field.

    Raises:
        CopyError: If the text holds a NUL character.
    """
    if '\x00' in value:
        raise CopyError(
            f'{where}: a value holds a NUL character, which PostgreSQL text cannot hold'
        )
    return value.translate(_ESCAPES)


def unescape_field(text: str) -> str | None:
    """Read one field of a row file back as text.

    Parameters:
        text: The field as written.

    Returns:
        The value, or None for NULL.

    Raises:
        CopyError: For an escape the writer never writes.
    """
    if text == NULL_FIELD:
        return None

    def replace(match: re.Match[str]) -> str:
        """Undo one escape."""
        if match[1] not in _UNESCAPES:
            raise CopyError(f'unknown escape {match[0]!r} in a row file')
        return _UNESCAPES[match[1]]

    return _ESCAPE.sub(replace, text)


def _write_integer(value: Any) -> str:
    """Write an integer."""
    return str(int(value))


def _write_float(value: Any) -> str:
    """Write a number read as a double; its shortest form parses back to the same bits."""
    return repr(float(value))


def _write_decimal(value: Any) -> str:
    """Write a ``decimal`` in its own digits."""
    return str(value)


def _write_binary(value: Any) -> str:
    """Write bytes as ``bytea``'s hexadecimal form, its backslash escaped."""
    return BINARY_PREFIX + bytes(value).hex()


def _write_date(value: Any) -> str:
    """Write a date."""
    return str(value.isoformat())


def value_writer(column: Column, table: str) -> Callable[[Any], str]:
    """Return the function that writes one of a column's non-NULL values to a row file.

    Parameters:
        column: The column.
        table: Its table, for errors.

    Returns:
        A function from the value the MySQL driver returns to the field's text.

    Raises:
        CopyError: For a kind no rule writes.
    """
    where = f'{table}.{column.name}'
    kind = column.kind
    if kind == 'integer':
        return _write_integer
    if kind in ('float', 'double'):
        return _write_float
    if kind == 'decimal':
        return _write_decimal
    if kind in ('text', 'enum'):
        return lambda value: escape_text(str(value), where)
    if kind == 'binary':
        return _write_binary
    if kind == 'datetime':
        digits = column.datetime_precision or 0

        def write_datetime(value: Any) -> str:
            """Write a datetime with the column's fractional digits."""
            text = str(value.strftime('%Y-%m-%d %H:%M:%S'))
            if digits > 0:
                text += '.' + f'{value.microsecond:06d}'[:digits]
            return text

        return write_datetime
    if kind == 'date':
        return _write_date
    if kind == 'json':

        def write_json(value: Any) -> str:
            """Write JSON as MySQL printed it."""
            text = value.decode('utf-8') if isinstance(value, bytes) else str(value)
            if _JSON_NUL in text:
                raise CopyError(f'{where}: a JSON value holds \\u0000, which jsonb refuses')
            return escape_text(text, where)

        return write_json
    raise CopyError(f'{where}: no rule writes a {kind} value')


def select_expression(column: Column, quote: Callable[[str], str]) -> str:
    """Return how a column is selected so that its values arrive exactly.

    Parameters:
        column: The column.
        quote: The server's identifier quoting.

    Returns:
        The column, widened to a double when it is a ``float``, since MySQL's text for a
        ``FLOAT`` does not hold all of its bits.
    """
    name = quote(column.name)
    if column.kind == 'float':
        return f'CAST({name} AS DOUBLE)'
    return name


def _decimal_text(value: decimal.Decimal) -> str:
    """Return a number's canonical text: its value, without trailing zeros.

    Every digit is kept: the trailing zeros are taken off the digits themselves rather than
    by ``Decimal.normalize``, which rounds to the context's precision first. A zero is
    ``0``, or ``-0`` when signed.
    """
    sign, digits, exponent = value.as_tuple()
    if not value.is_finite():
        return str(value)
    if value.is_zero():
        return '-0' if sign else '0'
    kept = len(digits)
    while digits[kept - 1] == 0:
        kept -= 1
    assert isinstance(exponent, int)
    return str(decimal.Decimal((sign, digits[:kept], exponent + len(digits) - kept)))


def _canonical_json(value: Any, *, sort_keys: bool) -> str:
    """Write parsed JSON canonically, numbers by value.

    Parameters:
        value: JSON parsed by `parse_json`.
        sort_keys: Whether to sort an object's keys; when false they keep their order.

    Returns:
        The canonical text.
    """
    if isinstance(value, _Object):
        pairs = sorted(value.pairs, key=lambda pair: pair[0]) if sort_keys else value.pairs
        members = [
            json.dumps(key, ensure_ascii=False) + ':' + _canonical_json(item, sort_keys=sort_keys)
            for key, item in pairs
        ]
        return '{' + ','.join(members) + '}'
    if isinstance(value, list):
        return '[' + ','.join(_canonical_json(item, sort_keys=sort_keys) for item in value) + ']'
    if isinstance(value, decimal.Decimal):
        return _decimal_text(value)
    return json.dumps(value, ensure_ascii=False)


@dataclass(frozen=True)
class _Object:
    """A JSON object's members in the order they were written."""

    pairs: tuple[tuple[str, Any], ...]


def parse_json(text: str | bytes) -> Any:
    """Parse JSON keeping every number exact and every object's key order.

    Parameters:
        text: The JSON text.

    Returns:
        The value: an object as an `_Object`, a number as `decimal.Decimal`.
    """
    return json.loads(
        text,
        parse_float=decimal.Decimal,
        parse_int=decimal.Decimal,
        object_pairs_hook=lambda pairs: _Object(tuple(pairs)),
    )


def canonical_json(text: str | bytes, *, sort_keys: bool = True) -> str:
    """Return JSON text in canonical form.

    Parameters:
        text: The JSON text.
        sort_keys: Whether to sort object keys; when false, each server's key order is
            kept, so that two servers' orders can be compared.

    Returns:
        The canonical text.
    """
    return _canonical_json(parse_json(text), sort_keys=sort_keys)


def _text_bytes(value: Any) -> bytes:
    """Return text's UTF-8 bytes."""
    return value.encode('utf-8') if isinstance(value, str) else bytes(value)


def _number_bytes(value: Any) -> bytes:
    """Return a number's IEEE 754 double bytes."""
    return struct.pack('>d', float(value))


def _datetime_bytes(value: Any) -> bytes:
    """Return a datetime's ISO form with microseconds, a time with a zone as its UTC time."""
    if not isinstance(value, datetime.datetime):
        raise CopyError(f'expected a datetime, got {value!r}')
    moment: datetime.datetime = value
    if moment.tzinfo is not None:
        moment = moment.astimezone(datetime.UTC).replace(tzinfo=None)
    return moment.isoformat(sep=' ', timespec='microseconds').encode('ascii')


#: The function that makes each kind's value canonical.
_CANONICAL: dict[str, Callable[[Any], bytes]] = {
    'integer': lambda value: str(int(value)).encode('ascii'),
    'float': _number_bytes,
    'double': _number_bytes,
    'decimal': lambda value: _decimal_text(decimal.Decimal(value)).encode('ascii'),
    'text': _text_bytes,
    'enum': _text_bytes,
    'binary': lambda value: bytes(value),
    'datetime': _datetime_bytes,
    'date': lambda value: value.isoformat().encode('ascii'),
    'json': lambda value: canonical_json(value).encode('utf-8'),
}


def canonical_value(kind: str, value: Any) -> bytes:
    """Reduce a non-NULL value to the bytes its checksum is taken over.

    Parameters:
        kind: The column's kind (`Column.kind`).
        value: The value as a driver returned it: a float column's as a double, a JSON
            column's as its text.

    Returns:
        The canonical bytes, the same for the same stored value on either server.
    """
    return _CANONICAL[kind](value)


#: The checksums' width.
DIGEST_BYTES = 16
_MODULUS = 1 << (8 * DIGEST_BYTES)


def _digest(data: bytes) -> int:
    """Return a 128-bit BLAKE2b digest as a number."""
    return int.from_bytes(hashlib.blake2b(data, digest_size=DIGEST_BYTES).digest(), 'big')


@dataclass
class ColumnDigest:
    """One column's NULL count and checksums.

    Attributes:
        nulls: How many values were NULL.
        checksum: The sum of the canonical values' digests.
        order_checksum: For a JSON column, the same with each object's keys in the order
            the server printed them; zero for any other kind.
    """

    nulls: int = 0
    checksum: int = 0
    order_checksum: int = 0


@dataclass
class TableDigest:
    """A table's row count and checksums, accumulated from rows in any order.

    Attributes:
        kinds: Each column's kind, in the order a row's values arrive.
        rows: How many rows were added.
        row_checksum: The sum of each whole row's digest, so values moved between rows
            are caught as well as values changed.
        columns: Each column's digest.
    """

    kinds: tuple[str, ...]
    rows: int = 0
    row_checksum: int = 0
    columns: list[ColumnDigest] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Start one empty digest per column."""
        if len(self.columns) == 0:
            self.columns = [ColumnDigest() for _ in self.kinds]

    def add(self, values: Sequence[Any]) -> None:
        """Add one row.

        Parameters:
            values: Its values, in column order; None for NULL.
        """
        parts = []
        for kind, value, column in zip(self.kinds, values, self.columns, strict=True):
            if value is None:
                column.nulls += 1
                parts.append(b'N')
                continue
            canonical = canonical_value(kind, value)
            column.checksum = (column.checksum + _digest(canonical)) % _MODULUS
            if kind == 'json':
                ordered = canonical_json(value, sort_keys=False).encode('utf-8')
                column.order_checksum = (column.order_checksum + _digest(ordered)) % _MODULUS
            parts.append(b'V' + len(canonical).to_bytes(8, 'big') + canonical)
        self.rows += 1
        self.row_checksum = (self.row_checksum + _digest(b''.join(parts))) % _MODULUS

    def to_json(self, names: Sequence[str]) -> dict[str, Any]:
        """Return the digest in a JSON-ready form.

        Parameters:
            names: The columns' names, in order.

        Returns:
            The rows, the row checksum and, per column, its NULL count and checksums, each
            checksum in hexadecimal.
        """
        return {
            'rows': self.rows,
            'row_checksum': f'{self.row_checksum:032x}',
            'columns': {
                name: {
                    'nulls': column.nulls,
                    'checksum': f'{column.checksum:032x}',
                    'order_checksum': f'{column.order_checksum:032x}',
                }
                for name, column in zip(names, self.columns, strict=True)
            },
        }
