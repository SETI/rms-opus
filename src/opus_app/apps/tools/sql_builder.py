################################################################################
#
# tools/sql_builder.py
#
# Composable assembly of the raw SQL the OPUS API issues through
# django.db.connection.cursor().
#
################################################################################

"""Assemble raw SQL from structure instead of from string concatenation.

Most of the OPUS API is served by hand-written SQL rather than by the ORM: the
search results live in ``search_results``, which has no Django model and is joined as
one search's rows (:func:`search_results_source`), and the queries that join a search
to its results are wide joins over the generated ``obs_*`` tables that are far clearer
as SQL than as ORM expressions.

This module is the one place allowed to turn Python values into SQL text. Every
call site elsewhere describes the *structure* of its statement -- these columns,
this join, that condition -- and this module renders it. That gives three
properties uniformly, none of which a concatenating call site can be checked for
by inspection:

* **Identifiers are quoted and validated.** Every table, column and alias goes
  through :func:`quote_identifier`, which rejects anything outside
  ``[A-Za-z0-9_]`` before the dialect quotes it. Neither brand's quoting escapes a
  quote character *inside* a name, so validation, not quoting, is what closes that
  hole. It matters here because several identifiers are computed at runtime: the
  column names that come from the ``param_info`` table.
* **Values are always parameters.** Anything that is data is rendered as ``%s``
  and collected into a parameter list; the module never formats a value into SQL
  text. There are exactly **two** exceptions, and both are numbers that shape the
  statement rather than data it operates on, so both are checked with
  ``isinstance(..., int)`` before being rendered literally: ``LIMIT``/``OFFSET``
  (see :meth:`Select.limit`) and the statement time limit (given to the
  :class:`Select` constructor), which MySQL's ``MAX_EXECUTION_TIME`` optimizer hint
  carries. PostgreSQL has no such hint; there the caller sets ``statement_timeout``
  through the dialect.

  ``LIMIT`` is literal although MySQL and mysqlclient both take an ``int`` placeholder
  there: mysqlclient interpolates client-side and quotes anything that is not a number,
  producing ``LIMIT '1'`` and a syntax error. The ``isinstance`` check is therefore the
  guarantee, and the literal states it rather than leaning on the driver's types.
* **Parameters come out in placeholder order.** A statement is rendered in a fixed
  clause order and each clause contributes its parameters at the point its
  placeholders appear, so a caller cannot get the ordering wrong by appending a
  parameter to the wrong list.

Every construct whose text depends on the database brand -- identifier quoting, the
join and index hints, the time limit, ``IN`` with a sequence parameter, the write that
replaces rows holding a unique key, the ``DELETE`` through a join, JSON, longitude
arithmetic and the place of NULL in a sort -- is rendered by the dialect of the
connection's brand (`opus_app.apps.tools.sql_dialect`). The statement's structure, and
so the order of its parameters, is the same on every brand. How text compares, and the
listing of a column's distinct values, are built from these expressions by
`opus_app.apps.tools.sql_text`.

The rendering conventions (a comma with no following space between list items,
``=`` with no surrounding spaces between two columns, spaces around an operator
that compares a column with a parameter) are the SQL text the integration suite
pins.

The expression layer is deliberately small: it has no construct that its call sites
in ``search``, ``results``, ``cart``, ``metadata`` and ``tools`` do not use.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from opus_app.apps.tools import sql_dialect
from opus_app.apps.tools.sql_dialect import SEPARATOR
from opus_import import list_junctions

#: The only identifier shape OPUS uses. Table, column and alias names come from
#: the generated models, from the `param_info` table, and from names computed at
#: runtime; none of them ever needs a character outside this set, so anything else
#: is a bug or an injection attempt rather than an exotic identifier.
_IDENTIFIER_RE = re.compile(r'\A[A-Za-z0-9_]+\Z')

#: Operators that may appear between two rendered expressions. Restricting the set
#: means `binary_op` cannot be handed arbitrary SQL text through its operator.
_BINARY_OPERATORS = frozenset(['=', '<', '<=', '>', '>=', '+', '-', 'LIKE', 'NOT LIKE', 'RLIKE'])

#: The alias one search's rows of ``search_results`` are joined under
#: (`search_results_source`), whose ``id`` is the observation's ``obs_general.id`` and
#: whose ``sort_order`` is the observation's position in the search's order, 1, 2, 3, ....
SEARCH_RESULTS_ALIAS = 'results'


class SQLIdentifierError(ValueError):
    """Raised when a name that is about to be used as an SQL identifier is unsafe."""


def quote_identifier(name: str) -> str:
    """Return `name` quoted for use as an identifier, rejecting unsafe names.

    Parameters:
        name: The table, column or alias name to quote.

    Returns:
        The name quoted by the dialect, in backticks on MySQL and in double quotes on
        PostgreSQL.

    Raises:
        SQLIdentifierError: If the name is not a string made up solely of ASCII
            letters, digits and underscores.
    """
    if not isinstance(name, str) or not _IDENTIFIER_RE.match(name):
        raise SQLIdentifierError(f'Unsafe SQL identifier: {name!r}')
    return sql_dialect.current().quote_identifier(name)


class Expr(NamedTuple):
    """A rendered SQL expression and the parameters its placeholders consume.

    This is a tuple of `(sql, params)` so that the search query builders can keep
    returning that pair to their callers while still handing this module something
    it can compose.
    """

    sql: str
    params: list[Any]


def column(name: str, table: str | None = None) -> Expr:
    """Return a reference to a column, optionally qualified by its table.

    Parameters:
        name: The column name, or the alias of a computed SELECT column.
        table: The table (or table alias) that owns it, or None to leave the
            reference unqualified -- used for a `SELECT ... AS x` alias referred
            to later in `GROUP BY`/`ORDER BY`, and for the columns of a statement
            that names only one table.
    """
    if table is None:
        return Expr(quote_identifier(name), [])
    return Expr(f'{quote_identifier(table)}.{quote_identifier(name)}', [])


def value(val: Any) -> Expr:
    """Return a placeholder that carries `val` as a parameter."""
    return Expr('%s', [val])


def ascii_comparable(text: str, *, compatibility: bool = True) -> str:
    """Return text as it may be compared with a column in the ASCII character set.

    An ASCII column holds ASCII text alone on both brands, and MySQL refuses to compare
    one with text holding any other character ("illegal mix of collations"). The text is
    folded toward ASCII as the accent-blind ``utf8mb4_0900_ai_ci`` compares it: decomposed
    (NFKD), with the combining marks dropped, so ``Müller`` compares as ``Muller``, the
    ligature U+FB01 as ``fi`` and the full-width U+FF21 as ``A``; the comparison ignores
    the case. A character that still has no ASCII form becomes
    `opus_support.UNSTORED_ASCII_CHARACTER`, which the import refuses in an ASCII column
    and ``LIKE`` and a regular expression read as itself, so it matches nothing and the
    comparison finds what it finds for any value the column does not hold: ``=`` and
    ``LIKE`` no row with the character, ``NOT LIKE`` every row.

    A regular expression is folded with canonical decomposition alone (NFD,
    `compatibility` False): the accents still go, but a compatibility character is not
    mapped onto its ASCII form, which may be an operator (the full-width full stop U+FF0E
    would be ``.``, which matches any character). Such a character becomes
    `opus_support.UNSTORED_ASCII_CHARACTER` and matches only itself, which no stored
    value holds.

    The folding is the same on both brands (`opus_app.apps.tools.sql_dialect`), and the
    folded text is compared through `opus_app.apps.tools.sql_text.text_equals`,
    `opus_app.apps.tools.sql_text.text_in` and `opus_app.apps.tools.sql_text.text_like`,
    which ignore case on both.

    Parameters:
        text: A value the caller gave, to be bound as a parameter.
        compatibility: True to decompose compatibility characters as well (NFKD), for a
            value compared literally; False for canonical decomposition alone (NFD), for
            a regular expression.

    Returns:
        The folded text, in ASCII.
    """
    return sql_dialect.ascii_comparable(text, compatibility=compatibility)


def ascii_collation_key(text: str) -> str:
    """Return the form of text that a comparison with an ASCII column sees.

    Two strings have equal keys exactly when an ASCII column's collation
    (`opus_support.ASCII_COLLATION`) calls their `ascii_comparable` forms equal: the folded text, its trailing
    spaces dropped (the collation pads with spaces) and its letters in lower case (the
    collation ignores case). A value read from such a column is its own folded form, so
    a stored OPUS ID and every caller's spelling that finds it have the same key.

    Parameters:
        text: A value the caller gave, or one read from an ASCII column.

    Returns:
        The key, in ASCII.
    """
    return ascii_comparable(text).rstrip(' ').lower()


def count_star() -> Expr:
    """Return `COUNT(*)`."""
    return Expr('COUNT(*)', [])


def _function(func_name: str, *args: Expr) -> Expr:
    """Return `func_name(arg, ...)` with the arguments' parameters in order."""
    params: list[Any] = []
    for arg in args:
        params += arg.params
    rendered = SEPARATOR.join(arg.sql for arg in args)
    return Expr(f'{func_name}({rendered})', params)


