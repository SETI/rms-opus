"""The PostgreSQL schema comparer on stand-in snapshots: what it finds and what it rules on."""

import dataclasses
import json
from typing import Any

import pytest

from benchmarks.pg_compare import compare_snapshots
from benchmarks.pg_compare._cli import parse_side, render_report, report_json
from benchmarks.pg_compare._model import (
    ColumnDigest,
    ColumnShape,
    ConstraintShape,
    IndexShape,
    SchemaSnapshot,
    SequenceShape,
    TableData,
    TableShape,
    ViewShape,
    snapshot_from_json,
    snapshot_to_json,
)
from benchmarks.pg_compare._read import digest_plan

_ID = ColumnShape(
    name='id',
    type='integer',
    not_null=True,
    identity='by default',
    identity_sequence='obs_pds__id__seq',
)
_NAME = ColumnShape(name='name', type='character varying(40)', collation='case_accent_insensitive')
_PRIMARY = IndexShape(
    definition='CREATE UNIQUE INDEX obs_pds__pkey ON obs_pds USING btree (id)',
    unique=True,
    primary=True,
)
_UPPER = IndexShape(
    definition='CREATE INDEX obs_pds__name__upper ON obs_pds USING btree (upper((name)::text))'
)
_FOREIGN = ConstraintShape(
    kind='f',
    definition='FOREIGN KEY (id) REFERENCES obs_general(id) ON DELETE CASCADE',
)
_SEQUENCE = SequenceShape(
    type='integer',
    start=1,
    increment=1,
    minimum=1,
    maximum=2147483647,
    cycle=False,
    next_value=11,
    owner='obs_pds.id',
)


def _snapshot(schema: str = 'copy', **changes: Any) -> SchemaSnapshot:
    """Return a stand-in schema: one table with an identity, a view, an enum and rows."""
    base = SchemaSnapshot(
        database='opus',
        schema=schema,
        server_version='16.16',
        tables={
            'obs_pds': TableShape(
                columns=(_ID, _NAME),
                indexes={'obs_pds__pkey': _PRIMARY, 'obs_pds__name__upper': _UPPER},
                constraints={
                    'obs_pds__pkey': ConstraintShape(kind='p', definition='PRIMARY KEY (id)'),
                    'obs_pds__id__fkey': _FOREIGN,
                },
            ),
        },
        views={
            'obs_general': ViewShape(
                columns=(_ID,),
                definition=' SELECT id FROM obs_general_rows;',
                options=('security_invoker=true',),
            )
        },
        enums={'obs_pds__state': ('pending', 'done')},
        collations={
            'case_accent_insensitive': {
                'name': 'case_accent_insensitive',
                'provider': 'icu',
                'locale': 'und-u-ks-level1',
                'deterministic': False,
            }
        },
        sequences={'obs_pds__id__seq': _SEQUENCE},
        data={
            'obs_pds': TableData(
                rows=10,
                digest='5:7',
                columns={
                    'id': ColumnDigest(nulls=0, digest='1:2'),
                    'name': ColumnDigest(nulls=1, digest='3:4'),
                },
                largest_ids={'id': 10},
            )
        },
    )
    return dataclasses.replace(base, **changes)


def _table(snapshot: SchemaSnapshot, **changes: Any) -> dict[str, TableShape]:
    """Return the stand-in's tables with its one table changed."""
    return {'obs_pds': dataclasses.replace(snapshot.tables['obs_pds'], **changes)}


def _kinds(first: SchemaSnapshot, second: SchemaSnapshot) -> list[tuple[str, str]]:
    """Return each difference's kind and place."""
    return [(found.kind, found.where) for found in compare_snapshots(first, second).differences]


def test_two_schemas_alike_but_their_names_are_equal() -> None:
    """The schemas' and databases' own names are not compared."""
    other = dataclasses.replace(_snapshot('direct'), database='opus_direct')
    assert compare_snapshots(_snapshot(), other).equal


@pytest.mark.parametrize(
    ('changes', 'expected'),
    [
        ({'type': 'bigint'}, ('column', 'obs_pds.id type')),
        ({'not_null': False}, ('column', 'obs_pds.id not_null')),
        ({'default': '0'}, ('column', 'obs_pds.id default')),
        ({'identity': 'always'}, ('column', 'obs_pds.id identity')),
        ({'identity_sequence': 'obs_pds_id_seq'}, ('column', 'obs_pds.id identity_sequence')),
    ],
)
def test_a_column_differing_in_one_field_is_named_by_it(
    changes: dict[str, Any], expected: tuple[str, str]
) -> None:
    """Each field of a column is compared on its own."""
    first = _snapshot()
    second = _snapshot(tables=_table(first, columns=(dataclasses.replace(_ID, **changes), _NAME)))
    assert expected in _kinds(first, second)


def test_a_different_collation_is_found() -> None:
    """A text column under another collation is a difference."""
    first = _snapshot()
    second = _snapshot(
        tables=_table(first, columns=(_ID, dataclasses.replace(_NAME, collation='C')))
    )
    assert _kinds(first, second) == [('column', 'obs_pds.name collation')]


