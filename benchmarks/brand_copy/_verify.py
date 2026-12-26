"""Prove a copy exact: the same rows, NULLs and values on the source, the reload and PostgreSQL.

Every table is streamed from each server and reduced by one piece of code
(`benchmarks.brand_copy._values.TableDigest`) to its row count, a checksum of its rows,
and per column a NULL count and a checksum of its canonical values. Each server is asked
for its values in a form that holds every bit: a ``float`` widened to a double on
either server, JSON as text, an enum as its label. On MySQL the reload is also compared
with the source row by row on the server itself (`mysql_bitwise`), text and enums as
binary, so a value the driver's text could not tell apart would still be caught. That
comparison does not pass through the driver that wrote the dump, and the reload and
PostgreSQL are loaded from the same files, so a value the dump's text misrepresents is
caught there even where the driver would read it alike on every copy. Each copy's
structure is checked too: every key, unique key, foreign key and view the load makes must
exist on it under the name the load gives it (`mysql_structure_problems`,
`postgres_structure_problems`), and every PostgreSQL text column must have the collation
its load recorded, as the catalog defines it (`collation_problems`); in the application
layout, the collation of its class, and every date-and-time column ``timestamptz``
(`application_layout_problems`).

Nothing here compares text under the copy's collation: every value is digested from its
bytes and every row is matched by its primary key on MySQL alone, so the checks mean the
same under a nondeterministic collation as under ``C``.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from benchmarks.bench_server import query, quote_identifier
from benchmarks.brand_copy._definition import UTC_SESSION
from benchmarks.brand_copy._dump import stream_rows
from benchmarks.brand_copy._pg_layout import copy_layout
from benchmarks.brand_copy._pg_types import COLLATION_COLUMNS, collation_definition
from benchmarks.brand_copy._values import TableDigest
from opus_import.importdb.pg_layout.column_types import (
    ICU_LEVEL1_COLLATION,
    ICU_LEVEL1_LOCALE,
    ColumnClass,
)
from opus_import.importdb.pg_layout.names import qualified
from opus_import.importdb.pg_layout.names import quote_identifier as pg_quote

if TYPE_CHECKING:
    from benchmarks.bench_server import MysqlServer
    from benchmarks.brand_copy._definition import Column, SchemaDefinition, Table
    from benchmarks.brand_copy._layout import ApplicationLayout
    from benchmarks.brand_copy._text_profile import TextProfile
    from benchmarks.pg_server import PostgresServer

#: The rows a PostgreSQL cursor fetches at a time.
PG_FETCH_ROWS = 10_000

#: The B-tree access method, of every index and twin the application layout builds.
BTREE = 'btree'


def _digest_rows(table: Table, rows: Any) -> TableDigest:
    """Reduce a table's streamed rows to its digest."""
    digest = TableDigest(kinds=tuple(column.kind for column in table.columns))
    for row in rows:
        digest.add(row)
    return digest


def digest_mysql(
    server: MysqlServer, schema: str, definition: SchemaDefinition
) -> dict[str, TableDigest]:
    """Digest every table of the definition as a MySQL schema holds it.

    Parameters:
        server: The owned MySQL server, running.
        schema: The schema read: the source or the reload.
        definition: The dump's definition, which names the tables and columns.

    Returns:
        Each table's digest.
    """
    with contextlib.closing(server.connect()) as connection:
        query(connection, UTC_SESSION)
        return {
            table.name: _digest_rows(table, stream_rows(connection, schema, table))
            for table in definition.tables
        }


def postgres_select_expression(column: Column, *, mult_id: bool = False) -> str:
    """Return how a column is read from PostgreSQL so that every bit arrives.

    Parameters:
        column: The column.
        mult_id: Whether the application layout converted the text column to an integer
            (`ColumnClass.MULT_ID`), which is read back as its decimal digits, the text
            the source holds.

    Returns:
        A ``real`` widened to ``float8``, which prints every bit of it; JSON and enum
        columns, and a converted mult field's column, as text; every other column as it
        is.
    """
    name = pg_quote(column.name)
    if mult_id:
        return f'{name}::text'
    if column.kind == 'float':
        return f'{name}::float8'
    if column.kind in ('json', 'enum'):
        return f'{name}::text'
    return name


