"""The application layout: how the copy classes each column, types it, guards it, and checks it."""

from __future__ import annotations

import dataclasses
import datetime
import json
from typing import TYPE_CHECKING, Any

import pytest

from benchmarks.brand_copy import CopyError, _cli
from benchmarks.brand_copy._definition import (
    Column,
    Key,
    KeyPart,
    SchemaDefinition,
    Table,
    View,
)
from benchmarks.brand_copy._dump import rows_file
from benchmarks.brand_copy._layout import (
    ICU_LEVEL1_COLLATION_FAILURE,
    MULT_ID_FAILURE,
    ApplicationLayout,
    integer_text,
    search_fields,
    stored_text_problems,
    stored_text_statement,
)
from benchmarks.brand_copy._pg_layout import copy_layout, described_column
from benchmarks.brand_copy._text_profile import TextProfile
from benchmarks.brand_copy._values import TableDigest, canonical_value
from benchmarks.brand_copy._verify import (
    IndexShape,
    PostgresCatalog,
    application_layout_problems,
    index_definition_problems,
    postgres_select_expression,
    postgres_structure_problems,
)
from opus_import.importdb.pg_layout.column_types import (
    APPLICATION_TEXT_COLLATION,
    ColumnClass,
    column_class,
)
from opus_import.importdb.pg_layout.model import SearchRole
from opus_import.importdb.pg_layout.statements import column_type_clause, index_statement

if TYPE_CHECKING:
    from pathlib import Path

    from opus_import.importdb.pg_layout.layout import IndexLayout, SchemaLayout


def _column(name: str, column_type: str, **fields: Any) -> Column:
    """Build a column whose data type is its type's first word."""
    data_type = column_type.split('(')[0].split(' ')[0]
    return Column(name=name, column_type=column_type, data_type=data_type, nullable=False, **fields)


def _text(name: str, length: int = 40, *, charset: str = 'utf8mb4') -> Column:
    """Build a ``varchar`` of a character set."""
    collation = 'ascii_general_ci' if charset == 'ascii' else 'utf8mb4_0900_ai_ci'
    return _column(name, f'varchar({length})', charset=charset, collation=collation, length=length)


def _table(name: str, columns: tuple[Column, ...], **fields: Any) -> Table:
    """Build a table keyed on its first column."""
    defaults: dict[str, Any] = {
        'primary_key': (columns[0].name,),
        'keys': (),
        'foreign_keys': (),
        'auto_increment': None,
        'create_statement': '',
    }
    defaults.update(fields)
    return Table(name=name, columns=columns, **defaults)


_ID = _column('id', 'int unsigned')
_PARAM_INFO = _table(
    'param_info',
    (_ID, _text('category_name'), _text('name'), _text('form_type'), _text('slug')),
)
_OBS_ROWS = _table(
    'obs_general_rows',
    (_ID, _text('opus_id', charset='ascii'), _text('note', 255)),
    keys=(Key('opus_id', False, (KeyPart('opus_id'),)),),
)
_OBS_GENERAL = View(
    'obs_general',
    (),
    'select `s`.`obs_general_rows`.`id` AS `id` from `s`.`obs_general_rows`',
    False,
    '',
    ('obs_general_rows',),
)
_CASSINI = _table(
    'obs_mission_cassini',
    (
        _ID,
        _text('rev_no', 3),
        _column('mission_id', 'smallint unsigned'),
        _column('at', 'datetime(6)', datetime_precision=6),
    ),
)
_MULT = _table(
    'mult',
    (_column('id', 'smallint unsigned'), _text('value')),
    integer_maxima={'id': 500},
)

#: ``param_info`` rows: a string search through a view, a string search on a non-ASCII
#: column, a mult field in text, a mult field in an integer, a mult field of no table,
#: and a range field.
_PARAM_ROWS = [
    ['1', 'obs_general', 'opus_id', 'STRING', 'opusid'],
    ['2', 'obs_general', 'note', 'STRING', 'note'],
    ['3', 'obs_mission_cassini', 'rev_no', 'GROUP:range_cassini_rev_no', 'revno'],
    ['4', 'obs_mission_cassini', 'mission_id', 'GROUP', 'mission'],
    ['5', 'obs_surface_geometry_name', 'target_name', 'GROUP', 'surfacegeometrytargetname'],
    ['6', 'obs_mission_cassini', 'at', 'RANGE:datetime', '\\N'],
]


def _definition(*tables: Table, views: tuple[View, ...] = (_OBS_GENERAL,)) -> SchemaDefinition:
    """Build a definition of the tables, in name order."""
    ordered = tuple(sorted(tables, key=lambda table: table.name))
    return SchemaDefinition('s', 'utf8mb4', 'utf8mb4_0900_ai_ci', '8.0', ordered, views)