def count_distinct(expr: Expr) -> Expr:
    """Return `COUNT(DISTINCT expr)`."""
    return Expr(f'COUNT(DISTINCT {expr.sql})', list(expr.params))


def sum_of(expr: Expr) -> Expr:
    """Return `SUM(expr)`."""
    return _function('SUM', expr)


def min_of(expr: Expr) -> Expr:
    """Return `MIN(expr)`."""
    return _function('MIN', expr)


def max_of(expr: Expr) -> Expr:
    """Return `MAX(expr)`."""
    return _function('MAX', expr)


def json_extract_first(expr: Expr) -> Expr:
    """Return the first element of a JSON array of integers, compared as an integer.

    Renders `JSON_EXTRACT(expr, "$[0]")` on MySQL and `(expr->>0)::integer` on
    PostgreSQL. A MULTIGROUP field has no single value to sort or join on, so the first
    element of its list stands in for it.
    """
    return Expr(sql_dialect.current().json_first_element(expr.sql), list(expr.params))


def angular_separation(longitude_column: Expr, target_longitude: float) -> Expr:
    """Return the angular distance in degrees between a column and a longitude.

    Renders `ABS(MOD(%s - <column> + 540., 360.) - 180.)` on MySQL, which maps the
    difference of two angles into [0, 180] regardless of how either one wraps
    through 360 degrees, and the same arithmetic in ``double precision`` on PostgreSQL
    (`opus_app.apps.tools.sql_dialect.PostgreSQLDialect.angular_separation`). Longitude
    searches compare this distance against the half-width of the user's range and of the
    observation's own range, which is what makes a search that straddles 0 degrees work.
    """
    return Expr(*sql_dialect.current().angular_separation(longitude_column, target_longitude))


