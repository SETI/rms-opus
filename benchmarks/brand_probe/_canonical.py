"""Canonical row text, so that the same value read by either driver gives the same text.

A row's canonical text is a JSON array with one entry per column: ``null`` for SQL NULL,
otherwise a pair ``[TAG, TEXT]``. The tag keeps values of different kinds apart (the
text ``'1'`` is not the number 1); the text is the value written one way only:

=====  ==============================================  ====================================
Tag    Python value from either driver                 Text
=====  ==============================================  ====================================
``n``  ``int``, ``bool``, ``Decimal``, ``float``       The exact decimal value, fixed-point,
                                                       without trailing zeros; ``0`` for any
                                                       zero; ``NaN``, ``Infinity``,
                                                       ``-Infinity``
``n``  ``float`` in a single-precision column          The 32-bit value rounded to
                                                       `SINGLE_DIGITS` significant digits,
                                                       then as above
``s``  ``str`` (text, ``enum``)                        The string itself
``b``  ``bytes``, ``bytearray``, ``memoryview``        Lower-case hexadecimal
``t``  ``datetime.datetime``                           ``YYYY-MM-DD HH:MM:SS.ffffff``, an
                                                       aware value converted to UTC first
``d``  ``datetime.date``                               ``YYYY-MM-DD``
``h``  ``datetime.time``, ``datetime.timedelta``       ``[-]HH:MM:SS.ffffff``, hours as many
                                                       digits as needed
``j``  JSON text or a parsed JSON value                The document parsed (numbers as exact
                                                       decimals) and written with sorted
                                                       keys, no spaces, and every number as
                                                       a ``n`` text
``x``  anything else                                   ``TYPE:str(value)``, which no value
                                                       of another type matches
=====  ==============================================  ====================================

A ``float`` is written by its shortest round-trip form (``repr``), so a double reads
the same from either driver. A boolean is a number, since MySQL has no boolean type and
returns ``tinyint(1)`` as 0 or 1. An integer and a ``Decimal`` of the same value give the
same text, since MySQL and PostgreSQL type an aggregate's result differently.

**Single precision.** MySQL's text protocol prints a ``FLOAT`` column's value to
`SINGLE_DIGITS` significant digits (``1.23457`` for the 32-bit value nearest 1.2345678),
which MySQLdb parses into the double nearest that decimal. PostgreSQL prints a ``real``
by the shortest decimal that reads back as the same 32-bit value, which psycopg parses
into a double that rounds to that 32-bit value. In a column the result set describes as
single-precision both are taken to 32 bits and written to `SINGLE_DIGITS` digits: the
PostgreSQL value is then the 32-bit value correctly rounded, and the MySQL value is
MySQL's own six digits, because any decimal of `SINGLE_DIGITS` digits survives the trip
through 32 bits (C's ``FLT_DIG``). The two agree wherever MySQL's six digits are the
32-bit value correctly rounded.

**JSON.** In a column the result set describes as JSON, a string or bytes value is
parsed and a value the driver parsed already is taken as it is. The probe's PostgreSQL
connections return ``json`` and ``jsonb`` as text (`register_json_as_text`), as MySQLdb
returns MySQL's ``JSON``, so both sides parse the same way, and a JSON ``null`` stays
apart from SQL NULL.

A statement's rows have two checksums (`RowChecksums`): one over the rows in the order
returned, and one over their sorted multiset. Each row's canonical text is hashed with
BLAKE2b to 16 bytes; the ordered checksum is the BLAKE2b of those digests in order, the
multiset checksum the BLAKE2b of them sorted.
"""

from __future__ import annotations

import datetime
import decimal
import hashlib
import json
import math
import struct
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

#: The significant digits a single-precision value is written with: C's ``FLT_DIG``, the
#: most that any decimal keeps through a 32-bit float and back, and the digits MySQL's
#: text protocol prints a ``FLOAT`` with.
SINGLE_DIGITS = 6

#: The bytes of a row digest and of a checksum.
DIGEST_BYTES = 16

_SINGLE = struct.Struct('<f')


