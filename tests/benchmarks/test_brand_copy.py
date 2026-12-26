"""How a MySQL schema is copied into PostgreSQL value for value, and how its loads are timed."""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import json
import struct
from typing import TYPE_CHECKING, Any, cast

import pytest

from benchmarks.brand_copy import _cli
from benchmarks.brand_copy._definition import (
    Column,
    CopyError,
    ForeignKey,
    Key,
    KeyPart,
    SchemaDefinition,
    Table,
    View,
    enum_members,
    views_in_order,
)
from benchmarks.brand_copy._dump import rows_file
from benchmarks.brand_copy._index_rule import (
    SortBounds,
    ddl_buffer_size,
    index_sort_bytes,
    key_part_bytes,
    maintenance_work_mem_kb,
    parallel_maintenance_workers,
)
from benchmarks.brand_copy._mysql_load import (
    KeysStatement,
    key_clauses,
    load_data_statement,
    reload_schema,
)
from benchmarks.brand_copy._pg_layout import (
    copy_layout,
    described_view,
    index_labels,
    integer_problems,
    profile_upper_columns,
    restart_value,
)
from benchmarks.brand_copy._pg_types import C_COLLATION, TextCollation
from benchmarks.brand_copy._postgres import WalMeter, launched_workers
from benchmarks.brand_copy._profile import (
    OrderCheck,
    ValueClasses,
    class_rule,
    file_facts,
    fixed_order,
    fold,
)
from benchmarks.brand_copy._sizes import TableSize, format_sizes, size_metrics
from benchmarks.brand_copy._text_profile import ColumnOrder, TextProfile
from benchmarks.brand_copy._timings import LoadTimings
from benchmarks.brand_copy._values import (
    NULL_FIELD,
    TableDigest,
    canonical_json,
    canonical_value,
    escape_text,
    unescape_field,
    value_writer,
)
from benchmarks.brand_copy._verify import compare, postgres_select_expression
from opus_import.importdb.pg_layout.statements import (
    column_type_clause,
    create_statements,
    foreign_keys_statement,
    index_statement,
    restart_statement,
    view_statement,
)

if TYPE_CHECKING:
    from pathlib import Path

    from opus_import.importdb.pg_layout.layout import TableLayout


def _column(name: str, column_type: str, **fields: Any) -> Column:
    """Build a column whose data type is its type's first word."""
    data_type = column_type.split('(')[0].split(' ')[0]
    return Column(name=name, column_type=column_type, data_type=data_type, nullable=False, **fields)


def _table(columns: tuple[Column, ...], **fields: Any) -> Table:
    """Build a table keyed on its first column."""
    defaults: dict[str, Any] = {
        'name': 'obs_child',
        'primary_key': (columns[0].name,),
        'keys': (),
        'foreign_keys': (),
        'auto_increment': None,
        'create_statement': '',
    }
    defaults.update(fields)
    return Table(columns=columns, **defaults)


_ID = _column('id', 'int unsigned')
_OPUS_ID = _column(
    'opus_id', 'varchar(40)', charset='ascii', collation='ascii_general_ci', length=40
)
_NOTE = dataclasses.replace(
    _column('note', 'text', charset='utf8mb4', collation='utf8mb4_0900_ai_ci'), nullable=True
)


# Row files.


@pytest.mark.parametrize(
    'text',
    ['plain', '', 'tab\there', 'line\nbreak', 'cr\rhere', 'back\\slash', '\\N', 'ends\\'],
    ids=['plain', 'empty', 'tab', 'newline', 'cr', 'backslash', 'literal-null', 'trailing-bs'],
)
def test_text_round_trips_through_a_row_field(text: str) -> None:
    """Every escape the writer makes, the reader undoes, and no field is mistaken for NULL."""
    assert unescape_field(escape_text(text, 't.c')) == text


def test_a_field_holds_no_separator() -> None:
    """Tabs and newlines are escaped, so a row splits on them safely."""
    field = escape_text('a\tb\nc\rd', 't.c')
    assert set(field) & {'\t', '\n', '\r'} == set()


def test_null_reads_back_as_none() -> None:
    """The NULL field is None, unlike the empty string."""
    assert unescape_field(NULL_FIELD) is None


def test_a_nul_character_is_refused() -> None:
    """PostgreSQL text cannot hold NUL, so the dump refuses it by name."""
    with pytest.raises(CopyError, match=r't\.c: a value holds a NUL character'):
        escape_text('a\x00b', 't.c')


def test_a_json_nul_escape_is_refused() -> None:
    """jsonb refuses the escape for NUL, so the dump does first."""
    writer = value_writer(_column('doc', 'json'), 't')
    with pytest.raises(CopyError, match=r'jsonb refuses'):
        writer('{"a": "x\\u0000"}')


def test_a_float_is_written_so_its_32_bits_come_back() -> None:
    """MySQL's six-digit text would lose the value; the double's shortest form does not."""
    stored = struct.unpack('>f', struct.pack('>f', 0.123456789))[0]
    written = value_writer(_column('w', 'float'), 't')(stored)
    assert struct.pack('>f', float(written)) == struct.pack('>f', stored)


def test_a_double_is_written_in_its_shortest_exact_form() -> None:
    """The text is the shortest that parses back to the same 64 bits."""
    assert value_writer(_column('d', 'double'), 't')(0.1 + 0.2) == '0.30000000000000004'


def test_the_largest_unsigned_bigint_is_written_whole() -> None:
    """No integer passes through a float."""
    assert value_writer(_column('n', 'bigint unsigned'), 't')(2**64 - 1) == str(2**64 - 1)


