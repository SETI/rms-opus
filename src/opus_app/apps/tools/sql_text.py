################################################################################
#
# tools/sql_text.py
#
# How a caller's text is compared with a column's, and a column's distinct values.
#
################################################################################

"""Compare a column's text with a caller's, and list a column's distinct values.

These build on `opus_app.apps.tools.sql_builder`'s expressions, and their text depends on
the brand more than any other construct's: MySQL's collations ignore case, and for the
string-search columns that are not ASCII accents too, while PostgreSQL compares through
``upper()`` and folds a caller's text (`opus_app.apps.tools.sql_dialect`). Each renders
through the dialect of the connection's brand.
"""

from collections.abc import Sequence
from typing import Any

from opus_app.apps.tools import sql_dialect
from opus_app.apps.tools.sql_builder import Expr, FromSource, combine_exprs, quote_identifier


def search_comparable(text: str, *, equality: bool) -> str:
    """Return a caller's text as a string search compares it with a column that is not ASCII.

    A string search of such a column ignores accents and case, as the collation
    ``utf8mb4_0900_ai_ci`` weighs them. On MySQL that is the column's collation, and the
    text is bound as it is. On PostgreSQL the column is compared byte by byte through
    ``upper()``, and the text is folded toward the ASCII text that collation finds it
    equal to (`opus_app.apps.tools.sql_dialect.PostgreSQLDialect.search_comparable`); the
    stored value is not folded.

    Parameters:
        text: The text the caller gave, before any escaping.
        equality: True for ``=``; False for the text of a ``LIKE`` pattern.

    Returns:
        The text to escape and bind.
    """
    return sql_dialect.current().search_comparable(text, equality=equality)


def text_equals(column_expr: Expr, text: str | None, *, pad_space: bool = True) -> Expr:
    """Return the condition that a text column equals a caller's text, ignoring case.

    Renders `<column> = %s` on MySQL, whose collation ignores case (and, for an ASCII
    column, trailing spaces), and `upper(<column>) = upper(%s COLLATE "C")` on PostgreSQL,
    the text without its trailing spaces when `pad_space` is true. The column is an ASCII
    column or a string-search column; on PostgreSQL such a column's index, where it has
    one, is on ``upper(<column>)``.

    Parameters:
        column_expr: The column.
        text: The text, already folded for the column (`ascii_comparable`,
            `search_comparable`); None matches nothing.
        pad_space: True for an ASCII column; False for a column that is not ASCII, whose
            trailing spaces the comparison keeps on both brands.
    """
    sql, params = sql_dialect.current().text_equal(column_expr.sql, text, pad_space=pad_space)
    return Expr(sql, [*column_expr.params, *params])


def text_in(column_expr: Expr, texts: Sequence[str]) -> Expr:
    """Return the condition that an ASCII column equals one of some texts, ignoring case.

    Renders `<column> IN %s` on MySQL, with the texts as given, as `in_sequence` does,
    and `upper(<column>) = ANY(%s)` on PostgreSQL, with the texts in upper case and
    without trailing spaces.

    Parameters:
        column_expr: The ASCII column.
        texts: The texts, already folded (`ascii_comparable`), bound as one parameter.
    """
    sql, params = sql_dialect.current().text_in(column_expr.sql, texts)
    return Expr(sql, [*column_expr.params, *params])


def text_like(column_expr: Expr, pattern: str, *, negated: bool = False) -> Expr:
    """Return the condition that a string-search column matches a pattern, ignoring case.

    Renders `<column> LIKE %s` (`NOT LIKE` when negated) on MySQL and `upper(<column>)
    LIKE upper(%s COLLATE "C")` on PostgreSQL.

    Parameters:
        column_expr: The column.
        pattern: The ``LIKE`` pattern, its literal characters escaped with a backslash.
        negated: True for ``NOT LIKE``.
    """
    sql, params = sql_dialect.current().text_like(column_expr.sql, pattern, negated=negated)
    return Expr(sql, [*column_expr.params, *params])


def regex_match(column_expr: Expr, pattern: str) -> Expr:
    """Return the condition that a string-search column matches a regular expression.

    Renders `<column> RLIKE %s` on MySQL and `<column> ~* %s` on PostgreSQL; both ignore
    case. The pattern is the dialect's form of the caller's
    (`opus_app.apps.tools.sql_dialect.SQLDialect.regular_expression`).

    Parameters:
        column_expr: The column.
        pattern: The pattern, as the brand's engine reads it.
    """
    sql, params = sql_dialect.current().regex_match(column_expr.sql, pattern)
    return Expr(sql, [*column_expr.params, *params])


def text_form(column_expr: Expr) -> Expr:
    """Return a column that is neither an ASCII nor a string-search column, as text.

    Renders the column itself on MySQL, which converts a number, a JSON value or a mult
    field's column to text where `text_like`, `text_equals` or `regex_match` compares it
    with the caller's text, and ``CAST(<column> AS text) COLLATE "C"`` on PostgreSQL
    (`opus_app.apps.tools.sql_dialect.PostgreSQLDialect.text_form`), which those take as
    they take a string-search column.

    Parameters:
        column_expr: The column.
    """
    return Expr(sql_dialect.current().text_form(column_expr.sql), list(column_expr.params))


