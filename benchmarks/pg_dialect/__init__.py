"""Translate the MySQL statements of a benchmark capture into PostgreSQL statements.

A capture (`benchmarks.query_capture`) holds the statements MySQL's general log wrote
while the web scenarios ran, every parameter already a MySQL literal. `translate` turns
one of them into the statement PostgreSQL is to run over the same rows, or into a named
reason it is not: the statement is not replayed (session state, transaction control,
DDL, the log's ``None``), or it is refused because it holds a construct no rule covers.

The statement is read by a lexer (`tokenize`) that knows MySQL's string literals with
backslash escapes, backquoted identifiers, numbers, comments and optimizer hints, and
every rule works on its tokens. Each MySQL-only construct has one named rule (`RULES`),
and a translation records the rules that changed it. An unknown function, a MySQL-only
keyword or operator, or a sort key that does not resolve to a column the text profile
lists is refused by name, never passed through. Any word that is neither a keyword nor
a function is an identifier, so an identifier that spells a keyword must be backquoted,
as MySQL requires of its reserved words.

Text columns are ``COLLATE "C"`` on the PostgreSQL side. The text profile
(`TextProfile`), measured from the stored rows, says for each column whether byte order
reproduces MySQL's order and whether it can be NULL. Where byte order does not, an
``ORDER BY`` key on the column sorts by ``upper(column)``, which is
``ascii_general_ci``'s order for ASCII text; where nothing reproduces it, or the column
held no value to measure, the key is left and the translation is flagged `FLAG_ORDER`.
A key that can be NULL gets ``NULLS FIRST`` ascending and ``NULLS LAST`` descending,
where MySQL puts NULLs. ``=`` against a string literal is left as written. ``LIKE`` on a
column the profile sorts by ``upper()`` becomes ``upper(column) LIKE upper(pattern)``,
which that column's ``upper()`` index can serve; any other ``LIKE`` becomes ``ILIKE``.
An ``enum`` sorts by member position on both servers, but MySQL compares it by its
string in ``MIN``, ``MAX``, ``<``, ``<=``, ``>``, ``>=`` and ``BETWEEN``, and with a number
by its member index, so those uses are refused.

The captured statements name their tables without a schema. The PostgreSQL side holds
them in a schema named as the MySQL schema is, which a runner selects with
`session_settings`; a statement that names a schema is translated only when it names
that one. Identifiers are always emitted double-quoted, in their exact case.

``python -m benchmarks.pg_dialect CAPTURE... --profile PROFILE [--show refused|all]``
prints, for each capture, its statements per class and outcome, per rule, per flag and
per refusal reason.
"""

from benchmarks.pg_dialect._lexer import RefusedError, Token, TokenKind, tokenize
from benchmarks.pg_dialect._profile import (
    ColumnOrder,
    ColumnProfile,
    TextProfile,
    quote_identifier,
    session_settings,
)
from benchmarks.pg_dialect._report import Counts, count, format_counts, main
from benchmarks.pg_dialect._result import (
    FLAG_ORDER,
    FLAG_REGEX,
    REFUSALS,
    RULES,
    Outcome,
    StatementClass,
    Translation,
)
from benchmarks.pg_dialect._translate import NOT_RECORDED_TEXT, translate

__all__ = [
    'FLAG_ORDER',
    'FLAG_REGEX',
    'NOT_RECORDED_TEXT',
    'REFUSALS',
    'RULES',
    'ColumnOrder',
    'ColumnProfile',
    'Counts',
    'Outcome',
    'RefusedError',
    'StatementClass',
    'TextProfile',
    'Token',
    'TokenKind',
    'Translation',
    'count',
    'format_counts',
    'main',
    'quote_identifier',
    'session_settings',
    'tokenize',
    'translate',
]
