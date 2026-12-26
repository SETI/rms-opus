"""The PostgreSQL schema comparer on stand-in snapshots: what it finds and what it rules on."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import re
from typing import TYPE_CHECKING, Any

import pytest

from benchmarks.brand_copy._record import completion_record
from benchmarks.pg_compare import _catalog, _cli, compare_snapshots
from benchmarks.pg_compare._cli import parse_side, render_report, report_json
from benchmarks.pg_compare._model import (
    ColumnDigest,
    ColumnShape,
    ConstraintShape,
    IndexShape,
    ObjectShape,
    SchemaSnapshot,
    SequenceShape,
    TableData,
    TableShape,
    ViewShape,
    snapshot_from_json,
    snapshot_to_json,
)
from benchmarks.pg_compare._objects import _DEFINITIONS, COMPARED_ELSEWHERE, SCHEMA_OBJECTS
from benchmarks.pg_compare._read import digest_plan

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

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
        ({'statistics': 5}, ('column', 'obs_pds.id statistics')),
        ({'storage': 'e'}, ('column', 'obs_pds.id storage')),
        ({'compression': 'l'}, ('column', 'obs_pds.id compression')),
        ({'options': ('n_distinct=5',)}, ('column', 'obs_pds.id options')),
        ({'privileges': ('opus=r/opus',)}, ('column', 'obs_pds.id privileges')),
        ({'local': False}, ('column', 'obs_pds.id local')),
        ({'inherited': 1}, ('column', 'obs_pds.id inherited')),
        (
            {'default': 'GENERATED ALWAYS AS ((id * 2)) VIRTUAL'},
            ('column', 'obs_pds.id default'),
        ),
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
        dataclasses.replace(_UPPER, tablespace='fast'),
        dataclasses.replace(_UPPER, clustered=True),
        dataclasses.replace(_UPPER, replica_identity=True),
        dataclasses.replace(_UPPER, statistics=('1=50',)),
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


_NOT_NULL = ConstraintShape(kind='n', definition='NOT NULL id')


def test_not_null_constraints_are_compared_by_column_not_by_name() -> None:
    """A NOT NULL constraint's name is not compared, and the comparison says so."""
    first = _snapshot(
        tables=_table(
            _snapshot(), not_null={'id': _NOT_NULL}, not_null_names={'id': 'obs_pds_id_not_null'}
        )
    )
    second = _snapshot(
        tables=_table(
            first, not_null={'id': _NOT_NULL}, not_null_names={'id': 'obs_pds_tmp_id_not_null'}
        )
    )
    comparison = compare_snapshots(first, second)
    assert comparison.equal
    assert comparison.expected['not_null_names'] == [
        'obs_pds.obs_pds_id_not_null',
        'obs_pds.obs_pds_tmp_id_not_null',
    ]


@pytest.mark.parametrize(
    'changed',
    [
        dataclasses.replace(_NOT_NULL, definition='NOT NULL id NOT VALID', validated=False),
        dataclasses.replace(_NOT_NULL, definition='NOT NULL id NO INHERIT', no_inherit=True),
        dataclasses.replace(_NOT_NULL, local=False, inherited=1),
        None,
    ],
    ids=['not-valid', 'no-inherit', 'inherited', 'missing'],
)
def test_a_not_null_constraint_differing_but_in_its_name_is_found(
    changed: ConstraintShape | None,
) -> None:
    """Everything of a NOT NULL constraint but its name is compared, by its column."""
    first = _snapshot(tables=_table(_snapshot(), not_null={'id': _NOT_NULL}))
    second = _snapshot(tables=_table(first, not_null={} if changed is None else {'id': changed}))
    assert _kinds(first, second) == [('not_null', 'obs_pds.id')]


@pytest.mark.parametrize(
    ('changes', 'expected'),
    [
        ({'persistence': 'u'}, 'obs_pds persistence'),
        ({'kind': 'p', 'partition_key': 'RANGE (id)'}, 'obs_pds kind'),
        ({'options': ('autovacuum_enabled=false', 'fillfactor=50')}, 'obs_pds options'),
        ({'options': ('toast.autovacuum_enabled=false',)}, 'obs_pds options'),
        ({'access_method': 'heap2'}, 'obs_pds access_method'),
        ({'tablespace': 'fast'}, 'obs_pds tablespace'),
        ({'replica_identity': 'f'}, 'obs_pds replica_identity'),
        ({'row_security': True}, 'obs_pds row_security'),
        ({'force_row_security': True}, 'obs_pds force_row_security'),
        ({'of_type': 'obs_type'}, 'obs_pds of_type'),
        ({'inherits': ('obs_general',)}, 'obs_pds inherits'),
        ({'partition_bound': 'FOR VALUES FROM (1) TO (9)'}, 'obs_pds partition_bound'),
        ({'owner_role': 'someone'}, 'obs_pds owner_role'),
        ({'privileges': ('=r/opus', 'opus=arwdDxtm/opus')}, 'obs_pds privileges'),
    ],
)
def test_a_table_differing_in_one_of_its_own_fields_is_named_by_it(
    changes: dict[str, Any], expected: str
) -> None:
    """Each of a table's own fields is compared on its own."""
    first = _snapshot()
    second = _snapshot(tables=_table(first, **changes))
    assert ('table', expected) in _kinds(first, second)