def digest_postgresql(
    server: PostgresServer,
    database: str,
    definition: SchemaDefinition,
    layout: ApplicationLayout | None = None,
) -> dict[str, TableDigest]:
    """Digest every table of the definition as PostgreSQL holds it.

    Parameters:
        server: The owned PostgreSQL server, running.
        database: The copy's database.
        definition: The dump's definition.
        layout: The application layout the copy was loaded in, or None.

    Returns:
        Each table's digest.
    """
    digests = {}
    with server.connect(database) as connection:
        for table in definition.tables:
            columns = ', '.join(
                postgres_select_expression(
                    column,
                    mult_id=layout is not None
                    and layout.column_class(table, column) is ColumnClass.MULT_ID,
                )
                for column in table.columns
            )
            statement = f'SELECT {columns} FROM {qualified(definition.schema, table.name)}'  # nosec B608 - quoted identifiers
            with connection.transaction(), connection.cursor(name='brand_copy_verify') as cursor:
                cursor.itersize = PG_FETCH_ROWS
                cursor.execute(statement)
                digests[table.name] = _digest_rows(table, cursor)
    return digests


def _equal_expression(column: Column) -> str:
    """Return the test that a source row's value and the reload's are the same bits."""
    name = quote_identifier(column.name)
    if column.kind in ('text', 'enum'):
        return f'CAST(`s`.{name} AS BINARY) <=> CAST(`r`.{name} AS BINARY)'
    return f'`s`.{name} <=> `r`.{name}'


def mysql_bitwise(server: MysqlServer, definition: SchemaDefinition, reload: str) -> list[str]:
    """Compare the reload with the source row by row on the MySQL server.

    Each reload row is matched to the source row of the same primary key, and each value
    is compared with ``<=>``, text and enums as binary.

    Parameters:
        server: The owned MySQL server, running.
        definition: The dump's definition; its schema is the source.
        reload: The reload schema.

    Returns:
        One line per table whose rows did not all match, or per column holding a value
        that differs; empty when the reload is the source.
    """
    problems = []
    with contextlib.closing(server.connect()) as connection:
        for table in definition.tables:
            join = ' AND '.join(
                f'`s`.{quote_identifier(name)} = `r`.{quote_identifier(name)}'
                for name in table.primary_key
            )
            sums = ', '.join(f'SUM(NOT ({_equal_expression(column)}))' for column in table.columns)
            source = f'{quote_identifier(definition.schema)}.{quote_identifier(table.name)}'
            target = f'{quote_identifier(reload)}.{quote_identifier(table.name)}'
            row = query(
                connection,
                f'SELECT COUNT(*), {sums} FROM {source} AS `s` JOIN {target} AS `r` ON {join}',  # nosec B608 - quoted identifiers
            )[0]
            if int(row[0]) != table.rows:
                problems.append(
                    f'{table.name}: {row[0]} rows match by primary key, not {table.rows}'
                )
            for column, differing in zip(table.columns, row[1:], strict=True):
                if differing is not None and int(differing) > 0:
                    problems.append(
                        f'{table.name}.{column.name}: {int(differing)} values differ on the server'
                    )
    return problems


def _missing(copy: str, kind: str, expected: set[str], found: set[str]) -> list[str]:
    """Name each expected object a copy lacks, in name order."""
    return [f'{copy}: no {kind} {name}' for name in sorted(expected - found)]


