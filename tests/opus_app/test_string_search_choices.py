"""How a string search's condition, a sort and the autocomplete's statement render by brand.

These need no database server: ``param_info`` rows are served from the view's cache and
no category is a table it does not name. `get_string_query` builds the condition of a
string search and of the autocomplete, which may be asked for the choices of any field;
a field that is not a string field is compared through its text, as MySQL converts it.
Each test pins the text a brand renders. Whether PostgreSQL's text selects MySQL's rows
is a property of the two servers. The last tests pin how the autocomplete highlights the
choices the server returned, which is the same on both brands.
"""

import sys
from types import SimpleNamespace
from typing import Any

import pytest
import regex
from django.conf import settings

from opus_app.apps.paraminfo.models import ParamInfo
from opus_app.apps.search import views as search_views
from opus_app.apps.tools import db_utils, sql_builder, sql_dialect, sql_text

_POSTGRESQL = sql_dialect.for_vendor('postgresql')

#: The fields the tests ask about: category, name and form type.
_FIELDS = [
    ('obs_pds', 'bundle_id', 'STRING'),
    ('obs_pds', 'note', 'STRING'),
    ('obs_general', 'planet_id', 'GROUP'),
    ('obs_general', 'target_name', 'MULTIGROUP'),
    ('obs_general', 'time1', 'RANGE'),
    ('obs_mission_cassini', 'rev_no', 'GROUP:range_cassini_rev_no'),
]


@pytest.fixture(autouse=True)
def _fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve `_FIELDS` as ``param_info`` rows, each category a table of its own."""
    for category, name, form_type in _FIELDS:
        monkeypatch.setitem(
            search_views._PARAMINFO_BY_NAME_CACHE,
            (category, name),
            ParamInfo(category_name=category, name=name, form_type=form_type),
        )
    monkeypatch.setattr(db_utils, '_category_tables', dict)


@pytest.fixture
def postgresql(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the PostgreSQL dialect the one sql_builder renders through."""
    monkeypatch.setattr(sql_dialect, 'current', lambda: _POSTGRESQL)


def _string_query(name: str, values: list[str], qtypes: list[str]) -> sql_builder.Expr:
    """Return `get_string_query`'s condition for one field's values."""
    query = search_views.get_string_query({name: values}, name, qtypes)
    assert isinstance(query, sql_builder.Expr)
    return query


# A string field


def test__mysql_string_query_of_a_string_field() -> None:
    """MySQL's column collation matches the bound pattern as it is."""
    assert _string_query('obs_pds.bundle_id', ['co_1'], ['contains']) == sql_builder.Expr(
        '`obs_pds`.`bundle_id` LIKE %s', ['%co\\_1%']
    )


@pytest.mark.usefixtures('postgresql')
@pytest.mark.parametrize(
    ('name', 'qtype', 'sql', 'params'),
    [
        (
            'obs_pds.bundle_id',
            'begins',
            'upper("obs_pds"."bundle_id") LIKE upper(%s COLLATE "C")',
            ['co\\_1%'],
        ),
        (
            'obs_pds.bundle_id',
            'matches',
            'upper("obs_pds"."bundle_id") = upper(%s COLLATE "C")',
            ['co_1'],
        ),
        (
            'obs_pds.note',
            'excludes',
            'upper("obs_pds"."note") NOT LIKE upper(%s COLLATE "C")',
            ['%co\\_1%'],
        ),
    ],
    ids=['ascii-begins', 'ascii-matches', 'not-ascii-excludes'],
)
def test__postgresql_string_query_of_a_string_field(
    name: str, qtype: str, sql: str, params: list[str]
) -> None:
    """The column and the caller's text are compared through upper() under "C"."""
    assert _string_query(name, ['co_1'], [qtype]) == sql_builder.Expr(sql, params)


# A field that is not a string field, whose choices the autocomplete may be asked for