_TRIGGER = ObjectShape(
    definition='CREATE TRIGGER t BEFORE INSERT ON obs_pds FOR EACH ROW EXECUTE FUNCTION f()',
    facts={'enabled': 'O'},
)


@pytest.mark.parametrize(
    ('field', 'kind', 'changed'),
    [
        ('triggers', 'trigger', dataclasses.replace(_TRIGGER, facts={'enabled': 'D'})),
        ('triggers', 'trigger', None),
        (
            'rules',
            'rule',
            ObjectShape(definition='CREATE RULE r AS ON UPDATE TO obs_pds DO INSTEAD NOTHING;'),
        ),
        (
            'policies',
            'policy',
            ObjectShape(definition='FOR ALL AS PERMISSIVE TO public USING (false)'),
        ),
        (
            'statistics',
            'statistics',
            ObjectShape(definition='CREATE STATISTICS s ON id, name FROM obs_pds'),
        ),
    ],
    ids=['trigger-disabled', 'trigger-missing', 'rule', 'policy', 'statistics'],
)
def test_an_object_of_a_table_differing_or_on_one_side_alone_is_found(
    field: str, kind: str, changed: ObjectShape | None
) -> None:
    """A table's triggers, rules, policies and extended statistics are compared by name."""
    first = _snapshot(tables=_table(_snapshot(), triggers={'t': _TRIGGER}))
    objects = {} if changed is None else {'t': changed}
    second = _snapshot(tables=_table(first, **{field: objects}))
    assert (kind, 'obs_pds.t') in _kinds(first, second)


@pytest.mark.parametrize(
    ('changes', 'expected'),
    [
        ({'owner_role': 'someone'}, ('schema', 'schema owner_role')),
        ({'privileges': ('opus=UC/opus', '=U/opus')}, ('schema', 'schema privileges')),
        ({'comments': {'table obs_pds': 'planted'}}, ('comment', 'table obs_pds')),
        (
            {'security_labels': {'dummy table obs_pds': 'x'}},
            ('security_label', 'dummy table obs_pds'),
        ),
        (
            {'objects': {'materialized view planted': ObjectShape(definition=' SELECT 1;')}},
            ('object', 'materialized view planted'),
        ),
    ],
    ids=['owner', 'privileges', 'comment', 'security-label', 'object'],
)
def test_what_belongs_to_the_schema_as_a_whole_is_compared(
    changes: dict[str, Any], expected: tuple[str, str]
) -> None:
    """The schema's owner and privileges, its comments and labels, and every object of a
    kind the import never makes."""
    assert _kinds(_snapshot(), _snapshot(**changes)) == [expected]


#: Two completion records of the kind brand_copy writes on a copy's schema, and comments
#: that are not records: not JSON, JSON naming no dump, and a JSON list.
_RECORD = completion_record('a' * 64, profile='p', rows_logged=False)
_OTHER_RECORD = completion_record('b' * 64, profile='q', rows_logged=True)
_NOT_RECORDS = ('made by hand', '{"finished": "2026-12-19T15:33:08+00:00"}', '["dump"]')


def _commented(schema_comment: str | None, schema: str = 'copy') -> SchemaSnapshot:
    """Return the stand-in with its schema's comment, beside a comment on its table."""
    comments = {'table obs_pds': 'the table'}
    if schema_comment is not None:
        comments['schema'] = schema_comment
    return _snapshot(schema, comments=comments)