_FULL = _definition(_PARAM_INFO, _OBS_ROWS, _CASSINI, _MULT)


def _dump(
    directory: Path,
    definition: SchemaDefinition = _FULL,
    param_rows: list[list[str]] | None = None,
    rev_no: tuple[str, ...] = ('7', '12', '\\N'),
) -> Path:
    """Write the row files the layout reads: ``param_info``'s and the Cassini table's."""
    (directory / 'rows').mkdir()
    rows = _PARAM_ROWS if param_rows is None else param_rows
    rows_file(directory, 'param_info').write_text(
        ''.join('\t'.join(row) + '\n' for row in rows), encoding='utf-8'
    )
    rows_file(directory, 'obs_mission_cassini').write_text(
        ''.join(f'{i}\t{value}\t1\t2026-01-01 00:00:00\n' for i, value in enumerate(rev_no)),
        encoding='utf-8',
    )
    return directory


def _layout(tmp_path: Path) -> ApplicationLayout:
    """Read the layout of the full test dump."""
    return ApplicationLayout.read(_dump(tmp_path), _FULL)


_EMPTY_PROFILE = TextProfile.from_json(json.dumps({'schema': 's', 'tables': {}}))


def _laid_out(
    layout: ApplicationLayout | None, definition: SchemaDefinition = _FULL
) -> SchemaLayout:
    """Lay a definition out in the application layout, or in ``C`` for None."""
    roles = None if layout is None else layout.search_roles()
    return copy_layout(definition, roles=roles, profile=_EMPTY_PROFILE)


# Where a column's class comes from.


def test_param_info_names_the_string_search_and_mult_text_columns(tmp_path: Path) -> None:
    """A view's field is its base table's column; a mult field without a table is set apart."""
    fields = search_fields(_dump(tmp_path), _FULL)
    assert fields.string_search == {'obs_general_rows.opus_id', 'obs_general_rows.note'}
    assert fields.mult_text == {'obs_mission_cassini.rev_no'}
    assert fields.unstored_mult == {'obs_surface_geometry_name.target_name'}


def test_a_form_type_is_read_as_the_application_reads_it(tmp_path: Path) -> None:
    """A ``%`` format, with or without a unit, leaves the type as it is."""
    rows = [
        ['1', 'obs_general', 'opus_id', 'STRING%s', 'opusid'],
        ['2', 'obs_mission_cassini', 'rev_no', 'GROUP%d:range_cassini_rev_no', 'revno'],
        ['3', 'obs_general', 'note', 'RANGE%.3f:latitude', 'note'],
    ]
    fields = search_fields(_dump(tmp_path, param_rows=rows), _FULL)
    assert fields.string_search == {'obs_general_rows.opus_id'}
    assert fields.mult_text == {'obs_mission_cassini.rev_no'}


def test_a_mult_field_of_a_view_is_its_base_tables_column(tmp_path: Path) -> None:
    """The view's base table holds the column, which takes the type of ``mult.id``."""
    rows_table = _table(
        'obs_general_rows',
        (_ID, _text('opus_id', charset='ascii'), _text('planet_id', 3, charset='ascii')),
    )
    definition = _definition(_PARAM_INFO, rows_table, _CASSINI, _MULT)
    directory = _dump(tmp_path, definition, [['1', 'obs_general', 'planet_id', 'MULTIGROUP', 'p']])
    rows_file(directory, 'obs_general_rows').write_text('1\tA\t3\n2\tB\t40\n', encoding='utf-8')
    layout = ApplicationLayout.read(directory, definition)
    assert layout.column_class(rows_table, rows_table.column('planet_id')) is ColumnClass.MULT_ID
    assert layout.mult_id_largest == {'obs_general_rows.planet_id': 40}


@pytest.mark.parametrize(
    'row',
    [
        ['1', 'obs_mission_cassini', 'absent', 'GROUP', 'x'],
        ['1', 'obs_general', 'absent', 'MULTIGROUP%s', 'x'],
    ],
    ids=['table', 'view'],
)
def test_a_mult_field_its_table_lacks_is_refused_by_name(tmp_path: Path, row: list[str]) -> None:
    """A mult field whose table or view the dump holds must name a column of it."""
    with pytest.raises(CopyError, match=rf'mult field {row[1]}\.absent, and no table'):
        search_fields(_dump(tmp_path, param_rows=[row]), _FULL)