def binary_op(left: Expr, operator: str, right: Expr) -> Expr:
    """Return `left <operator> right`, with spaces around the operator.

    Parameters:
        left: The left-hand expression.
        operator: One of the operators in `_BINARY_OPERATORS`.
        right: The right-hand expression.

    Raises:
        ValueError: If the operator is not one this module renders.
        NotImplementedError: For ``LIKE``, ``NOT LIKE`` and ``RLIKE`` on PostgreSQL.
    """
    if operator not in _BINARY_OPERATORS:
        raise ValueError(f'Unsupported SQL operator: {operator!r}')
    rendered = sql_dialect.current().operator(operator)
    return Expr(f'{left.sql} {rendered} {right.sql}', list(left.params) + list(right.params))


def columns_equal(left: Expr, right: Expr) -> Expr:
    """Return `left=right` for two column references, with no surrounding spaces.

    Kept distinct from `binary_op(left, '=', right)` because a join condition and
    a comparison against user data are different things: this one takes no
    parameters at all, which is the property that makes a join condition safe.
    """
    if left.params or right.params:
        raise ValueError('columns_equal takes no parameters')
    return Expr(f'{left.sql}={right.sql}', [])


def is_null(expr: Expr) -> Expr:
    """Return `expr IS NULL`."""
    return Expr(f'{expr.sql} IS NULL', list(expr.params))


def in_values(expr: Expr, vals: list[Any]) -> Expr:
    """Return `expr IN (%s,...)` with one placeholder per value."""
    placeholders = SEPARATOR.join(['%s'] * len(vals))
    return Expr(f'{expr.sql} IN ({placeholders})', list(expr.params) + list(vals))


def in_sequence(expr: Expr, vals: list[Any] | tuple[Any, ...]) -> Expr:
    """Return the condition that `expr` is one of a sequence, passed as one parameter.

    Renders `expr IN %s` on MySQL, with the sequence as given: mysqlclient expands a
    list or tuple parameter into a parenthesized list, so this selects what `in_values`
    does while keeping the sequence a single parameter. Renders `expr = ANY(%s)` on
    PostgreSQL, with the sequence as a list, which psycopg binds as an array. Either way
    the sequence is the one parameter after the expression's own.
    """
    sql, params = sql_dialect.current().in_sequence(expr.sql, vals)
    return Expr(sql, [*expr.params, *params])


def between(expr: Expr, low: Any, high: Any) -> Expr:
    """Return `expr BETWEEN %s AND %s`, the two bounds as parameters."""
    return Expr(f'{expr.sql} BETWEEN %s AND %s', [*expr.params, low, high])


def sort_order_range(table: str, offset: int, count: int) -> Expr:
    """Return the condition selecting one page of an ordered list by its `sort_order`.

    In a search's results (`search_results_source`), and in the cart listed in a sort
    order with `row_number`, `sort_order` is each row's position, counting 1, 2, 3, ...
    with no gaps. So the `count` rows after the first `offset` are exactly those whose
    `sort_order` lies in the range, and a key on `sort_order` reads only them.

    Parameters:
        table: The table, or the alias of the derived table, whose `sort_order` is
            meant.
        offset: How many rows come before the window.
        count: How many rows the window holds.
    """
    return between(column('sort_order', table), offset + 1, offset + count)


