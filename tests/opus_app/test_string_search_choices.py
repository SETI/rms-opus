"""How a string search's condition, a sort and the autocomplete's statement render by brand.

These need no database server: ``param_info`` rows are served from the view's cache and
no category is a table it does not name. `get_string_query` builds the condition of a
string search and of the autocomplete, which may be asked for the choices of any field;
a field that is not a string field is compared through its text, as MySQL converts it.
Each test pins the text a brand renders. Whether PostgreSQL's text selects MySQL's rows
is a property of the two servers.
"""

from typing import Any

import pytest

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