@pytest.mark.parametrize(
    ('precision', 'expected'),
    [
        (None, '2026-12-16 01:02:03'),
        (3, '2026-12-16 01:02:03.456'),
        (6, '2026-12-16 01:02:03.456789'),
    ],
    ids=['seconds', 'millis', 'micros'],
)
def test_a_datetime_keeps_its_columns_digits(precision: int | None, expected: str) -> None:
    """A datetime is written with as many fractional digits as its column keeps."""
    column = _column('at', 'datetime', datetime_precision=precision)
    value = datetime.datetime(2026, 12, 16, 1, 2, 3, 456789)
    assert value_writer(column, 't')(value) == expected


def test_binary_is_written_as_escaped_hex() -> None:
    """Both loaders read the same field: COPY as bytea, LOAD DATA through UNHEX."""
    assert value_writer(_column('h', 'binary(2)'), 't')(b'\x00\xff') == '\\\\x00ff'


def test_a_row_file_name_cannot_leave_the_directory(tmp_path: Path) -> None:
    """A table name that would name another directory is refused."""
    with pytest.raises(CopyError, match='cannot name a file'):
        rows_file(tmp_path, '../escape')


# Canonical values and digests.


def _digest(kinds: tuple[str, ...], rows: list[tuple[Any, ...]]) -> TableDigest:
    """Digest some rows."""
    digest = TableDigest(kinds=kinds)
    for row in rows:
        digest.add(row)
    return digest


def test_the_same_json_from_either_server_digests_alike() -> None:
    """Spacing, key order and the spelling of a number do not change the checksum."""
    mysql = _digest(('json',), [('{"b": 1e20, "a": [1.50, true]}',)])
    postgres = _digest(('json',), [('{"a":[1.5,true],"b":100000000000000000000}',)])
    assert mysql.columns[0].checksum == postgres.columns[0].checksum


def test_json_key_order_is_measured_apart() -> None:
    """Two key orders are the same value but not the same order checksum."""
    first = _digest(('json',), [('{"a": 1, "b": 2}',)])
    second = _digest(('json',), [('{"b": 2, "a": 1}',)])
    assert first.columns[0].order_checksum != second.columns[0].order_checksum


@pytest.mark.parametrize('kind', ['decimal', 'json'])
def test_numbers_beyond_the_default_decimal_precision_keep_every_digit(kind: str) -> None:
    """Two 29-digit numbers differing in their last digit do not digest alike.

    Python's default decimal context keeps 28 digits, and rounding to it would make them
    one value.
    """
    first, second = 10**28 + 1, 10**28 + 2
    values = (first, second) if kind == 'decimal' else (f'[{first}]', f'[{second}]')
    digests = [_digest((kind,), [(value,)]) for value in values]
    assert digests[0].columns[0].checksum != digests[1].columns[0].checksum


@pytest.mark.parametrize(
    ('text', 'canonical'),
    [('1.50', '1.5'), ('100', '1E+2'), ('0.000', '0'), ('-0.00', '-0'), ('1e-30', '1E-30')],
)
def test_a_decimal_is_written_without_trailing_zeros(text: str, canonical: str) -> None:
    """The value alone decides the text, as with any digits within the default precision."""
    assert canonical_value('decimal', decimal.Decimal(text)) == canonical.encode('ascii')


def test_an_empty_object_and_an_empty_array_differ() -> None:
    """JSON's two empty containers are not one value."""
    assert canonical_json('{}') != canonical_json('[]')


@pytest.mark.parametrize(
    ('kind', 'first', 'second'),
    [
        ('double', 0.34005599999999997, 0.340056),
        ('float', 0.4406470060348511, 0.44064706563949585),
        ('text', 'COISS_2001', 'coiss_2001'),
        ('text', '', None),
        ('double', 0.0, -0.0),
    ],
    ids=['double-ulp', 'float-ulps', 'case', 'empty-vs-null', 'signed-zero'],
)
def test_a_difference_in_any_bit_changes_the_digest(kind: str, first: Any, second: Any) -> None:
    """One ulp, a letter's case, NULL against empty and the sign of zero all count."""
    one = _digest((kind,), [(first,)])
    other = _digest((kind,), [(second,)])
    assert (one.columns[0].checksum, one.columns[0].nulls) != (
        other.columns[0].checksum,
        other.columns[0].nulls,
    )


def test_the_digest_does_not_depend_on_row_order() -> None:
    """Rows arriving in another order digest alike."""
    rows = [(1, 'a'), (2, 'b')]
    forward = _digest(('integer', 'text'), rows)
    backward = _digest(('integer', 'text'), rows[::-1])
    assert forward.row_checksum == backward.row_checksum


def test_values_moved_between_rows_change_the_row_checksum() -> None:
    """Each column keeps its values, but the rows are not the same rows."""
    one = _digest(('integer', 'text'), [(1, 'a'), (2, 'b')])
    other = _digest(('integer', 'text'), [(1, 'b'), (2, 'a')])
    assert one.row_checksum != other.row_checksum


def test_compare_names_the_copy_table_and_column() -> None:
    """A mismatch says where it is."""
    table = _table((_ID, _OPUS_ID), rows=1)
    definition = SchemaDefinition('s', 'utf8mb4', 'utf8mb4_0900_ai_ci', '8.0', (table,), ())
    kinds = ('integer', 'text')
    copies = {
        'source': {'obs_child': _digest(kinds, [(1, 'a')])},
        'postgresql': {'obs_child': _digest(kinds, [(1, 'A')])},
    }
    assert compare(definition, copies).mismatches == [
        'postgresql.obs_child: the rows differ',
        'postgresql.obs_child.opus_id: the values differ',
    ]