def text_sort_keys(column_expr: Expr) -> list[Expr]:
    """Return the sort terms that order an ASCII or string-search column without regard to case.

    The column alone on MySQL, whose collation ignores case; `upper(<column>)` and then
    the column on PostgreSQL, whose byte order would put every lower-case letter after
    every upper-case one. Each term takes the sort's direction.

    Parameters:
        column_expr: The column, which takes no parameters.

    Raises:
        ValueError: If the column carries parameters, which each term would repeat.
    """
    if column_expr.params:
        raise ValueError('text_sort_keys takes no parameters')
    return [Expr(key, []) for key in sql_dialect.current().text_sort_keys(column_expr.sql)]


def distinct_values(
    column_name: str,
    from_source: FromSource,
    alias: str,
    conditions: Sequence[Expr],
    match: Expr | None,
    *,
    prefix: bool,
    limit: int,
    max_execution_time: int,
    text: bool,
    declared_text: bool,
    nullable: bool,
    upper_indexed: bool = False,
    match_ignores_case: bool = False,
) -> tuple[str, list[Any]]:
    """Return the `(sql, params)` of a statement listing a column's distinct values.

    The values meet the conditions and the match, come sorted, and are at most `limit`
    many. On MySQL the statement is `SELECT /*+ MAX_EXECUTION_TIME(<ms>) */ DISTINCT
    <column> FROM <source> WHERE <conditions> AND <match> ORDER BY <column> LIMIT
    <limit>`. On PostgreSQL a text column's values come, over a join or from a table no
    index of which leads with ``upper(<column>)`` (`upper_indexed`), or with a match that
    may tell spellings apart (`match_ignores_case`), from a `SELECT DISTINCT ON
    (upper(<column>))`; over a single table with no match or a prefix, from a
    recursive statement that steps through the column's ``upper()`` index from one
    distinct value to the next; and over a single table with another match, from that
    stepping, keeping the values that meet the match and stopping once it has `limit` of
    them or has taken a cap of steps, or from the `SELECT DISTINCT ON` when the cap cut
    the stepping off. Another column's come from a `SELECT DISTINCT`, of its text form
    when its model field is text
    (`opus_app.apps.tools.sql_dialect.PostgreSQLDialect.distinct_values`). The caller
    sets the PostgreSQL statement's time limit with the dialect's `time_limit`.

    Parameters:
        column_name: The column.
        from_source: The column's table, under `alias`, with any joins.
        alias: The name `from_source` gives the column's table.
        conditions: The conditions every row read must meet, such as a category's body.
        match: The condition the value must meet, naming the column as
            ``<alias>.<column_name>``, or None for every value.
        prefix: Whether the match is a pattern the value must begin with, whose range of
            the column's index PostgreSQL can seek to.
        limit: How many values to return at most.
        max_execution_time: The statement's time limit, in milliseconds.
        text: Whether the column is an ASCII or string-search column
            (`opus_app.apps.tools.db_utils.is_text_search_column`), compared through
            ``upper()`` on PostgreSQL.
        declared_text: Whether the column's model field is text, whose values are
            strings on both brands (`opus_app.apps.tools.db_utils.is_text_column`).
        nullable: Whether the column may hold NULL, which decides where PostgreSQL's
            indexes on it put NULL.
        upper_indexed: Whether an index of the column's table leads with ``upper()`` of
            the column in the order PostgreSQL's statement steps through
            (`opus_app.apps.tools.sql_dialect.SQLDialect.column_leads_upper_index`).
            Without one, PostgreSQL reads the rows with `SELECT DISTINCT ON` whatever the
            match, which is always safe, so false is the default; MySQL's statement does
            not use it.
        match_ignores_case: Whether the match gives the same answer for every spelling of
            a value that ``upper()`` finds equal on PostgreSQL, which steps through one
            spelling of each value and tests the match on it. Without it, PostgreSQL
            reads the rows with `SELECT DISTINCT ON`, which is always safe, so false is
            the default; MySQL's statement does not use it.

    Raises:
        ValueError: If the limit or the time limit is not an `int`, or the dialect refuses
            it (`opus_app.apps.tools.sql_dialect.SQLDialect.distinct_values`).
    """
    if not isinstance(limit, int) or not isinstance(max_execution_time, int):
        raise ValueError(f'The limits must be ints: {limit!r}, {max_execution_time!r}')
    quote_identifier(column_name)
    quote_identifier(alias)
    source = from_source.render()
    # Each of several conditions is one term of their AND, in parentheses, since one may be
    # clauses joined by OR; a single condition is passed as it is.
    condition = combine_exprs(list(conditions), 'AND') if conditions else None
    return sql_dialect.current().distinct_values(
        (alias, column_name),
        source,
        condition,
        match,
        joined=bool(from_source.joins),
        prefix=prefix,
        limit=limit,
        max_execution_time=max_execution_time,
        text=text,
        declared_text=declared_text,
        nullable=nullable,
        upper_indexed=upper_indexed,
        match_ignores_case=match_ignores_case,
    )