def test_columns_in_another_order_are_found() -> None:
    """The order of a table's columns is compared, not only their set."""
    first = _snapshot()
    second = _snapshot(tables=_table(first, columns=(_NAME, _ID)))
    assert ('columns', 'obs_pds') in _kinds(first, second)


def test_a_missing_index_is_found() -> None:
    """An index the first has and the second lacks is named, with nothing in its place."""
    first = _snapshot()
    second = _snapshot(tables=_table(first, indexes={'obs_pds__pkey': _PRIMARY}))
    found = compare_snapshots(first, second).differences
    assert [(item.kind, item.where, item.second) for item in found] == [
        ('index', 'obs_pds.obs_pds__name__upper', None)
    ]


@pytest.mark.parametrize(
    'changed',
    [
        dataclasses.replace(_UPPER, unique=True),
        dataclasses.replace(_UPPER, valid=False),
        dataclasses.replace(
            _UPPER,
            definition='CREATE INDEX obs_pds__name__upper ON obs_pds USING btree (name)',
        ),
    ],
)
def test_an_index_of_the_same_name_that_differs_is_found(changed: IndexShape) -> None:
    """An index is compared by its definition, uniqueness and validity."""
    first = _snapshot()
    second = _snapshot(
        tables=_table(first, indexes={'obs_pds__pkey': _PRIMARY, 'obs_pds__name__upper': changed})
    )
    assert _kinds(first, second) == [('index', 'obs_pds.obs_pds__name__upper')]


@pytest.mark.parametrize(
    'changed',
    [
        dataclasses.replace(
            _FOREIGN, definition='FOREIGN KEY (id) REFERENCES obs_general(id) ON DELETE RESTRICT'
        ),
        dataclasses.replace(_FOREIGN, validated=False),
    ],
)
def test_a_foreign_key_differing_in_action_or_validity_is_found(changed: ConstraintShape) -> None:
    """A foreign key's actions and validation are compared."""
    first = _snapshot()
    constraints = dict(first.tables['obs_pds'].constraints, obs_pds__id__fkey=changed)
    second = _snapshot(tables=_table(first, constraints=constraints))
    assert _kinds(first, second) == [('constraint', 'obs_pds.obs_pds__id__fkey')]


def test_not_null_constraints_are_left_to_the_columns_nullability() -> None:
    """A NOT NULL constraint's name is not compared, and the comparison says so."""
    first = _snapshot()
    constraints = dict(
        first.tables['obs_pds'].constraints,
        obs_pds_tmp_id_not_null=ConstraintShape(kind='n', definition='NOT NULL id'),
    )
    comparison = compare_snapshots(first, _snapshot(tables=_table(first, constraints=constraints)))
    assert comparison.equal
    assert comparison.expected['not_null_names'] == ['obs_pds.obs_pds_tmp_id_not_null']


def test_an_unlogged_table_is_found() -> None:
    """A table's persistence is compared."""
    first = _snapshot()
    second = _snapshot(tables=_table(first, persistence='u'))
    assert _kinds(first, second) == [('persistence', 'obs_pds')]


def test_a_missing_table_is_found() -> None:
    """A table only one schema holds is named."""
    first = _snapshot()
    assert _kinds(first, _snapshot(tables={}, data={})) == [('table', 'obs_pds')]


@pytest.mark.parametrize(
    'view',
    [
        ViewShape(columns=(_ID,), definition=' SELECT id FROM obs_general_rows;'),
        ViewShape(
            columns=(_ID,),
            definition=' SELECT id FROM obs_general_rows WHERE id > 0;',
            options=('security_invoker=true',),
        ),
    ],
)
def test_a_view_differing_in_definition_or_options_is_found(view: ViewShape) -> None:
    """A view is compared by its definition and options."""
    assert _kinds(_snapshot(), _snapshot(views={'obs_general': view})) == [('view', 'obs_general')]


def test_enum_labels_in_another_order_are_found() -> None:
    """An enum type's labels are compared in their order."""
    second = _snapshot(enums={'obs_pds__state': ('done', 'pending')})
    assert _kinds(_snapshot(), second) == [('enum', 'obs_pds__state')]


def test_a_collation_defined_otherwise_is_found() -> None:
    """A collation the schema defines is compared by its definition."""
    first = _snapshot()
    changed = dict(first.collations['case_accent_insensitive'], deterministic=True)
    second = _snapshot(collations={'case_accent_insensitive': changed})
    assert _kinds(first, second) == [('collation', 'case_accent_insensitive')]


def _data(**changes: Any) -> dict[str, TableData]:
    """Return the stand-in's table figures with its one table's changed."""
    return {'obs_pds': dataclasses.replace(_snapshot().data['obs_pds'], **changes)}


def test_a_missing_row_is_found() -> None:
    """A table with a row fewer differs in its count and its digest."""
    second = _snapshot(data=_data(rows=9, digest='5:6'))
    assert _kinds(_snapshot(), second) == [('rows', 'obs_pds'), ('rows', 'obs_pds digest')]