def mysql_structure_problems(
    server: MysqlServer, definition: SchemaDefinition, schema: str
) -> list[str]:
    """Check that a MySQL copy has every key, unique key, foreign key and view of the dump.

    Parameters:
        server: The owned MySQL server, running.
        definition: The dump's definition.
        schema: The copy's schema, which holds them under their MySQL names.

    Returns:
        One line per object missing, or per unique key that is not unique, naming the
        copy (``reload``), the table and the object.
    """
    with contextlib.closing(server.connect()) as connection:
        indexes = {
            f'{table}.{index}': int(non_unique) == 0
            for table, index, non_unique in query(
                connection,
                'SELECT TABLE_NAME, INDEX_NAME, MIN(NON_UNIQUE) FROM information_schema.STATISTICS '
                'WHERE TABLE_SCHEMA = %s GROUP BY TABLE_NAME, INDEX_NAME',
                [schema],
            )
        }
        foreign = {
            str(row[0])
            for row in query(
                connection,
                'SELECT CONSTRAINT_NAME FROM information_schema.REFERENTIAL_CONSTRAINTS '
                'WHERE CONSTRAINT_SCHEMA = %s',
                [schema],
            )
        }
        views = {
            str(row[0])
            for row in query(
                connection,
                'SELECT TABLE_NAME FROM information_schema.VIEWS WHERE TABLE_SCHEMA = %s',
                [schema],
            )
        }
    unique = {f'{table.name}.PRIMARY' for table in definition.tables}
    unique |= {f'{t.name}.{key.name}' for t in definition.tables for key in t.keys if key.unique}
    keys = {f'{t.name}.{key.name}' for t in definition.tables for key in t.keys} | unique
    problems = _missing('reload', 'key', keys, set(indexes))
    problems += [
        f'reload: key {name} is not unique'
        for name in sorted(unique)
        if name in indexes and not indexes[name]
    ]
    problems += _missing(
        'reload',
        'foreign key',
        {fk.name for table in definition.tables for fk in table.foreign_keys},
        foreign,
    )
    problems += _missing('reload', 'view', {view.name for view in definition.views}, views)
    return problems


@dataclass(frozen=True)
class IndexShape:
    """What the catalog says an index is built as.

    Attributes:
        method: Its access method, such as ``btree``.
        keys: What each key column indexes, as ``pg_get_indexdef`` prints it, in order.
    """

    method: str
    keys: tuple[str, ...]


def key_text(expression: str) -> str:
    """Return a key expression in the form both the load's text and the catalog's reduce to.

    The catalog prints a key with its own quoting and spacing, ``left`` quoted as a
    keyword, ``substring`` in capitals, and a ``varchar`` column cast to ``text`` where a
    function takes text; none of that changes what is indexed.

    Parameters:
        expression: A key expression, as the layout writes it
            (`opus_import.importdb.pg_layout.layout.IndexPart.expression`) or as
            ``pg_get_indexdef`` prints it.

    Returns:
        It in lower case, without double quotes, ``::text`` casts or white space.
    """
    return ''.join(expression.replace('"', '').replace('::text', '').lower().split())


def index_definition_problems(
    expected: dict[str, tuple[str, ...]], found: dict[str, IndexShape]
) -> list[str]:
    """Check that each index found is a B-tree on the key expressions its load built.

    Parameters:
        expected: Each index's key expressions in order
            (`opus_import.importdb.pg_layout.layout.IndexPart.expression`), by name.
        found: Each index the catalog holds, by name; one not found is left to the check
            of missing indexes.

    Returns:
        One line per index of another method, or whose key differs at any position,
        naming the index and both keys.
    """
    problems = []
    for name, keys in sorted(expected.items()):
        shape = found.get(name)
        if shape is None:
            continue
        if shape.method != BTREE:
            problems.append(f'postgresql: index {name} is a {shape.method} index, not {BTREE}')
        if [key_text(key) for key in shape.keys] != [key_text(key) for key in keys]:
            problems.append(
                f'postgresql: index {name} indexes ({", ".join(shape.keys)}), '
                f'not ({", ".join(keys)})'
            )
    return problems