class ColumnClass(StrEnum):
    """How a result column's values are canonicalized, from the result set's column type."""

    #: By each value's Python type.
    VALUE = 'value'
    #: A single-precision float column: MySQL ``FLOAT``, PostgreSQL ``real``.
    SINGLE = 'single'
    #: A JSON column: MySQL ``JSON``, PostgreSQL ``json`` or ``jsonb``.
    JSON = 'json'


@dataclass(frozen=True)
class RowChecksums:
    """A statement's rows, summarized.

    Attributes:
        rows: How many rows.
        ordered: The hexadecimal checksum over the rows in the order returned.
        multiset: The hexadecimal checksum over the rows sorted.
    """

    rows: int
    ordered: str
    multiset: str


def _decimal_text(value: decimal.Decimal) -> str:
    """Write a decimal exactly: fixed-point, no trailing zeros, ``0`` for any zero."""
    if value.is_nan():
        return 'NaN'
    if value.is_infinite():
        return 'Infinity' if value > 0 else '-Infinity'
    if value.is_zero():
        return '0'
    text = format(value, 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return text


def _float_text(value: float) -> str:
    """Write a double by its exact decimal value as the shortest round-trip form gives it."""
    if math.isnan(value):
        return 'NaN'
    if math.isinf(value):
        return 'Infinity' if value > 0 else '-Infinity'
    if value == 0:
        return '0'
    if value.is_integer():
        return str(int(value))
    return _decimal_text(decimal.Decimal(repr(value)))


def number_text(value: int | float | decimal.Decimal) -> str:
    """Write a number as the ``n`` text of the canonical form.

    Parameters:
        value: An integer, boolean, double or decimal.

    Returns:
        Its exact decimal value, fixed-point and without trailing zeros; ``0`` for any
        zero; ``NaN``, ``Infinity`` or ``-Infinity`` for those. A double is taken at the
        decimal value of its shortest round-trip form.
    """
    if isinstance(value, bool):
        return '1' if value else '0'
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _float_text(value)
    return _decimal_text(value)


def single_text(value: float) -> str:
    """Write a single-precision value: its 32-bit value to `SINGLE_DIGITS` digits.

    Parameters:
        value: A double read from a single-precision column.

    Returns:
        The ``n`` text of the 32-bit float nearest ``value``, rounded to `SINGLE_DIGITS`
        significant digits; a value beyond the 32-bit range is written as a double.
    """
    try:
        narrowed = _SINGLE.unpack(_SINGLE.pack(value))[0]
    except OverflowError:
        return _float_text(value)
    if not math.isfinite(narrowed):
        return _float_text(narrowed)
    return _decimal_text(decimal.Decimal(format(narrowed, f'.{SINGLE_DIGITS}g')))


def _duration_text(microseconds: int) -> str:
    """Write a signed number of microseconds as ``[-]HH:MM:SS.ffffff``."""
    sign = '-' if microseconds < 0 else ''
    seconds, fraction = divmod(abs(microseconds), 1_000_000)
    minutes, second = divmod(seconds, 60)
    hours, minute = divmod(minutes, 60)
    return f'{sign}{hours:02d}:{minute:02d}:{second:02d}.{fraction:06d}'


def json_text(value: Any) -> str:
    """Write a parsed JSON value canonically.

    Parameters:
        value: What `json.loads` returns, with numbers as ``int``, ``float`` or
            ``Decimal``.

    Returns:
        Compact JSON with sorted keys, and every number written as its ``n`` text.
    """
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (int, float, decimal.Decimal)):
        return number_text(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return '[' + ','.join(json_text(item) for item in value) + ']'
    if isinstance(value, dict):
        return (
            '{'
            + ','.join(
                f'{json.dumps(str(key), ensure_ascii=False)}:{json_text(value[key])}'
                for key in sorted(value)
            )
            + '}'
        )
    return json.dumps(f'{type(value).__name__}:{value}', ensure_ascii=False)


def _other(value: Any) -> list[str]:
    """Tag a value of a type the canonical form does not know."""
    return ['x', f'{type(value).__name__}:{value}']


def canonical_value(value: Any) -> list[str] | None:
    """Canonicalize one value by its Python type (`ColumnClass.VALUE`).

    Parameters:
        value: A value either driver returned.

    Returns:
        None for SQL NULL, else the ``[TAG, TEXT]`` pair the module's table gives.
    """
    if value is None:
        return None
    if isinstance(value, (bool, int, float, decimal.Decimal)):
        return ['n', number_text(value)]
    if isinstance(value, str):
        return ['s', value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return ['b', bytes(value).hex()]
    if isinstance(value, datetime.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(datetime.UTC).replace(tzinfo=None)
        return ['t', value.isoformat(sep=' ', timespec='microseconds')]
    if isinstance(value, datetime.date):
        return ['d', value.isoformat()]
    if isinstance(value, datetime.time):
        clock = (value.hour * 3600 + value.minute * 60 + value.second) * 1_000_000
        return ['h', _duration_text(clock + value.microsecond)]
    if isinstance(value, datetime.timedelta):
        whole = (value.days * 86_400 + value.seconds) * 1_000_000
        return ['h', _duration_text(whole + value.microseconds)]
    return _other(value)


def canonical_single(value: Any) -> list[str] | None:
    """Canonicalize one value of a single-precision column (`ColumnClass.SINGLE`).

    Parameters:
        value: A value either driver returned.

    Returns:
        For a ``float``, its `single_text`; any other value as `canonical_value` gives it.
    """
    if isinstance(value, float):
        return ['n', single_text(value)]
    return canonical_value(value)


def canonical_json(value: Any) -> list[str] | None:
    """Canonicalize one value of a JSON column (`ColumnClass.JSON`).

    Parameters:
        value: JSON text as a string or bytes, or a value a driver parsed already.

    Returns:
        None for SQL NULL; else ``['j', TEXT]`` with the document's `json_text`, its
        numbers parsed as exact decimals. Text that does not parse is tagged ``x``.
    """
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).decode('utf-8')
    if isinstance(value, str):
        try:
            value = json.loads(value, parse_float=decimal.Decimal)
        except json.JSONDecodeError:
            return _other(value)
    return ['j', json_text(value)]


_CANONICALIZERS: dict[ColumnClass, Callable[[Any], list[str] | None]] = {
    ColumnClass.VALUE: canonical_value,
    ColumnClass.SINGLE: canonical_single,
    ColumnClass.JSON: canonical_json,
}


def canonical_row(row: Sequence[Any], classes: Sequence[ColumnClass]) -> str:
    """Return a row's canonical text.

    Parameters:
        row: The row's values, as a driver returned them.
        classes: Each column's class, in the same order.

    Returns:
        The compact JSON array of the columns' canonical forms.

    Raises:
        ValueError: If the row and the classes differ in length.
    """
    return json.dumps(
        [_CANONICALIZERS[column](value) for column, value in zip(classes, row, strict=True)],
        ensure_ascii=False,
        separators=(',', ':'),
    )


def checksum_rows(
    rows: Sequence[Sequence[Any]], classes: Sequence[ColumnClass], *, keep: int = 0
) -> tuple[RowChecksums, list[str]]:
    """Checksum a statement's rows, keeping the canonical text of the first few.

    Parameters:
        rows: The rows, in the order returned.
        classes: Each column's class.
        keep: How many of the first rows' canonical texts to return.

    Returns:
        The checksums, and the canonical texts of the first ``keep`` rows.
    """
    ordered = hashlib.blake2b(digest_size=DIGEST_BYTES)
    digests: list[bytes] = []
    kept: list[str] = []
    for row in rows:
        text = canonical_row(row, classes)
        digest = hashlib.blake2b(text.encode('utf-8'), digest_size=DIGEST_BYTES).digest()
        ordered.update(digest)
        digests.append(digest)
        if len(kept) < keep:
            kept.append(text)
    digests.sort()
    multiset = hashlib.blake2b(b''.join(digests), digest_size=DIGEST_BYTES)
    return RowChecksums(len(digests), ordered.hexdigest(), multiset.hexdigest()), kept