@pytest.mark.parametrize(
    ('column', 'expected'),
    [
        (_column('w', 'float'), '"w"::float8'),
        (_column('j', 'json'), '"j"::text'),
        (_column('e', "enum('Y','N')"), '"e"::text'),
        (_ID, '"id"'),
    ],
    ids=['float', 'json', 'enum', 'integer'],
)
def test_postgresql_is_read_with_every_bit(column: Column, expected: str) -> None:
    """A real is widened, and JSON and enums arrive as text."""
    assert postgres_select_expression(column) == expected


# The definition.


def test_enum_members_undo_doubled_quotes() -> None:
    """``COLUMN_TYPE`` doubles a quote inside a member."""
    assert enum_members("enum('Y','it''s')") == ('Y', "it's")


def test_a_definition_round_trips_through_json() -> None:
    """What the dump writes, the loads read back unchanged."""
    table = _table(
        (_ID, _OPUS_ID),
        keys=(Key('opus_id', True, (KeyPart('opus_id', prefix=10, descending=True),)),),
        foreign_keys=(ForeignKey('fk', ('id',), 'parent', ('id',), 'CASCADE', 'RESTRICT'),),
        rows=3,
        integer_maxima={'id': 7},
    )
    view = View('v', (_ID,), 'select 1', True, 'CREATE VIEW v', ('obs_child',))
    definition = SchemaDefinition(
        's', 'utf8mb4', 'utf8mb4_0900_ai_ci', '8.0', (table,), (view,), {'innodb_ddl_threads': 4}
    )
    assert SchemaDefinition.from_json(definition.to_json()) == definition


def test_views_come_after_the_views_they_read() -> None:
    """A view reading another is created second; independent views go by name."""
    views = tuple(
        View(name, (), '', True, '', reads) for name, reads in [('a', ('c',)), ('b', ()), ('c', ())]
    )
    assert [view.name for view in views_in_order(views)] == ['b', 'c', 'a']


def test_a_type_no_rule_copies_is_refused() -> None:
    """A column of another type is refused by name."""
    with pytest.raises(CopyError, match="column 'g' has type point"):
        _ = _column('g', 'point').kind


# The index-build rule.


@pytest.mark.parametrize(
    ('column', 'expected'),
    [
        (_ID, 4),
        (_column('flag', 'tinyint(1)'), 1),
        (_OPUS_ID, 42),
        (_column('v', 'varchar(10)', charset='utf8mb4', length=10), 42),
        (_column('e', "enum('Y','N')"), 2),
        (_NOTE, 3072),
    ],
    ids=['int-unsigned', 'tinyint-width', 'ascii-varchar', 'utf8-varchar', 'enum', 'text'],
)
def test_key_bytes_follow_the_import(column: Column, expected: int) -> None:
    """Each type is sized by the import's own table."""
    assert key_part_bytes(column) == expected


def test_the_sort_estimate_is_the_imports() -> None:
    """``rows x (key + primary key + 10) x 1.3``."""
    table = _table((_ID, _OPUS_ID), rows=1000)
    assert index_sort_bytes(table, (KeyPart('opus_id'),)) == int(1000 * (42 + 4 + 10) * 1.3)


@pytest.mark.parametrize(
    ('sort_bytes', 'key_count', 'expected'),
    [(10, 1, 1 << 20), (5 << 20, 1, 5 << 20), (1 << 40, 1, 64 << 20), (1 << 40, 8, 16 << 20)],
    ids=['raised-to-setting', 'estimate', 'held-to-share', 'share-divided-by-threads'],
)
def test_the_buffer_is_sized_by_the_imports_rule(
    sort_bytes: int, key_count: int, expected: int
) -> None:
    """The estimate, raised to the setting, within the share over the builds at once."""
    bounds = SortBounds.from_server(1 << 20, 256 << 20, 4)
    assert ddl_buffer_size(bounds, sort_bytes, key_count) == expected


def test_postgresql_gets_the_same_bytes_and_sorting_processes() -> None:
    """The bytes are rounded up to kilobytes, and the leader is one of the processes."""
    assert (maintenance_work_mem_kb((5 << 20) + 1), parallel_maintenance_workers(4)) == (5121, 3)


# The PostgreSQL schema.


def _profile(orders: dict[str, str]) -> TextProfile:
    """Build a profile of ``obs_child`` giving each named column its order."""
    return TextProfile.from_json(
        json.dumps(
            {
                'schema': 's',
                'tables': {
                    'obs_child': {
                        name: {'order': order, 'nullable': False} for name, order in orders.items()
                    }
                },
            }
        )
    )


def _definition(*tables: Table, views: tuple[View, ...] = ()) -> SchemaDefinition:
    """Build a definition of schema ``s`` holding the tables and views."""
    return SchemaDefinition('s', 'utf8mb4', 'utf8mb4_0900_ai_ci', '8.0', tables, views)


def _laid_out(
    table: Table,
    *,
    collation: TextCollation = C_COLLATION,
    profile: TextProfile | None = None,
) -> TableLayout:
    """Lay out one table without the application layout."""
    definition = _definition(table)
    layout = copy_layout(
        definition, roles=None, profile=profile or _profile({}), text_collation=collation
    )
    return layout.table(table.name)