@pytest.mark.parametrize(
    ('name', 'value', 'column'),
    [
        ('obs_general.planet_id', 'Jupiter', '`obs_general`.`planet_id`'),
        ('obs_general.target_name', 'Jupiter', '`obs_general`.`target_name`'),
        ('obs_mission_cassini.rev_no', '123', '`obs_mission_cassini`.`rev_no`'),
    ],
    ids=['mult-id', 'mult-list', 'mult-text'],
)
def test__mysql_string_query_of_another_field_is_the_column(
    name: str, value: str, column: str
) -> None:
    """MySQL converts the column to text itself, so the statement names the column."""
    assert _string_query(name, [value], ['contains']) == sql_builder.Expr(
        f'{column} LIKE %s', [f'%{value}%']
    )


@pytest.mark.usefixtures('postgresql')
@pytest.mark.parametrize(
    ('name', 'value', 'column'),
    [
        ('obs_general.planet_id', 'Jupiter', '"obs_general"."planet_id"'),
        ('obs_general.target_name', 'Jupiter', '"obs_general"."target_name"'),
        ('obs_mission_cassini.rev_no', '123', '"obs_mission_cassini"."rev_no"'),
    ],
    ids=['mult-id', 'mult-list', 'mult-text'],
)
def test__postgresql_string_query_of_another_field_is_its_text(
    name: str, value: str, column: str
) -> None:
    """PostgreSQL has no upper() of a number or of jsonb; the column's text is compared."""
    assert _string_query(name, [value], ['contains']) == sql_builder.Expr(
        f'upper(CAST({column} AS text) COLLATE "C") LIKE upper(%s COLLATE "C")', [f'%{value}%']
    )


def test__a_numeric_field_with_no_partial_query_builds_a_condition() -> None:
    """With nothing typed the autocomplete's selection is empty text, which builds."""
    assert _string_query('obs_general.time1', [''], []) == sql_builder.Expr(
        '`obs_general`.`time1` LIKE %s', ['%%']
    )


# The autocomplete's statement for a field that is not a string field


def _choices(name: str, match: sql_builder.Expr) -> tuple[str, list[Any]]:
    """Return the autocomplete's statement over every row, as the view builds it."""
    category, column = name.split('.')
    table = db_utils.resolve_category(category).table
    return sql_text.distinct_values(
        column,
        sql_builder.FromSource(category),
        category,
        [],
        match,
        prefix=False,
        limit=11,
        max_execution_time=500,
        text=db_utils.is_text_search_column(table, column, 'GROUP'),
        declared_text=db_utils.is_text_column(table, column),
        nullable=db_utils.table_model_from_name(table)._meta.get_field(column).null,
    )


