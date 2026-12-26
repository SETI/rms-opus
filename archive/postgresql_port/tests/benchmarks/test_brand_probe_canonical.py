"""How the probe writes a row so that the same value from either driver gives the same text."""

import datetime
import decimal
import hashlib
import json
import struct

import pytest

from benchmarks.brand_probe import (
    SINGLE_DIGITS,
    ColumnClass,
    canonical_row,
    checksum_rows,
    number_text,
    single_text,
)
from benchmarks.brand_probe._canonical import DIGEST_BYTES, canonical_json, canonical_value

SINGLE = struct.Struct('<f')
VALUE = ColumnClass.VALUE


def _narrow(value: float) -> float:
    """Return the 32-bit float nearest a double."""
    return float(SINGLE.unpack(SINGLE.pack(value))[0])


def _shortest(exact: float) -> str:
    """Return the shortest decimal that reads back as a 32-bit value, as PostgreSQL prints a real."""
    for digits in range(1, 10):
        text = format(exact, f'.{digits}g')
        if _narrow(float(text)) == exact:
            return text
    raise AssertionError(f'no decimal of nine digits reads back as {exact!r}')


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        (5, '5'),
        (-12, '-12'),
        (True, '1'),
        (False, '0'),
        (decimal.Decimal('5.000'), '5'),
        (decimal.Decimal('-1.50'), '-1.5'),
        (decimal.Decimal('0.00'), '0'),
        (decimal.Decimal('1E+3'), '1000'),
        (decimal.Decimal('NaN'), 'NaN'),
        (1.5, '1.5'),
        (-0.0, '0'),
        (1e20, '100000000000000000000'),
        (1e23, '100000000000000000000000'),
        (3.0, '3'),
        (1e-7, '0.0000001'),
        (0.1, '0.1'),
        (float('inf'), 'Infinity'),
        (float('-inf'), '-Infinity'),
        (float('nan'), 'NaN'),
    ],
    ids=[
        'int',
        'negative-int',
        'true',
        'false',
        'decimal-trailing-zeros',
        'negative-decimal',
        'decimal-zero',
        'decimal-exponent',
        'decimal-nan',
        'double',
        'negative-zero',
        'large-double',
        'whole-double-above-its-exact-integer',
        'whole-double',
        'small-double',
        'shortest-double',
        'infinity',
        'negative-infinity',
        'nan',
    ],
)
def test_a_number_is_written_by_its_exact_value(
    value: int | float | decimal.Decimal, expected: str
) -> None:
    """Every numeric type either driver returns is written as one fixed-point decimal."""
    assert number_text(value) == expected


def test_an_integer_and_a_decimal_of_one_value_give_one_row() -> None:
    """MySQL may return a sum as a decimal where PostgreSQL returns a bigint."""
    assert canonical_row([3], [VALUE]) == canonical_row([decimal.Decimal('3.0')], [VALUE])


def test_a_string_of_a_number_is_not_the_number() -> None:
    """The tag keeps text and numbers apart."""
    assert canonical_row(['1'], [VALUE]) != canonical_row([1], [VALUE])


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        (None, None),
        ('Saturn', ['s', 'Saturn']),
        (b'\x00\xff', ['b', '00ff']),
        (memoryview(b'\x0a'), ['b', '0a']),
        (
            datetime.datetime(2020, 1, 2, 3, 4, 5, 6),
            ['t', '2020-01-02 03:04:05.000006'],
        ),
        (
            datetime.datetime(
                2020, 1, 2, 5, 4, 5, tzinfo=datetime.timezone(datetime.timedelta(hours=2))
            ),
            ['t', '2020-01-02 03:04:05.000000'],
        ),
        (datetime.date(2020, 1, 2), ['d', '2020-01-02']),
        (datetime.time(1, 2, 3, 4), ['h', '01:02:03.000004']),
        (datetime.timedelta(hours=-1, seconds=1), ['h', '-00:59:59.000000']),
        (datetime.timedelta(days=2), ['h', '48:00:00.000000']),
        (complex(1, 2), ['x', 'complex:(1+2j)']),
    ],
    ids=[
        'null',
        'string',
        'bytes',
        'memoryview',
        'datetime',
        'aware-datetime',
        'date',
        'time',
        'negative-duration',
        'long-duration',
        'unknown-type',
    ],
)
def test_a_value_is_written_by_its_python_type(value: object, expected: list[str] | None) -> None:
    """Each Python type has one canonical tag and text."""
    assert canonical_value(value) == expected


def test_mysql_s_six_digits_and_postgresql_s_shortest_form_give_one_single() -> None:
    """The two texts of the 32-bit value nearest 1.2345678 canonicalize alike."""
    exact = _narrow(1.2345678)
    assert single_text(float('1.23457')) == single_text(float(_shortest(exact)))