@pytest.mark.parametrize(
    ('column_type_', 'expected'),
    [
        ('tinyint unsigned', 'smallint'),
        ('smallint unsigned', 'smallint'),
        ('mediumint unsigned', 'integer'),
        ('int unsigned', 'integer'),
        ('bigint unsigned', 'bigint'),
        ('int', 'integer'),
    ],
    ids=['tinyint', 'smallint', 'mediumint', 'int', 'bigint', 'signed'],
)
def test_an_integer_takes_the_type_of_its_width(column_type_: str, expected: str) -> None:
    """The type is the column's declared width's, signed, whatever the column holds."""
    column = _column('n', column_type_)
    table = _table((column,), integer_maxima={'n': 5})
    assert _laid_out(table).column('n').type == expected


@pytest.mark.parametrize(
    ('column_type_', 'largest', 'problems'),
    [
        ('smallint unsigned', 32767, []),
        ('smallint unsigned', 32768, ['obs_child.n: needs 32768, past the largest smallint']),
        ('int unsigned', 2**31, ['obs_child.n: needs 2147483648, past the largest integer']),
        ('bigint unsigned', 2**63, ['obs_child.n: needs 9223372036854775808, past the largest']),
        ('int unsigned', None, []),
    ],
    ids=['fits', 'small-past', 'int-past', 'bigint-past', 'empty'],
)
def test_a_value_past_its_integer_type_is_refused(
    column_type_: str, largest: int | None, problems: list[str]
) -> None:
    """An unsigned column's value above the signed type's largest is named, not widened."""
    column = _column('n', column_type_)
    definition = _definition(_table((column,), integer_maxima={'n': largest}))
    layout = copy_layout(definition, roles=None, profile=_profile({}))
    found = integer_problems(definition, layout)
    assert [line[: len(problem)] for line, problem in zip(found, problems, strict=True)] == problems


def test_an_identitys_restart_counts_toward_its_type() -> None:
    """A counter past the signed range is refused even if no row is there yet."""
    column = _column('id', 'int unsigned', auto_increment=True)
    definition = _definition(_table((column,), auto_increment=2**31, integer_maxima={'id': 5}))
    layout = copy_layout(definition, roles=None, profile=_profile({}))
    assert integer_problems(definition, layout) == [
        'obs_child.id: needs 2147483648, past the largest integer (2147483647)'
    ]


@pytest.mark.parametrize(
    ('column', 'expected'),
    [
        (_OPUS_ID, 'varchar(40) COLLATE "C"'),
        (_NOTE, 'text COLLATE "C"'),
        (_column('c', 'char(3)', charset='ascii', length=3), 'varchar(3) COLLATE "C"'),
        (_column('w', 'float'), 'real'),
        (_column('d', 'double'), 'double precision'),
        (_column('at', 'datetime(6)', datetime_precision=6), 'timestamp(6) without time zone'),
        (_column('j', 'json'), 'jsonb'),
        (_column('h', 'binary(32)', length=32), 'bytea'),
        (_column('e', "enum('Y','N')", enum_values=('Y', 'N')), '"s"."obs_child__e"'),
        (_column('m', 'decimal(10,2)'), 'numeric(10,2)'),
    ],
    ids=[
        'varchar',
        'text',
        'char',
        'float',
        'double',
        'datetime',
        'json',
        'binary',
        'enum',
        'decimal',
    ],
)
def test_each_type_has_its_counterpart(column: Column, expected: str) -> None:
    """The type map, column by column."""
    laid_out = _laid_out(_table((_ID, column)))
    assert column_type_clause('s', laid_out.column(column.name)) == expected


def test_every_text_column_takes_the_named_collation() -> None:
    """A linguistic collation replaces ``C`` in each text column's definition."""
    table = _table((_ID, _OPUS_ID, _NOTE))
    laid_out = _laid_out(table, collation=TextCollation('en_US.utf8'))
    statement = create_statements('s', laid_out)[-1]
    assert statement.splitlines()[2:4] == [
        '  "opus_id" varchar(40) COLLATE "en_US.utf8" NOT NULL,',
        '  "note" text COLLATE "en_US.utf8",',
    ]


def test_a_created_collation_is_named_in_the_schema_of_the_copy() -> None:
    """A collation the load creates lives in the copy's schema, and the columns say so."""
    table = _table((_ID, _OPUS_ID))
    collation = TextCollation('ci_ai', icu_locale='und-u-ks-level1', deterministic=False)
    statement = create_statements('s', _laid_out(table, collation=collation))[-1]
    assert statement.splitlines()[2] == '  "opus_id" varchar(40) COLLATE "s"."ci_ai" NOT NULL,'


@pytest.mark.parametrize(
    ('deterministic', 'expected'), [(False, 'false'), (True, 'true')], ids=['non', 'det']
)
def test_a_created_collation_is_icu_of_its_locale(deterministic: bool, expected: str) -> None:
    """The statement names the provider, the locale as a literal, and the determinism."""
    collation = TextCollation('ci', icu_locale="und-u-ks-level1'", deterministic=deterministic)
    assert collation.create_statement('s') == (
        'CREATE COLLATION "s"."ci" (provider = icu, '
        f"locale = 'und-u-ks-level1''', deterministic = {expected})"
    )


def test_a_collation_the_database_has_is_not_created() -> None:
    """Without an ICU locale the name is the database's, unqualified, and nothing is created."""
    collation = TextCollation('en_US.utf8')
    assert (collation.created, collation.reference('s')) == (False, '"en_US.utf8"')
    with pytest.raises(CopyError, match=r"'en_US\.utf8' is not one the load creates"):
        collation.create_statement('s')