def test_a_mult_field_of_no_table_is_recorded_and_typed_nowhere(tmp_path: Path) -> None:
    """The one field the dump need not place: its category names no table or view."""
    layout = _layout(tmp_path)
    assert layout.to_record()['unstored_mult_fields'] == ['obs_surface_geometry_name.target_name']
    assert 'obs_surface_geometry_name.target_name' not in layout.classes


def test_a_dump_without_param_info_has_no_layout(tmp_path: Path) -> None:
    """The string-search columns cannot be learned, so the layout is refused."""
    definition = _definition(_OBS_ROWS)
    with pytest.raises(CopyError, match='holds no param_info table'):
        search_fields(tmp_path, definition)


@pytest.mark.parametrize(
    ('row', 'message'),
    [
        (['1', 'obs_nowhere', 'opus_id', 'STRING', 'x'], r'obs_nowhere\.opus_id, and no table'),
        (['1', 'obs_general', 'absent', 'STRING', 'x'], r'obs_general\.absent, and no table'),
        (
            ['1', 'obs_mission_cassini', 'mission_id', 'STRING', 'x'],
            r'mission_cassini\.mission_id is smallint unsigned, not text',
        ),
    ],
    ids=['no-table', 'no-column', 'not-text'],
)
def test_a_string_search_field_the_dump_cannot_place_is_refused(
    tmp_path: Path, row: list[str], message: str
) -> None:
    """A string-search field must name a text column the dump holds."""
    with pytest.raises(CopyError, match=message):
        search_fields(_dump(tmp_path, param_rows=[row]), _FULL)


@pytest.mark.parametrize(
    ('column', 'flags', 'expected'),
    [
        (_text('opus_id', charset='ascii'), {}, ColumnClass.C_UPPER),
        (_text('note'), {'string_search': True}, ColumnClass.C_UPPER),
        (_text('label'), {}, ColumnClass.ICU_LEVEL1),
        (_text('rev_no', charset='ascii'), {'mult_id': True}, ColumnClass.MULT_ID),
        (_column('at', 'datetime(6)', datetime_precision=6), {}, ColumnClass.TIMESTAMPTZ),
        (_column('ts', 'timestamp'), {}, ColumnClass.TIMESTAMPTZ),
        (_column('n', 'int'), {}, None),
        (_column('j', 'json'), {'mult_id': True}, None),
    ],
    ids=['ascii', 'searched', 'other-text', 'mult', 'datetime', 'timestamp', 'integer', 'json'],
)
def test_each_column_falls_in_its_class(
    column: Column, flags: dict[str, bool], expected: ColumnClass | None
) -> None:
    """The class rules, a mult field's text column first."""
    role = None
    if flags.get('mult_id', False):
        role = SearchRole.MULT
    elif flags.get('string_search', False):
        role = SearchRole.STRING
    assert column_class(described_column(column, role)) is expected


def _collated(name: str, collation: str) -> Column:
    """Build a ``utf8mb4`` ``varchar`` of a collation."""
    return dataclasses.replace(_text(name), collation=collation)


def test_an_icu_level1_column_of_the_case_and_accent_blind_no_pad_collation_is_classed() -> None:
    """MySQL compares case, accents and a trailing space under it as the ICU collation does."""
    table = _table('notes', (_text('id'), _collated('remark', 'utf8mb4_0900_ai_ci')))
    layout = ApplicationLayout.build(_definition(table), frozenset())
    assert layout.classes['notes.remark'] is ColumnClass.ICU_LEVEL1


def test_an_icu_level1_column_of_another_collation_is_refused_by_name() -> None:
    """A ``PAD SPACE``, case- or accent-telling, or binary collation compares unlike ICU's."""
    table = _table(
        'notes',
        (
            _text('id'),
            _collated('remark', 'utf8mb4_general_ci'),
            _collated('label', 'utf8mb4_bin'),
            _collated('cased', 'utf8mb4_0900_as_cs'),
            _collated('accented', 'utf8mb4_0900_as_ci'),
            _collated('fine', 'utf8mb4_0900_ai_ci'),
        ),
    )
    with pytest.raises(CopyError) as raised:
        ApplicationLayout.build(_definition(table), frozenset())
    assert str(raised.value) == (
        f'{ICU_LEVEL1_COLLATION_FAILURE}: notes.remark (utf8mb4_general_ci), '
        'notes.label (utf8mb4_bin), notes.cased (utf8mb4_0900_as_cs), '
        'notes.accented (utf8mb4_0900_as_ci)'
    )


