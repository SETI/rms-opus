################################################################################
#
# tools/sql_dialect/folding.py
#
# A caller's text folded toward ASCII, and a single-precision value's text as MySQL
# gives it.
#
################################################################################

"""A caller's text as an ASCII column compares it, and a ``FLOAT`` as MySQL's client reads it.

`ascii_comparable` is the same on both brands. The tables and `_ascii_form` are what
`opus_app.apps.tools.sql_dialect.postgresql.PostgreSQLDialect.search_comparable` folds a
caller's text with for a string-search column that is not ASCII, toward the ASCII text
MySQL's ``utf8mb4_0900_ai_ci`` would match it with. `mysql_float` gives a ``real``
PostgreSQL sends the value MySQL's client would read for the ``FLOAT``.
"""

import string
import struct
import unicodedata

from opus_support import UNSTORED_ASCII_CHARACTER

#: The ASCII control characters MySQL's ``utf8mb4_0900_ai_ci`` ignores in ``=``, NUL among
#: them; tab, line feed, vertical tab, form feed and carriage return it weighs.
_IGNORED_CONTROLS = frozenset(
    [*(chr(c) for c in range(0x00, 0x09)), *(chr(c) for c in range(0x0E, 0x20)), '\x7f']
)

#: The Latin letters outside ASCII that ``utf8mb4_0900_ai_ci`` weighs as ASCII letters and
#: Unicode does not decompose, with those letters (measured with MySQL's
#: ``WEIGHT_STRING``).
_ASCII_LETTERS = {
    'Æ': 'AE',
    'æ': 'ae',
    'Ð': 'D',
    'ð': 'd',
    'Ø': 'O',
    'ø': 'o',
    'Đ': 'D',
    'đ': 'd',
    'Ħ': 'H',
    'ħ': 'h',
    'Ŀ': 'L',
    'ŀ': 'l',
    'Ł': 'L',
    'ł': 'l',
    'Œ': 'OE',
    'œ': 'oe',
}

#: The character a caller's character with no ASCII form becomes in
#: `PostgreSQLDialect.search_comparable`: the replacement character, which no column
#: holding ASCII text alone holds, so text with it equals no value and a pattern with it
#: matches none.
_UNMATCHED_CHARACTER = '\ufffd'

#: The table that puts ASCII letters, and nothing else, in upper case.
_ASCII_UPPER = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)

#: The table that puts ASCII letters, and nothing else, in lower case.
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def mysql_float(text: bytes | bytearray | memoryview) -> float:
    """Return a single-precision value's text as MySQL gives a ``FLOAT``: to 6 digits.

    MySQL sends a ``FLOAT`` to its client rounded to 6 significant digits; PostgreSQL
    sends a ``real`` with as many as it takes to name the stored value, up to 9. The text
    is read back to the stored binary32 value, which it names exactly, and that value is
    rounded to 6 significant digits. A search still compares the stored value with its
    bounds on both brands; only what the client reads is rounded.

    Parameters:
        text: The ``real``'s text, as PostgreSQL sends it.

    Returns:
        The value MySQL's client would read.
    """
    stored = struct.unpack('f', struct.pack('f', float(bytes(text))))[0]
    return float(f'{stored:.6g}')


def ascii_comparable(text: str, *, compatibility: bool) -> str:
    """Return text as it may be compared with a column in the ASCII character set.

    The text is decomposed, its combining marks dropped, and a character that has no
    ASCII form becomes `opus_support.UNSTORED_ASCII_CHARACTER`. The folding is the same
    on both brands; `opus_app.apps.tools.sql_builder.ascii_comparable` documents it.

    Parameters:
        text: A value the caller gave, to be bound as a parameter.
        compatibility: True to decompose compatibility characters as well; False for
            canonical decomposition alone, for a regular expression.

    Returns:
        The folded text.
    """
    decomposed = unicodedata.normalize('NFKD' if compatibility else 'NFD', text)
    return ''.join(
        c if c.isascii() else UNSTORED_ASCII_CHARACTER
        for c in decomposed
        if not unicodedata.combining(c)
    )


def _ascii_form(char: str, *, expand: bool) -> str:
    """Return the ASCII text a character outside ASCII compares equal with, or the unstored one.

    Parameters:
        char: The character, which is neither a mark, a control nor a space separator.
        expand: True to allow more than one character (``=``); False for one (``LIKE``).

    Returns:
        The ASCII form, or `_UNMATCHED_CHARACTER` when there is none.
    """
    form = _ASCII_LETTERS.get(char)
    if form is None:
        decomposed = unicodedata.normalize('NFKD', char)
        form = ''.join(
            _ASCII_LETTERS.get(c, c if c.isascii() or not expand else c.casefold())
            for c in decomposed
            if not unicodedata.combining(c)
        )
    if not form.isascii() or ' ' in form or (len(form) != 1 and not expand) or not form:
        return _UNMATCHED_CHARACTER
    return form