@pytest.mark.parametrize(
    ('fields', 'message'),
    [
        ({'deterministic': False}, 'nondeterministic collation is one the load creates'),
        ({'icu_locale': ' '}, 'ICU locale of the collation to create is empty'),
    ],
    ids=['nondeterministic-without-locale', 'empty-locale'],
)
def test_a_collation_no_load_can_give_is_refused(fields: dict[str, Any], message: str) -> None:
    """Only a created collation can be nondeterministic, and it needs a locale."""
    with pytest.raises(CopyError, match=message):
        TextCollation('ci', **fields)


def test_a_table_is_created_with_its_primary_key_alone() -> None:
    """Enum types first, then the table with identity, defaults and no autovacuum."""
    display = _column('display', "enum('Y','N')", enum_values=('Y', 'N'), default='Y')
    ident = _column('id', 'int unsigned', auto_increment=True)
    table = _table((ident, display), keys=(Key('display', False, (KeyPart('display'),)),))
    assert create_statements('s', _laid_out(table), autovacuum=False) == [
        'CREATE TYPE "s"."obs_child__display" AS ENUM (\'Y\', \'N\')',
        'CREATE TABLE "s"."obs_child" (\n'
        '  "id" integer GENERATED BY DEFAULT AS IDENTITY '
        '(SEQUENCE NAME "s"."obs_child__id__seq") NOT NULL,\n'
        '  "display" "s"."obs_child__display" DEFAULT \'Y\' NOT NULL,\n'
        '  CONSTRAINT "obs_child__pkey" PRIMARY KEY ("id")\n'
        ') WITH (autovacuum_enabled = false)',
    ]


def test_only_a_nullable_key_part_puts_nulls_first() -> None:
    """MySQL's NULL order is declared where NULLs can be; elsewhere the default stays."""
    key = Key('opus_id', False, (KeyPart('opus_id'), KeyPart('note', descending=True)))
    laid_out = _laid_out(_table((_ID, _OPUS_ID, _NOTE), keys=(key,)))
    assert index_statement('s', laid_out.name, laid_out.indexes[0]) == (
        'CREATE INDEX "obs_child__opus_id__note__idx" ON "s"."obs_child" '
        '("opus_id" ASC, "note" DESC NULLS LAST)'
    )


def test_a_prefix_part_indexes_the_leading_characters() -> None:
    """A prefix key part becomes ``left()``."""
    key = Key('note', True, (KeyPart('note', prefix=20),))
    laid_out = _laid_out(_table((_ID, _NOTE), keys=(key,)))
    assert index_statement('s', laid_out.name, laid_out.indexes[0]) == (
        'CREATE UNIQUE INDEX "obs_child__note__key" ON "s"."obs_child" '
        '((left("note", 20)) ASC NULLS FIRST)'
    )


def test_an_upper_twin_is_a_plain_index_on_upper() -> None:
    """The twin is named apart, sorts by ``upper()``, and does not enforce uniqueness."""
    key = Key('opus_id', True, (KeyPart('opus_id'), KeyPart('id')))
    profile = _profile({'id': 'not_text', 'opus_id': 'upper'})
    laid_out = _laid_out(_table((_ID, _OPUS_ID), keys=(key,)), profile=profile)
    assert index_statement('s', laid_out.name, laid_out.upper_twins[0]) == (
        'CREATE INDEX "obs_child__opus_id__id__key__upper" ON "s"."obs_child" '
        '((upper("opus_id")) ASC, "id" ASC)'
    )


def test_the_profile_picks_the_columns_that_get_a_twin() -> None:
    """Only a column the profile sorts by ``upper()`` is twinned, however a key spells it."""
    profile = _profile({'id': 'not_text', 'opus_id': 'upper'})
    key = Key('k', False, (KeyPart('OPUS_ID'), KeyPart('id')))
    table = _table((_ID, _OPUS_ID), keys=(key,))
    assert profile_upper_columns(profile, table) == frozenset({'opus_id'})
    twin = _laid_out(table, profile=profile).upper_twins[0]
    assert [(part.column, part.upper) for part in twin.parts] == [('opus_id', True), ('id', False)]


def test_a_primary_key_on_an_upper_column_gets_a_twin_first() -> None:
    """The primary key is twinned like any other key, and its twin comes first."""
    profile = _profile({'id': 'not_text', 'opus_id': 'upper'})
    secondary = Key('k', False, (KeyPart('opus_id'),))
    plain = Key('j', False, (KeyPart('id'),))
    table = _table((_OPUS_ID, _ID), keys=(plain, secondary))
    laid_out = _laid_out(table, profile=profile)
    labels = index_labels(_definition(table))
    assert [labels[twin.name] for twin in laid_out.upper_twins] == [('PRIMARY', True), ('k', True)]
    assert index_statement('s', laid_out.name, laid_out.upper_twins[0]) == (
        'CREATE INDEX "obs_child__pkey__upper" ON "s"."obs_child" ((upper("opus_id")) ASC)'
    )


def test_each_index_is_labeled_by_its_mysql_key() -> None:
    """The primary key's index is ``PRIMARY``, each other index its key's name."""
    keys = (Key('by_note', True, (KeyPart('note', prefix=20),)), Key('k', False, (KeyPart('id'),)))
    table = _table((_ID, _NOTE), keys=keys)
    laid_out = _laid_out(table)
    labels = index_labels(_definition(table))
    assert [labels[name] for name in (laid_out.primary_key_name, laid_out.indexes[0].name)] == [
        ('PRIMARY', False),
        ('by_note', False),
    ]
    assert labels[laid_out.indexes[1].name] == ('k', False)