def test_a_pad_space_column_of_the_c_upper_class_is_not_refused() -> None:
    """Its trailing spaces are counted on the copy (`stored_text_problems`) instead."""
    table = _table(
        'notes',
        (_text('id'), _text('code', charset='ascii'), _collated('name', 'utf8mb4_general_ci')),
    )
    layout = ApplicationLayout.build(_definition(table), frozenset({'notes.name'}))
    assert layout.classes['notes.code'] is ColumnClass.C_UPPER
    assert layout.classes['notes.name'] is ColumnClass.C_UPPER


def test_the_layout_records_its_classes_and_counts(tmp_path: Path) -> None:
    """Every classed column of every table, by ``<table>.<column>``."""
    layout = _layout(tmp_path)
    record = layout.to_record()
    assert record['layout'] == 'application'
    assert record['string_search_columns'] == [
        'obs_general_rows.note',
        'obs_general_rows.opus_id',
    ]
    assert record['column_classes']['obs_mission_cassini.rev_no'] == 'mult_id'
    assert record['column_classes']['param_info.slug'] == 'icu_level1'
    assert layout.counts() == {'c_upper': 2, 'icu_level1': 5, 'mult_id': 1, 'timestamptz': 1}
    assert layout.mult_id_largest == {'obs_mission_cassini.rev_no': 12}


# The mult fields' text columns.


@pytest.mark.parametrize(
    ('values', 'not_integer', 'largest'),
    [
        (['7', '12', None, '0'], 0, 12),
        (['007', '12'], 1, 12),
        (['', '-1', '1.0', ' 3', 'A12'], 5, None),
    ],
    ids=['digits', 'leading-zero', 'not-integers'],
)
def test_a_value_is_an_integer_only_as_its_own_digits(
    values: list[str | None], not_integer: int, largest: int | None
) -> None:
    """Only text an integer prints back as is counts, so the conversion keeps every value."""
    measured = integer_text(iter(values))
    assert measured.not_integer == not_integer
    assert measured.largest == largest


def test_a_mult_column_holding_other_text_fails_naming_it(tmp_path: Path) -> None:
    """The layout is refused before any server, naming the column and the count."""
    directory = _dump(tmp_path, rev_no=('7', 'A12', '007'))
    with pytest.raises(CopyError) as raised:
        ApplicationLayout.read(directory, _FULL)
    assert str(raised.value) == (
        MULT_ID_FAILURE + '\nobs_mission_cassini.rev_no: 2 values are not an integer written '
        'as its decimal digits'
    )


def test_mult_text_without_a_mult_table_is_refused(tmp_path: Path) -> None:
    """The column has no id type to take."""
    definition = _definition(_PARAM_INFO, _OBS_ROWS, _CASSINI)
    with pytest.raises(CopyError, match=r'obs_mission_cassini\.rev_no\) and no mult table'):
        ApplicationLayout.read(_dump(tmp_path, definition), definition)


def test_a_mult_column_takes_the_type_of_mult_id(tmp_path: Path) -> None:
    """``smallint unsigned`` ids are ``smallint``, and so is the mult field's column."""
    layout = _layout(tmp_path)
    rev_no = _laid_out(layout).table('obs_mission_cassini').column('rev_no')
    assert column_type_clause('s', rev_no) == 'smallint'
    assert layout.mult_id_types() == {'obs_mission_cassini.rev_no': 'smallint'}


def test_a_mult_column_takes_a_wider_id_type(tmp_path: Path) -> None:
    """The type is ``mult.id``'s declared width's, whatever the ids it holds."""
    mult = dataclasses.replace(_MULT, columns=(_column('id', 'int unsigned'), _text('value')))
    definition = _definition(_PARAM_INFO, _OBS_ROWS, _CASSINI, mult)
    layout = ApplicationLayout.read(_dump(tmp_path, definition), definition)
    assert layout.mult_id_types() == {'obs_mission_cassini.rev_no': 'integer'}


@pytest.mark.parametrize('largest', [32_768, 2**63], ids=['past-smallint', 'past-bigint'])
def test_a_mult_value_past_the_id_type_is_refused_by_column(tmp_path: Path, largest: int) -> None:
    """No column widens past ``mult.id``'s type; the load names the column instead."""
    layout = dataclasses.replace(
        _layout(tmp_path),
        mult_id_largest={'obs_mission_cassini.rev_no': largest, 'obs_pds.x': 7},
    )
    with pytest.raises(CopyError, match=r'and obs_mission_cassini\.rev_no holds a value larger'):
        layout.mult_id_types()


def test_a_mult_column_is_read_back_as_its_digits() -> None:
    """Verification reads the integer as text, the canonical form of the source's value."""
    rev_no = _CASSINI.column('rev_no')
    assert postgres_select_expression(rev_no, mult_id=True) == '"rev_no"::text'
    assert postgres_select_expression(rev_no) == '"rev_no"'