def postgres_structure_problems(
    server: PostgresServer,
    database: str,
    definition: SchemaDefinition,
    profile: TextProfile,
    layout: ApplicationLayout | None = None,
) -> list[str]:
    """Check that the PostgreSQL copy has every index, constraint and view the load makes.

    The layout the load gave the dump (`benchmarks.brand_copy._pg_layout.copy_layout`)
    names every object: each of its indexes must exist under its name, a unique one
    unique; each ``upper()`` twin must exist as a B-tree indexing, at each position, what
    the layout gives that position (`index_definition_problems`); each foreign key must
    be a validated constraint of its own table, by the table's name and its own, since
    PostgreSQL names a constraint within its table and two tables' generated names can
    be one; each view must exist; every index must be valid.

    Parameters:
        server: The owned PostgreSQL server, running.
        database: The copy's database.
        definition: The dump's definition; its schema names the copy's schema.
        profile: The text profile the copy was loaded with.
        layout: The application layout the copy was loaded in, or None.

    Returns:
        One line per problem, naming the copy (``postgresql``) and the object, a foreign
        key as ``table.name``.
    """
    schema = definition.schema
    with server.connect(database) as connection:
        found_indexes = connection.execute(
            'SELECT c.relname, x.indisunique, x.indisvalid, am.amname, '
            'array(SELECT pg_get_indexdef(x.indexrelid, k, true) '
            'FROM generate_series(1, x.indnkeyatts) AS k ORDER BY k) FROM pg_index x '
            'JOIN pg_class c ON c.oid = x.indexrelid JOIN pg_am am ON am.oid = c.relam '
            'JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s',
            [schema],
        ).fetchall()
        foreign = {
            f'{table}.{name}': bool(validated)
            for table, name, validated in connection.execute(
                'SELECT c.relname, co.conname, co.convalidated FROM pg_constraint co '
                'JOIN pg_class c ON c.oid = co.conrelid '
                "JOIN pg_namespace n ON n.oid = co.connamespace WHERE co.contype = 'f' "
                'AND n.nspname = %s',
                [schema],
            ).fetchall()
        }
        views = {
            str(row[0])
            for row in connection.execute(
                'SELECT viewname FROM pg_views WHERE schemaname = %s', [schema]
            ).fetchall()
        }
    indexes = {str(row[0]): (bool(row[1]), bool(row[2])) for row in found_indexes}
    shapes = {
        str(row[0]): IndexShape(str(row[3]), tuple(str(key) for key in row[4]))
        for row in found_indexes
    }
    unique: set[str] = set()
    plain: set[str] = set()
    twins: dict[str, tuple[str, ...]] = {}
    laid_out = copy_layout(
        definition, roles=None if layout is None else layout.search_roles(), profile=profile
    )
    for table in laid_out.tables:
        unique.add(table.primary_key_name)
        for index in table.indexes:
            (unique if index.unique else plain).add(index.name)
        for twin in table.upper_twins:
            twins[twin.name] = tuple(part.expression() for part in twin.parts)
    plain |= set(twins)
    problems = _missing('postgresql', 'index', unique | plain, set(indexes))
    problems += index_definition_problems(twins, shapes)
    problems += [
        f'postgresql: index {name} is not unique'
        for name in sorted(unique)
        if name in indexes and not indexes[name][0]
    ]
    problems += [
        f'postgresql: index {name} is not valid' for name in sorted(indexes) if not indexes[name][1]
    ]
    expected_foreign = {
        f'{table.name}.{foreign.name}'
        for table in laid_out.tables
        for foreign in table.foreign_keys
    }
    problems += _missing('postgresql', 'foreign key', expected_foreign, set(foreign))
    problems += [
        f'postgresql: foreign key {name} is not validated'
        for name in sorted(expected_foreign)
        if name in foreign and not foreign[name]
    ]
    problems += _missing('postgresql', 'view', {view.name for view in definition.views}, views)
    return problems


