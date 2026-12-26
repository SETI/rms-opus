"""The PostgreSQL layout's rules: names, types, indexes and statements, from a description."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from opus_import import import_util
from opus_import.importdb.definition import TABLE_SCHEMA_DIR, table_definition
from opus_import.importdb.pg_layout.column_types import (
    APPLICATION_TEXT_COLLATION,
    C_COLLATION,
    INTEGER_LIMITS,
    Collation,
    ColumnClass,
    TextStyle,
    column_class,
    default_literal,
    integer_type,
    search_role,
)
from opus_import.importdb.pg_layout.layout import (
    RenamedKind,
    RenamedObject,
    mult_id_type,
    renamed_objects,
    schema_layout,
    table_layout,
)
from opus_import.importdb.pg_layout.model import (
    Column,
    ForeignKey,
    Key,
    KeyPart,
    LayoutModelError,
    ReferentialAction,
    SearchRole,
    Table,
    ValueKind,
    View,
)
from opus_import.importdb.pg_layout.names import PG_NAME_BYTES, pg_name
from opus_import.importdb.pg_layout.schema_files import (
    created_layout,
    described_foreign_key,
    described_schema_layout,
    described_table,
    described_table_layout,
    key_foreign_key,
    key_indexes,
    packaged_ascii_columns,
)
from opus_import.importdb.pg_layout.statements import (
    create_statements,
    foreign_key_statement,
    foreign_keys_statement,
    identity_restart_statement,
    index_statement,
    rename_statement,
    restart_statement,
    validate_statements,
    view_statement,
)
from opus_import.table_keys import TableKey

from .conftest import make_context

#: The packaged schema files that describe no table the import creates: Django's own
#: table, a file of dictionary definitions alone, and a file that is not a list of entries.
_NOT_IMPORT_TABLES = {'django_session', 'internal_def_product_types', 'param_info_ranges'}

_ID = Column('id', ValueKind.INTEGER, not_null=True, width=4, identity=True)
_CODE = Column('code', ValueKind.TEXT, not_null=True, length=20, ascii_only=True)
_NOTE = Column('note', ValueKind.TEXT)


def _table(*columns: Column, **fields: Any) -> Table:
    """Build table ``t`` keyed on its first column."""
    defaults: dict[str, Any] = {'primary_key': (columns[0].name,)}
    defaults.update(fields)
    return Table('t', columns, **defaults)


# Names.


def test_a_long_name_is_cut_and_kept_unique() -> None:
    """Two long names sharing their start stay distinct and exactly at the limit."""
    first = pg_name('t' * 40, 'k' * 40 + '1')
    second = pg_name('t' * 40, 'k' * 40 + '2')
    assert (len(first.encode()), len(second.encode()), first != second) == (
        PG_NAME_BYTES,
        PG_NAME_BYTES,
        True,
    )


def test_a_name_is_cut_at_a_character_boundary() -> None:
    """A multi-byte character is never split, so the name stays valid UTF-8 within the limit."""
    name = pg_name('é' * 40)
    assert len(name.encode()) <= PG_NAME_BYTES
    assert name.encode().decode() == name


def test_every_object_is_named_from_its_table_and_columns() -> None:
    """Primary key, unique and plain index, twin, foreign key, sequence and enum type."""
    table = _table(
        _ID,
        _CODE,
        Column('flag', ValueKind.ENUM, enum_values=('Y', 'N')),
        keys=(Key(True, (KeyPart('code'),)), Key(False, (KeyPart('code'), KeyPart('id')))),
        foreign_keys=(
            ForeignKey(
                ('code',),
                'parent',
                ('code',),
                ReferentialAction.CASCADE,
                ReferentialAction.RESTRICT,
            ),
        ),
    )
    laid_out = table_layout(table)
    assert laid_out.primary_key_name == 't__pkey'
    assert [index.name for index in laid_out.indexes] == ['t__code__key', 't__code__id__idx']
    assert [twin.name for twin in laid_out.upper_twins] == [
        't__code__key__upper',
        't__code__id__idx__upper',
    ]
    assert [foreign.name for foreign in laid_out.foreign_keys] == ['t__code__fkey']
    assert laid_out.column('id').identity_sequence == 't__id__seq'
    assert laid_out.column('flag').type == 't__flag'


def test_two_objects_of_one_name_are_refused() -> None:
    """Two keys on the same columns would share a name, so the layout names them instead."""
    table = _table(_ID, _CODE, keys=(Key(False, (KeyPart('code'),)),) * 2)
    with pytest.raises(
        LayoutModelError, match=r"two objects each of these names: \['t__code__idx'"
    ):
        schema_layout([table], [])


# Types.


@pytest.mark.parametrize(
    ('width', 'expected'),
    [(1, 'smallint'), (2, 'smallint'), (3, 'integer'), (4, 'integer'), (8, 'bigint')],
)
def test_an_integer_takes_the_type_of_its_width(width: int, expected: str) -> None:
    """Signed, whatever the source's sign, and whatever the column holds."""
    assert integer_type('t', Column('n', ValueKind.INTEGER, width=width)) == expected