def test_a_changed_value_is_found_with_its_column() -> None:
    """A value changed in place leaves the count alone and names its column."""
    columns = dict(_snapshot().data['obs_pds'].columns, name=ColumnDigest(nulls=1, digest='3:5'))
    second = _snapshot(data=_data(digest='5:8', columns=columns))
    assert _kinds(_snapshot(), second) == [
        ('rows', 'obs_pds digest'),
        ('values', 'obs_pds.name'),
    ]


def test_identity_restarts_apart_are_ruled_on_not_compared() -> None:
    """Two identities past their largest id are alike, whatever their next values."""
    later = dataclasses.replace(_SEQUENCE, next_value=4000)
    comparison = compare_snapshots(_snapshot(), _snapshot(sequences={'obs_pds__id__seq': later}))
    assert comparison.equal
    assert comparison.expected['identity_restart'] == ['obs_pds__id__seq: next value 11 and 4000']


def test_an_identity_not_past_its_largest_id_is_found() -> None:
    """An identity whose next value is an id the table holds is a difference."""
    behind = dataclasses.replace(_SEQUENCE, next_value=10)
    found = compare_snapshots(
        _snapshot(), _snapshot(sequences={'obs_pds__id__seq': behind})
    ).differences
    assert [(item.where, item.first, item.second) for item in found] == [
        (
            'obs_pds__id__seq restart',
            None,
            'next value 10 is not past the largest id, 10',
        )
    ]


def test_an_identity_of_another_type_is_found() -> None:
    """Outside its next value an identity's sequence is compared by equality."""
    wider = dataclasses.replace(_SEQUENCE, type='bigint')
    second = _snapshot(sequences={'obs_pds__id__seq': wider})
    assert _kinds(_snapshot(), second) == [('sequence', 'obs_pds__id__seq')]


def test_djangos_tables_are_left_out_and_said_to_be() -> None:
    """A table Django creates is in neither comparison, and the classes record it."""
    first = _snapshot()
    tables = dict(first.tables, django_session=TableShape(columns=(_NAME,)))
    comparison = compare_snapshots(first, _snapshot('direct', tables=tables))
    assert comparison.equal
    assert comparison.expected['django_tables'] == ['direct: table django_session']


def test_run_facts_are_left_out_of_the_digest() -> None:
    """The columns that record the run are not digested; the rest are."""
    table = TableShape(
        columns=(
            ColumnShape(name='bundle_id', type='character varying(75)'),
            ColumnShape(name='started_at', type='timestamp(0) without time zone'),
        )
    )
    plan = digest_plan('import_bundle', table, ())
    assert [column.name for column in plan.columns] == ['bundle_id']
    assert plan.left_out == (('started_at', 'run_facts'),)


def test_the_previews_viewables_alone_are_digested_unordered() -> None:
    """``obs_preview.preview_images`` is read by the list's rule; the column beside it by type."""
    columns = (
        ColumnShape(name='preview_images', type='jsonb'),
        ColumnShape(name='other_images', type='jsonb'),
    )
    plan = digest_plan('obs_preview', TableShape(columns=columns), ())
    rendered = {column.name: column.rendered for column in plan.columns}
    assert "#> '{viewables}'" in rendered['preview_images']
    assert '#>' not in rendered['other_images']
    assert plan.by_rule == (('preview_images', 'unordered_lists'),)
    elsewhere = digest_plan('obs_other', TableShape(columns=columns[:1]), ())
    assert '#>' not in elsewhere.columns[0].rendered
    assert elsewhere.by_rule == ()


def test_a_snapshot_survives_its_json() -> None:
    """A snapshot written to JSON reads back the same."""
    snapshot = _snapshot()
    assert snapshot_from_json(json.loads(json.dumps(snapshot_to_json(snapshot)))) == snapshot


def test_the_report_names_each_difference_and_each_class() -> None:
    """The printed report lists the differences and every class with its reason."""
    first = _snapshot()
    second = _snapshot(data=_data(rows=9, digest='5:6'))
    text = render_report(first, second, compare_snapshots(first, second))
    assert '2 differences:' in text
    assert 'rows obs_pds: first 10, second 9' in text
    assert 'identity_restart: 1 objects;' in text


def test_the_report_file_says_whether_the_schemas_are_equal() -> None:
    """The JSON report carries the verdict and both snapshots."""
    first = _snapshot()
    report = report_json(first, first, [{}, {}], compare_snapshots(first, first))
    assert report['equal'] is True
    assert len(report['snapshots']) == 2


@pytest.mark.parametrize('text', ['opus', 'opus:', ':copy', 'a:b:c'])
def test_a_side_is_a_database_and_a_schema(text: str) -> None:
    """A side names both, joined by one colon."""
    with pytest.raises(Exception, match='is not DATABASE:SCHEMA'):
        parse_side(text)


def test_a_side_reads_as_its_two_names() -> None:
    """``DATABASE:SCHEMA`` reads as the pair."""
    assert parse_side('opus_import_x:bench_test') == ('opus_import_x', 'bench_test')