# The other classes' types and indexes.


@pytest.mark.parametrize(
    ('table', 'column', 'expected'),
    [
        (_OBS_ROWS, 'opus_id', 'varchar(40) COLLATE "C"'),
        (_OBS_ROWS, 'note', 'varchar(255) COLLATE "C"'),
        (_PARAM_INFO, 'slug', 'varchar(40) COLLATE "s"."case_accent_insensitive"'),
        (_CASSINI, 'at', 'timestamp(6) with time zone'),
        (_CASSINI, 'mission_id', 'smallint'),
    ],
    ids=['ascii', 'searched', 'other-text', 'datetime', 'unclassed'],
)
def test_the_layout_types_each_column_by_its_class(
    tmp_path: Path, table: Table, column: str, expected: str
) -> None:
    """``C`` or the created ICU collation by class, and ``timestamptz``."""
    laid_out = _laid_out(_layout(tmp_path)).table(table.name)
    assert column_type_clause('s', laid_out.column(column)) == expected


def test_without_a_layout_a_date_and_time_has_no_zone() -> None:
    """A ``timestamp`` maps like a ``datetime`` in the single-collation layout."""
    column = _column('ts', 'timestamp(3)', datetime_precision=3)
    assert column.kind == 'datetime'
    table = _table('times', (_ID, column))
    laid_out = _laid_out(None, _definition(table, views=())).table('times')
    assert column_type_clause('s', laid_out.column('ts')) == 'timestamp(3) without time zone'


def test_the_created_collation_is_icu_level1_nondeterministic() -> None:
    """The ``icu_level1`` collation ignores case and accents."""
    assert APPLICATION_TEXT_COLLATION.create_statement('s') == (
        'CREATE COLLATION "s"."case_accent_insensitive" (provider = icu, '
        "locale = 'und-u-ks-level1', deterministic = false)"
    )


def test_every_key_on_a_c_upper_column_gets_a_twin_whatever_the_profile(tmp_path: Path) -> None:
    """The layout, not the profile, picks the twinned columns, the other parts kept."""
    files = _table(
        'obs_general_rows',
        (_ID, _text('opus_id', charset='ascii'), _text('note', 255), _text('label')),
        keys=(
            Key('opus_id', False, (KeyPart('opus_id'), KeyPart('label'))),
            Key('label', False, (KeyPart('label'),)),
        ),
    )
    definition = _definition(_PARAM_INFO, files, _CASSINI, _MULT)
    twins = _laid_out(_layout(tmp_path), definition).table(files.name).upper_twins
    assert [twin.twin_of for twin in twins] == ['obs_general_rows__opus_id__label__idx']
    assert index_statement('s', files.name, twins[0]) == (
        'CREATE INDEX "obs_general_rows__opus_id__label__idx__upper" ON "s"."obs_general_rows" '
        '((upper("opus_id")) ASC, "label" ASC)'
    )
    assert _laid_out(None, definition).table(files.name).upper_twins == ()


_PREFIXED = _table(
    'obs_pds',
    (_ID, _text('opus_id', charset='ascii'), _column('n', 'int')),
    keys=(
        Key('opus_id', False, (KeyPart('opus_id', prefix=10), KeyPart('n'))),
        Key('unique_opus_id', True, (KeyPart('opus_id'),)),
    ),
)


_PREFIXED_DEFINITION = _definition(_PARAM_INFO, _OBS_ROWS, _CASSINI, _MULT, _PREFIXED)


def _prefixed_twins(tmp_path: Path) -> tuple[IndexLayout, ...]:
    """Return the ``upper()`` twins the layout gives ``obs_pds``."""
    layout = ApplicationLayout.read(_dump(tmp_path, _PREFIXED_DEFINITION), _PREFIXED_DEFINITION)
    return _laid_out(layout, _PREFIXED_DEFINITION).table(_PREFIXED.name).upper_twins


def test_a_prefix_key_twins_on_upper_of_its_prefix(tmp_path: Path) -> None:
    """``upper()`` wraps ``left()``, the other parts kept as they are."""
    twin = _prefixed_twins(tmp_path)[0]
    assert index_statement('s', _PREFIXED.name, twin) == (
        'CREATE INDEX "obs_pds__opus_id__n__idx__upper" ON "s"."obs_pds" '
        '((upper(left("opus_id", 10))) ASC, "n" ASC)'
    )