def test_the_widened_columns_take_their_wider_type() -> None:
    """``obs_files.size`` holds more than a signed integer, and a bundle's number more than a
    signed ``smallint``."""
    size = Column('size', ValueKind.INTEGER, width=4)
    assert (integer_type('obs_files', size), integer_type('t', size)) == ('bigint', 'integer')
    number = Column('bundle_number', ValueKind.INTEGER, width=2)
    assert (integer_type('import_bundle', number), integer_type('t', number)) == (
        'integer',
        'smallint',
    )


def test_each_integer_type_has_its_largest_value() -> None:
    """The limit a copy refuses past is the signed type's."""
    assert INTEGER_LIMITS == {'smallint': 2**15 - 1, 'integer': 2**31 - 1, 'bigint': 2**63 - 1}


@pytest.mark.parametrize(
    ('form_type', 'expected'),
    [
        ('STRING', SearchRole.STRING),
        ('GROUP:range_cassini_rev_no', SearchRole.MULT),
        ('MULTIGROUP', SearchRole.MULT),
        ('RANGE:datetime', None),
        (None, None),
    ],
)
def test_a_form_type_gives_a_search_role(
    form_type: str | None, expected: SearchRole | None
) -> None:
    """Read as the application reads it, a format or unit after the type ignored."""
    assert search_role(form_type) is expected


@pytest.mark.parametrize(
    ('column', 'expected'),
    [
        (Column('a', ValueKind.TEXT, ascii_only=True), ColumnClass.C_UPPER),
        (Column('s', ValueKind.TEXT, search_role=SearchRole.STRING), ColumnClass.C_UPPER),
        (Column('o', ValueKind.TEXT), ColumnClass.ICU_LEVEL1),
        (
            Column('m', ValueKind.TEXT, ascii_only=True, search_role=SearchRole.MULT),
            ColumnClass.MULT_ID,
        ),
        (Column('t', ValueKind.DATETIME), ColumnClass.TIMESTAMPTZ),
        (Column('j', ValueKind.JSON, search_role=SearchRole.MULT), None),
        (Column('n', ValueKind.INTEGER, width=2), None),
    ],
    ids=['ascii', 'string-search', 'other-text', 'mult-text', 'datetime', 'mult-json', 'integer'],
)
def test_each_column_falls_in_its_class(column: Column, expected: ColumnClass | None) -> None:
    """The class rules, a mult field's text column first."""
    assert column_class(column) is expected


@pytest.mark.parametrize(
    ('column', 'expected'),
    [
        (Column('n', ValueKind.INTEGER, width=4, default='07'), '7'),
        (Column('r', ValueKind.REAL, width=8, default='0.1'), '0.1'),
        (Column('s', ValueKind.TEXT, default="it's"), "'it''s'"),
        (Column('i', ValueKind.INTEGER, width=4, default='1', identity=True), None),
        (Column('n', ValueKind.INTEGER, width=4), None),
    ],
    ids=['integer', 'real', 'text', 'identity', 'none'],
)
def test_a_default_is_written_as_its_kind_reads(column: Column, expected: str | None) -> None:
    """An identity has no default of its own; text is a quoted literal."""
    assert default_literal('t', column) == expected


def test_a_default_no_rule_writes_is_refused() -> None:
    """JSON and binary columns take no default."""
    with pytest.raises(LayoutModelError, match=r't\.j: no rule writes a default for json'):
        default_literal('t', Column('j', ValueKind.JSON, default='{}'))


