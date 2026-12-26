"""A ``real`` read as MySQL reads a ``FLOAT``, and the ``options`` of a libpq connection."""

import struct

import pytest

from opus_support import libpq_options, mysql_float


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        (b'0.2391209', 0.239121),
        (b'0.118000016', 0.118),
        (b'1', 1.0),
        (b'1234567', 1234570.0),
        (b'-3.4028235e+38', -3.40282e38),
        (b'1e-45', 1.4013e-45),
        (b'Infinity', float('inf')),
    ],
)
def test__mysql_float(text: bytes, expected: float) -> None:
    """The stored single-precision value, to 6 significant digits."""
    assert mysql_float(text) == expected
    assert mysql_float(memoryview(text)) == expected


def test__mysql_float_rounds_the_stored_value_not_its_text() -> None:
    """The text names a binary32 value; that value, not the text, is what is rounded."""
    stored = struct.unpack('f', struct.pack('f', 0.1234565))[0]
    assert mysql_float(repr(stored).encode()) == float(f'{stored:.6g}')


@pytest.mark.parametrize(
    ('settings', 'expected'),
    [
        ({}, ''),
        ({'TimeZone': 'UTC'}, '-c TimeZone=UTC'),
        (
            {'search_path': '"opus"', 'lock_timeout': '50000'},
            '-c search_path="opus" -c lock_timeout=50000',
        ),
        (
            {'default_transaction_isolation': 'read committed'},
            r'-c default_transaction_isolation=read\ committed',
        ),
        ({'search_path': '"a\tb\\c"'}, '-c search_path="a\\\tb\\\\c"'),
    ],
    ids=['none', 'one', 'two-in-order', 'space', 'tab-and-backslash'],
)
def test__libpq_options(settings: dict[str, str], expected: str) -> None:
    """One ``-c`` argument a setting, white space and backslashes escaped."""
    assert libpq_options(settings) == expected