def row_number(order_terms: Sequence[tuple[Expr, bool | None]]) -> Expr:
    """Return `ROW_NUMBER() OVER (ORDER BY ...)`, numbering rows from 1 in that order.

    Parameters:
        order_terms: The sort, as `(expression, descending)` pairs; descending is
            True for DESC, False for ASC, or None for no keyword, as in
            `Select.add_order_by`. With none, the rows are numbered in no stated order,
            as `ROW_NUMBER() OVER ()`.
    """
    if not order_terms:
        return Expr('ROW_NUMBER() OVER ()', [])
    dialect = sql_dialect.current()
    terms: list[str] = []
    params: list[Any] = []
    for expr, descending in order_terms:
        terms.append(expr.sql + dialect.order_direction(descending))
        params += expr.params
    return Expr(f'ROW_NUMBER() OVER (ORDER BY {SEPARATOR.join(terms)})', params)


def parenthesize(expr: Expr) -> Expr:
    """Return `(expr)`."""
    return Expr(f'({expr.sql})', list(expr.params))


def join_exprs(exprs: list[Expr], operator: str) -> Expr:
    """Return the expressions joined by `operator`, without adding parentheses.

    Parameters:
        exprs: The expressions to join, in the order their placeholders appear.
        operator: 'AND' or 'OR'.
    """
    if operator not in ('AND', 'OR'):
        raise ValueError(f'Unsupported logical operator: {operator!r}')
    params: list[Any] = []
    for expr in exprs:
        params += expr.params
    return Expr(f' {operator} '.join(expr.sql for expr in exprs), params)


def combine_exprs(exprs: list[Expr], operator: str) -> Expr:
    """Return the expressions combined by `operator`, parenthesized if there is more than one.

    A single expression is returned unchanged, so a one-clause search reads as
    plainly as it did before there was anything to combine it with.

    Parameters:
        exprs: The expressions to combine, in the order their placeholders appear.
        operator: 'AND' or 'OR'.
    """
    if len(exprs) == 1:
        return exprs[0]
    return join_exprs([parenthesize(expr) for expr in exprs], operator)


@dataclass(frozen=True)
class Subquery:
    """A `Select` used as a table source, under a mandatory alias."""

    select: 'Select'
    alias: str

    def render(self) -> tuple[str, list[Any]]:
        """Return the `(sql, params)` of this source as it appears in a FROM clause."""
        sql, params = self.select.build()
        return f'({sql}) AS {quote_identifier(self.alias)}', params


def scalar_subquery(select: 'Select') -> Expr:
    """Return a `Select` of one column and at most one row as a value, `(SELECT ...)`.

    Parameters:
        select: The statement, which may name the outer statement's tables.

    Returns:
        An `Expr` whose SQL is the statement's in parentheses and whose parameters are
        the statement's, in order.
    """
    sql, params = select.build()
    return Expr(f'({sql})', params)


def search_results_source(search_id: int) -> Subquery:
    """Return one search's rows of ``search_results``, as a source to join.

    The source is ``(SELECT obs_general_id AS id, sort_order FROM search_results WHERE
    search_id = %s)`` under `SEARCH_RESULTS_ALIAS`. The server merges a derived table
    this simple into the statement that names it, so a join on ``id`` reads the table's
    ``(search_id, obs_general_id)`` key and a range of ``sort_order`` its primary key.

    Parameters:
        search_id: The search's ``user_searches`` row.
    """
    select = Select()
    select.add_column(column('obs_general_id', 'search_results'), 'id')
    select.add_column(column('sort_order', 'search_results'))
    select.add_from('search_results')
    select.add_where(binary_op(column('search_id', 'search_results'), '=', value(search_id)))
    return Subquery(select, SEARCH_RESULTS_ALIAS)


@dataclass(frozen=True)
class AliasedTable:
    """A table joined under an alias, rendered `<table> AS <alias>`.

    The ``mult`` table is joined once for each mult column a statement reads, each time
    under its own alias, and ``obs_surface_geometry_target`` once for each surface geometry
    category, under the category's name.

    `ignore_for_group_by` names keys the server is not to use for the statement's
    grouping, rendered as MySQL's `IGNORE INDEX FOR GROUP BY (...)` after the alias. The
    hint changes no row the statement reads, and PostgreSQL, which has no index hints,
    renders nothing for it.
    """

    table: str
    alias: str
    ignore_for_group_by: tuple[str, ...] = ()

    def render(self) -> tuple[str, list[Any]]:
        """Return the `(sql, params)` of this source as it appears in a FROM clause."""
        sql = f'{quote_identifier(self.table)} AS {quote_identifier(self.alias)}'
        if self.ignore_for_group_by:
            keys = SEPARATOR.join(quote_identifier(key) for key in self.ignore_for_group_by)
            sql += sql_dialect.current().ignore_index_for_group_by(keys)
        return sql, []


TableSource = str | Subquery | AliasedTable
"""The sources a FROM clause or a join can name -- a table, a `Subquery` or an
`AliasedTable`."""


def _render_source(source: TableSource) -> tuple[str, list[Any]]:
    """Return the `(sql, params)` for a table name or any other `TableSource`."""
    if isinstance(source, str):
        return quote_identifier(source), []
    return source.render()


