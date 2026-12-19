"""Tests for how each brand compares, matches and sorts text, and lists a column's values.

These need no database server. MySQL's collations ignore case, and for the string-search
columns that are not ASCII, accents too; PostgreSQL holds those columns ``COLLATE "C"``
in ASCII, and reaches MySQL's rows through ``upper()``, folded text and translated
regular expressions. Each test pins the text a brand renders; on MySQL it is the text
the MySQL suites pin. Whether the PostgreSQL text selects MySQL's rows is a property of
the two servers, measured on them.
"""

import struct
from typing import Any

import psycopg
import pytest
from django.db import DatabaseError, transaction
from django.db.models import F, Q, Value
from django.db.models.functions import Collate, Upper
from django.db.models.lookups import Exact, In
from django.test import RequestFactory

from opus_app.apps.tools import (
    app_utils,
    apps,
    db_utils,
    icu_regex,
    sql_builder,
    sql_dialect,
    sql_text,
)
from opus_app.apps.tools.sql_dialect import postgresql as postgresql_dialect

_POSTGRESQL = sql_dialect.for_vendor('postgresql')
_MYSQL = sql_dialect.for_vendor('mysql')


def _bundle() -> sql_builder.Expr:
    """Return obs_pds.bundle_id, quoted by the dialect in force."""
    return sql_builder.column('bundle_id', 'obs_pds')