@pytest.mark.parametrize(
    ('column', 'message'),
    [
        (
            Column('r', ValueKind.REAL, width=8, default='nan'),
            "t.r: the default 'nan' is not a finite number",
        ),
        (
            Column('r', ValueKind.REAL, width=4, default='-inf'),
            "t.r: the default '-inf' is not a finite number",
        ),
        (
            Column('n', ValueKind.INTEGER, width=4, default='1.0'),
            "t.n: the default '1.0' is not an integer",
        ),
    ],
    ids=['nan', 'infinity', 'integer-with-a-fraction'],
)
def test_a_default_its_column_cannot_take_is_refused(column: Column, message: str) -> None:
    """The layout's own error names the table, the column and the value."""
    with pytest.raises(LayoutModelError) as raised:
        default_literal('t', column)
    assert str(raised.value) == message


def test_a_foreign_key_over_more_than_one_column_is_refused() -> None:
    """PostgreSQL's layout keys one column to one column."""
    key = TableKey('foreign', ('a', 'b'), references=('obs_other', ('x', 'y')))
    with pytest.raises(LayoutModelError) as raised:
        described_foreign_key(key)
    assert str(raised.value) == (
        f'{key.describe()}: a foreign key over more than one column is not supported on PostgreSQL'
    )


@pytest.mark.parametrize(
    ('fields', 'message'),
    [
        ({'kind': ValueKind.INTEGER}, 'bytes wide'),
        ({'kind': ValueKind.INTEGER, 'width': 5}, 'bytes wide'),
        ({'kind': ValueKind.DECIMAL}, 'precision and scale'),
        ({'kind': ValueKind.ENUM}, 'values'),
    ],
    ids=['integer-without-width', 'odd-width', 'decimal-without-digits', 'enum-without-values'],
)
def test_a_column_the_rules_cannot_type_is_refused(fields: dict[str, Any], message: str) -> None:
    """The description is checked as it is built."""
    with pytest.raises(LayoutModelError, match=message):
        Column('c', **fields)


def test_a_key_on_a_missing_column_is_refused() -> None:
    """Every key names columns of its table, spelled as the table spells them."""
    with pytest.raises(LayoutModelError, match='CODE'):
        _table(_ID, _CODE, keys=(Key(False, (KeyPart('CODE'),)),))


def test_a_mult_text_column_takes_the_type_of_mult_id() -> None:
    """``mult.id``'s declared width gives the type; no ``mult`` table gives none."""
    mult = Table('mult', (Column('id', ValueKind.INTEGER, width=2),), ('id',))
    rev_no = Column('rev_no', ValueKind.TEXT, length=3, search_role=SearchRole.MULT)
    table = _table(_ID, rev_no)
    assert mult_id_type([mult, table]) == 'smallint'
    assert schema_layout([mult, table], []).table('t').column('rev_no').type == 'smallint'
    with pytest.raises(LayoutModelError, match=r't\.rev_no holds mult ids, and no mult table'):
        schema_layout([table], [])


def test_one_collation_gives_every_text_column_it_and_no_class() -> None:
    """Without the application layout a mult text column stays text and times have no zone."""
    rev_no = Column('rev_no', ValueKind.TEXT, length=3, search_role=SearchRole.MULT)
    at = Column('at', ValueKind.DATETIME, fraction_digits=3)
    laid_out = table_layout(_table(_ID, _CODE, rev_no, at), style=TextStyle(Collation('en_US')))
    assert [(c.type, c.collation, c.column_class) for c in laid_out.columns[1:]] == [
        ('varchar(20)', Collation('en_US'), None),
        ('varchar(3)', Collation('en_US'), None),
        ('timestamp(3) without time zone', None, None),
    ]
    assert laid_out.upper_twins == ()


def test_the_application_layout_gives_each_class_its_collation() -> None:
    """``C`` for ``c_upper``, the created ICU collation for ``icu_level1``."""
    laid_out = table_layout(_table(_ID, _CODE, _NOTE))
    assert [laid_out.column(name).collation for name in ('code', 'note')] == [
        C_COLLATION,
        APPLICATION_TEXT_COLLATION,
    ]


# Statements.