def exists(source: TableSource, where: Expr) -> Expr:
    """Return a condition that holds when a source has a row meeting another condition.

    Renders `EXISTS (SELECT 1 FROM <source> WHERE <where>)`. A condition on a table that
    can hold several rows of one observation is put this way rather than as a join, which
    would repeat the observation once for each row it matched.

    Parameters:
        source: The table, or other `TableSource`, the rows are looked for in.
        where: The condition a row must meet, which may name the outer statement's
            tables.

    Returns:
        An `Expr` whose parameters are the source's followed by the condition's, in the
        order their placeholders appear.
    """
    source_sql, params = _render_source(source)
    # The source is rendered from identifiers validated by quote_identifier, and the
    # condition's own values are %s placeholders in where.params.
    return Expr(
        f'EXISTS (SELECT 1 FROM {source_sql} WHERE {where.sql})',  # nosec B608
        params + list(where.params),
    )


def list_contains_any(table: str, column_name: str, mult_ids: Sequence[int]) -> Expr:
    """Return the condition that an observation's ``mult_list`` column holds any of some ids.

    The column's junction table (`opus_import.list_junctions`) holds one row per id of
    each observation's list, so the condition is a semi-join on it: `EXISTS (SELECT 1 FROM
    <junction> WHERE <junction>.obs_general_id=obs_general.id AND <junction>.mult_id IN
    (%s,...))`, one placeholder per id, which reads the junction table's
    ``(mult_id, obs_general_id)`` primary key. The statement it goes into names
    ``obs_general``.

    Parameters:
        table: The table holding the column.
        column_name: The ``mult_list`` column.
        mult_ids: The ids, any of which the list must hold, bound as the integers they
            are.

    Returns:
        An `Expr` whose parameters are the ids, in order.
    """
    junction = list_junctions.junction_table(table, column_name)
    where = join_exprs(
        [
            columns_equal(
                column(list_junctions.JUNCTION_OBSERVATION_COLUMN, junction),
                column('id', 'obs_general'),
            ),
            in_values(
                column(list_junctions.JUNCTION_MULT_COLUMN, junction),
                list(mult_ids),
            ),
        ],
        'AND',
    )
    return exists(junction, where)


@dataclass(frozen=True)
class Join:
    """One join onto a table source."""

    #: 'INNER', 'LEFT', or 'STRAIGHT' for MySQL's ``STRAIGHT_JOIN``, an inner join that
    #: reads the source it is hung on before the one it joins; PostgreSQL renders it as a
    #: plain inner join, which selects the same rows.
    kind: str
    #: The table name, or other `TableSource`, being joined in.
    source: TableSource
    #: The ON condition.
    on: Expr

    def render(self) -> tuple[str, list[Any]]:
        """Return the `(sql, params)` of this join.

        Raises:
            ValueError: If the kind is not one of `opus_app.apps.tools.sql_dialect.JOIN_KINDS`.
        """
        keyword = sql_dialect.current().join_keyword(self.kind)
        source_sql, params = _render_source(self.source)
        return f' {keyword} {source_sql} ON {self.on.sql}', params + list(self.on.params)


@dataclass
class FromSource:
    """One entry of a FROM clause: a table source plus the joins hung off it.

    A statement may have more than one of these, rendered comma-separated. The
    comma binds more loosely than JOIN, so `a, b INNER JOIN c ON ...` joins c to b
    and then cross-joins the result with a -- which is what the cart's download
    summary and the queries that join a search to its results rely on.
    """

    source: TableSource
    joins: list[Join] = field(default_factory=list)

    def add_join(self, kind: str, source: TableSource, on: Expr) -> 'FromSource':
        """Append a join to this source and return self."""
        self.joins.append(Join(kind, source, on))
        return self

    def append_join(self, join: Join) -> 'FromSource':
        """Append a join built elsewhere, such as by `mult_join`, and return self."""
        self.joins.append(join)
        return self

    def render(self) -> tuple[str, list[Any]]:
        """Return the `(sql, params)` of this source and its joins."""
        sql, params = _render_source(self.source)
        for join in self.joins:
            join_sql, join_params = join.render()
            sql += join_sql
            params = params + join_params
        return sql, params


#: The served observations, a view of the rows of the import generation the schema
#: serves (`opus_import.generations`). A child table carries no generation, so while the
#: schema holds another generation's rows, a statement reading a child's rows outside a
#: search's results reaches them through this view.
OBS_GENERAL_TABLE = 'obs_general'


def served_observations_join(table: str) -> Join:
    """Return the join that keeps a child table's rows to the served observations.

    Renders `STRAIGHT_JOIN obs_general ON obs_general.id = <table>.obs_general_id`: an
    inner join that drops the rows of a generation the schema does not serve, and that
    reads the child first, so the statement keeps the child's own access path and the
    order its rows come in, and reads each row's observation through the view's primary
    key. A caller hangs it only while the schema holds such rows
    (`opus_app.apps.tools.db_utils.unserved_observations_exist`); otherwise it drops
    nothing and costs each child row the lookup. On PostgreSQL it is a plain inner join,
    and the planner chooses the order.

    Parameters:
        table: The child table, or the alias its columns are read under.
    """
    return Join(
        'STRAIGHT',
        OBS_GENERAL_TABLE,
        columns_equal(column('id', OBS_GENERAL_TABLE), column('obs_general_id', table)),
    )


