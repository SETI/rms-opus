"""Each brand's form of a step's own query, on a real server, with one set of expectations.

The database object gives a step the parts of its own queries whose form differs by
brand (`opus_import.importdb.super.ImportDBSuper.count_nulls` and the methods after it).
Each test runs them on the brand the suite's credentials name, in the schemas and
connections of ``test_rows_layer.py``, and checks that both brands select, count, order
and show the same rows: NULLs counted, numbers shown as text with NULL among them, a
NULL-safe comparison, a pattern and a comparison that ignore case on both kinds of text
column, and the values more than one row holds. The one expectation that differs is
each brand's largest ``mult.id``, which its type decides, and the server refuses the
next.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from import_tests.test_rows_layer import (  # noqa: F401 - the fixtures the tests take
    _packaged,
    _rows,
    credentials,
    db,
    schemas,
)
from opus_import.importdb.errors import ImportDBError

if TYPE_CHECKING:
    from import_tests.tools.golden_io import DatabaseCredentials
    from opus_import.importdb.super import ImportDBSuper

#: A table of an ASCII column, an application text column, a group and three numbers.
_FORMS: list[dict[str, Any]] = [
    {'field_name': 'id', 'field_type': 'uint4', 'field_key': 'primary', 'field_notnull': True},
    {'field_name': 'code', 'field_type': 'varchar20', 'field_charset': 'ascii'},
    {'field_name': 'name', 'field_type': 'varchar40'},
    {'field_name': 'g', 'field_type': 'uint4'},
    {'field_name': 'r4', 'field_type': 'real4'},
    {'field_name': 'r8', 'field_type': 'real8'},
    {'field_name': 'n', 'field_type': 'uint4'},
]

#: The rows of `_FORMS`: ``(id, code, name, g, r4, r8, n)``.
_ROWS = [
    (1, 'x-1', 'obs_surface_ab', 1, 0.5, 0.25, 10),
    (2, 'X-1', 'OBS_SURFACE_ac', 1, 0.5, None, 9),
    (3, 'y-2', 'obsxsurface', 2, None, None, None),
    (4, 'a_b', 'other', 2, 1.5, 2.0, 1),
    (5, 'aab', 'other', 2, 1.5, 2.0, 1),
    (6, 'abc', 'other', 2, 1.5, 2.0, 1),
]

#: Each brand's largest ``mult.id``: MySQL's ``smallint unsigned``, PostgreSQL's
#: ``smallint``.
_LARGEST_MULT_ID = {'MYSQL': 65_535, 'POSTGRESQL': 32_767}


@pytest.fixture
def forms(db: ImportDBSuper) -> ImportDBSuper:  # noqa: F811 - the fixture imported
    """Return the layer with `_FORMS` created and holding `_ROWS`."""
    db.create_table('forms', _FORMS, ignore_if_exists=False)
    names = [str(column['field_name']) for column in _FORMS]
    db.insert_rows('forms', [dict(zip(names, row, strict=True)) for row in _ROWS])
    return db


def _ids(layer: ImportDBSuper, condition: str, params: list[Any]) -> list[int]:
    """Return the ids of the rows of ``forms`` a condition selects, in order."""
    q = layer.quote_identifier
    # The condition is a form of the layer's with placeholders.
    cmd = f'{q("id")} FROM {q("forms")} WHERE {condition} ORDER BY {q("id")}'  # nosec B608
    return [int(row[0]) for row in _rows(layer, cmd, params)]


def test_nulls_are_counted_in_one_query(forms: ImportDBSuper) -> None:
    """Every column's NULLs, over every row, over a joined alias, and over none."""
    q = forms.quote_identifier
    columns = [q('r4'), q('r8'), q('n')]
    assert forms.count_nulls(columns, q('forms')) == [1, 2, 1]
    qualified = [f'{q("c")}.{name}' for name in columns]
    source = f'{q("forms")} {q("c")} WHERE {q("c")}.{q("g")} = %s'
    assert forms.count_nulls(qualified, source, [1]) == [0, 1, 0]
    assert forms.count_nulls(qualified, source, [7]) == [0, 0, 0]


def test_numbers_shown_as_text_order_as_text_with_null_among_them(forms: ImportDBSuper) -> None:
    """``MIN`` and ``MAX`` of each column of group 1, as text, NULL a value of its own."""
    q = forms.quote_identifier
    texts = [
        forms.value_or_null_text(q(name), field_type)
        for name, field_type in (('r4', 'real4'), ('r8', 'real8'), ('n', 'uint4'))
    ]
    ranges = ', '.join(f'MIN({text}), MAX({text})' for text in texts)
    cmd = f'{q("g")}, {ranges} FROM {q("forms")} WHERE {q("g")} = %s GROUP BY {q("g")}'  # nosec B608
    assert _rows(forms, cmd, [1]) == [(1, '0.5', '0.5', '0.25', 'NULL', '10', '9')]