def postgres_text_collations(
    server: PostgresServer, database: str, definition: SchemaDefinition
) -> list[dict[str, Any]]:
    """Return the collations the PostgreSQL copy's text columns have, as the catalog defines them.

    Parameters:
        server: The owned PostgreSQL server, running.
        database: The copy's database.
        definition: The dump's definition; its schema names the copy's schema.

    Returns:
        The definition (`collation_definition`) of each distinct collation of the base
        tables' columns that have one, in order of schema and name.
    """
    with server.connect(database) as connection:
        rows = connection.execute(
            f'SELECT DISTINCT {COLLATION_COLUMNS} FROM pg_attribute a '  # nosec B608 - fixed columns
            'JOIN pg_class c ON c.oid = a.attrelid '
            'JOIN pg_namespace n ON n.oid = c.relnamespace '
            'JOIN pg_collation co ON co.oid = a.attcollation '
            'JOIN pg_namespace cn ON cn.oid = co.collnamespace '
            "WHERE n.nspname = %s AND c.relkind = 'r' AND a.attnum > 0 "
            'AND NOT a.attisdropped ORDER BY 1, 2',
            [definition.schema],
        ).fetchall()
    return [collation_definition(row) for row in rows]


def collation_problems(found: list[dict[str, Any]], record: dict[str, Any] | None) -> list[str]:
    """Check the text columns' collations against the one the PostgreSQL load recorded.

    Parameters:
        found: The definitions of the collations the text columns have
            (`postgres_text_collations`).
        record: The load's completion record, or None when it has none (which is a
            problem of its own).

    Returns:
        One line per collation that is not the one recorded, in name and definition
        (schema, provider, locale, determinism and version), and one when the record
        holds no definition; empty when every text column has the recorded collation.
    """
    if record is None:
        return []
    recorded = record.get('text_collation_definition')
    if not isinstance(recorded, dict):
        return [
            f'postgresql: its load recorded no definition of its text collation '
            f'{record.get("text_collation")!r}; reload it'
        ]
    problems = []
    if recorded.get('name') != record.get('text_collation'):
        problems.append(
            f'postgresql: its load recorded text collation {record.get("text_collation")!r} '
            f'and a definition of {recorded.get("name")!r}'
        )
    problems += [
        f'postgresql: text columns have collation {definition}, its load recorded {recorded}'
        for definition in found
        if definition != recorded
    ]
    return problems


#: The PostgreSQL type of a ``timestamptz`` column, as ``pg_type`` names it.
TIMESTAMPTZ_TYPE = 'timestamptz'

#: The ``pg_type`` name of each integer type a ``mult_id`` column can take.
PG_TYPE_NAMES = {'smallint': 'int2', 'integer': 'int4', 'bigint': 'int8'}


@dataclass
class PostgresCatalog:
    """What the PostgreSQL catalog says of a copy's base-table columns and indexes.

    Attributes:
        columns: For each column, by ``<table>.<column>``: ``type``, its type's
            ``pg_type`` name, and ``collation``, its collation's definition
            (`collation_definition`), or None for a type without one.
        index_methods: Each index's access method, such as ``btree``, by index name.
    """

    columns: dict[str, dict[str, Any]] = field(default_factory=dict)
    index_methods: dict[str, str] = field(default_factory=dict)