@pytest.fixture
def postgresql(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the PostgreSQL dialect the one sql_builder renders through."""
    monkeypatch.setattr(sql_dialect, 'current', lambda: _POSTGRESQL)


class _RecordingCursor:
    """A cursor that records the statements it is given instead of running them."""

    def __init__(self, events: list[str]) -> None:
        self.events = events

    def execute(self, sql: str, params: Any = None) -> None:
        self.events.append(f'{sql} % {params!r}')


@pytest.fixture
def transaction_events(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace `transaction.atomic` with a recorder, returning the events list."""
    events: list[str] = []

    class _Atomic:
        def __enter__(self) -> None:
            events.append('begin')

        def __exit__(self, *exc: object) -> None:
            events.append('end')

    monkeypatch.setattr(transaction, 'atomic', _Atomic)
    return events


# Comparing a caller's text: MySQL


def test__mysql_text_comparisons_are_the_columns_own() -> None:
    """MySQL's collation ignores case and pads with spaces, so the text is bound as given."""
    assert sql_text.text_equals(_bundle(), 'coiss_2001 ') == sql_builder.Expr(
        '`obs_pds`.`bundle_id` = %s', ['coiss_2001 ']
    )
    assert sql_text.text_equals(_bundle(), None, pad_space=False) == sql_builder.Expr(
        '`obs_pds`.`bundle_id` = %s', [None]
    )
    assert sql_text.text_in(_bundle(), ('a ', 'b')) == sql_builder.Expr(
        '`obs_pds`.`bundle_id` IN %s', [('a ', 'b')]
    )
    assert sql_text.text_like(_bundle(), '%co%') == sql_builder.Expr(
        '`obs_pds`.`bundle_id` LIKE %s', ['%co%']
    )
    assert sql_text.text_like(_bundle(), '%co%', negated=True) == sql_builder.Expr(
        '`obs_pds`.`bundle_id` NOT LIKE %s', ['%co%']
    )
    assert sql_text.regex_match(_bundle(), r'^co\b') == sql_builder.Expr(
        '`obs_pds`.`bundle_id` RLIKE %s', [r'^co\b']
    )
    assert sql_text.text_sort_keys(_bundle()) == [_bundle()]
    assert sql_text.search_comparable('Müller ß', equality=True) == 'Müller ß'
    assert _MYSQL.regular_expression(r'^ß\b', ascii_column=True) == r'^ß\b'


def test__mysql_validates_a_regular_expression_by_running_it() -> None:
    """MySQL's validator runs the pattern against a literal, which compiles it."""
    events: list[str] = []
    _MYSQL.check_regular_expression(_RecordingCursor(events), '^a(')
    assert events == ['SELECT REGEXP_LIKE("x", %s) % (\'^a(\',)']


def test__mysql_orm_text_filters_are_djangos_own() -> None:
    """The ORM's lookups are the plain ones, so their SQL is unchanged."""
    assert db_utils.text_equal_filter('opus_id', 'x') == Q(opus_id='x')
    assert db_utils.text_in_filter('opus_id', ['x']) == Q(opus_id__in=['x'])
    assert db_utils.text_order('bundle_id') == ['bundle_id']


def test__mysql_reads_a_grouped_column_without_grouping_it() -> None:
    """A selected column with one value per group is not grouped on MySQL."""
    select = sql_builder.Select()
    select.add_column(sql_builder.column('a', 't'))
    select.add_column(sql_builder.column('b', 't'))
    select.add_from('t')
    select.add_group_by(sql_builder.column('a', 't'))
    select.add_selected_group_by(sql_builder.column('b', 't'))
    assert select.build() == ('SELECT `t`.`a`,`t`.`b` FROM `t` GROUP BY `t`.`a`', [])


class _WatchedConnection:
    """A connection wrapper that records every attribute asked of it."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def __getattr__(self, name: str) -> Any:
        self.asked.append(name)
        return None


def test__mysql_prepares_no_connection() -> None:
    """A MySQL connection returns MySQL's values already, so it is left untouched."""
    connection = _WatchedConnection()
    _MYSQL.prepare_connection(connection)
    assert connection.asked == []


# Comparing a caller's text: PostgreSQL


@pytest.mark.usefixtures('postgresql')
def test__postgresql_equality_compares_upper_case() -> None:
    """The upper(column) index serves `=`; an ASCII column's trailing spaces are padding."""
    assert sql_text.text_equals(_bundle(), 'coiss_2001 ') == sql_builder.Expr(
        'upper("obs_pds"."bundle_id") = upper(%s COLLATE "C")', ['coiss_2001']
    )
    assert sql_text.text_equals(_bundle(), 'muller ', pad_space=False) == sql_builder.Expr(
        'upper("obs_pds"."bundle_id") = upper(%s COLLATE "C")', ['muller ']
    )
    assert sql_text.text_equals(_bundle(), None) == sql_builder.Expr(
        'upper("obs_pds"."bundle_id") = upper(%s COLLATE "C")', [None]
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_in_compares_upper_case_texts() -> None:
    """The texts are put in upper case, ASCII letters alone, without trailing spaces."""
    expr = sql_text.text_in(_bundle(), ('coiss_2001 ', 'Vg\x7fé'))
    assert expr == sql_builder.Expr(
        'upper("obs_pds"."bundle_id") = ANY(%s)', [['COISS_2001', 'VG\x7fé']]
    )
    assert sql_text.text_in(_bundle(), ()) == sql_builder.Expr(
        'upper("obs_pds"."bundle_id") = ANY(%s)', [[]]
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_patterns_match_upper_case() -> None:
    """LIKE runs on upper() of both sides, which an upper(column) index serves for a prefix."""
    assert sql_text.text_like(_bundle(), 'co\\_%') == sql_builder.Expr(
        'upper("obs_pds"."bundle_id") LIKE upper(%s COLLATE "C")', ['co\\_%']
    )
    assert sql_text.text_like(_bundle(), '%co%', negated=True) == sql_builder.Expr(
        'upper("obs_pds"."bundle_id") NOT LIKE upper(%s COLLATE "C")', ['%co%']
    )
    assert sql_text.regex_match(_bundle(), r'^co\y') == sql_builder.Expr(
        '"obs_pds"."bundle_id" ~* %s', [r'^co\y']
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_binds_a_nul_as_the_replacement_character() -> None:
    """PostgreSQL's text holds no NUL; the replacement character, in no stored value either,
    is bound in its place by every comparison of a caller's text."""
    nul = sql_builder.Expr('upper("obs_pds"."bundle_id") = upper(%s COLLATE "C")', ['a\ufffdb'])
    assert sql_text.text_equals(_bundle(), 'a\x00b ') == nul
    assert sql_text.text_equals(_bundle(), 'a\x00b', pad_space=False) == nul
    assert sql_text.text_in(_bundle(), ('a\x00b ',)) == sql_builder.Expr(
        'upper("obs_pds"."bundle_id") = ANY(%s)', [['A\ufffdB']]
    )
    assert sql_text.text_like(_bundle(), '%a\x00%', negated=True) == sql_builder.Expr(
        'upper("obs_pds"."bundle_id") NOT LIKE upper(%s COLLATE "C")', ['%a\ufffd%']
    )
    equal = db_utils.text_equal_filter('opus_id', 'a\x00b ')
    assert isinstance(equal, Exact)
    assert equal.rhs == Upper(Collate(Value('a\ufffdb'), 'C'))
    among = db_utils.text_in_filter('opus_id', ['a\x00b'])
    assert isinstance(among, In)
    assert among.rhs == ['A\ufffdB']


def test__mysql_binds_a_nul_as_given() -> None:
    """MySQL's statements bind a caller's NUL unchanged."""
    assert sql_text.text_equals(_bundle(), 'a\x00b') == sql_builder.Expr(
        '`obs_pds`.`bundle_id` = %s', ['a\x00b']
    )
    assert sql_text.text_in(_bundle(), ('a\x00b',)) == sql_builder.Expr(
        '`obs_pds`.`bundle_id` IN %s', [('a\x00b',)]
    )
    assert sql_text.text_like(_bundle(), '%a\x00%') == sql_builder.Expr(
        '`obs_pds`.`bundle_id` LIKE %s', ['%a\x00%']
    )
    assert db_utils.text_equal_filter('opus_id', 'a\x00b') == Q(opus_id='a\x00b')
    assert _MYSQL.session_key('Nul\x00Key ') == 'Nul\x00Key '


@pytest.mark.usefixtures('postgresql')
def test__postgresql_sorts_by_upper_case_then_the_column() -> None:
    """MySQL's collation sorts without regard to case; the column breaks the ties."""
    assert sql_text.text_sort_keys(_bundle()) == [
        sql_builder.Expr('upper("obs_pds"."bundle_id")', []),
        _bundle(),
    ]
    assert db_utils.text_order('bundle_id') == [
        Upper(F('bundle_id')).asc(nulls_first=True),
        F('bundle_id').asc(nulls_first=True),
    ]


def test__text_sort_keys_take_no_parameters() -> None:
    """Each sort term would repeat the column's parameters, so none are taken."""
    with pytest.raises(ValueError, match='text_sort_keys takes no parameters'):
        sql_text.text_sort_keys(sql_builder.value('x'))


@pytest.mark.usefixtures('postgresql')
def test__postgresql_orm_filters_compare_upper_case() -> None:
    """The ORM compares upper() of both sides, as text_equals does."""
    equal = db_utils.text_equal_filter('obs_general__opus_id', 'co-iss-n1 ')
    assert isinstance(equal, Exact)
    assert equal.lhs == Upper(F('obs_general__opus_id'))
    assert equal.rhs == Upper(Collate(Value('co-iss-n1'), 'C'))
    assert db_utils.text_equal_filter('session_id', None) == Q(session_id=None)
    among = db_utils.text_in_filter('opus_id', ['co-iss-n1 ', 'Vg'])
    assert isinstance(among, In)
    assert among.lhs == Upper(F('opus_id'))
    assert among.rhs == ['CO-ISS-N1', 'VG']


@pytest.mark.usefixtures('postgresql')
def test__postgresql_groups_a_selected_column_too() -> None:
    """PostgreSQL refuses a selected column it cannot prove has one value per group."""
    select = sql_builder.Select()
    select.add_column(sql_builder.column('a', 't'))
    select.add_column(sql_builder.column('b', 't'))
    select.add_from('t')
    select.add_group_by(sql_builder.column('a', 't'))
    select.add_selected_group_by(sql_builder.column('b', 't'))
    assert select.build() == ('SELECT "t"."a","t"."b" FROM "t" GROUP BY "t"."a","t"."b"', [])


# Folding a caller's text for a string-search column that is not ASCII


@pytest.mark.usefixtures('postgresql')
@pytest.mark.parametrize(
    ('text', 'equality', 'expected'),
    [
        ('Muller', True, 'Muller'),
        ('Müller', True, 'Muller'),
        ('Mu\u0308ller', True, 'Muller'),
        ('straße', True, 'strasse'),
        ('STRAẞE', True, 'STRAssE'),
        ('ærø', True, 'aero'),
        ('Łukasz', True, 'Lukasz'),
        ('ﬁnal', True, 'final'),
        ('İstanbul', True, 'Istanbul'),
        ('a\u00a0b', True, 'a b'),
        ('a\u00adb\u200bc', True, 'abc'),
        ('a\x01b\tc', True, 'ab\tc'),
        ('a\x00b', True, 'ab'),
        ('½', True, '\ufffd'),
        ('ab\u00b4', True, 'ab\ufffd'),
        ('\u03c3€', True, '\ufffd\ufffd'),
        ('Þ', True, '\ufffd'),
        ('\u0131', True, '\ufffd'),
        ('\uff05', True, '%'),
        ('Müller', False, 'Muller'),
        ('ø', False, 'o'),
        ('straße', False, 'stra\ufffde'),
        ('æ', False, '\ufffd'),
        ('ﬁ', False, '\ufffd'),
        ('a\u0301', False, 'a\ufffd'),
        ('a\u00adb', False, 'a\ufffdb'),
        ('a\x01b', False, 'a\x01b'),
        ('a\x00b', False, 'a\x00b'),
        ('a\u3000b', False, 'a b'),
        ('\uff05', False, '%'),
    ],
)
def test__postgresql_search_comparable(text: str, equality: bool, expected: str) -> None:
    """Each character becomes the ASCII text MySQL's collation finds equal to it, or none."""
    assert sql_text.search_comparable(text, equality=equality) == expected


# Regular expressions


def test__postgresql_regular_expression_is_translated() -> None:
    """An ASCII column's pattern is folded first; either way it is translated."""
    assert _POSTGRESQL.regular_expression(r'^vǵ\b', ascii_column=True) == r'^vg\y'
    assert _POSTGRESQL.regular_expression(r'^vǵ\b', ascii_column=False) == r'^vǵ\y'
    with pytest.raises(icu_regex.UnsupportedPatternError, match='matches ASCII text'):
        _POSTGRESQL.regular_expression('ß', ascii_column=False)


def test__postgresql_validates_a_regular_expression_in_a_savepoint(
    transaction_events: list[str],
) -> None:
    """The literal is not NULL, so the server compiles the pattern; a refusal is contained."""
    _POSTGRESQL.check_regular_expression(_RecordingCursor(transaction_events), '^a(')
    assert transaction_events == ['begin', "SELECT 'x' ~* %s COLLATE \"C\" % ('^a(',)", 'end']


# Comparing two text columns


def test__text_columns_identical() -> None:
    """MySQL compares the two columns as they are; PostgreSQL names a collation both accept."""
    assert _MYSQL.text_columns_identical('s.session_key', 'c.session_id') == (
        's.session_key = c.session_id'
    )
    assert _POSTGRESQL.text_columns_identical('s.session_key', 'c.session_id') == (
        's.session_key = c.session_id COLLATE "C"'
    )


# A cart's session id

#: Session ids written by hand: spellings of one id that differ in case and trailing
#: spaces, and ids that differ from those in a leading space, a trailing tab, a letter, or
#: a character ``upper()`` leaves alone.
_SESSION_IDS = (
    'CartSpell',
    'cartspell',
    'CARTSPELL  ',
    'cartSpell ',
    ' cartspell',
    'cartspell\t',
    'cartspels',
    'cart_spell',
    'cart-spell',
    '',
    '   ',
    '0aZz~ ',
    '0AzZ~',
)

#: A key in the form Django issues: lower-case ASCII letters and digits.
_DJANGO_SESSION_KEY = 'k3x9q0v7m2c8a1w5z4y6t0r3e8u2i9o1'


@pytest.mark.parametrize(
    ('session_id', 'expected'),
    [
        ('CartSpell', 'cartspell'),
        ('CARTSPELL  ', 'cartspell'),
        (' Cart Spell ', ' cart spell'),
        ('cartspell\t', 'cartspell\t'),
        ('A_~Z@[`{', 'a_~z@[`{'),
        ('   ', ''),
        ('Nul\x00Key ', 'nul\ufffdkey'),
        (_DJANGO_SESSION_KEY, _DJANGO_SESSION_KEY),
    ],
)
def test__postgresql_session_key(session_id: str, expected: str) -> None:
    """Trailing spaces go, ASCII letters are put in lower case and a NUL is the replacement
    character; nothing else changes."""
    assert _POSTGRESQL.session_key(session_id) == expected


@pytest.mark.parametrize('session_id', [*_SESSION_IDS, _DJANGO_SESSION_KEY])
def test__mysql_session_key_is_the_id_as_given(session_id: str) -> None:
    """MySQL's collation makes every spelling one key, so the id is bound as given."""
    assert _MYSQL.session_key(session_id) == session_id


@pytest.mark.parametrize('left', _SESSION_IDS)
@pytest.mark.parametrize('right', _SESSION_IDS)
def test__postgresql_session_key_is_one_for_ids_the_lookups_find_equal(
    left: str, right: str
) -> None:
    """Two ids have one key exactly when PostgreSQL's padded upper() comparison finds them equal.

    The comparison is `text_equal`'s: both sides without trailing spaces, then in upper
    case, which under ``COLLATE "C"`` changes ASCII letters alone.
    """
    compared_equal = (
        _POSTGRESQL.text_equal('c', left, pad_space=True)[1][0].upper()
        == _POSTGRESQL.text_equal('c', right, pad_space=True)[1][0].upper()
    )
    assert (_POSTGRESQL.session_key(left) == _POSTGRESQL.session_key(right)) is compared_equal


@pytest.mark.parametrize(
    ('dialect', 'expected'),
    [(_POSTGRESQL, 'cartspell'), (_MYSQL, 'CartSpell  ')],
    ids=['postgresql', 'mysql'],
)
def test__get_session_id_gives_the_dialects_key(
    monkeypatch: pytest.MonkeyPatch, dialect: sql_dialect.SQLDialect, expected: str
) -> None:
    """The ``__sessionid`` override reaches every statement in the brand's spelling."""
    monkeypatch.setattr(sql_dialect, 'current', lambda: dialect)
    request = RequestFactory().get('/__cart/status.json?reqno=1&__sessionid=CartSpell%20%20')
    assert app_utils.get_session_id(request) == expected


@pytest.mark.parametrize(
    ('dialect', 'condition'),
    [
        (
            _POSTGRESQL,
            sql_builder.Expr('upper("cart"."session_id") = upper(%s COLLATE "C")', ['cartspell']),
        ),
        (_MYSQL, sql_builder.Expr('`cart`.`session_id` = %s', ['CartSpell  '])),
    ],
    ids=['postgresql', 'mysql'],
)
def test__the_carts_statements_bind_the_dialects_key(
    monkeypatch: pytest.MonkeyPatch, dialect: sql_dialect.SQLDialect, condition: sql_builder.Expr
) -> None:
    """The cart's session condition binds the key on PostgreSQL and the id as given on MySQL."""
    monkeypatch.setattr(sql_dialect, 'current', lambda: dialect)
    request = RequestFactory().get('/__cart/add.json?reqno=1&__sessionid=CartSpell%20%20')
    session_id = app_utils.get_session_id(request)
    column = sql_builder.column('session_id', 'cart')
    assert sql_text.text_equals(column, session_id) == condition


# Listing a column's distinct values


def _source(joined: bool) -> sql_builder.FromSource:
    source = sql_builder.FromSource('obs_pds')
    if joined:
        source.add_join(
            'INNER',
            sql_builder.search_results_source(7),
            sql_builder.columns_equal(
                sql_builder.column('obs_general_id', 'obs_pds'),
                sql_builder.column('id', sql_builder.SEARCH_RESULTS_ALIAS),
            ),
        )
    return source


def _target() -> sql_builder.Expr:
    """Return a category's condition, quoted by the dialect in force."""
    return sql_builder.binary_op(
        sql_builder.column('target_name', 'obs_pds'), '=', sql_builder.value(3)
    )


_JOIN_SQL = (
    ' INNER JOIN (SELECT "search_results"."obs_general_id" AS "id","search_results"."sort_order"'
    ' FROM "search_results" WHERE "search_results"."search_id" = %s) AS "results"'
    ' ON "obs_pds"."obs_general_id"="results"."id"'
)


def _distinct(
    joined: bool,
    conditions: list[sql_builder.Expr],
    match: sql_builder.Expr | None,
    prefix: bool,
    *,
    text: bool = True,
    declared_text: bool = False,
    nullable: bool = True,
    upper_indexed: bool = True,
    match_ignores_case: bool = True,
) -> tuple[str, list[Any]]:
    return sql_text.distinct_values(
        'bundle_id',
        _source(joined),
        'obs_pds',
        conditions,
        match,
        prefix=prefix,
        limit=11,
        max_execution_time=500,
        text=text,
        declared_text=declared_text,
        nullable=nullable,
        upper_indexed=upper_indexed,
        match_ignores_case=match_ignores_case,
    )


@pytest.mark.parametrize(('text', 'nullable'), [(True, True), (False, False)])
def test__mysql_distinct_values(text: bool, nullable: bool) -> None:
    """MySQL's statement is a DISTINCT of the column, sorted by it, with its time-limit hint."""
    match = sql_text.text_like(_bundle(), 'co%')
    assert _distinct(False, [], None, prefix=False, text=text, nullable=nullable) == (
        'SELECT /*+ MAX_EXECUTION_TIME(500) */ DISTINCT `obs_pds`.`bundle_id` FROM `obs_pds`'
        ' ORDER BY `obs_pds`.`bundle_id` LIMIT 11',
        [],
    )
    sql, params = _distinct(True, [_target()], match, prefix=True, text=text, nullable=nullable)
    assert sql == (
        'SELECT /*+ MAX_EXECUTION_TIME(500) */ DISTINCT `obs_pds`.`bundle_id` FROM `obs_pds`'
        ' INNER JOIN (SELECT `search_results`.`obs_general_id` AS `id`,'
        '`search_results`.`sort_order` FROM `search_results`'
        ' WHERE `search_results`.`search_id` = %s) AS `results`'
        ' ON `obs_pds`.`obs_general_id`=`results`.`id`'
        ' WHERE `obs_pds`.`target_name` = %s AND `obs_pds`.`bundle_id` LIKE %s'
        ' ORDER BY `obs_pds`.`bundle_id` LIMIT 11'
    )
    assert params == [7, 3, 'co%']


def _either_target() -> sql_builder.Expr:
    """Return a condition of two clauses joined by OR, quoted by the dialect in force."""
    return sql_builder.combine_exprs(
        [_target(), sql_builder.binary_op(_bundle(), '=', sql_builder.value('x'))], 'OR'
    )


def test__mysql_distinct_values_groups_each_of_several_conditions() -> None:
    """Each of several conditions is one term of their AND; one condition is as it was."""
    match = sql_text.text_like(_bundle(), 'co%')
    sql, params = _distinct(False, [_either_target(), _target()], match, prefix=True)
    assert sql == (
        'SELECT /*+ MAX_EXECUTION_TIME(500) */ DISTINCT `obs_pds`.`bundle_id` FROM `obs_pds`'
        ' WHERE ((`obs_pds`.`target_name` = %s) OR (`obs_pds`.`bundle_id` = %s))'
        ' AND (`obs_pds`.`target_name` = %s) AND `obs_pds`.`bundle_id` LIKE %s'
        ' ORDER BY `obs_pds`.`bundle_id` LIMIT 11'
    )
    assert params == [3, 'x', 3, 'co%']
    assert _distinct(False, [_target()], match, prefix=True)[0] == (
        'SELECT /*+ MAX_EXECUTION_TIME(500) */ DISTINCT `obs_pds`.`bundle_id` FROM `obs_pds`'
        ' WHERE `obs_pds`.`target_name` = %s AND `obs_pds`.`bundle_id` LIKE %s'
        ' ORDER BY `obs_pds`.`bundle_id` LIMIT 11'
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_distinct_values_groups_each_of_several_conditions() -> None:
    """Each of several conditions is one term of their AND, inside the conditions' own
    parentheses; one condition is as it was."""
    match = sql_text.text_like(_bundle(), 'co%')
    sql, params = _distinct(
        False, [_either_target(), _target()], match, prefix=False, upper_indexed=False
    )
    assert sql == (
        f'{_DISTINCT_ON} WHERE ((("obs_pds"."target_name" = %s) OR ("obs_pds"."bundle_id" = %s))'
        ' AND ("obs_pds"."target_name" = %s)) AND (upper("obs_pds"."bundle_id")'
        ' LIKE upper(%s COLLATE "C"))'
        ' ORDER BY upper("obs_pds"."bundle_id") NULLS FIRST,"obs_pds"."bundle_id" NULLS FIRST'
        ' LIMIT 11'
    )
    assert params == [3, 'x', 3, 'co%']
    sql, params = _distinct(False, [_target()], match, prefix=False, upper_indexed=False)
    assert sql == (
        f'{_DISTINCT_ON} WHERE ("obs_pds"."target_name" = %s) AND (upper("obs_pds"."bundle_id")'
        ' LIKE upper(%s COLLATE "C"))'
        ' ORDER BY upper("obs_pds"."bundle_id") NULLS FIRST,"obs_pds"."bundle_id" NULLS FIRST'
        ' LIMIT 11'
    )


@pytest.mark.parametrize('upper_indexed', [True, False])
def test__mysql_distinct_values_of_a_contains_is_one_distinct(upper_indexed: bool) -> None:
    """A match that is no prefix changes nothing on MySQL: one DISTINCT, one parameter,
    whatever is said of an upper() index."""
    match = sql_text.text_like(_bundle(), '%co%')
    assert _distinct(False, [], match, prefix=False, upper_indexed=upper_indexed) == (
        'SELECT /*+ MAX_EXECUTION_TIME(500) */ DISTINCT `obs_pds`.`bundle_id` FROM `obs_pds`'
        ' WHERE `obs_pds`.`bundle_id` LIKE %s ORDER BY `obs_pds`.`bundle_id` LIMIT 11',
        ['%co%'],
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_distinct_values_over_a_join_is_distinct_on() -> None:
    """Over the search's results, DISTINCT ON upper() keeps one spelling of each value."""
    match = sql_text.text_like(_bundle(), 'co%')
    sql, params = _distinct(True, [_target()], match, prefix=True)
    assert sql == (
        'SELECT DISTINCT ON (upper("obs_pds"."bundle_id")) "obs_pds"."bundle_id" FROM "obs_pds"'
        + _JOIN_SQL
        + ' WHERE ("obs_pds"."target_name" = %s)'
        ' AND (upper("obs_pds"."bundle_id") LIKE upper(%s COLLATE "C"))'
        ' ORDER BY upper("obs_pds"."bundle_id") NULLS FIRST,"obs_pds"."bundle_id" NULLS FIRST'
        ' LIMIT 11'
    )
    assert params == [7, 3, 'co%']
    assert _distinct(True, [], None, prefix=False, nullable=False) == (
        'SELECT DISTINCT ON (upper("obs_pds"."bundle_id")) "obs_pds"."bundle_id" FROM "obs_pds"'
        + _JOIN_SQL
        + ' ORDER BY upper("obs_pds"."bundle_id"),"obs_pds"."bundle_id" LIMIT 11',
        [7],
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_distinct_values_of_a_contains_over_a_join_reads_the_matching_rows() -> None:
    """Over the search's results a match that is no prefix reads the rows it leaves."""
    match = sql_text.text_like(_bundle(), '%co%')
    assert _distinct(True, [], match, prefix=False) == (
        'SELECT DISTINCT ON (upper("obs_pds"."bundle_id")) "obs_pds"."bundle_id" FROM "obs_pds"'
        + _JOIN_SQL
        + ' WHERE (upper("obs_pds"."bundle_id") LIKE upper(%s COLLATE "C"))'
        ' ORDER BY upper("obs_pds"."bundle_id") NULLS FIRST,"obs_pds"."bundle_id" NULLS FIRST'
        ' LIMIT 11',
        [7, '%co%'],
    )


#: Whether the capped stepping was cut off: its last step found a value, and fewer values
#: than the limit met the match.
_CUT_OFF = (
    'EXISTS (SELECT FROM "distinct_values" WHERE "distinct_values"."step" = 4000'
    ' AND "distinct_values"."value" IS NOT NULL AND "distinct_values"."found" < 11)'
)
_LIKE = 'upper("obs_pds"."bundle_id") LIKE upper(%s COLLATE "C")'


@pytest.mark.usefixtures('postgresql')
@pytest.mark.parametrize(('targeted', 'nullable'), [(False, True), (False, False), (True, True)])
def test__postgresql_distinct_values_of_a_contains_steps_then_reads(
    targeted: bool, nullable: bool
) -> None:
    """A match that is no prefix over one table: the stepping under the conditions, counting
    the values that meet the match and stopping at the limit or the cap, then its values
    that meet the match in stepping order, or, when the cap cut it off, the rows the
    conditions and the match leave, each branch gated on the cut-off."""
    match = sql_text.text_like(_bundle(), '%co%')
    conditions = [_target()] if targeted else []
    sql, params = _distinct(False, conditions, match, prefix=False, nullable=nullable)
    inner = ' AND ("obs_pds"."target_name" = %s)' if targeted else ''
    where = '("obs_pds"."target_name" = %s) AND ' if targeted else ''
    nulls = ' NULLS FIRST' if nullable else ''
    met = f'CASE WHEN ({_LIKE}) THEN 1 ELSE 0 END'
    assert sql == (
        'WITH RECURSIVE "distinct_values"("value","step","found") AS ('
        f'(SELECT "obs_pds"."bundle_id",1,{met} FROM "obs_pds"'
        f' WHERE upper("obs_pds"."bundle_id") IS NOT NULL{inner}'
        f' ORDER BY upper("obs_pds"."bundle_id"){nulls} LIMIT 1)'
        ' UNION ALL SELECT "obs_pds"."bundle_id","distinct_values"."step" + 1,'
        f'"distinct_values"."found" + {met}'
        ' FROM "distinct_values" CROSS JOIN LATERAL'
        ' (SELECT "obs_pds"."bundle_id" AS "bundle_id" FROM "obs_pds"'
        f' WHERE upper("obs_pds"."bundle_id") > upper("distinct_values"."value"){inner}'
        f' ORDER BY upper("obs_pds"."bundle_id"){nulls} LIMIT 1) AS "obs_pds"'
        ' WHERE "distinct_values"."value" IS NOT NULL'
        ' AND "distinct_values"."step" < 4000 AND "distinct_values"."found" < 11)'
        ' (SELECT "obs_pds"."bundle_id" FROM (SELECT "value" AS "bundle_id","step"'
        ' FROM "distinct_values" WHERE "value" IS NOT NULL) AS "obs_pds"'
        f' WHERE ({_LIKE}) AND NOT {_CUT_OFF} ORDER BY "obs_pds"."step" LIMIT 11)'
        ' UNION ALL (SELECT DISTINCT ON (upper("obs_pds"."bundle_id")) "obs_pds"."bundle_id"'
        f' FROM "obs_pds" WHERE {where}({_LIKE}) AND {_CUT_OFF}'
        f' ORDER BY upper("obs_pds"."bundle_id"){nulls},"obs_pds"."bundle_id"{nulls} LIMIT 11)'
    )
    step = ['%co%', 3] if targeted else ['%co%']
    read = [3, '%co%'] if targeted else ['%co%']
    assert params == [*step, *step, '%co%', *read]


@pytest.mark.usefixtures('postgresql')
def test__postgresql_distinct_values_of_a_contains_keeps_clauses_joined_by_or_together() -> None:
    """A match of clauses joined by OR is one term, so the gate applies to all of it."""
    match = sql_builder.combine_exprs(
        [sql_text.text_like(_bundle(), '%co%'), sql_text.text_like(_bundle(), '%vg%')], 'OR'
    )
    sql, params = _distinct(False, [], match, prefix=False)
    both = f'(({_LIKE}) OR ({_LIKE}))'
    assert sql.count(f'CASE WHEN {both} THEN 1 ELSE 0 END') == 2
    assert f' WHERE {both} AND NOT {_CUT_OFF} ORDER BY' in sql
    assert f' WHERE {both} AND {_CUT_OFF} ORDER BY' in sql
    assert params == ['%co%', '%vg%'] * 4


def _two_prefixes() -> sql_builder.Expr:
    """Return two prefixes of bundle_id joined by OR, as `get_string_query` joins clauses."""
    return sql_builder.combine_exprs(
        [sql_text.text_like(_bundle(), 'co%'), sql_text.text_like(_bundle(), 'vg%')], 'OR'
    )


def test__mysql_distinct_values_of_clauses_joined_by_or() -> None:
    """MySQL's statement takes a match of clauses joined by OR as it is given."""
    assert _distinct(False, [], _two_prefixes(), prefix=True) == (
        'SELECT /*+ MAX_EXECUTION_TIME(500) */ DISTINCT `obs_pds`.`bundle_id` FROM `obs_pds`'
        ' WHERE (`obs_pds`.`bundle_id` LIKE %s) OR (`obs_pds`.`bundle_id` LIKE %s)'
        ' ORDER BY `obs_pds`.`bundle_id` LIMIT 11',
        ['co%', 'vg%'],
    )


@pytest.mark.usefixtures('postgresql')
@pytest.mark.parametrize('nullable', [True, False])
def test__postgresql_distinct_values_of_two_prefixes_keeps_each_step_past_the_last(
    nullable: bool,
) -> None:
    """Each step's bound and the conditions meet the prefixes, joined by OR, as one term, so
    no step can go back to a value it has passed."""
    sql, params = _distinct(False, [_target()], _two_prefixes(), prefix=True, nullable=nullable)
    inner = f' AND ("obs_pds"."target_name" = %s) AND (({_LIKE}) OR ({_LIKE}))'
    nulls = ' NULLS FIRST' if nullable else ''
    assert sql == _STEP.format(inner=inner, nulls=nulls, found=_FOUND) + ' LIMIT 11'
    assert params == [3, 'co%', 'vg%', 3, 'co%', 'vg%']


@pytest.mark.usefixtures('postgresql')
@pytest.mark.parametrize(
    ('joined', 'text', 'upper_indexed'),
    [(True, True, True), (False, True, False), (False, False, True)],
    ids=['over a join', 'without an upper index', 'not text'],
)
def test__postgresql_distinct_values_reading_the_rows_keeps_clauses_joined_by_or_together(
    joined: bool, text: bool, upper_indexed: bool
) -> None:
    """Where the rows are read, the conditions and a match of clauses joined by OR are each
    one term."""
    sql, params = _distinct(
        joined, [_target()], _two_prefixes(), prefix=True, text=text, upper_indexed=upper_indexed
    )
    assert f' WHERE ("obs_pds"."target_name" = %s) AND (({_LIKE}) OR ({_LIKE})) ORDER BY' in sql
    assert params == [*([7] if joined else []), 3, 'co%', 'vg%']


@pytest.mark.usefixtures('postgresql')
def test__postgresql_distinct_values_of_a_match_that_tells_case_apart_reads_the_rows() -> None:
    """A match that may tell apart spellings upper() finds equal is tested on every row, then
    one spelling of each value is kept, rather than tested on the one spelling the stepping
    keeps."""
    match = sql_text.regex_match(_bundle(), '(?c)^co')
    assert _distinct(False, [_target()], match, prefix=False, match_ignores_case=False) == (
        f'{_DISTINCT_ON} WHERE ("obs_pds"."target_name" = %s)'
        ' AND ("obs_pds"."bundle_id" ~* %s)'
        ' ORDER BY upper("obs_pds"."bundle_id") NULLS FIRST,"obs_pds"."bundle_id" NULLS FIRST'
        ' LIMIT 11',
        [3, '(?c)^co'],
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_distinct_values_without_a_match_steps_whatever_is_said_of_case() -> None:
    """With no match there is nothing to tell spellings apart, and the stepping lists the
    values."""
    assert _distinct(False, [], None, prefix=False, nullable=False, match_ignores_case=False) == (
        _STEP.format(inner='', nulls='', found=_FOUND) + ' LIMIT 11',
        [],
    )


@pytest.mark.parametrize('match_ignores_case', [True, False])
def test__mysql_distinct_values_whatever_is_said_of_case(match_ignores_case: bool) -> None:
    """MySQL's statement does not depend on whether the match tells case apart."""
    match = sql_text.regex_match(_bundle(), '(?-i)^co')
    assert _distinct(False, [], match, prefix=False, match_ignores_case=match_ignores_case) == (
        'SELECT /*+ MAX_EXECUTION_TIME(500) */ DISTINCT `obs_pds`.`bundle_id` FROM `obs_pds`'
        ' WHERE `obs_pds`.`bundle_id` RLIKE %s ORDER BY `obs_pds`.`bundle_id` LIMIT 11',
        ['(?-i)^co'],
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_distinct_values_step_cap_is_the_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cap rendered is the dialect module's constant, an int."""
    monkeypatch.setattr(postgresql_dialect, '_DISTINCT_VALUES_STEP_CAP', 25)
    sql, _ = _distinct(False, [], sql_text.text_like(_bundle(), '%co%'), prefix=False)
    assert '"distinct_values"."step" < 25 AND' in sql
    assert sql.count('"distinct_values"."step" = 25 AND') == 2
    assert '4000' not in sql


@pytest.mark.usefixtures('postgresql')
def test__postgresql_distinct_values_of_a_contains_stops_at_the_limit() -> None:
    """The stepping stops once the limit's number of values meet the match, and the cap
    cuts it off only when fewer did; both read the statement's own limit."""
    sql, _ = sql_text.distinct_values(
        'bundle_id',
        _source(False),
        'obs_pds',
        [],
        sql_text.text_like(_bundle(), '%co%'),
        prefix=False,
        limit=7,
        max_execution_time=500,
        text=True,
        declared_text=False,
        nullable=False,
        upper_indexed=True,
        match_ignores_case=True,
    )
    assert ' AND "distinct_values"."step" < 4000 AND "distinct_values"."found" < 7)' in sql
    cut_off = 'AND "distinct_values"."value" IS NOT NULL AND "distinct_values"."found" < 7)'
    assert sql.count(cut_off) == 2
    assert sql.count('ORDER BY "obs_pds"."step" LIMIT 7)') == 1
    assert sql.endswith(' LIMIT 7)')


@pytest.mark.usefixtures('postgresql')
def test__postgresql_distinct_values_of_a_contains_steps_under_the_sources_alias() -> None:
    """Each step's row is a lateral subquery under the alias the column is read through, so
    the match and the conditions name it as the caller wrote them."""
    column = sql_builder.column('target_list', 'sg')
    sql, params = sql_text.distinct_values(
        'target_list',
        sql_builder.FromSource(sql_builder.AliasedTable('obs_surface_geometry', 'sg')),
        'sg',
        [sql_builder.binary_op(sql_builder.column('target_name', 'sg'), '=', sql_builder.value(3))],
        sql_text.text_like(column, '%sat%'),
        prefix=False,
        limit=11,
        max_execution_time=500,
        text=True,
        declared_text=False,
        nullable=True,
        upper_indexed=True,
        match_ignores_case=True,
    )
    like = 'upper("sg"."target_list") LIKE upper(%s COLLATE "C")'
    assert (
        ' UNION ALL SELECT "sg"."target_list","distinct_values"."step" + 1,'
        f'"distinct_values"."found" + CASE WHEN ({like}) THEN 1 ELSE 0 END'
        ' FROM "distinct_values" CROSS JOIN LATERAL'
        ' (SELECT "sg"."target_list" AS "target_list" FROM "obs_surface_geometry" AS "sg"'
        ' WHERE upper("sg"."target_list") > upper("distinct_values"."value")'
        ' AND ("sg"."target_name" = %s)'
        ' ORDER BY upper("sg"."target_list") NULLS FIRST LIMIT 1) AS "sg" WHERE'
    ) in sql
    assert params == ['%sat%', 3, '%sat%', 3, '%sat%', 3, '%sat%']


@pytest.mark.usefixtures('postgresql')
@pytest.mark.parametrize(
    'text',
    ['', '%', '_', '\\', 'é', '~', 'co%_\\x'],
    ids=['empty', 'percent', 'underscore', 'backslash', 'not ascii', 'highest ascii', 'mixed'],
)
def test__postgresql_distinct_values_of_a_contains_binds_the_pattern_in_every_place(
    text: str,
) -> None:
    """The contains pattern, its wildcards escaped as the view escapes them, is bound where
    each step counts it, where the stepped branch tests it and where the read branch does;
    the statement's text is the same whatever the pattern."""
    value = sql_text.search_comparable(text, equality=False)
    value = value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    pattern = f'%{value}%'
    sql, params = _distinct(False, [], sql_text.text_like(_bundle(), pattern), prefix=False)
    assert params == [pattern] * 4
    assert sql.count(f'({_LIKE})') == 4
    assert sql == _distinct(False, [], sql_text.text_like(_bundle(), '%co%'), prefix=False)[0]


@pytest.mark.usefixtures('postgresql')
@pytest.mark.parametrize('nullable', [True, False])
def test__postgresql_distinct_values_of_another_column_is_distinct(nullable: bool) -> None:
    """A column that is not text sorts as itself, NULL first where it may hold one."""
    nulls = ' NULLS FIRST' if nullable else ''
    assert _distinct(False, [_target()], None, prefix=False, text=False, nullable=nullable) == (
        'SELECT DISTINCT "obs_pds"."bundle_id" FROM "obs_pds" WHERE ("obs_pds"."target_name" = %s)'
        f' ORDER BY "obs_pds"."bundle_id"{nulls} LIMIT 11',
        [3],
    )


_STEP = (
    'WITH RECURSIVE "distinct_values"("value","step") AS ('
    '(SELECT "obs_pds"."bundle_id",1 FROM "obs_pds" WHERE upper("obs_pds"."bundle_id") IS NOT NULL{inner}'
    ' ORDER BY upper("obs_pds"."bundle_id"){nulls} LIMIT 1)'
    ' UNION ALL SELECT (SELECT "obs_pds"."bundle_id" FROM "obs_pds"'
    ' WHERE upper("obs_pds"."bundle_id") > upper("distinct_values"."value"){inner}'
    ' ORDER BY upper("obs_pds"."bundle_id"){nulls} LIMIT 1),"distinct_values"."step" + 1'
    ' FROM "distinct_values" WHERE "distinct_values"."value" IS NOT NULL'
    ' AND "distinct_values"."step" < 11)'
    ' SELECT "obs_pds"."bundle_id" FROM ({found}) AS "obs_pds" ORDER BY "obs_pds"."step"'
)
_FOUND = 'SELECT "value" AS "bundle_id","step" FROM "distinct_values" WHERE "value" IS NOT NULL'


@pytest.mark.usefixtures('postgresql')
@pytest.mark.parametrize('nullable', [True, False])
def test__postgresql_distinct_values_of_a_prefix_steps_through_its_range(nullable: bool) -> None:
    """A prefix is a range of the upper() index, which the recursion keeps to; its order
    puts NULL where the index does, so the index gives it."""
    match = sql_text.text_like(_bundle(), 'co%')
    sql, params = _distinct(False, [_target()], match, prefix=True, nullable=nullable)
    inner = f' AND ("obs_pds"."target_name" = %s) AND ({_LIKE})'
    nulls = ' NULLS FIRST' if nullable else ''
    assert sql == _STEP.format(inner=inner, nulls=nulls, found=_FOUND) + ' LIMIT 11'
    assert params == [3, 'co%', 3, 'co%']


@pytest.mark.usefixtures('postgresql')
@pytest.mark.parametrize(
    ('targeted', 'inner', 'params'),
    [(False, '', []), (True, ' AND ("obs_pds"."target_name" = %s)', [3, 3, 3])],
)
def test__postgresql_distinct_values_of_every_value_begins_with_null(
    targeted: bool, inner: str, params: list[Any]
) -> None:
    """Every value is asked for: NULL comes first, as MySQL sorts it, when a row holds it."""
    found = (
        '(SELECT NULL AS "bundle_id",0 AS "step" WHERE EXISTS (SELECT 1 FROM "obs_pds"'
        f' WHERE "obs_pds"."bundle_id" IS NULL{inner})) UNION ALL ({_FOUND})'
    )
    conditions = [_target()] if targeted else []
    assert _distinct(False, conditions, None, prefix=False) == (
        _STEP.format(inner=inner, nulls=' NULLS FIRST', found=found) + ' LIMIT 11',
        params,
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_distinct_values_of_a_column_without_null_asks_for_none() -> None:
    """A column that cannot hold NULL gives none."""
    assert _distinct(False, [], None, prefix=False, nullable=False) == (
        _STEP.format(inner='', nulls='', found=_FOUND) + ' LIMIT 11',
        [],
    )


_DISTINCT_ON = (
    'SELECT DISTINCT ON (upper("obs_pds"."bundle_id")) "obs_pds"."bundle_id" FROM "obs_pds"'
)


@pytest.mark.usefixtures('postgresql')
@pytest.mark.parametrize(
    ('kind', 'nullable', 'where', 'params'),
    [
        ('none', True, '', [3]),
        ('none', False, '', [3]),
        ('prefix', True, f' AND ({_LIKE})', [3, 'co%']),
        ('contains', True, f' AND ({_LIKE})', [3, '%co%']),
        ('contains', False, f' AND ({_LIKE})', [3, '%co%']),
    ],
)
def test__postgresql_distinct_values_without_an_upper_index_reads_the_rows(
    kind: str, nullable: bool, where: str, params: list[Any]
) -> None:
    """With no index to step through, every kind of match reads the rows it leaves, NULL
    first where the column is nullable, as the stepping would give it."""
    match = {
        'none': None,
        'prefix': sql_text.text_like(_bundle(), 'co%'),
        'contains': sql_text.text_like(_bundle(), '%co%'),
    }[kind]
    nulls = ' NULLS FIRST' if nullable else ''
    assert _distinct(
        False, [_target()], match, prefix=kind == 'prefix', nullable=nullable, upper_indexed=False
    ) == (
        f'{_DISTINCT_ON} WHERE ("obs_pds"."target_name" = %s){where}'
        f' ORDER BY upper("obs_pds"."bundle_id"){nulls},"obs_pds"."bundle_id"{nulls} LIMIT 11',
        params,
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_distinct_values_reads_the_rows_unless_told_of_an_index() -> None:
    """The answer defaults to no index, which is always safe."""
    sql, params = sql_text.distinct_values(
        'bundle_id',
        _source(False),
        'obs_pds',
        [],
        None,
        prefix=False,
        limit=11,
        max_execution_time=500,
        text=True,
        declared_text=False,
        nullable=False,
    )
    assert (
        sql
        == f'{_DISTINCT_ON} ORDER BY upper("obs_pds"."bundle_id"),"obs_pds"."bundle_id" LIMIT 11'
    )
    assert params == []


@pytest.mark.parametrize(('limit', 'time_limit'), [('11', 500), (11, 500.0)])
def test__distinct_values_takes_int_limits(limit: Any, time_limit: Any) -> None:
    """The limits are rendered into the text, so they must be ints."""
    with pytest.raises(ValueError, match='The limits must be ints'):
        sql_text.distinct_values(
            'bundle_id',
            _source(False),
            'obs_pds',
            [],
            None,
            prefix=False,
            limit=limit,
            max_execution_time=time_limit,
            text=True,
            declared_text=True,
            nullable=True,
        )


# Which columns compare as text


@pytest.mark.parametrize(
    ('table', 'column', 'form_type', 'expected'),
    [
        ('obs_pds', 'note', 'STRING', True),
        ('obs_pds', 'bundle_id', 'STRING', True),
        ('obs_general', 'time1', 'RANGE', False),
        ('obs_general', 'instrument_id', 'MULT', False),
        ('obs_pds', 'bundle_id', None, True),
        ('obs_pds', 'note', None, False),
    ],
)
def test__is_text_search_column(
    table: str, column: str, form_type: str | None, expected: bool
) -> None:
    """A string field's column, or a field without a form type whose column is ASCII."""
    assert db_utils.is_text_search_column(table, column, form_type) is expected


# Reading a real as MySQL reads a FLOAT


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
    assert sql_dialect.mysql_float(text) == expected
    assert sql_dialect.mysql_float(memoryview(text)) == expected


def test__mysql_float_rounds_the_stored_value_not_its_text() -> None:
    """The text names a binary32 value; that value, not the text, is what is rounded."""
    stored = struct.unpack('f', struct.pack('f', 0.1234565))[0]
    assert sql_dialect.mysql_float(repr(stored).encode()) == float(f'{stored:.6g}')


class _Wrapper:
    """Stands in for Django's wrapper of a psycopg connection."""

    def __init__(self) -> None:
        self.connection = type(
            'Raw', (), {'adapters': psycopg.adapt.AdaptersMap(psycopg.adapters)}
        )()


def test__postgresql_prepares_a_connection_to_read_a_real_as_mysql() -> None:
    """The connection's float4 loader gives MySQL's six digits."""
    wrapper = _Wrapper()
    _POSTGRESQL.prepare_connection(wrapper)
    oid = psycopg.adapters.types['float4'].oid
    loader = wrapper.connection.adapters.get_loader(oid, psycopg.pq.Format.TEXT)
    assert loader is not None
    assert loader(oid).load(b'0.2391209') == 0.239121
    assert psycopg.adapters.get_loader(oid, psycopg.pq.Format.TEXT) is not loader


def test__the_tools_app_prepares_each_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Django's connection_created signal reaches the brand's dialect."""
    prepared: list[Any] = []
    monkeypatch.setattr(_POSTGRESQL, 'prepare_connection', prepared.append, raising=False)
    connection = type('Connection', (), {'vendor': 'postgresql'})()
    apps.prepare_connection(signal=None, sender=None, connection=connection)
    assert prepared == [connection]


def test__a_refused_pattern_is_a_database_error_or_unsupported() -> None:
    """The view's validator treats both refusals alike."""
    assert issubclass(icu_regex.UnsupportedPatternError, ValueError)
    assert not issubclass(icu_regex.UnsupportedPatternError, DatabaseError)