def test_a_twin_of_a_unique_key_is_not_unique(tmp_path: Path) -> None:
    """Upper-casing can make distinct values equal, so the twin enforces nothing, and the
    key it twins stays unique in the same layout."""
    layout = ApplicationLayout.read(_dump(tmp_path, _PREFIXED_DEFINITION), _PREFIXED_DEFINITION)
    laid_out = _laid_out(layout, _PREFIXED_DEFINITION).table(_PREFIXED.name)
    assert index_statement('s', _PREFIXED.name, laid_out.upper_twins[1]).startswith(
        'CREATE INDEX "obs_pds__opus_id__key__upper" ON'
    )
    assert index_statement('s', _PREFIXED.name, laid_out.indexes[1]).startswith(
        'CREATE UNIQUE INDEX "obs_pds__opus_id__key" ON'
    )


def test_a_twin_matches_the_catalogs_printing_of_its_key(tmp_path: Path) -> None:
    """Quoting, the ``text`` cast and the keyword ``left`` aside, each position must match."""
    keys = tuple(part.expression() for part in _prefixed_twins(tmp_path)[0].parts)
    printed = IndexShape('btree', ('upper("left"(opus_id::text, 10))', 'n'))
    assert index_definition_problems({'t': keys}, {'t': printed}) == []


@pytest.mark.parametrize(
    ('shape', 'expected'),
    [
        (
            IndexShape('btree', ('n', 'upper("left"(opus_id::text, 10))')),
            'indexes (n, upper("left"(opus_id::text, 10))), not (upper(left("opus_id", 10)), "n")',
        ),
        (
            IndexShape('btree', ('"left"(opus_id::text, 10)', 'n')),
            'indexes ("left"(opus_id::text, 10), n), not (upper(left("opus_id", 10)), "n")',
        ),
        (
            IndexShape('btree', ('upper("left"(opus_id::text, 12))', 'n')),
            'indexes (upper("left"(opus_id::text, 12)), n), not (upper(left("opus_id", 10)), "n")',
        ),
        (
            IndexShape('gin', ('upper("left"(opus_id::text, 10))', 'n')),
            'is a gin index, not btree',
        ),
    ],
    ids=['positions', 'no-upper', 'prefix', 'method'],
)
def test_a_twin_of_another_definition_is_named(
    tmp_path: Path, shape: IndexShape, expected: str
) -> None:
    """The name alone does not pass a twin."""
    keys = tuple(part.expression() for part in _prefixed_twins(tmp_path)[0].parts)
    assert index_definition_problems({'t': keys}, {'t': shape}) == [
        f'postgresql: index t {expected}'
    ]


# The stored-text guard.


def test_the_stored_text_statement_counts_each_condition_in_column_order() -> None:
    """Non-ASCII for every column, the trailing space for a ``c_upper`` one only.

    What the counts count needs a PostgreSQL server to show; the unit suite has none, so
    this pins the order `stored_text_problems` reads them in.
    """
    statement = stored_text_statement('s', 't', [('a', True), ('b', False), ('c', True)])
    counts = statement.removeprefix('SELECT ').removesuffix(' FROM "s"."t"').split(', count')
    assert [('right(' in count, count.split('"')[1]) for count in counts] == [
        (False, 'a'),
        (True, 'a'),
        (False, 'b'),
        (False, 'c'),
        (True, 'c'),
    ]


class _Counts:
    """A connection that answers each table's statement with that table's counts."""

    def __init__(self, rows: dict[str, tuple[int, ...]]) -> None:
        """Hold each table's counts, zeros for a table not given, and the statements sent."""
        self.rows = rows
        self.sent: list[str] = []

    def execute(self, statement: str) -> _Counts:
        """Record the statement."""
        self.sent.append(statement)
        return self

    def fetchone(self) -> tuple[int, ...]:
        """Return the counts of the table the last statement read."""
        statement = self.sent[-1]
        table = statement.rsplit('.', 1)[1].strip('"')
        return self.rows.get(table, (0,) * statement.count('count(*)'))


def test_each_broken_text_column_is_named_with_its_class_and_counts(tmp_path: Path) -> None:
    """Every text class is read; a trailing space is counted for ``c_upper`` alone."""
    connection = _Counts({'obs_general_rows': (0, 2, 3, 0), 'param_info': (0, 0, 4, 0)})
    problems = stored_text_problems(connection, 's', _FULL, _layout(tmp_path))  # type: ignore[arg-type]  # a connection stand-in
    assert problems == [
        'c_upper column obs_general_rows.opus_id: 2 values end in a space',
        'c_upper column obs_general_rows.note: 3 values hold a character outside ASCII',
        'icu_level1 column param_info.form_type: 4 values hold a character outside ASCII',
    ]
    assert [statement.rsplit('.', 1)[1] for statement in connection.sent] == [
        '"mult"',
        '"obs_general_rows"',
        '"param_info"',
    ]