def read_postgres_catalog(
    server: PostgresServer, database: str, definition: SchemaDefinition
) -> PostgresCatalog:
    """Read the types, collations and index methods of a PostgreSQL copy.

    Parameters:
        server: The owned PostgreSQL server, running.
        database: The copy's database.
        definition: The dump's definition; its schema names the copy's schema.

    Returns:
        The catalog's answers.
    """
    catalog = PostgresCatalog()
    with server.connect(database) as connection:
        for row in connection.execute(
            f'SELECT c.relname, a.attname, t.typname, {COLLATION_COLUMNS} '  # nosec B608 - fixed columns
            'FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid '
            'JOIN pg_namespace n ON n.oid = c.relnamespace '
            'JOIN pg_type t ON t.oid = a.atttypid '
            'LEFT JOIN pg_collation co ON co.oid = a.attcollation '
            'LEFT JOIN pg_namespace cn ON cn.oid = co.collnamespace '
            "WHERE n.nspname = %s AND c.relkind = 'r' AND a.attnum > 0 "
            'AND NOT a.attisdropped',
            [definition.schema],
        ).fetchall():
            catalog.columns[f'{row[0]}.{row[1]}'] = {
                'type': str(row[2]),
                'collation': None if row[4] is None else collation_definition(row[3:]),
            }
        catalog.index_methods = {
            str(name): str(method)
            for name, method in connection.execute(
                'SELECT c.relname, am.amname FROM pg_index x '
                'JOIN pg_class c ON c.oid = x.indexrelid '
                'JOIN pg_am am ON am.oid = c.relam '
                'JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s',
                [definition.schema],
            ).fetchall()
        }
    return catalog


def expected_collations(schema: str) -> dict[str, dict[str, Any]]:
    """Return what the application layout's two text collations must be, by class.

    Parameters:
        schema: The copy's schema, which holds the collation the load creates.

    Returns:
        For ``c_upper``, the schema and name of ``"C"``; for ``icu_level1``, the schema,
        name, provider, locale and determinism of the collation the load creates. A
        recorded definition must hold these entries; it may hold more, such as a version.
    """
    return {
        ColumnClass.C_UPPER.value: {'schema': 'pg_catalog', 'name': 'C'},
        ColumnClass.ICU_LEVEL1.value: {
            'schema': schema,
            'name': ICU_LEVEL1_COLLATION,
            'provider': 'icu',
            'locale': ICU_LEVEL1_LOCALE,
            'deterministic': False,
        },
    }


def application_layout_problems(
    catalog: PostgresCatalog,
    layout: ApplicationLayout,
    record: dict[str, Any] | None,
    schema: str,
) -> list[str]:
    """Check a copy loaded in the application layout against the layout the dump gives.

    The load must have recorded the layout's classes and string-search columns as the dump
    gives them now, and each text class's collation as `expected_collations` describes it;
    each ``c_upper`` and ``icu_level1`` column must have its class's recorded collation, as
    the catalog defines it; each ``timestamptz`` column must be ``timestamptz``; each
    ``mult_id`` column the integer type of ``mult.id``, which the load recorded
    (``mult_id_types``); and every
    index must be a B-tree. The ``upper()`` twins are checked with the other indexes
    (`postgres_structure_problems`), and the stored text by
    `benchmarks.brand_copy._layout.stored_text_problems`.

    Parameters:
        catalog: The copy's catalog (`read_postgres_catalog`).
        layout: The layout the dump gives.
        record: The load's completion record, or None when it has none (which is a
            problem of its own).
        schema: The copy's schema.

    Returns:
        One line per problem, naming the copy (``postgresql``) and the column, index or
        record entry; empty when the copy is laid out as the layout says.
    """
    if record is None:
        return []
    expected_record = {**layout.to_record(), 'mult_id_types': layout.mult_id_types()}
    problems = [
        f'postgresql: its load recorded {name} {record.get(name)!r}, the dump gives {value!r}; '
        'reload it'
        for name, value in expected_record.items()
        if name != 'column_classes' and record.get(name) != value
    ]
    recorded_classes = record.get('column_classes')
    if not isinstance(recorded_classes, dict):
        recorded_classes = {}
    problems += [
        f'postgresql: its load recorded {key} as {recorded_classes.get(key)!r}, the dump '
        f'gives {found.value!r}'
        for key, found in layout.classes.items()
        if recorded_classes.get(key) != found.value
    ]
    problems += [
        f'postgresql: its load recorded class {recorded_classes[key]!r} for {key}, which the '
        'dump does not class'
        for key in sorted(set(recorded_classes) - set(layout.classes))
    ]
    collations = record.get('collations')
    if not isinstance(collations, dict):
        collations = {}
    for name, expected in expected_collations(schema).items():
        recorded = collations.get(name)
        if not isinstance(recorded, dict) or any(
            recorded.get(entry) != value for entry, value in expected.items()
        ):
            problems.append(
                f'postgresql: its load recorded collation {recorded!r} for {name}, not one '
                f'of {expected}'
            )
    for key, found in layout.classes.items():
        column = catalog.columns.get(key)
        if column is None:
            problems.append(f'postgresql: no column {key}')
        elif found is ColumnClass.TIMESTAMPTZ:
            if column['type'] != TIMESTAMPTZ_TYPE:
                problems.append(
                    f'postgresql: {key} is {column["type"]}, its class needs {TIMESTAMPTZ_TYPE}'
                )
        elif found is ColumnClass.MULT_ID:
            expected_type = PG_TYPE_NAMES.get(str(layout.mult_id_type))
            if column['type'] != expected_type:
                problems.append(
                    f'postgresql: {key} is {column["type"]}, its class needs {expected_type}'
                )
        elif column['collation'] != collations.get(found.value):
            problems.append(
                f'postgresql: {key} has collation {column["collation"]}, its class '
                f'{found.value} has {collations.get(found.value)}'
            )
    problems += [
        f'postgresql: index {name} is a {method} index; the application layout builds '
        f'{BTREE} indexes alone'
        for name, method in sorted(catalog.index_methods.items())
        if method != BTREE
    ]
    return problems