def test_a_table_is_created_with_its_primary_key_alone() -> None:
    """Enum types first, then the table with its identity's sequence named."""
    flag = Column('flag', ValueKind.ENUM, not_null=True, enum_values=('Y', 'N'), default='Y')
    laid_out = table_layout(_table(_ID, flag, _NOTE, keys=(Key(False, (KeyPart('flag'),)),)))
    assert create_statements('s', laid_out) == [
        'CREATE TYPE "s"."t__flag" AS ENUM (\'Y\', \'N\')',
        'CREATE TABLE "s"."t" (\n'
        '  "id" integer GENERATED BY DEFAULT AS IDENTITY (SEQUENCE NAME "s"."t__id__seq") '
        'NOT NULL,\n'
        '  "flag" "s"."t__flag" DEFAULT \'Y\' NOT NULL,\n'
        '  "note" text COLLATE "s"."case_accent_insensitive",\n'
        '  CONSTRAINT "t__pkey" PRIMARY KEY ("id")\n'
        ')',
    ]


def test_a_twin_reads_upper_of_its_text_and_enforces_nothing() -> None:
    """A unique key's twin is a plain index; a prefix sits inside ``upper()``."""
    key = Key(True, (KeyPart('code', prefix=5), KeyPart('id', descending=True)))
    laid_out = table_layout(_table(_ID, _CODE, _NOTE, keys=(key,)))
    assert index_statement('s', 't', laid_out.indexes[0]) == (
        'CREATE UNIQUE INDEX "t__code__id__key" ON "s"."t" ((left("code", 5)) ASC, "id" DESC)'
    )
    assert index_statement('s', 't', laid_out.upper_twins[0]) == (
        'CREATE INDEX "t__code__id__key__upper" ON "s"."t" '
        '((upper(left("code", 5))) ASC, "id" DESC)'
    )


def test_a_nullable_part_declares_mysqls_null_order() -> None:
    """NULLs first ascending, last descending; a column that cannot be NULL keeps the default."""
    key = Key(False, (KeyPart('note'), KeyPart('note', descending=True), KeyPart('id')))
    laid_out = table_layout(_table(_ID, _NOTE, keys=(key,)))
    assert index_statement('s', 't', laid_out.indexes[0]).endswith(
        '("note" ASC NULLS FIRST, "note" DESC NULLS LAST, "id" ASC)'
    )


def test_foreign_keys_are_added_in_one_statement_and_validated_apart() -> None:
    """Unchecked for a load, checked for a table created empty."""
    action = ReferentialAction
    foreign = ForeignKey(('id',), 'parent', ('pid',), action.CASCADE, action.SET_NULL)
    laid_out = table_layout(_table(_ID, foreign_keys=(foreign,)))
    clause = (
        'ADD CONSTRAINT "t__id__fkey" FOREIGN KEY ("id") REFERENCES "s"."parent" ("pid") '
        'ON UPDATE CASCADE ON DELETE SET NULL'
    )
    assert foreign_keys_statement('s', laid_out, validated=True) == (
        f'ALTER TABLE "s"."t" {clause}'
    )
    assert foreign_keys_statement('s', laid_out, validated=False) == (
        f'ALTER TABLE "s"."t" {clause} NOT VALID'
    )
    assert validate_statements('s', laid_out) == [
        'ALTER TABLE "s"."t" VALIDATE CONSTRAINT "t__id__fkey"'
    ]
    assert foreign_keys_statement('s', table_layout(_table(_ID)), validated=True) is None


def test_a_view_lists_its_tables_columns() -> None:
    """Each column qualified by schema and table, under its own name."""
    layout = schema_layout([_table(_ID, _CODE)], [View('v', 't', ('id', 'code'), True)])
    assert view_statement('s', layout.views[0]) == (
        'CREATE VIEW "s"."v" WITH (security_invoker = true) AS '
        'select "s"."t"."id" AS "id", "s"."t"."code" AS "code" from "s"."t"'
    )


def test_one_foreign_key_is_added_alone() -> None:
    """The clause `foreign_keys_statement` gives, on a statement of its own."""
    action = ReferentialAction
    foreign = ForeignKey(('id',), 'parent', ('pid',), action.CASCADE, action.RESTRICT)
    laid_out = table_layout(_table(_ID, foreign_keys=(foreign,)))
    assert foreign_key_statement('s', 't', laid_out.foreign_keys[0], validated=False) == (
        'ALTER TABLE "s"."t" ADD CONSTRAINT "t__id__fkey" FOREIGN KEY ("id") REFERENCES '
        '"s"."parent" ("pid") ON UPDATE CASCADE ON DELETE RESTRICT NOT VALID'
    )


