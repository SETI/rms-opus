################################################################################
#
# tools/sql_dialect/__init__.py
#
# The SQL that differs between the database brands the web application runs on.
#
################################################################################

"""The SQL that differs between MySQL and PostgreSQL, behind one object per brand.

`opus_app.apps.tools.sql_builder` renders every construct whose text depends on the
brand through the dialect `current` returns, which is chosen by the vendor of Django's
default connection. No other code asks which brand it runs on: a caller that needs a
brand-specific behavior, such as a statement time limit, asks the dialect for it.

A dialect is stateless, and reading the vendor needs no connection to the server, so
`current` is cheap and safe to call while a statement is being assembled.

The unit suite pins each dialect's text, and the integration suite pins MySQL's. The two
dialects' statements reach the same rows. MySQL's dialect renders optimizer hints, of
which PostgreSQL has no form, so its dialect drops them; where MySQL has a statement of
its own (``REPLACE INTO``, the multi-table ``DELETE``, ``DELETE ... LIMIT``), PostgreSQL's
dialect reaches the same rows through standard SQL.

Text is compared without regard to case, and in a string-search column that is not ASCII
without regard to accents; each brand does this by its own means. On MySQL an ASCII
column's collation ignores case and trailing spaces, and the string-search columns that
are not ASCII have the collation ``utf8mb4_0900_ai_ci``, which ignores case and accents.
On PostgreSQL every such column (every ASCII column and every string-search column) is
``COLLATE "C"`` and has its btree index on ``upper(column)``, and an ASCII column holds
ASCII text alone, with no trailing space; the dialect compares through ``upper()``,
matches patterns on ``upper()`` of both sides, gives the caller's text ``COLLATE "C"`` so
that the database's default collation plays no part, sorts by ``upper(column)`` before
the column, runs regular expressions with ``~*`` after translating them
(`opus_app.apps.tools.icu_regex`),
and folds a caller's text for a column that is not ASCII toward the ASCII text
``utf8mb4_0900_ai_ci`` finds it equal to
(`opus_app.apps.tools.sql_dialect.postgresql.PostgreSQLDialect.search_comparable`). The
stored value is not folded, and ``upper()`` under ``"C"`` changes ASCII letters alone, so
a letter outside ASCII stored in a string-search column keeps its accent and its case on
PostgreSQL. A number, a JSON value or a mult field's text column is matched through its
text (`opus_app.apps.tools.sql_dialect.base.SQLDialect.text_form`): MySQL converts it to text
where a pattern is compared with it, and PostgreSQL's dialect casts it to text.

A dialect also recognizes the brand's errors (a statement out of time, a lock wait that
timed out, a deadlock, a missing table): MySQL's driver puts an error number in the
exception's first argument, and psycopg's error, which Django raises its own from,
carries a SQLSTATE.

The abstract dialect and the constants the brands share are in
`opus_app.apps.tools.sql_dialect.base`, each brand's dialect in a module of its own
(`opus_app.apps.tools.sql_dialect.mysql`, `opus_app.apps.tools.sql_dialect.postgresql`),
and the folding of a caller's text in `opus_app.apps.tools.sql_dialect.folding`. This
package names what callers use.
"""

from django.db import connection

from opus_app.apps.tools.sql_dialect.base import (
    JOIN_KINDS,
    MYSQL_DEADLOCK,
    MYSQL_EXECUTION_TIME_EXCEEDED,
    MYSQL_LOCK_WAIT_TIMEOUT,
    MYSQL_TABLE_NOT_EXISTS,
    POSTGRESQL_DEADLOCK_DETECTED,
    POSTGRESQL_LOCK_NOT_AVAILABLE,
    POSTGRESQL_QUERY_CANCELED,
    POSTGRESQL_UNDEFINED_TABLE,
    SEPARATOR,
    Fragment,
    LockWaitLimit,
    SQLDialect,
)
from opus_app.apps.tools.sql_dialect.folding import ascii_comparable
from opus_app.apps.tools.sql_dialect.mysql import MySQLDialect
from opus_app.apps.tools.sql_dialect.postgresql import PostgreSQLDialect

__all__ = [
    'JOIN_KINDS',
    'MYSQL_DEADLOCK',
    'MYSQL_EXECUTION_TIME_EXCEEDED',
    'MYSQL_LOCK_WAIT_TIMEOUT',
    'MYSQL_TABLE_NOT_EXISTS',
    'POSTGRESQL_DEADLOCK_DETECTED',
    'POSTGRESQL_LOCK_NOT_AVAILABLE',
    'POSTGRESQL_QUERY_CANCELED',
    'POSTGRESQL_UNDEFINED_TABLE',
    'SEPARATOR',
    'Fragment',
    'LockWaitLimit',
    'MySQLDialect',
    'PostgreSQLDialect',
    'SQLDialect',
    'ascii_comparable',
    'current',
    'for_vendor',
]

_DIALECTS: dict[str, SQLDialect] = {
    dialect.vendor: dialect for dialect in (MySQLDialect(), PostgreSQLDialect())
}


def for_vendor(vendor: str) -> SQLDialect:
    """Return the dialect of a Django database vendor.

    Parameters:
        vendor: A value of ``connection.vendor``, ``mysql`` or ``postgresql``.

    Returns:
        The vendor's dialect.

    Raises:
        ValueError: If the vendor is neither.
    """
    if vendor not in _DIALECTS:
        raise ValueError(f'No SQL dialect for the database vendor {vendor!r}')
    return _DIALECTS[vendor]


def current() -> SQLDialect:
    """Return the dialect of Django's default connection, without connecting to the server.

    Returns:
        The dialect of ``django.db.connection.vendor``.

    Raises:
        ValueError: If the connection's vendor is neither MySQL nor PostgreSQL.
    """
    return for_vendor(connection.vendor)