@pytest.mark.parametrize(
    ('first', 'second'),
    [(_RECORD, None), (None, _RECORD), (_RECORD, _OTHER_RECORD)],
    ids=['first-record', 'second-record', 'two-records'],
)
def test_the_completion_record_of_a_copy_on_the_schema_is_left_out(
    first: str | None, second: str | None
) -> None:
    """The schema's comment is left out on each side where it is a record, and noted."""
    comparison = compare_snapshots(_commented(first), _commented(second, 'direct'))
    assert comparison.equal
    noted = comparison.expected['copy_record']
    assert [line.split(':')[0] for line in noted] == [
        name for name, comment in (('copy', first), ('direct', second)) if comment is not None
    ]
    assert all('completion record of a load that finished' in line for line in noted)


@pytest.mark.parametrize('comment', _NOT_RECORDS, ids=['text', 'no-dump', 'list'])
@pytest.mark.parametrize(
    'other', [None, 'another comment', _RECORD], ids=['none', 'another', 'record']
)
def test_a_schema_comment_that_is_not_a_record_is_compared(comment: str, other: str | None) -> None:
    """A comment that is not a record differs from no comment, another, or a record."""
    for first, second in ((comment, other), (other, comment)):
        assert ('comment', 'schema') in _kinds(_commented(first), _commented(second))


def test_the_record_class_leaves_no_other_comment_out() -> None:
    """Comments on what is in the schema are compared beside a record on the schema."""
    first = _commented(_RECORD)
    second = dataclasses.replace(_commented(None), comments={'table obs_pds': 'another'})
    assert _kinds(first, second) == [('comment', 'table obs_pds')]


@pytest.mark.parametrize(
    ('changes', 'expected'),
    [
        ({'owner_role': 'someone'}, ('view', 'obs_general owner_role')),
        ({'triggers': {'t': _TRIGGER}}, ('trigger', 'obs_general.t')),
    ],
)
def test_a_views_owner_and_triggers_are_compared(
    changes: dict[str, Any], expected: tuple[str, str]
) -> None:
    """A view's own fields and the objects on it are compared as a table's are."""
    first = _snapshot()
    view = dataclasses.replace(first.views['obs_general'], **changes)
    assert _kinds(first, _snapshot(views={'obs_general': view})) == [expected]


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


def _serial(snapshot: SchemaSnapshot, sequence: SequenceShape) -> SchemaSnapshot:
    """Return a snapshot whose ``id`` is no identity, its sequence owned by it as a serial's."""
    plain = dataclasses.replace(_ID, identity='', identity_sequence=None)
    return dataclasses.replace(
        snapshot,
        tables=_table(snapshot, columns=(plain, _NAME)),
        sequences={'obs_pds__id__seq': sequence},
    )


def test_an_owned_sequence_of_no_identity_is_compared_whole() -> None:
    """A serial's sequence apart in its next value alone differs, with no rule applied."""
    later = dataclasses.replace(_SEQUENCE, next_value=4000)
    comparison = compare_snapshots(_serial(_snapshot(), _SEQUENCE), _serial(_snapshot(), later))
    assert [(item.kind, item.where) for item in comparison.differences] == [
        ('sequence', 'obs_pds__id__seq')
    ]
    assert 'identity_restart' not in comparison.expected


def test_an_identity_against_a_serial_is_compared_whole() -> None:
    """The rule applies only where both sides' sequences are an identity's."""
    later = dataclasses.replace(_SEQUENCE, next_value=4000)
    comparison = compare_snapshots(_snapshot(), _serial(_snapshot(), later))
    assert ('sequence', 'obs_pds__id__seq') in [
        (item.kind, item.where) for item in comparison.differences
    ]
    assert 'identity_restart' not in comparison.expected


@pytest.mark.parametrize('unowned_side', [0, 1])
def test_an_owned_sequence_against_an_unowned_one_is_a_difference(unowned_side: int) -> None:
    """A sequence a column owns on one side alone is reported, and the report completes."""
    unowned = dataclasses.replace(_SEQUENCE, owner=None)
    sides = [_snapshot(), _snapshot()]
    sides[unowned_side] = _snapshot(sequences={'obs_pds__id__seq': unowned})
    found = compare_snapshots(*sides).differences
    assert [(item.kind, item.where) for item in found] == [('sequence', 'obs_pds__id__seq')]
    assert [found[0].first['owner'], found[0].second['owner']][unowned_side] is None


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


def test_every_catalog_the_schema_objects_are_found_in_is_read() -> None:
    """Each catalog whose objects are found is read by a definition or field by field."""
    found = set(re.findall(r"'(pg_\w+)'::regclass", SCHEMA_OBJECTS))
    assert found == set(_DEFINITIONS) | set(COMPARED_ELSEWHERE)
    assert not set(_DEFINITIONS) & set(COMPARED_ELSEWHERE)