def test_a_view_replaces_its_namesake_and_selects_by_a_condition() -> None:
    """The condition follows the select as it is written."""
    layout = schema_layout([_table(_ID)], [View('v', 't', ('id',), False)])
    assert view_statement('s', layout.views[0], replace=True, condition='"id" > 2') == (
        'CREATE OR REPLACE VIEW "s"."v" AS select "s"."t"."id" AS "id" from "s"."t" where "id" > 2'
    )


def test_a_collation_may_be_created_only_when_absent() -> None:
    """The ICU collation, left alone where the schema has it."""
    assert APPLICATION_TEXT_COLLATION.create_statement('s', if_not_exists=True) == (
        'CREATE COLLATION IF NOT EXISTS "s"."case_accent_insensitive" '
        "(provider = icu, locale = 'und-u-ks-level1', deterministic = false)"
    )


def test_an_identity_restarts_where_it_is_told() -> None:
    """A table without an identity has nothing to restart."""
    assert restart_statement('s', table_layout(_table(_ID)), 21) == (
        'ALTER TABLE "s"."t" ALTER COLUMN "id" RESTART WITH 21'
    )
    plain = Column('n', ValueKind.INTEGER, width=4)
    assert restart_statement('s', table_layout(_table(plain)), 21) is None
    assert identity_restart_statement('s', 't', 'id', 7) == (
        'ALTER TABLE "s"."t" ALTER COLUMN "id" RESTART WITH 7'
    )


# Renames.

_FLAG = Column('flag', ValueKind.ENUM, enum_values=('Y', 'N'))


def _renamable(name: str) -> Table:
    """Build a table of an identity, an enum, a key with a twin and a foreign key."""
    action = ReferentialAction
    return Table(
        name,
        (_ID, _CODE, _FLAG),
        primary_key=('id',),
        keys=(Key(False, (KeyPart('code'),)),),
        foreign_keys=(ForeignKey(('code',), 'parent', ('code',), action.CASCADE, action.RESTRICT),),
    )


def test_a_rename_renames_every_object_named_from_the_table() -> None:
    """The table first, then its keys, twin, foreign key, sequence and enum type."""
    renamed = renamed_objects(table_layout(_renamable('t__new')), table_layout(_renamable('t')))
    assert renamed == [
        RenamedObject(RenamedKind.TABLE, 't__new', 't'),
        RenamedObject(RenamedKind.INDEX, 't__new__pkey', 't__pkey'),
        RenamedObject(RenamedKind.INDEX, 't__new__code__idx', 't__code__idx'),
        RenamedObject(RenamedKind.INDEX, 't__new__code__idx__upper', 't__code__idx__upper'),
        RenamedObject(RenamedKind.CONSTRAINT, 't__new__code__fkey', 't__code__fkey'),
        RenamedObject(RenamedKind.SEQUENCE, 't__new__id__seq', 't__id__seq'),
        RenamedObject(RenamedKind.TYPE, 't__new__flag', 't__flag'),
    ]
    assert [rename_statement('s', 't', r) for r in renamed[::3]] == [
        'ALTER TABLE "s"."t__new" RENAME TO "t"',
        'ALTER INDEX "s"."t__new__code__idx__upper" RENAME TO "t__code__idx__upper"',
        'ALTER TYPE "s"."t__new__flag" RENAME TO "t__flag"',
    ]
    assert rename_statement('s', 't', renamed[4]) == (
        'ALTER TABLE "s"."t" RENAME CONSTRAINT "t__new__code__fkey" TO "t__code__fkey"'
    )
    assert rename_statement('s', 't', renamed[5]) == (
        'ALTER SEQUENCE "s"."t__new__id__seq" RENAME TO "t__id__seq"'
    )


def test_a_rename_of_two_descriptions_is_refused() -> None:
    """Objects stand for one another only when the tables are one description."""
    other = Table('t', (_ID, _CODE, _FLAG), primary_key=('id',))
    with pytest.raises(LayoutModelError, match='different indexes'):
        renamed_objects(table_layout(_renamable('t__new')), table_layout(other))


# The schema files.


def _schema(name: str) -> list[dict[str, Any]]:
    """Read a packaged table schema."""
    schema = import_util.read_schema_for_table(make_context(), name)
    assert schema is not None
    return schema