def test_foreign_keys_are_added_unchecked() -> None:
    """They are added NOT VALID, as MySQL adds them with checks off, and validated later."""
    table = _table(
        (_ID,), foreign_keys=(ForeignKey('fk', ('id',), 'parent', ('id',), 'CASCADE', 'RESTRICT'),)
    )
    assert foreign_keys_statement('s', _laid_out(table), validated=False) == (
        'ALTER TABLE "s"."obs_child" ADD CONSTRAINT "obs_child__id__fkey" FOREIGN KEY ("id") '
        'REFERENCES "s"."parent" ("id") ON UPDATE CASCADE ON DELETE RESTRICT NOT VALID'
    )


@pytest.mark.parametrize(
    ('select', 'columns'),
    [
        ('select `s`.`t`.`a``b` AS `a``b`,`s`.`t`.`c` AS `c` from `s`.`t`', ('a`b', 'c')),
        ('select `t`.`a` AS `a` from `s`.`t`', ('a',)),
        ('SELECT `a` AS `a` FROM `t`', ('a',)),
    ],
    ids=['schema-qualified', 'table-qualified', 'bare'],
)
def test_a_view_of_plain_columns_is_its_tables_columns(
    select: str, columns: tuple[str, ...]
) -> None:
    """Each spelling MySQL prints is the same description: a table and its columns."""
    view = described_view(View('v', (), select, True, '', ()), 's')
    assert (view.table, view.columns, view.security_invoker) == ('t', columns, True)


def test_a_view_is_created_over_its_tables_columns() -> None:
    """Every column is qualified by the schema and the table, under its own name."""
    view = View('v', (), 'select `t`.`a``b` AS `a``b` from `t`', True, '', ('t',))
    laid_out = copy_layout(
        _definition(_table((_column('a`b', 'int'),), name='t'), views=(view,)),
        roles=None,
        profile=_profile({}),
    )
    assert view_statement('s', laid_out.views[0]) == (
        'CREATE VIEW "s"."v" WITH (security_invoker = true) AS '
        'select "s"."t"."a`b" AS "a`b" from "s"."t"'
    )


@pytest.mark.parametrize(
    ('select', 'found'),
    [
        ('select `t`.`a` AS `x` from `t`', 't.a renamed x'),
        ("select 'a' AS `x` from `t`", 'a name expected'),
        ('select `u`.`a` AS `a` from `t`', 'u.a is not a column of t'),
        ('select `t`.`a` AS `a` from `t` join `u`', 'join after the table'),
        ('select `t`.`a` AS `a` from `t` where `t`.`a` = 1', 'where after the table'),
        ('select upper(`t`.`a`) AS `a` from `t`', 'a name expected'),
        ('select `t`.`a` from `t`', 'AS expected'),
        ('select `o`.`t`.`a` AS `a` from `o`.`t`', 'o.t is not a table of schema s'),
    ],
    ids=[
        'renamed',
        'literal',
        'other-table',
        'join',
        'where',
        'expression',
        'no-alias',
        'other-schema',
    ],
)
def test_a_view_of_anything_else_is_refused(select: str, found: str) -> None:
    """Only plain columns of one table under their own names mean the same on both."""
    with pytest.raises(CopyError, match=f'view v: its SELECT is not plain columns.*\\({found}\\)'):
        described_view(View('v', (), select, True, '', ()), 's')


def test_an_identity_restarts_past_its_counter_and_its_ids() -> None:
    """MySQL's next value, or the largest id plus one if that is larger."""
    column = _column('id', 'int unsigned', auto_increment=True)
    table = _table((column,), auto_increment=10, integer_maxima={'id': 20})
    assert restart_statement('s', _laid_out(table), restart_value(table)) == (
        'ALTER TABLE "s"."obs_child" ALTER COLUMN "id" RESTART WITH 21'
    )


# The MySQL reload.


def test_load_data_unhexes_a_binary_column() -> None:
    """A binary field goes through a variable and UNHEX; the others load directly."""
    table = _table((_ID, _column('h', 'binary(32)', length=32)))
    assert load_data_statement('r', table) == (
        'LOAD DATA LOCAL INFILE %s INTO TABLE `r`.`obs_child` CHARACTER SET utf8mb4 '
        "FIELDS TERMINATED BY '\\t' ESCAPED BY '\\\\' LINES TERMINATED BY '\\n' "
        '(`id`, @binary_1) SET `h` = UNHEX(SUBSTRING(@binary_1, 3))'
    )


def test_key_clauses_come_from_the_tables_own_definition() -> None:
    """Each key's clause is found by its name."""
    table = _table(
        (_ID, _OPUS_ID),
        keys=(Key('opus_id', True, (KeyPart('opus_id'),)),),
        create_statement='CREATE TABLE `t` (\n  `id` int,\n  PRIMARY KEY (`id`),\n'
        '  UNIQUE KEY `opus_id` (`opus_id`)\n) ENGINE=InnoDB',
    )
    assert key_clauses(table) == {'opus_id': 'UNIQUE KEY `opus_id` (`opus_id`)'}


def test_key_clauses_refuse_a_disagreeing_catalog() -> None:
    """A key the catalog lists but the definition lacks stops the load."""
    table = _table(
        (_ID,),
        keys=(Key('gone', False, (KeyPart('id'),)),),
        create_statement='CREATE TABLE `t` (\n  `id` int,\n  PRIMARY KEY (`id`)\n)',
    )
    with pytest.raises(CopyError, match='list different keys'):
        key_clauses(table)