#: The table holding every mult field's values, keyed ``(field_id, id)``.
MULT_TABLE = 'mult'


def mult_join(alias: str, field_id: int, mult_column: Expr) -> Join:
    """Return the join that reads one mult column's labels.

    Renders `LEFT JOIN mult AS <alias> ON <alias>.field_id = %s AND <alias>.id =
    <mult_column>`, the field id as a parameter, so a statement reads each mult column's
    rows of ``mult`` through the table's primary key, under an alias of its own.

    Parameters:
        alias: The alias the join's columns are read under, such as ``<alias>.label``.
        field_id: The ``mult_field`` id of the column's field.
        mult_column: The column holding the id, or an expression giving it.
    """
    on = binary_op(column('field_id', alias), '=', value(field_id))
    on = join_exprs([on, columns_equal(column('id', alias), mult_column)], 'AND')
    return Join('LEFT', AliasedTable(MULT_TABLE, alias), on)


class _OrderBy(NamedTuple):
    """One ORDER BY item. `descending` of None emits no direction keyword."""

    expr: Expr
    descending: bool | None
    nullable: bool


class Select:
    """A SELECT statement assembled from its parts.

    The clauses are rendered in a fixed order -- columns, FROM (with its joins),
    WHERE, GROUP BY, ORDER BY, LIMIT/OFFSET -- and each contributes its parameters
    where its placeholders appear, so `build()` always returns a parameter list in
    placeholder order.
    """

    def __init__(self, distinct: bool = False, max_execution_time: int | None = None) -> None:
        """Create an empty statement.

        Parameters:
            distinct: True to emit SELECT DISTINCT.
            max_execution_time: Milliseconds, or None. When given, emits MySQL's
                `MAX_EXECUTION_TIME` optimizer hint, which makes the server abort
                the query itself rather than leaving the user waiting. A hint is a
                *comment*, and the server never scans a comment for placeholders --
                preparing one that contains `?` yields a statement with zero
                parameters -- so the value is checked to be an `int` and rendered
                literally, exactly as `limit` is. (mysqlclient would interpolate a
                `%s` here, because it formats the whole query text, comments
                included; that would be relying on an accident of the driver.)
                PostgreSQL has no such hint and renders nothing; the caller runs the
                statement in the dialect's
                `opus_app.apps.tools.sql_dialect.SQLDialect.time_limit`.
        """
        self._distinct = distinct
        if max_execution_time is not None and not isinstance(max_execution_time, int):
            raise ValueError(
                f'max_execution_time must be an int number of milliseconds: {max_execution_time!r}'
            )
        self._max_execution_time = max_execution_time
        self._columns: list[Expr] = []
        self._from: list[FromSource] = []
        self._where: list[Expr] = []
        self._group_by: list[Expr] = []
        self._selected_group_by: list[Expr] = []
        self._order_by: list[_OrderBy] = []
        self._limit: int | None = None
        self._offset: int | None = None

    def add_column(self, expr: Expr, alias: str | None = None) -> 'Select':
        """Add a result column, optionally under an alias, and return self."""
        if alias is not None:
            expr = Expr(f'{expr.sql} AS {quote_identifier(alias)}', expr.params)
        self._columns.append(expr)
        return self

    def add_from(self, source: TableSource) -> FromSource:
        """Add a comma-separated table source and return the `FromSource` for it.

        The return value is the `FromSource`, not the statement, so that joins can
        be hung on the source they belong to.
        """
        return self.add_from_source(FromSource(source))

    def add_from_source(self, from_source: FromSource) -> FromSource:
        """Add an already-built `FromSource` and return it.

        This is for a FROM clause that is assembled once and used by more than one
        statement, which is how the cart's range editor counts the rows it is
        about to change and then changes them.
        """
        self._from.append(from_source)
        return from_source

    def add_where(self, expr: Expr) -> 'Select':
        """AND another condition into the WHERE clause and return self."""
        self._where.append(expr)
        return self

    def add_group_by(self, expr: Expr) -> 'Select':
        """Add a GROUP BY term and return self."""
        self._group_by.append(expr)
        return self

    def add_selected_group_by(self, expr: Expr) -> 'Select':
        """Group by a selected column that holds one value in each group, where the brand asks.

        MySQL reads such a column in a grouped statement without its being grouped, and
        the statement names it in no GROUP BY there; PostgreSQL refuses a column it
        cannot prove has one value per group, so it is grouped after the other terms
        (`opus_app.apps.tools.sql_dialect.SQLDialect.groups_every_selected_column`).
        Grouping by it changes no group.

        Parameters:
            expr: The column.

        Returns:
            The statement.
        """
        self._selected_group_by.append(expr)
        return self

    def add_order_by(
        self, expr: Expr, descending: bool | None = None, *, nullable: bool = True
    ) -> 'Select':
        """Add an ORDER BY term and return self.

        Parameters:
            expr: The expression to sort on.
            descending: True for DESC, False for ASC, or None to emit no
                direction keyword and take the server's default, ascending. NULL sorts
                first in ascending order and last in descending order on every brand
                (`opus_app.apps.tools.sql_dialect.SQLDialect.order_direction`).
            nullable: False when the expression is a column that cannot be NULL, whose
                term then needs no NULL placement; on PostgreSQL that lets the column's
                index give the order.
        """
        self._order_by.append(_OrderBy(expr, descending, nullable))
        return self

    def limit(self, count: int) -> 'Select':
        """Set LIMIT and return self.

        The count is rendered as a literal rather than as a parameter: it is a
        row count, never user data that reaches this point unchecked, and both
        call sites have already range-checked it. It must be an `int`, which is
        what makes rendering it literally safe.
        """
        if not isinstance(count, int):
            raise ValueError(f'LIMIT must be an int: {count!r}')
        self._limit = count
        return self

    def offset(self, count: int) -> 'Select':
        """Set OFFSET and return self. The count is an `int`; see `limit`."""
        if not isinstance(count, int):
            raise ValueError(f'OFFSET must be an int: {count!r}')
        self._offset = count
        return self

    def build(self) -> tuple[str, list[Any]]:
        """Return the `(sql, params)` of the finished statement."""
        dialect = sql_dialect.current()
        params: list[Any] = []
        sql = 'SELECT '
        if self._max_execution_time is not None:
            sql += dialect.execution_time_hint(self._max_execution_time)
        if self._distinct:
            sql += 'DISTINCT '
        sql += SEPARATOR.join(col.sql for col in self._columns)
        for col in self._columns:
            params += col.params

        from_sql: list[str] = []
        for from_source in self._from:
            source_sql, source_params = from_source.render()
            from_sql.append(source_sql)
            params += source_params
        sql += ' FROM ' + SEPARATOR.join(from_sql)

        if self._where:
            where = join_exprs(self._where, 'AND')
            sql += f' WHERE {where.sql}'
            params += where.params

        group_by = list(self._group_by)
        if dialect.groups_every_selected_column:
            group_by += self._selected_group_by
        if group_by:
            sql += ' GROUP BY ' + SEPARATOR.join(g.sql for g in group_by)
            for group in group_by:
                params += group.params

        if self._order_by:
            terms: list[str] = []
            for order in self._order_by:
                direction = dialect.order_direction(order.descending, nullable=order.nullable)
                terms.append(order.expr.sql + direction)
                params += order.expr.params
            sql += ' ORDER BY ' + SEPARATOR.join(terms)

        if self._limit is not None:
            sql += f' LIMIT {self._limit}'
        if self._offset is not None:
            sql += f' OFFSET {self._offset}'

        return sql, params


