"""How the database server compares two strings, for code that compares them itself.

Every OPUS string column but the ASCII ones compares strings without regard to case and
accents: on MySQL through the collation ``utf8mb4_0900_ai_ci``, and on PostgreSQL through
the layout's collations and ``upper()`` (`opus_import.importdb.pg_layout.column_types`).
The import keys its cache of a field's mult values this way, so that a value the server's
unique key would call a duplicate finds the row already there, and the web application
keys its in-memory copies of the import's tables this way, so that a lookup finds what a
query would. An ASCII column ignores case only (on MySQL through `ASCII_COLLATION`, on
PostgreSQL through ``upper()`` under ``"C"``); `UNSTORED_ASCII_CHARACTER` is the one
ASCII character none may hold.
"""

from __future__ import annotations

import unicodedata

#: The character no ASCII column holds. The import refuses a value carrying it, and the
#: web application binds it in place of a character that has no ASCII form, so that it
#: matches nothing.
UNSTORED_ASCII_CHARACTER = '\x7f'

#: MySQL's collation of every column in the ASCII character set. The import creates such
#: a column with it on MySQL, and the web application's models name it as the column's
#: ``db_collation``. On PostgreSQL the import gives such a column the collation ``"C"``.
ASCII_COLLATION = 'ascii_general_ci'


def collation_key(text: str) -> str:
    """Return the form of a string that the server's collation compares.

    The server compares strings without regard to case and accents (on MySQL with
    ``utf8mb4_0900_ai_ci``, on PostgreSQL with an ICU collation of primary strength), so
    two strings it calls equal have the same key here. The key is not the collation in
    full: it does not ignore what the collation ignores, such as a soft hyphen or an ASCII
    control character, and it maps some characters onto others the collation keeps apart
    (``¨`` onto a space). Two strings of printable ASCII have equal keys exactly when the
    collation calls them equal.

    Parameters:
        text: The string to compare.

    Returns:
        The string with its accents removed and its case folded.
    """
    decomposed = unicodedata.normalize('NFKD', text)
    return ''.join(char for char in decomposed if not unicodedata.combining(char)).casefold()
