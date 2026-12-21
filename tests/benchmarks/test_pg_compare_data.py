"""The comparer's renderings and the statement that reduces a table's rows."""

import pytest

from benchmarks.pg_compare import _data
from benchmarks.pg_compare._catalog import unqualified
from benchmarks.pg_compare._data import (
    CANONICAL_JSON_FUNCTION,
    DigestedColumn,
    base_type,
    digest_statement,
    render,
    render_unordered,
    table_data,
)
from benchmarks.pg_compare._model import ColumnDigest


@pytest.mark.parametrize(
    ('written', 'expected'),
    [
        ('character varying(20)', 'character varying'),
        ('timestamp(0) with time zone', 'timestamp with time zone'),
        ('numeric(9,3)', 'numeric'),
        ('double precision', 'double precision'),
        ('obs_pds__state', 'obs_pds__state'),
    ],
)
def test_a_types_modifier_is_dropped(written: str, expected: str) -> None:
    """The rule is chosen by the type's name, whatever its length or precision."""
    assert base_type(written) == expected


@pytest.mark.parametrize(
    ('type_', 'expected'),
    [
        ('integer', '(t.c)::text'),
        ('real', "encode(float8send((t.c)::double precision), 'hex')"),
        ('double precision', "encode(float8send(t.c), 'hex')"),
        ('numeric(9,3)', 'trim_scale(t.c)::text'),
        ('character varying(20)', '(t.c)::text'),
        ('bytea', "encode(t.c, 'hex')"),
        (
            'timestamp(6) with time zone',
            "CASE WHEN isfinite(t.c) THEN to_char((t.c) AT TIME ZONE 'UTC', "
            "'YYYY-MM-DD HH24:MI:SS.US BC') ELSE (t.c)::text END",
        ),
        (
            'timestamp without time zone',
            "CASE WHEN isfinite(t.c) THEN to_char(t.c, 'YYYY-MM-DD HH24:MI:SS.US BC') "
            'ELSE (t.c)::text END',
        ),
        ('date', "CASE WHEN isfinite(t.c) THEN to_char(t.c, 'YYYY-MM-DD BC') ELSE (t.c)::text END"),
        ('jsonb', f'{CANONICAL_JSON_FUNCTION}(t.c)'),
        ('json', '(t.c)::text'),
        ('obs_pds__state', '(t.c)::text'),
    ],
)
def test_each_type_renders_by_its_rule(type_: str, expected: str) -> None:
    """Each type is rendered as the module's rules say."""
    assert render('t.c', type_, {'obs_pds__state'}) == expected


def test_a_type_without_a_rule_is_refused() -> None:
    """A column no rule renders stops the reading rather than being skipped."""
    with pytest.raises(ValueError, match='no rule renders a value of type point'):
        render('t.c', 'point', ())


_COLUMNS = (
    DigestedColumn(name='id', rendered='(t."id")::text'),
    DigestedColumn(name='name', rendered='(t."name")::text'),
)


def test_the_statement_reads_the_schemas_table_quoted() -> None:
    """The table is named with its schema, both quoted."""
    statement = digest_statement('bench "x"', 'obs_pds', _COLUMNS, ('id',))
    assert 'FROM "bench ""x"""."obs_pds" AS t' in statement


def test_the_statement_marks_a_null_apart_from_any_text() -> None:
    """A row renders NULL as ``N`` and a value with its length, so no two rows collide."""
    statement = digest_statement('s', 't', _COLUMNS, ())
    assert "coalesce('V' || length(r0) || ':' || r0, 'N')" in statement


def test_the_statement_reads_each_identitys_largest_value() -> None:
    """An identity column's largest value is read from the table itself."""
    statement = digest_statement('s', 't', _COLUMNS, ('id',))
    assert 'max("id")' in statement


def test_the_figures_are_read_from_the_row_in_order() -> None:
    """Count, row sums, then each column's NULLs and sums, then the largest ids."""
    row = (3, 10, 20, 0, 1, 2, 1, 3, 4, 7)
    figures = table_data(row, _COLUMNS, ('id',))
    assert (figures.rows, figures.digest) == (3, '10:20')
    assert figures.columns == {
        'id': ColumnDigest(nulls=0, digest='1:2'),
        'name': ColumnDigest(nulls=1, digest='3:4'),
    }
    assert figures.largest_ids == {'id': 7}


def test_an_empty_table_reads_as_zero_sums() -> None:
    """The sums over no rows are NULL on the server and read as zero."""
    row = (0, None, None, 0, None, None, 0, None, None, None)
    figures = table_data(row, _COLUMNS, ('id',))
    assert (figures.digest, figures.largest_ids) == ('0:0', {'id': None})


def test_a_definition_loses_its_own_schemas_qualification() -> None:
    """Two schemas of different names that hold the same index read the same."""
    first = unqualified('CREATE INDEX i ON "bench a".t USING btree (c)', '"bench a"')
    second = unqualified('CREATE INDEX i ON bench_b.t USING btree (c)', 'bench_b')
    assert first == second


def test_the_canonical_json_function_is_made_and_called_by_one_name() -> None:
    """The body creates the function the renderings call, and recurses into it alone."""
    created = f'CREATE OR REPLACE FUNCTION {CANONICAL_JSON_FUNCTION}(value jsonb)'
    assert created in _data._CANONICAL_JSON_BODY
    assert _data._CANONICAL_JSON_BODY.count('pg_temp.') == _data._CANONICAL_JSON_BODY.count(
        f'{CANONICAL_JSON_FUNCTION}('
    )


def test_an_unordered_list_is_sorted_at_its_path_alone() -> None:
    """The list at the path is rebuilt sorted by its entries' canonical text, then written."""
    rendered = render_unordered('t.preview_images', 'jsonb', ('viewables',))
    assert rendered.startswith(f'{CANONICAL_JSON_FUNCTION}(CASE WHEN jsonb_typeof(')
    assert "jsonb_set((t.preview_images)::jsonb, '{viewables}', " in rendered
    assert f'ORDER BY {CANONICAL_JSON_FUNCTION}(entry.value) COLLATE "C"' in rendered
    assert "jsonb_array_elements((t.preview_images)::jsonb #> '{viewables}')" in rendered


@pytest.mark.parametrize(
    ('type_', 'path'),
    [('text', ('viewables',)), ('jsonb', ()), ('jsonb', ("viewables'",))],
)
def test_an_unordered_list_needs_a_json_column_and_a_plain_path(
    type_: str, path: tuple[str, ...]
) -> None:
    """Text, an empty path and a key that would need quoting are refused."""
    with pytest.raises(ValueError, match='unordered list'):
        render_unordered('t.c', type_, path)


def test_another_schemas_qualification_is_kept() -> None:
    """Only the schema's own name is taken out."""
    assert unqualified('x REFERENCES other.t(id)', 'bench_b') == 'x REFERENCES other.t(id)'