def test_an_icu_level1_value_ending_in_a_space_is_not_counted(tmp_path: Path) -> None:
    """MySQL's ``utf8mb4`` collations are ``NO PAD``, as ICU is, so only ASCII is asked."""
    connection = _Counts({})
    stored_text_problems(connection, 's', _FULL, _layout(tmp_path))  # type: ignore[arg-type]  # a connection stand-in
    mult = connection.sent[0]
    assert mult.count('count(*)') == 1
    assert 'right(' not in mult


def test_stored_text_that_fits_has_no_problem(tmp_path: Path) -> None:
    """Zero counts report nothing."""
    assert stored_text_problems(_Counts({}), 's', _FULL, _layout(tmp_path)) == []  # type: ignore[arg-type]  # a connection stand-in


# Dates and times.


def test_a_time_with_a_zone_digests_as_its_utc_time() -> None:
    """A ``timestamptz`` from PostgreSQL equals the MySQL value it was read from as UTC."""
    stored = datetime.datetime(2026, 11, 1, 8, 30, 0, 250)
    pacific = datetime.timezone(datetime.timedelta(hours=-8))
    aware = datetime.datetime(2026, 11, 1, 0, 30, 0, 250, tzinfo=pacific)
    assert canonical_value('datetime', aware) == canonical_value('datetime', stored)
    shifted = stored.replace(tzinfo=pacific)
    assert canonical_value('datetime', shifted) != canonical_value('datetime', stored)


def test_a_digest_of_utc_times_matches_the_source() -> None:
    """Whole rows compare equal once the zone is read as UTC."""
    source, copy = TableDigest(kinds=('datetime',)), TableDigest(kinds=('datetime',))
    source.add([datetime.datetime(2026, 1, 2, 3, 4, 5)])
    copy.add([datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)])
    assert source.row_checksum == copy.row_checksum


# What verify checks of a copy in the layout.


_C = {'schema': 'pg_catalog', 'name': 'C', 'provider': 'libc', 'locale': 'C'}
_ICU = {
    'schema': 's',
    'name': 'case_accent_insensitive',
    'provider': 'icu',
    'locale': 'und-u-ks-level1',
    'deterministic': False,
    'version': '153.121',
}


def _record(layout: ApplicationLayout, **changes: Any) -> dict[str, Any]:
    """Return the completion record a load of the layout leaves, with changes."""
    record = {
        **layout.to_record(),
        'collations': {'c_upper': _C, 'icu_level1': _ICU},
        'mult_id_types': layout.mult_id_types(),
        'dump': 'x',
    }
    record.update(changes)
    return record


def _catalog(
    layout: ApplicationLayout, changes: dict[str, dict[str, Any]] | None = None
) -> PostgresCatalog:
    """Return a catalog of a copy laid out as the layout says, with columns changed."""
    columns: dict[str, dict[str, Any]] = {}
    for key, found in layout.classes.items():
        if found is ColumnClass.C_UPPER:
            columns[key] = {'type': 'varchar', 'collation': _C}
        elif found is ColumnClass.ICU_LEVEL1:
            columns[key] = {'type': 'varchar', 'collation': _ICU}
        elif found is ColumnClass.MULT_ID:
            columns[key] = {'type': 'int2', 'collation': None}
        else:
            columns[key] = {'type': 'timestamptz', 'collation': None}
    columns.update(changes or {})
    return PostgresCatalog(columns=columns, index_methods={'t__pkey': 'btree'})


def test_a_copy_laid_out_as_its_dump_says_has_no_problem(tmp_path: Path) -> None:
    """Every class's type and collation as recorded."""
    layout = _layout(tmp_path)
    assert application_layout_problems(_catalog(layout), layout, _record(layout), 's') == []


def test_each_column_out_of_its_class_is_named(tmp_path: Path) -> None:
    """A wrong collation, a zone-less time, a text mult column; a GIN index."""
    layout = _layout(tmp_path)
    catalog = _catalog(
        layout,
        {
            'obs_general_rows.note': {'type': 'varchar', 'collation': _ICU},
            'obs_mission_cassini.at': {'type': 'timestamp', 'collation': None},
            'obs_mission_cassini.rev_no': {'type': 'varchar', 'collation': _ICU},
        },
    )
    catalog.index_methods['t__trgm'] = 'gin'
    problems = application_layout_problems(catalog, layout, _record(layout), 's')
    assert problems == [
        f'postgresql: obs_general_rows.note has collation {_ICU}, its class c_upper has {_C}',
        'postgresql: obs_mission_cassini.rev_no is varchar, its class needs int2',
        'postgresql: obs_mission_cassini.at is timestamp, its class needs timestamptz',
        'postgresql: index t__trgm is a gin index; the application layout builds btree '
        'indexes alone',
    ]