@pytest.mark.parametrize(
    ('name', 'column'),
    [
        ('obs_general.planet_id', '`obs_general`.`planet_id`'),
        ('obs_mission_cassini.rev_no', '`obs_mission_cassini`.`rev_no`'),
    ],
    ids=['mult-id', 'mult-text'],
)
def test__mysql_choices_of_another_field_are_the_columns_values(name: str, column: str) -> None:
    """MySQL's statement selects and sorts the column as it is."""
    match = _string_query(name, ['12'], ['contains'])
    table = name.split('.')[0]
    assert _choices(name, match) == (
        f'SELECT /*+ MAX_EXECUTION_TIME(500) */ DISTINCT {column} FROM `{table}`'
        f' WHERE {column} LIKE %s ORDER BY {column} LIMIT 11',
        ['%12%'],
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_choices_of_a_mult_id_column_are_numbers() -> None:
    """An integer column's values are integers, sorted as numbers, as on MySQL."""
    match = _string_query('obs_general.planet_id', ['12'], ['contains'])
    column = '"obs_general"."planet_id"'
    assert _choices('obs_general.planet_id', match) == (
        f'SELECT DISTINCT {column} FROM "obs_general"'
        f' WHERE (upper(CAST({column} AS text) COLLATE "C") LIKE upper(%s COLLATE "C"))'
        f' ORDER BY {column} LIMIT 11',
        ['%12%'],
    )


@pytest.mark.usefixtures('postgresql')
def test__postgresql_choices_of_a_mult_text_column_are_strings() -> None:
    """A column the model declares as text, held as an integer, gives its digits, sorted as
    MySQL sorts the text."""
    match = _string_query('obs_mission_cassini.rev_no', ['12'], ['contains'])
    text = 'CAST("obs_mission_cassini"."rev_no" AS text) COLLATE "C"'
    assert _choices('obs_mission_cassini.rev_no', match) == (
        f'SELECT DISTINCT {text} FROM "obs_mission_cassini"'
        f' WHERE (upper({text}) LIKE upper(%s COLLATE "C"))'
        f' ORDER BY {text} NULLS FIRST LIMIT 11',
        ['%12%'],
    )


@pytest.mark.parametrize(
    ('table', 'column', 'expected'),
    [
        ('obs_mission_cassini', 'rev_no', True),
        ('obs_pds', 'note', True),
        ('obs_general', 'planet_id', False),
        ('obs_general', 'target_name', False),
        ('obs_general', 'time1', False),
    ],
)
def test__is_text_column(table: str, column: str, expected: bool) -> None:
    """A column the model declares as a CharField or a TextField is text."""
    assert db_utils.is_text_column(table, column) is expected


# Sorting


@pytest.mark.usefixtures('postgresql')
def test__postgresql_order_by_terms() -> None:
    """A string field sorts by upper() then itself; a number by itself."""
    terms, mult_tables, obs_tables = search_views.create_order_by_terms(
        ['obs_pds.bundle_id', 'obs_general.time1'], [False, True]
    )
    assert terms == [
        (sql_builder.Expr('upper("obs_pds"."bundle_id")', []), False),
        (sql_builder.Expr('"obs_pds"."bundle_id"', []), False),
        (sql_builder.Expr('"obs_general"."time1"', []), True),
    ]
    assert mult_tables == set()
    assert obs_tables == {'obs_pds', 'obs_general'}


@pytest.mark.usefixtures('postgresql')
def test__postgresql_order_by_places_nulls_as_mysql_does() -> None:
    """The terms take NULLS FIRST ascending and NULLS LAST descending in a statement."""
    terms, _mult_tables, _obs_tables = search_views.create_order_by_terms(
        ['obs_pds.bundle_id', 'obs_general.time1'], [False, True]
    )
    assert terms is not None
    select = sql_builder.Select()
    select.add_column(sql_builder.column('id', 'obs_general'))
    select.add_from('obs_general')
    for expr, descending in terms:
        select.add_order_by(expr, descending)
    assert select.build()[0] == (
        'SELECT "obs_general"."id" FROM "obs_general" ORDER BY'
        ' upper("obs_pds"."bundle_id") ASC NULLS FIRST,"obs_pds"."bundle_id" ASC NULLS FIRST,'
        '"obs_general"."time1" DESC NULLS LAST'
    )


# Highlighting the partial query in the choices


class _SteppingClock:
    """Stands in for `time.monotonic`, advancing a fixed step at every reading."""

    def __init__(self, step: float) -> None:
        self.now = 0.0
        self.step = step

    def monotonic(self) -> float:
        """Return the time, then advance it by one step."""
        reading = self.now
        self.now += self.step
        return reading


@pytest.mark.parametrize(
    ('choices', 'partial_query', 'qtype', 'expected'),
    [
        (['co-iss-n1', 'VIMS'], 'iss', 'contains', ['co-<b>iss</b>-n1', 'VIMS']),
        (['ISS', 'iss iss'], 'iss', 'begins', ['<b>ISS</b>', '<b>iss</b> <b>iss</b>']),
        (['a.b', 'axb'], 'a.b', 'contains', ['<b>a.b</b>', 'axb']),
        (['co-iss', 'go-ssi'], '^co|ssi$', 'regex', ['<b>co</b>-iss', 'go-<b>ssi</b>']),
        (['co-iss'], '(iss', 'regex', ['co-iss']),
        ([12, 'x12'], '12', 'contains', [12, 'x12']),
    ],
    ids=['contains', 'case-and-repeats', 'literal-dot', 'regex', 'bad-regex', 'not-text'],
)
def test__highlighted_choices_within_the_time(
    choices: list[Any], partial_query: str, qtype: str, expected: list[Any]
) -> None:
    """Each match is marked, or no choice is when the pattern or a choice will not match."""
    assert search_views._highlighted_choices(choices, partial_query, qtype) == expected


def test__highlighted_choices_out_of_time_are_returned_as_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no time to spend, every choice comes back as the database gave it."""
    monkeypatch.setattr(settings, 'STRINGCHOICE_HIGHLIGHT_TIME_LIMIT', 0)
    choices = ['co-iss-n1', 'co-iss-n2', 'go-ssi']
    assert search_views._highlighted_choices(choices, 'iss', 'regex') == choices


def test__highlighted_choices_share_one_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each choice is given what the earlier ones left, so the first choice's match fits and
    the second's has no time, and then no choice is highlighted."""
    monkeypatch.setattr(settings, 'STRINGCHOICE_HIGHLIGHT_TIME_LIMIT', 1000)
    clock = _SteppingClock(0.6)
    monkeypatch.setattr(search_views, 'time', clock)
    choices = ['co-iss-n1', 'co-iss-n2']
    assert search_views._highlighted_choices(choices, 'iss', 'contains') == choices
    # The deadline and one reading per choice.
    assert clock.now == pytest.approx(1.8)


def test__highlighted_choices_a_timed_out_match_leaves_every_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A match that raises the regex module's TimeoutError partway leaves no choice marked."""
    timeouts: list[float] = []

    class TimingOutPattern:
        """Highlights its first choice and runs out of time on the second."""

        def sub(self, repl: str, text: str, *, timeout: float) -> str:
            """Put the whole text in the replacement, or raise TimeoutError once a choice has
            been marked."""
            timeouts.append(timeout)
            if len(timeouts) > 1:
                raise TimeoutError('regex timed out')
            return repl.replace('\\1', text)

    stand_in = SimpleNamespace(
        compile=lambda *_, **__: TimingOutPattern(),
        purge=lambda: None,
        IGNORECASE=regex.IGNORECASE,
        V1=regex.V1,
    )
    monkeypatch.setattr(search_views, 'regex', stand_in)
    choices = ['iss', 'iss', 'iss']
    assert search_views._highlighted_choices(choices, 'iss', 'contains') == choices
    assert len(timeouts) == 2


# What a highlighting pattern may cost to compile


@pytest.mark.parametrize(
    ('pattern_text', 'units'),
    [
        ('a{10}b{10}', 1000),
        ('(?:a{2}){3}', 66),
        ('a{2,100}', 16),
        ('a{5,}', 25),
        ('a{,101}', 7),
        ('a{0}b{5}', 40),
        ('a{0010}b{3}', 330),
        ('[a-z]{3}', 54),
        ('\\p{L}{2}', 36),
        ('[{3}]', 45),
        ('a{ 101 }', 8),
        ('(?<=x)a', 7),
        ('(?:x)a', 6),
        ('(?P<n>x)a', 9),
        ('(?#x)a', 6),
        ('(?x)a', None),
        ('(?ix:a)', None),
        ('(?i-x)a', None),
        ('(?V1x', None),
    ],
    ids=[
        'sequential',
        'nested',
        'minimum-of-two',
        'open-maximum',
        'no-minimum',
        'zero-counts-as-one',
        'leading-zeros',
        'set',
        'property',
        'brace-in-a-set',
        'not-a-repeat',
        'lookbehind',
        'group',
        'named-group',
        'comment',
        'verbose',
        'scoped-verbose',
        'verbose-turned-off',
        'verbose-unclosed',
    ],
)
def test__compile_units(
    monkeypatch: pytest.MonkeyPatch, pattern_text: str, units: int | None
) -> None:
    """The minimums' product times the length and the weighted sets and properties."""
    monkeypatch.setattr(search_views, '_HIGHLIGHT_ATOM_WEIGHT', 10)
    assert search_views._compile_units(pattern_text) == units


@pytest.mark.parametrize(
    'pattern_text',
    ['a{10}b{10}c{2}', 'a{100000000000000000000000}', '[a-z]{3}[a-z]{3}[a-z]{3}'],
    ids=['product', 'wide-number', 'sets'],
)
def test__compile_units_past_the_limit(monkeypatch: pytest.MonkeyPatch, pattern_text: str) -> None:
    """A pattern past the limit is reported past it, however far the scan went."""
    monkeypatch.setattr(search_views, '_HIGHLIGHT_ATOM_WEIGHT', 10)
    monkeypatch.setattr(search_views, '_HIGHLIGHT_COMPILE_LIMIT', 1000)
    units = search_views._compile_units(pattern_text)
    assert units is not None
    assert units > 1000


@pytest.mark.parametrize(
    'pattern_text',
    [
        '\\d{10}_\\d{10}',
        '\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}',
        '(?<=data/\\d{10}_\\d{10}/)N\\d{10}',
        '\\d{10}\\d{10}\\d{10}',
        '.{0,100}x.{0,100}y.{0,100}z.{0,100}',
        'co-iss-n[0-9]{10}_[0-9]{10}',
    ],
    ids=['two-numbers', 'timestamp', 'lookbehind', 'three-numbers', 'wide-gaps', 'sets'],
)
def test__ordinary_patterns_are_within_the_compile_limit(pattern_text: str) -> None:
    """Patterns of the kind the autocomplete is given are compiled and highlighted."""
    units = search_views._compile_units(pattern_text)
    assert units is not None
    assert units <= search_views._HIGHLIGHT_COMPILE_LIMIT


def test__a_pattern_over_the_compile_limit_is_not_compiled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Choices are returned as given, and the regex module is never asked to compile."""
    compiled: list[str] = []
    stand_in = SimpleNamespace(
        compile=lambda text, *_, **__: compiled.append(text),
        purge=lambda: None,
        IGNORECASE=regex.IGNORECASE,
        V1=regex.V1,
    )
    monkeypatch.setattr(search_views, 'regex', stand_in)
    monkeypatch.setattr(search_views, '_HIGHLIGHT_COMPILE_LIMIT', 200)
    choices = ['aaaa', 'baaa']
    assert search_views._highlighted_choices(choices, '(?:a{2}){51}', 'regex') == choices
    assert compiled == []


def test__a_pattern_within_the_compile_limit_is_highlighted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pattern within the limit is highlighted as any other."""
    monkeypatch.setattr(search_views, '_HIGHLIGHT_COMPILE_LIMIT', 200)
    choices = ['n1460961026', 'n14']
    assert search_views._highlighted_choices(choices, 'n(?:\\d{5}){2}', 'regex') == [
        '<b>n1460961026</b>',
        'n14',
    ]


def test__a_literal_query_with_braces_is_highlighted() -> None:
    """A literal query's braces are escaped, so its numbers are not read as repeats."""
    choices = ['x{100000000}y', 'xy']
    assert search_views._highlighted_choices(choices, '{100000000}', 'contains') == [
        'x<b>{100000000}</b>y',
        'xy',
    ]


def test__highlighting_keeps_nothing_of_a_pattern() -> None:
    """The regex module holds neither the compiled pattern nor a note of its text afterwards."""
    module = sys.modules[regex.compile.__module__]
    pattern_text = 'iss-highlighting-cache-probe'
    choices = [f'co-{pattern_text}']
    assert search_views._highlighted_choices(choices, pattern_text, 'regex') == [
        f'co-<b>{pattern_text}</b>'
    ]
    assert [key for key in module._cache if key[0] == f'({pattern_text})'] == []
    assert [key for key in module._locale_sensitive if key[1] == f'({pattern_text})'] == []


def test__highlighting_out_of_time_or_refused_keeps_nothing_either(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The note of a pattern's text goes when the time runs out, and when it does not compile."""
    module = sys.modules[regex.compile.__module__]
    monkeypatch.setattr(settings, 'STRINGCHOICE_HIGHLIGHT_TIME_LIMIT', 0)
    assert search_views._highlighted_choices(['iss'], 'iss-probe-out-of-time', 'regex') == ['iss']
    assert search_views._highlighted_choices(['iss'], 'iss-probe-(refused', 'regex') == ['iss']
    assert [key for key in module._locale_sensitive if 'iss-probe-' in key[1]] == []