def delete_from(table_name: str, where: Expr) -> tuple[str, list[Any]]:
    """Return the `(sql, params)` of a DELETE from one table.

    Parameters:
        table_name: The table to delete from.
        where: The WHERE condition. It is required: this module has no call site
            that empties a table, and making it optional would let a caller emit
            one by leaving an argument out.
    """
    # The table name is the only interpolation and identifiers are validated by quote_identifier (^[A-Za-z0-9_]+$);
    # the WHERE clause's own values are %s placeholders in where.params.
    return (
        f'DELETE FROM {quote_identifier(table_name)} WHERE {where.sql}',  # nosec B608
        list(where.params),
    )


def delete_joined(target_table: str, from_source: FromSource, where: Expr) -> tuple[str, list[Any]]:
    """Return the `(sql, params)` of a DELETE that selects its rows through a join.

    Renders `DELETE <target> FROM <source> ... WHERE ...` on MySQL: the rows to delete
    come from `target_table`, but which ones is decided by joining it to another table.
    PostgreSQL deletes the same rows through a subquery
    (`opus_app.apps.tools.sql_dialect.PostgreSQLDialect.delete_joined`).

    Parameters:
        target_table: The table whose rows are deleted.
        from_source: The `FromSource` naming that table, under its own name, and its joins.
        where: The WHERE condition.
    """
    from_sql, from_params = from_source.render()
    # Every interpolation is an identifier or an already-rendered clause, and identifiers
    # are validated by quote_identifier; all values travel in from_params and
    # where.params as %s placeholders.
    sql = sql_dialect.current().delete_joined(quote_identifier(target_table), from_sql, where.sql)
    return sql, from_params + list(where.params)