def test_every_import_table_schema_is_laid_out_together() -> None:
    """Every table the schema files describe, with the ``obs_general`` view."""
    directory = Path(str(TABLE_SCHEMA_DIR))
    names = sorted(path.stem for path in directory.glob('*.json'))
    schemas = {name: _schema(name) for name in names if name not in _NOT_IMPORT_TABLES}
    layout = described_schema_layout(schemas)
    assert len(layout.tables) == len(schemas)
    assert [(view.name, view.table) for view in layout.views] == [
        ('obs_general', 'obs_general_rows')
    ]
    assert layout.table('obs_files').column('size').type == 'bigint'
    number = layout.table('import_bundle').column('bundle_number')
    assert (number.type, number.identity_sequence) == (
        'integer',
        'import_bundle__bundle_number__seq',
    )


def test_a_foreign_key_no_index_leads_gets_one() -> None:
    """``cart.obs_general_id`` is indexed alone, as MySQL indexes it; the constraint is unique."""
    cart = described_table('cart', _schema('cart'))
    assert [(key.unique, key.columns) for key in cart.keys] == [
        (False, ('session_id',)),
        (False, ('opus_id',)),
        (True, ('session_id', 'obs_general_id')),
        (False, ('obs_general_id',)),
    ]
    assert [(f.referenced_table, f.on_delete) for f in cart.foreign_keys] == [
        ('obs_general_rows', ReferentialAction.CASCADE)
    ]


def test_an_empty_default_is_no_default() -> None:
    """The import writes no ``DEFAULT`` for a ``field_default`` of ``""``."""
    schema: list[dict[str, Any]] = [
        {'field_name': 'id', 'field_type': 'uint4', 'field_key': 'primary', 'field_notnull': True},
        {'field_name': 'label', 'field_type': 'varchar10', 'field_default': ''},
        {'field_name': 'count', 'field_type': 'int2', 'field_default': '0'},
    ]
    table = described_table('t', schema)
    assert [column.default for column in table.columns] == [None, None, '0']


def test_a_type_no_rule_maps_is_refused() -> None:
    """A ``field_type`` outside the rules is named with its table and column."""
    schema: list[dict[str, Any]] = [
        {'field_name': 'id', 'field_type': 'uint16', 'field_key': 'primary'}
    ]
    with pytest.raises(LayoutModelError, match=r't\.id: no rule maps field_type uint16'):
        described_table('t', schema)


@pytest.mark.parametrize(
    ('table_name', 'expected'),
    [
        (
            'obs_pds',
            {
                'opus_id',
                'bundle_id',
                'data_set_id',
                'product_id',
                'primary_lid',
                'primary_filespec',
            },
        ),
        ('obs_general', {'opus_id', 'bundle_id'}),
        ('param_info', set()),
        ('param_info__new', None),
    ],
)
def test_a_packaged_schema_names_its_ascii_columns(
    table_name: str, expected: set[str] | None
) -> None:
    """The text columns of ``field_charset`` ``ascii``, not a string-search column that is
    not ASCII (``obs_pds.note``); None for a name no schema is packaged under."""
    found = packaged_ascii_columns(table_name)
    assert (None if found is None else set(found)) == expected


# A table's keys, as the import creates and builds them.


def test_each_declared_key_has_the_layout_objects_that_build_it() -> None:
    """A key's index and twin; a foreign key its supporting index and constraint."""
    definition = table_definition('obs_files', _schema('obs_files'))
    layout = described_table_layout(definition)
    foreign = next(key for key in definition.keys if key.kind == 'foreign')
    assert key_foreign_key(layout, foreign).columns == foreign.columns
    assert key_indexes(layout, TableKey('primary', layout.primary_key)) == tuple(
        twin for twin in layout.upper_twins if twin.twin_of == layout.primary_key_name
    )
    with pytest.raises(LayoutModelError, match='no primary key'):
        key_indexes(layout, TableKey('primary', ('no_such_column',)))
    for key in definition.keys:
        for index in key_indexes(layout, key):
            assert index in layout.indexes + layout.upper_twins
    created = created_layout(layout, definition, [])
    assert (created.indexes, created.upper_twins, created.foreign_keys) == ((), (), ())
    whole = created_layout(layout, definition, definition.keys)
    assert whole == layout