def test_every_key_of_a_table_is_added_in_one_statement() -> None:
    """One ALTER adds every key, sized by its largest sort over the keys it builds."""
    table = _table(
        (_ID, _OPUS_ID),
        keys=(Key('opus_id', True, (KeyPart('opus_id'),)), Key('both', False, (KeyPart('id'),))),
        create_statement='CREATE TABLE `t` (\n  `id` int,\n  PRIMARY KEY (`id`),\n'
        '  UNIQUE KEY `opus_id` (`opus_id`),\n  KEY `both` (`id`)\n) ENGINE=InnoDB',
        rows=10_000_000,
    )
    bounds = SortBounds(current=1 << 20, share=1 << 30, threads=4)
    build = KeysStatement.for_table(table, bounds)
    assert (build.statement('r', table), build.sort_bytes, build.buffer_bytes) == (
        'ALTER TABLE `r`.`obs_child` ADD UNIQUE KEY `opus_id` (`opus_id`), ADD KEY `both` (`id`)',
        int(10_000_000 * (42 + 4 + 10) * 1.3),
        (1 << 30) // 2,
    )


@pytest.mark.parametrize(
    ('ended', 'expected'),
    [
        ([2, 1, 3, 0, -1], 3),
        ([1, 0, -1], 1),
        ([1, 0, 1, 0, -1], 1),
        ([-1], 0),
    ],
    ids=['three', 'one', 'unique-spools', 'serial'],
)
def test_the_workers_a_build_launched_are_counted(ended: list[int], expected: int) -> None:
    """Each participant's sort is numbered from 0, the leader's among them; its merge is -1.

    A B-tree build's leader sorts as a participant even with
    ``parallel_leader_participation`` off, so the count is always one less than the
    participants.
    """
    messages = ['begin index sort: unique = f, workMem = 1024, randomAccess = f']
    messages += [
        f'{"parallel " if worker >= 0 else ""}external sort of worker {worker} ended, '
        '10 disk blocks used'
        for worker in ended
    ]
    assert launched_workers(messages) == expected


class _WalServer:
    """A connection whose WAL insert position takes the given values in turn."""

    def __init__(self, positions: list[int]) -> None:
        self.positions = iter(positions)
        self.row: tuple[Any, ...] = ()

    def execute(self, query: str, params: list[str] | None = None) -> _WalServer:
        position = next(self.positions)
        text = f'{position >> 32:X}/{position & 0xFFFFFFFF:X}'
        if params is None:
            self.row = (text,)
        else:
            high, low = params[0].split('/')
            self.row = (text, position - (int(high, 16) << 32 | int(low, 16)))
        return self

    def fetchone(self) -> tuple[Any, ...]:
        return self.row


def test_the_wal_is_counted_under_each_phase_from_the_last_count() -> None:
    """A phase counted twice adds up; the total is every phase's."""
    meter = WalMeter.start(cast('Any', _WalServer([100, 150, (1 << 32) + 10, (1 << 32) + 40])))
    for phase in ('rows', 'indexes', 'indexes'):
        meter.count(phase)
    assert meter.phases == {'rows': 50, 'indexes': (1 << 32) - 110}
    assert meter.total == (1 << 32) - 60


def test_the_wal_is_counted_only_under_a_load_phase() -> None:
    """A phase the timings do not know is refused before the server is asked."""
    meter = WalMeter.start(cast('Any', _WalServer([0])))
    with pytest.raises(ValueError, match="unknown load phase 'loading'"):
        meter.count('loading')


def test_the_reload_schema_name_must_fit() -> None:
    """MySQL refuses a schema name past 64 characters."""
    with pytest.raises(CopyError, match='longer than 64'):
        reload_schema('s' * 60)


# The text profile.


@pytest.mark.parametrize(
    ('values', 'distinct', 'distinct_bytes', 'distinct_upper', 'collation', 'expected'),
    [
        (['A_1', 'B'], 2, 2, 2, 'ascii_general_ci', ColumnOrder.BYTES),
        (['vgiss_6210', 'vg_2810'], 2, 2, 2, 'ascii_general_ci', ColumnOrder.UPPER),
        (['ab', 'aZ'], 2, 2, 2, 'ascii_general_ci', ColumnOrder.UPPER),
        (['a', 'b'], 2, 3, 2, 'ascii_general_ci', ColumnOrder.UPPER),
        (['a', 'b'], 2, 3, 3, 'ascii_general_ci', ColumnOrder.DIFFERS),
        (['obs__saturn', 'obs_name'], 2, 2, 2, 'utf8mb4_0900_ai_ci', ColumnOrder.BYTES),
        (['_x', 'a'], 2, 2, 2, 'utf8mb4_0900_ai_ci', ColumnOrder.BYTES),
        (['b', 'a'], 2, 2, 2, 'utf8mb4_0900_ai_ci', ColumnOrder.DIFFERS),
        ([], 0, 0, 0, 'ascii_general_ci', ColumnOrder.UNMEASURED),
    ],
    ids=[
        'bytes-rise',
        'upper-fixes-underscore',
        'upper-fixes-case',
        'case-tie-upper',
        'tie-not-upper',
        'utf8-rise',
        'utf8-punct-first',
        'utf8-falls',
        'no-values',
    ],
)
def test_a_columns_order_class_is_measured(
    values: list[str],
    distinct: int,
    distinct_bytes: int,
    distinct_upper: int,
    collation: str,
    expected: ColumnOrder,
) -> None:
    """Bytes must rise in MySQL's order with no tie; else upper() for ascii_general_ci."""
    check = OrderCheck(
        distinct=distinct, distinct_bytes=distinct_bytes, distinct_upper_bytes=distinct_upper
    )
    check.add_in_order(values, 1024)
    assert check.order(collation) is expected