@pytest.mark.parametrize(
    ('field_type', 'value', 'text'),
    [
        ('real4', 0.123456789, '0.123457'),
        ('real4', 1234567.0, '1234570'),
        ('real4', 3e-7, '0.0000003'),
        ('real8', 0.1 + 0.2, '0.30000000000000004'),
        ('real8', 1e-05, '0.00001'),
        ('real8', 123456.789, '123456.789'),
    ],
)
def test_a_number_is_written_as_mysql_writes_it(
    db: ImportDBSuper,  # noqa: F811 - the fixture imported
    field_type: str,
    value: float,
    text: str,
) -> None:
    """A ``real4`` to 6 significant digits, a ``real8`` with its shortest digits, no exponent."""
    db.create_table(
        'number',
        [
            {
                'field_name': 'id',
                'field_type': 'uint4',
                'field_key': 'primary',
                'field_notnull': True,
            },
            {'field_name': 'x', 'field_type': field_type},
        ],
        ignore_if_exists=False,
    )
    db.insert_rows('number', [{'id': 1, 'x': value}])
    q = db.quote_identifier
    shown = db.value_or_null_text(q('x'), field_type)
    assert _rows(db, f'{shown} FROM {q("number")}') == [(text,)]  # nosec B608


@pytest.mark.parametrize(('value', 'ids'), [(None, [2, 3]), (0.25, [1]), (2.0, [4, 5, 6])])
def test_a_null_safe_comparison_matches_null_with_null(
    forms: ImportDBSuper, value: float | None, ids: list[int]
) -> None:
    """NULL equals NULL; a number equals itself."""
    assert _ids(forms, forms.null_safe_equal(forms.quote_identifier('r8')), [value]) == ids


@pytest.mark.parametrize(
    ('column', 'pattern', 'ids'),
    [('name', 'obs\\_surface\\_a%', [1, 2]), ('code', 'X-%', [1, 2]), ('code', 'a\\_%', [4])],
    ids=['application-text', 'ascii', 'escaped'],
)
def test_a_pattern_ignores_case_on_either_kind_of_text(
    forms: ImportDBSuper, column: str, pattern: str, ids: list[int]
) -> None:
    """A ``LIKE`` pattern, its escaped ``_`` literal, matched without regard to case."""
    assert _ids(forms, forms.like_ignoring_case(forms.quote_identifier(column)), [pattern]) == ids


def test_folded_text_compares_without_case_and_orders_letters_before_underscore(
    forms: ImportDBSuper,
) -> None:
    """Two spellings of one code are equal; ``_`` sorts after every letter."""
    q = forms.quote_identifier
    code = forms.folded_text(q('code'))
    assert _ids(forms, f'{code} = {forms.folded_text("%s")}', ['X-1']) == [1, 2]
    cmd = f'{q("code")} FROM {q("forms")} WHERE {q("id")} >= %s ORDER BY {code}'  # nosec B608
    assert _rows(forms, cmd, [4]) == [('aab',), ('abc',), ('a_b',)]


def test_a_value_two_spellings_share_is_repeated_once(forms: ImportDBSuper) -> None:
    """``x-1`` and ``X-1`` are one value held twice, named by one of its spellings."""
    q = forms.quote_identifier
    shared = forms.repeated_values_query(
        q('code'), f'{q("forms")} {q("f")}', f'{q("f")}.{q("id")} > %s'
    )
    rows = _rows(forms, f'{q("code")} FROM ({shared}) {q("d")}', [0])  # nosec B608
    assert len(rows) == 1
    assert str(rows[0][0]) in ('x-1', 'X-1')


def test_the_largest_mult_id_is_stored_and_the_next_refused(
    db: ImportDBSuper,  # noqa: F811 - the fixture imported
    credentials: DatabaseCredentials,  # noqa: F811 - the fixture imported
) -> None:
    """The largest id the brand gives ``mult.id`` is the largest its column holds."""
    largest = db.largest_integer('mult', 'id')
    assert largest == _LARGEST_MULT_ID[credentials.brand.upper()]
    db.create_table('mult', _packaged('mult'), ignore_if_exists=False)
    row = {'field_id': 1, 'value': 'a', 'label': 'A', 'display': 'Y'}
    db.insert_rows('mult', [{**row, 'id': largest}])
    q = db.quote_identifier
    assert _rows(db, f'{q("id")} FROM {q("mult")}') == [(largest,)]
    with pytest.raises(ImportDBError):
        db.insert_rows('mult', [{**row, 'id': largest + 1, 'value': 'b'}])