def _quoted_column_list(column_names: tuple[str, ...] | list[str]) -> str:
    """Return the column names quoted and validated, separated by commas.

    The parentheses that enclose a column list are added by the caller.
    """
    return SEPARATOR.join(quote_identifier(name) for name in column_names)


def _replace_into(
    table_name: str,
    column_names: tuple[str, ...] | list[str],
    source_sql: str,
    unique_key: Sequence[str],
) -> str:
    """Return the dialect's write that replaces rows, from a source of new rows.

    Parameters:
        table_name: The table written to.
        column_names: The columns the source supplies, in order.
        source_sql: ``VALUES (...)`` or a rendered ``SELECT``.
        unique_key: The columns of the unique key a new row replaces an existing row on.

    Raises:
        ValueError: If a column of the key is not among the columns written.
    """
    missing = [name for name in unique_key if name not in column_names]
    if missing:
        raise ValueError(f'The unique key columns {missing!r} are not among those written')
    return sql_dialect.current().replace_into(
        quote_identifier(table_name),
        [quote_identifier(name) for name in column_names],
        source_sql,
        [quote_identifier(name) for name in unique_key],
    )


def replace_into_values(
    table_name: str, column_names: tuple[str, ...] | list[str], *, unique_key: Sequence[str] = ()
) -> str:
    """Return the SQL of a write of rows that replace the rows holding their unique key.

    Renders `REPLACE INTO <table> (...) VALUES (%s,...)` on MySQL, and `INSERT INTO
    <table> (...) VALUES (%s,...) ON CONFLICT (<unique_key>) DO UPDATE SET ...` on
    PostgreSQL (`opus_app.apps.tools.sql_dialect.PostgreSQLDialect.replace_into`).

    One placeholder per column, so the statement is what `cursor.executemany` wants:
    the caller supplies one tuple of values per row.

    A replacing write, rather than a delete followed by an insert, is what makes adding
    an observation that is already in the cart safe against a concurrent request:
    the cart table's (session_id, obs_general_id) unique key turns the second write
    into a replacement instead of a duplicate.

    Parameters:
        table_name: The table written to.
        column_names: The columns each row supplies, in order.
        unique_key: The columns of the unique key a new row replaces an existing row on,
            all among `column_names`. MySQL finds the key from the table and does not
            name it; PostgreSQL names it, and refuses a statement given none.

    Raises:
        ValueError: If a column of the key is not among the columns written, or, on
            PostgreSQL, if no key is given.
    """
    placeholders = SEPARATOR.join(['%s'] * len(column_names))
    return _replace_into(table_name, column_names, f'VALUES ({placeholders})', unique_key)


def insert_into_select(
    table_name: str, column_names: tuple[str, ...] | list[str], select: Select
) -> tuple[str, list[Any]]:
    """Return the `(sql, params)` of an `INSERT INTO <table> (...) SELECT ...`."""
    sql, params = select.build()
    return (
        f'INSERT INTO {quote_identifier(table_name)} ({_quoted_column_list(column_names)}) {sql}',
        params,
    )


def replace_into_select(
    table_name: str,
    column_names: tuple[str, ...] | list[str],
    select: Select,
    *,
    unique_key: Sequence[str] = (),
) -> tuple[str, list[Any]]:
    """Return the `(sql, params)` of a write of selected rows that replace existing ones.

    Renders `REPLACE INTO <table> (...) SELECT ...` on MySQL and its `INSERT ... ON
    CONFLICT` form on PostgreSQL, as `replace_into_values` does. The selected rows must
    not hold one unique key twice: PostgreSQL refuses a statement that changes a row
    twice, where MySQL keeps the last.

    Parameters:
        table_name: The table written to.
        column_names: The columns the statement's columns are written to, in order.
        select: The statement selecting the new rows.
        unique_key: As for `replace_into_values`.

    Raises:
        ValueError: As for `replace_into_values`.
    """
    sql, params = select.build()
    return _replace_into(table_name, column_names, sql, unique_key), params


def update(
    table_name: str, assignments: list[tuple[str, Any]], where: Expr
) -> tuple[str, list[Any]]:
    """Return the `(sql, params)` of an UPDATE.

    Parameters:
        table_name: The table to update.
        assignments: A list of `(column_name, value)` pairs. Each value is
            rendered as a parameter.
        where: The WHERE condition. Required, for the reason `delete_from` gives.
    """
    params: list[Any] = []
    sets: list[str] = []
    for column_name, val in assignments:
        sets.append(f'{quote_identifier(column_name)}=%s')
        params.append(val)
    # Table and column names are the only interpolations and identifiers are validated by quote_identifier (^[A-Za-z0-9_]+$);
    # every assigned value is a %s placeholder appended to params above.
    return (
        f'UPDATE {quote_identifier(table_name)} SET '  # nosec B608
        f'{SEPARATOR.join(sets)} WHERE {where.sql}',
        params + list(where.params),
    )