@dataclass
class Verification:
    """The digests of each copy and every difference between them.

    Attributes:
        digests: For each copy read (``source``, ``reload``, ``postgresql``), each table's
            digest in JSON form.
        mismatches: Each difference, naming the copy, table and column.
        json_key_order: For each JSON column, whether PostgreSQL prints each object's
            keys in the order the source does (a difference here is not a mismatch).
    """

    digests: dict[str, dict[str, Any]] = field(default_factory=dict)
    mismatches: list[str] = field(default_factory=list)
    json_key_order: dict[str, bool] = field(default_factory=dict)


def compare(
    definition: SchemaDefinition,
    copies: dict[str, dict[str, TableDigest]],
    reference: str = 'source',
) -> Verification:
    """Compare every copy's digests with the reference copy's and the dump's row counts.

    Parameters:
        definition: The dump's definition.
        copies: Each copy's digests, by copy name; it must hold the reference.
        reference: The copy the others are compared with.

    Returns:
        The verification.
    """
    result = Verification()
    expected = copies[reference]
    for name, digests in copies.items():
        result.digests[name] = {
            table.name: digests[table.name].to_json([column.name for column in table.columns])
            for table in definition.tables
        }
    for table in definition.tables:
        names = [column.name for column in table.columns]
        want = expected[table.name]
        if want.rows != table.rows:
            result.mismatches.append(
                f'{reference}.{table.name}: {want.rows} rows, the dump wrote {table.rows}'
            )
        for name, digests in copies.items():
            if name == reference:
                continue
            got = digests[table.name]
            if got.rows != want.rows:
                result.mismatches.append(f'{name}.{table.name}: {got.rows} rows, not {want.rows}')
            if got.row_checksum != want.row_checksum:
                result.mismatches.append(f'{name}.{table.name}: the rows differ')
            for column, mine, theirs in zip(names, got.columns, want.columns, strict=True):
                if mine.nulls != theirs.nulls:
                    result.mismatches.append(
                        f'{name}.{table.name}.{column}: {mine.nulls} NULLs, not {theirs.nulls}'
                    )
                if mine.checksum != theirs.checksum:
                    result.mismatches.append(f'{name}.{table.name}.{column}: the values differ')
            if name == 'postgresql':
                for column, kind, mine, theirs in zip(
                    names, want.kinds, got.columns, want.columns, strict=True
                ):
                    if kind == 'json':
                        result.json_key_order[f'{table.name}.{column}'] = (
                            mine.order_checksum == theirs.order_checksum
                        )
    return result