def test_a_record_of_another_layout_is_named(tmp_path: Path) -> None:
    """A class, a conversion and a collation the load recorded otherwise than the dump gives."""
    layout = _layout(tmp_path)
    classes = {**layout.to_record()['column_classes'], 'param_info.slug': 'c_upper'}
    record = _record(
        layout,
        column_classes=classes,
        mult_id_types={},
        collations={'c_upper': _C, 'icu_level1': {**_ICU, 'deterministic': True}},
    )
    problems = application_layout_problems(_catalog(layout), layout, record, 's')
    assert problems[0] == (
        'postgresql: its load recorded mult_id_types {}, the dump gives '
        "{'obs_mission_cassini.rev_no': 'smallint'}; reload it"
    )
    assert problems[1] == (
        "postgresql: its load recorded param_info.slug as 'c_upper', the dump gives 'icu_level1'"
    )
    assert problems[2].startswith('postgresql: its load recorded collation {')
    assert len(problems) == 3 + 5


def test_a_copy_without_a_record_is_left_to_the_completion_check(tmp_path: Path) -> None:
    """A missing record is reported once, by `completion_problems`."""
    layout = _layout(tmp_path)
    assert application_layout_problems(_catalog(layout), layout, None, 's') == []


class _Indexes:
    """A connection whose catalog holds the given indexes, constraints and views."""

    def __init__(self, indexes: list[str]) -> None:
        """Hold the index names."""
        self.indexes = indexes

    def __enter__(self) -> _Indexes:
        """Open."""
        return self

    def __exit__(self, *_: object) -> None:
        """Close."""

    def connect(self, _database: str = '') -> _Indexes:
        """Stand in for the server too."""
        return self

    def execute(self, statement: str, _parameters: list[Any] | None = None) -> _Indexes:
        """Remember which catalog is asked."""
        self.asked = statement
        return self

    def fetchall(self) -> list[tuple[Any, ...]]:
        """Answer from the catalog asked."""
        if 'pg_index' in self.asked:
            return [
                (name, not name.endswith('__upper') and name.endswith('__pkey'), True, 'btree', [])
                for name in self.indexes
            ]
        if 'pg_views' in self.asked:
            return [('obs_general',)]
        return []


def test_verify_expects_the_layouts_twins(tmp_path: Path) -> None:
    """A copy in the layout lacking a ``c_upper`` twin is reported."""
    layout = _layout(tmp_path)
    names = [f'{t.name}__pkey' for t in _FULL.tables] + ['obs_general_rows__opus_id__idx']
    problems = postgres_structure_problems(_Indexes(names), 'db', _FULL, _EMPTY_PROFILE, layout)  # type: ignore[arg-type]  # a catalog stand-in
    assert problems == ['postgresql: no index obs_general_rows__opus_id__idx__upper']


# The command line.


_LABEL = ['--scale', 'test', '--side', 'before', '--pr', 'PR-9', '--session', 'copy']


def test_the_application_layout_is_an_explicit_choice() -> None:
    """It is off unless named."""
    args = _cli._parse_arguments(['load-postgresql', '--dir', 'copy', *_LABEL])
    assert args.application_layout is False
    args = _cli._parse_arguments(
        ['load-postgresql', '--dir', 'copy', *_LABEL, '--application-layout']
    )
    assert args.application_layout is True


@pytest.mark.parametrize(
    'options',
    [
        ['--text-collation', 'en_US.utf8'],
        ['--text-collation', 'C'],
        ['--icu-locale', 'und-u-ks-level1'],
        ['--nondeterministic'],
    ],
    ids=['collation', 'default-collation', 'locale', 'nondeterministic'],
)
def test_the_layout_takes_no_collation_option(tmp_path: Path, options: list[str]) -> None:
    """Each class has its collation, so any collation option is refused before the dump is read.

    Naming the default collation is refused too: the option says the copy has one.
    """
    directory = str(tmp_path / 'absent')
    with pytest.raises(SystemExit, match=f'load-postgresql: .*it takes no {options[0]}$'):
        _cli.main(
            ['load-postgresql', '--dir', directory, *_LABEL, '--application-layout', *options]
        )


def test_a_load_without_collation_options_resolves_the_default() -> None:
    """The default fills in after parsing, so no option is counted as given."""
    args = _cli._parse_arguments(['load-postgresql', '--dir', 'copy', *_LABEL])
    assert args.text_collation == 'C'
    assert args.collation_options == []