@pytest.mark.parametrize(
    ('column', 'expected'),
    [
        (_column('e', "enum('b','a')", enum_values=('b', 'a')), ColumnOrder.ENUM),
        (_column('j', 'json'), ColumnOrder.DIFFERS),
        (_ID, ColumnOrder.NOT_TEXT),
    ],
    ids=['enum', 'json', 'integer'],
)
def test_a_column_that_is_not_text_has_a_fixed_class(column: Column, expected: ColumnOrder) -> None:
    """An enum has its own class; JSON's order differs; numbers sort alike."""
    assert fixed_order(column) is expected


def test_values_sharing_mysqls_sort_length_are_a_tie() -> None:
    """MySQL sorts only by the first ``max_sort_length`` bytes, so their order is not known."""
    check = OrderCheck(distinct=2, distinct_bytes=2, distinct_upper_bytes=2)
    check.add_in_order(['aaaa1', 'aaaa2'], 4)
    assert check.order('ascii_general_ci') is ColumnOrder.DIFFERS


def test_character_classes_record_what_explains_an_order() -> None:
    """Letters of each case, the characters between Z and a, trailing spaces, non-ASCII."""
    classes = ValueClasses()
    for value in ['co-iss_w1', 'Müller ']:
        classes.add(value)
    assert dataclasses.astuple(classes) == (True, True, True, True, True, ' -_', 9)


@pytest.mark.parametrize(
    ('values', 'expected'),
    [
        (['COISS_2001'], 'bytes'),
        (['coiss_2001'], 'upper'),
        (['abc', 'ABC'], 'upper'),
        (['ab '], 'upper'),
    ],
    ids=['upper-only', 'lower-and-underscore', 'both-cases', 'trailing-space'],
)
def test_the_character_class_criterion(values: list[str], expected: str) -> None:
    """The plan's conservative criterion, recorded beside the measured class."""
    classes = ValueClasses()
    for value in values:
        classes.add(value)
    assert class_rule(_OPUS_ID, classes) == expected


def test_folding_ignores_case_accents_and_pad_space() -> None:
    """Accents and case fold away; trailing spaces only under PAD SPACE."""
    assert (fold('Müller ', pad_space=True), fold('Müller ', pad_space=False)) == (
        'muller',
        'muller ',
    )


def test_file_facts_count_case_only_duplicates_of_a_unique_key(tmp_path: Path) -> None:
    """Two values of a unique text key that differ only by case are counted once as a group."""
    table = _table((_ID, _NOTE), keys=(Key('note', True, (KeyPart('note'),)),), name='obs_child')
    path = rows_file(tmp_path, table.name)
    path.parent.mkdir()
    path.write_text('1\tMüller\n2\tmuller\n3\t\\N\n4\tother\n', encoding='utf-8')
    _, duplicates = file_facts(tmp_path, table)
    assert duplicates == [
        {'key': 'note', 'columns': ['note'], 'case_or_accent_only_duplicates': 1},
    ]


# Timings, sizes and results.


def test_timings_become_metrics_by_table_phase_and_total() -> None:
    """Each step, each table's phases (index builds summed), each phase, and the total."""
    timings = LoadTimings()
    timings.add('t', 'indexes', 2.0, 'index.k')
    timings.add('t', 'indexes', 0.5, 'index.j')
    timings.add('t', 'rows', 1.0)
    assert timings.metrics() == {
        'brand_load.table.t.index.k_s': 2.0,
        'brand_load.table.t.index.j_s': 0.5,
        'brand_load.table.t.indexes_s': 2.5,
        'brand_load.table.t.rows_s': 1.0,
        'brand_load.phase.indexes_s': 2.5,
        'brand_load.phase.rows_s': 1.0,
        'brand_load.total_s': 3.5,
    }


def test_an_unknown_phase_is_refused() -> None:
    """A step must belong to a known phase."""
    with pytest.raises(ValueError, match="unknown load phase 'warmup'"):
        LoadTimings().add('t', 'warmup', 1.0)


def test_sizes_become_metrics_with_schema_totals() -> None:
    """Per table, per index, and the schema's sums."""
    sizes = {
        'a': TableSize(rows=2, data_bytes=10, index_bytes=4, indexes={'PRIMARY': 4}),
        'b': TableSize(rows=1, data_bytes=5, index_bytes=0, toast_bytes=3, upper_index_bytes=1),
    }
    metrics = size_metrics(sizes)
    assert (
        metrics['brand_load.size.table.a.index.PRIMARY_bytes'],
        metrics['brand_load.size.schema.data_bytes'],
        metrics['brand_load.size.schema.toast_bytes'],
        metrics['brand_load.size.schema.upper_index_bytes'],
    ) == (4, 15, 3, 1)


def test_sizes_print_a_total_line() -> None:
    """The last line sums every table."""
    sizes = {'a': TableSize(rows=2, data_bytes=10, index_bytes=4)}
    assert format_sizes(sizes).splitlines()[-1].split() == ['total', '2', '10', '4', '0', '0']


def test_a_postgresql_load_gets_its_own_result_file() -> None:
    """The brand is part of the label, so the two servers' runs go to two files."""
    label = ['--scale', 'test', '--side', 'before', '--pr', 'PR-9', '--session', 'copy']
    args = _cli._parse_arguments(
        ['load-postgresql', '--dir', 'copy', *label, '--date', '2026-12-16']
    )
    assert _cli._label(args, 'postgresql').file_name == (
        '2026-12-16_PR-9_before_test_postgresql_copy.json'
    )