def test_every_sampled_32_bit_value_reads_alike_from_both_drivers() -> None:
    """Across exponents and signs, MySQL's correctly rounded digits meet PostgreSQL's shortest."""
    disagreements = []
    for bits in range(0, 0x7F800000, 32749):
        for sign in (0, 0x80000000):
            exact = float(struct.unpack('<f', struct.pack('<I', bits | sign))[0])
            mysql = float(format(exact, f'.{SINGLE_DIGITS}g'))
            postgresql = float(_shortest(exact))
            if single_text(mysql) != single_text(postgresql):
                disagreements.append((exact, mysql, postgresql))
    assert disagreements == []


def test_a_single_beyond_the_32_bit_range_is_written_as_a_double() -> None:
    """A value no real can hold is not silently turned into infinity."""
    assert single_text(1e300) == number_text(1e300)


def test_a_single_precision_column_differs_from_a_double_one() -> None:
    """In a double column, MySQL's six digits and the shortest form are different values."""
    exact = _narrow(1.2345678)
    shortest = float(_shortest(exact))
    assert canonical_row([1.23457], [VALUE]) != canonical_row([shortest], [VALUE])


def test_json_text_and_a_parsed_document_give_one_value() -> None:
    """Key order, spacing and how a number is written do not matter; the document does."""
    text = '{"b": 1.50, "a": [1, null, "x"]}'
    parsed = {'a': [1, None, 'x'], 'b': decimal.Decimal('1.5')}
    assert canonical_json(text) == canonical_json(parsed)


def test_json_is_written_with_sorted_keys_and_exact_numbers() -> None:
    """The canonical text of a document is compact JSON with ``n`` texts for numbers."""
    assert canonical_json(b'{"z": true, "a": 1e2}') == ['j', '{"a":100,"z":true}']


def test_a_json_null_is_not_sql_null() -> None:
    """The document ``null`` is a value; a NULL column is not."""
    assert canonical_json('null') == ['j', 'null']


def test_json_text_that_does_not_parse_is_kept_apart() -> None:
    """Text a JSON column should never hold is tagged as unknown rather than dropped."""
    assert canonical_json('{nope') == ['x', 'str:{nope']


def test_a_row_is_a_compact_json_array_of_its_columns() -> None:
    """The row text is what the kept-rows files hold."""
    row = canonical_row([1, None, '{"a":1}'], [VALUE, VALUE, ColumnClass.JSON])
    assert json.loads(row) == [['n', '1'], None, ['j', '{"a":1}']]


def test_a_row_and_its_column_classes_must_agree_in_length() -> None:
    """A row the description does not describe is refused."""
    with pytest.raises(ValueError, match='is longer than argument 1'):
        canonical_row([1, 2], [VALUE])


ROWS: list[list[object]] = [[1, 'a'], [2, 'b'], [2, 'b'], [3, None]]
CLASSES = [VALUE, VALUE]


def test_reordered_rows_keep_the_multiset_checksum() -> None:
    """The multiset checksum ignores order."""
    reordered = [ROWS[3], ROWS[1], ROWS[0], ROWS[2]]
    first, _ = checksum_rows(ROWS, CLASSES)
    second, _ = checksum_rows(reordered, CLASSES)
    assert first.multiset == second.multiset


def test_reordered_rows_change_the_ordered_checksum() -> None:
    """The ordered checksum follows order."""
    reordered = [ROWS[3], ROWS[1], ROWS[0], ROWS[2]]
    first, _ = checksum_rows(ROWS, CLASSES)
    second, _ = checksum_rows(reordered, CLASSES)
    assert first.ordered != second.ordered


def test_a_duplicated_row_changes_the_multiset_checksum() -> None:
    """A multiset counts each row as often as it appears."""
    first, _ = checksum_rows([[1], [1], [2]], [VALUE])
    second, _ = checksum_rows([[1], [2], [2]], [VALUE])
    assert first.multiset != second.multiset


def test_the_same_values_from_two_drivers_give_one_checksum() -> None:
    """A decimal count and an integer count of the same rows are one result."""
    first, _ = checksum_rows([[decimal.Decimal('2'), 'x']], CLASSES)
    second, _ = checksum_rows([[2, 'x']], CLASSES)
    assert first == second


def test_the_first_rows_are_kept_as_their_canonical_texts() -> None:
    """Only as many rows as asked for are kept, in the order returned."""
    checksums, kept = checksum_rows(ROWS, CLASSES, keep=2)
    assert kept == ['[["n","1"],["s","a"]]', '[["n","2"],["s","b"]]']
    assert checksums.rows == len(ROWS)


def test_no_rows_have_checksums_too() -> None:
    """An empty result is counted and checksummed like any other."""
    checksums, _ = checksum_rows([], CLASSES)
    empty = hashlib.blake2b(b'', digest_size=DIGEST_BYTES).hexdigest()
    assert (checksums.rows, checksums.ordered, checksums.multiset) == (0, empty, empty)