def test_a_side_reads_as_its_two_names() -> None:
    """``DATABASE:SCHEMA`` reads as the pair."""
    assert parse_side('opus_import_x:bench_test') == ('opus_import_x', 'bench_test')


class _Server:
    """A running server that is never connected to."""

    def __init__(self, config: Any) -> None:
        """Keep nothing."""

    def pid(self) -> int:
        """Run."""
        return 1

    @contextlib.contextmanager
    def held(self) -> Iterator[None]:
        """Hold nothing."""
        yield


@pytest.mark.parametrize('writable', [True, False])
def test_a_report_that_cannot_be_written_is_the_refused_exit(
    writable: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The comparison is printed either way; a report it cannot write refuses the command."""
    first, second = _snapshot(), _snapshot('direct')
    monkeypatch.setattr(_cli, 'load_postgres_config', lambda path: None)
    monkeypatch.setattr(_cli, 'PostgresServer', _Server)
    monkeypatch.setattr(
        _cli,
        'compare_schemas',
        lambda *args, **options: ([first, second, [{}, {}], compare_snapshots(first, second)]),
    )
    report = tmp_path / ('report.json' if writable else 'missing/report.json')
    status = _cli.main(['opus:copy', 'opus:direct', '--report', str(report)])
    captured = capsys.readouterr()
    assert 'no difference outside the classes' in captured.out
    if writable:
        assert (status, captured.err) == (0, '')
        assert json.loads(report.read_text(encoding='utf-8'))['equal'] is True
    else:
        assert status == _cli.REFUSED_EXIT
        assert captured.err.startswith(
            f'python -m benchmarks.pg_compare: cannot write the report {report}: '
        )


def test_a_server_file_that_cannot_be_read_is_the_refused_exit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing ``--server-file`` refuses the comparison, which is not a difference found."""
    missing = tmp_path / 'server.toml'
    status = _cli.main(['opus:copy', 'opus:direct', '--server-file', str(missing)])
    captured = capsys.readouterr()
    assert status == _cli.REFUSED_EXIT
    assert captured.err.startswith('python -m benchmarks.pg_compare: ')
    assert str(missing) in captured.err


@pytest.mark.parametrize('unread', [0, 1])
def test_rows_read_in_one_snapshot_alone_are_refused(unread: int) -> None:
    """A snapshot read without its rows compared with one read with them is refused, not
    found equal over rows never compared."""
    snapshots = [_snapshot(), _snapshot('direct')]
    snapshots[unread] = dataclasses.replace(snapshots[unread], data={})
    with pytest.raises(ValueError, match='the rows of obs_pds were read in one snapshot alone'):
        compare_snapshots(*snapshots)


def test_snapshots_both_read_without_their_rows_are_compared() -> None:
    """The structure alone is compared when neither snapshot holds rows."""
    assert compare_snapshots(_snapshot(data={}), _snapshot('direct', data={})).equal


def test_a_foreign_tables_columns_are_read_with_their_defaults() -> None:
    """Two foreign tables whose columns differ in a default alone are defined apart: each
    column is written with its type and, where it has one, its default."""
    statement = _DEFINITIONS['pg_class']
    assert "|| coalesce(' DEFAULT ' || pg_get_expr(d.adbin, d.adrelid), '')" in statement
    assert 'LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum' in statement


class _Policies:
    """A connection whose schema's one table holds one policy for the roles given."""

    def __init__(self, roles: list[str]) -> None:
        """Hold the policy's roles."""
        self.roles = roles

    def execute(self, statement: str, _parameters: Any = None) -> _Policies:
        """Remember whether the policies are asked for."""
        self.policies = 'pg_policy' in statement
        return self

    def fetchall(self) -> list[tuple[Any, ...]]:
        """Return the policy, or nothing of any other catalog."""
        return [(1, 'p', 'r', True, self.roles, 'true', None)] if self.policies else []


def _policy(roles: list[str]) -> str:
    """Return the definition the catalog reader gives a policy for the roles."""
    read = _catalog._relation_objects(_Policies(roles), 7, 'copy')  # type: ignore[arg-type]  # a catalog stand-in
    return read['policies'][1]['p'].definition


def test_the_roles_of_a_policy_are_read_apart_from_one_role_named_as_their_list() -> None:
    """Two roles are not one role whose name is theirs joined; every role is ``public``."""
    assert _policy(['analyst', 'ops']) != _policy(['analyst, ops'])
    assert _policy(['public']) == 'FOR SELECT AS PERMISSIVE TO public USING (true)'
