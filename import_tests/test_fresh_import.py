"""The fresh import against a server: the keys it leaves, and the states it passes through.

The main run is imported fresh and finalized, so its schema is where the keys are
checked: every observation and mult table carries exactly the keys its schema file
declares, read back from ``information_schema`` and matched by kind and ordered columns.
The goldens record tables, columns and primary keys only, so they prove the data and not
the keys.

The rest runs one sequence on a schema of its own: two bundles imported fresh by two
invocations, a copy of two observations planted under higher ids (one under another
bundle, one under the same), ``--finalize``, then an import into the finalized but
unstamped schema, which is refused, then two of its keys dropped, as an interrupted
finalization leaves them, and ``--finalize`` again. Each test reads what one stage left.
"""

from __future__ import annotations

import functools
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from import_tests.tools import brand_sql, build_run, fixture_layout, golden_io, run_logs
from opus_import import generations
from opus_import.importdb import mysql
from opus_import.importdb.definition import TABLE_SCHEMA_DIR, packaged_table_definition
from opus_import.importdb.pg_layout.column_types import C_COLLATION
from opus_import.importdb.pg_layout.schema_files import described_table_layout
from opus_import.steps import do_import
from opus_import.table_keys import (
    TableKey,
    add_secondary_indexes,
    create_time_keys,
    is_key_filtered_table,
)

if TYPE_CHECKING:
    from import_tests.tools.golden_io import DatabaseCredentials

#: The schema case the sequence runs under.
_CASE = 'fresh'

#: The two bundles the sequence imports, one invocation each.
_FIRST_BUNDLE = 'GO_0011'
_SECOND_BUNDLE = 'COISS_2055'

#: How far a planted copy's child-table ids are moved, past every id the fixture holds.
_CHILD_ID_OFFSET = 1_000_000

#: Where the packaged table schemas are.
_SCHEMA_DIR = Path(str(TABLE_SCHEMA_DIR))

#: The tables a schema file describes that Django's own migrations create, not the import.
_CREATED_BY_DJANGO = {'django_session'}

#: The name prefixes of the tables Django's own applications create through their
#: migrations, which the schema holds beside the import's tables.
_DJANGO_APP_PREFIXES = ('auth_', 'django_')


def _schema_for(table: str) -> list[dict[str, Any]]:
    """Return the schema an observation or mult table was created from.

    Parameters:
        table: The table's name.

    Returns:
        Its schema file's entries.
    """
    schema: list[dict[str, Any]] = json.loads(
        (_SCHEMA_DIR / f'{table}.json').read_text(encoding='utf-8')
    )
    return schema


def _server_keys(credentials: DatabaseCredentials, schema: str) -> dict[str, set[TableKey]]:
    """Return every observation and mult table's keys, as the server's catalog lists them
    (`import_tests.tools.brand_sql.index_columns_query`).

    Parameters:
        credentials: How to reach the server.
        schema: The schema to read.

    Returns:
        Each table's keys, keyed by table name, ``obs_general`` for its base table, in
        what a foreign key references too.
    """
    logical = generations.logical_table_name
    indexes: dict[tuple[str, str], tuple[str, list[str]]] = {}
    for table, index, non_unique, column in golden_io.query(
        credentials, None, brand_sql.index_columns_query(credentials), [schema]
    ):
        kind = 'primary' if index == 'PRIMARY' else 'key' if int(non_unique) else 'unique'
        indexes.setdefault((logical(table), index), (kind, []))[1].append(column)
    keys: dict[str, set[TableKey]] = {}
    for (table, _index), (kind, columns) in indexes.items():
        keys.setdefault(table, set()).add(TableKey(kind, tuple(columns)))  # type: ignore[arg-type]
    foreign: dict[tuple[str, str], tuple[str, list[str], list[str]]] = {}
    for table, constraint, column, ref_table, ref_column in golden_io.query(
        credentials, None, brand_sql.foreign_key_columns_query(credentials), [schema]
    ):
        entry = foreign.setdefault((logical(table), constraint), (logical(ref_table), [], []))
        entry[1].append(column)
        entry[2].append(ref_column)
    for (table, _constraint), (ref_table, columns, ref_columns) in foreign.items():
        keys.setdefault(table, set()).add(
            TableKey('foreign', tuple(columns), (ref_table, tuple(ref_columns)))
        )
    return {table: found for table, found in keys.items() if is_key_filtered_table(table)}


def _key_differences(credentials: DatabaseCredentials, schema: str) -> dict[str, Any]:
    """Return each observation or mult table whose keys are not exactly what it declares.

    Parameters:
        credentials: How to reach the server.
        schema: The schema to read.

    Returns:
        For each such table, the keys missing and the keys extra; empty when every table
        carries exactly the keys created with it plus the keys finalization adds.
    """
    differences: dict[str, Any] = {}
    tables = [t for t in golden_io.list_tables(credentials, schema) if is_key_filtered_table(t)]
    found = _server_keys(credentials, schema)
    for table in tables:
        declared = _schema_for(table)
        expected = {*create_time_keys(table, declared), *add_secondary_indexes(table, declared)}
        have = found.get(table, set())
        if have != expected:
            differences[table] = {
                'missing': sorted(map(TableKey.describe, expected - have)),
                'extra': sorted(map(TableKey.describe, have - expected)),
            }
    return differences


def test_the_finalized_schema_carries_exactly_the_declared_keys(
    main_run: build_run.ImportRun, db_credentials: DatabaseCredentials
) -> None:
    """Every observation and mult table of the main run, after finalization."""
    assert _key_differences(db_credentials, main_run.schema) == {}


def test_every_string_column_has_the_character_set_its_schema_names(
    main_run: build_run.ImportRun, db_credentials: DatabaseCredentials
) -> None:
    """Each string column of a table the import creates from a schema file of its own has
    the type that file declares, and is ASCII exactly where it names ``field_charset``.

    ``mult``, ``obs_surface_geometry_target`` and every observation table are among them.
    PostgreSQL has no character set a column, so there a column is collated as the
    layout's class of it says (`_string_column_class`), and ``C``, whose text the import
    holds to ASCII, wherever the file names ``field_charset``; a column the layout makes
    a mult id, as it does a ``GROUP`` field's, is not a string column there.
    """
    found: dict[tuple[str, str], tuple[str, str]] = {
        (str(table), str(column)): (str(data_type), str(charset))
        for table, column, data_type, charset in golden_io.query(
            db_credentials,
            None,
            brand_sql.string_columns_query(db_credentials),
            [main_run.schema],
        )
    }
    postgresql = brand_sql.is_postgresql(db_credentials)
    expected: dict[tuple[str, str], tuple[str, str]] = {}
    ascii_columns: set[tuple[str, str]] = set()
    for table in golden_io.list_tables(db_credentials, main_run.schema):
        if table in _CREATED_BY_DJANGO or not (_SCHEMA_DIR / f'{table}.json').is_file():
            continue
        for entry in _schema_for(table):
            field_type = entry.get('field_type', '')
            if field_type.startswith('varchar') or field_type in ('text', 'enum'):
                kind = 'varchar' if field_type.startswith('varchar') else field_type
                charset = entry.get('field_charset', 'utf8mb4')
                column = (table, entry['field_name'])
                if not postgresql:
                    expected[column] = (kind, charset)
                    continue
                string_class = _string_column_class(table, entry['field_name'], kind)
                if string_class is not None:
                    expected[column] = string_class
                    if charset == 'ascii':
                        ascii_columns.add(column)
    assert {('obs_general', 'opus_id'), ('cart', 'session_id')} <= expected.keys()
    assert {key: found.get(key) for key in expected} == expected
    if postgresql:
        assert {found[key][1] for key in ascii_columns} == {C_COLLATION.name}


#: Columns of each kind the PostgreSQL layout decides, with the type and collation the
#: catalog must show for each, written out rather than taken from the layout.
_POSTGRESQL_COLUMN_TYPES = {
    ('obs_general_rows', 'id'): ('integer', ''),
    ('mult', 'id'): ('smallint', ''),
    ('obs_general_rows', 'planet_id'): ('smallint', ''),
    ('obs_general_rows', 'opus_id'): ('character varying(50)', 'C'),
    ('mult', 'label'): ('character varying(100)', 'case_accent_insensitive'),
    ('import_bundle', 'state'): ('enum import_bundle__state', ''),
    ('obs_wavelength', 'wavelength1'): ('real', ''),
    ('import_bundle', 'started_at'): ('timestamp(0) with time zone', ''),
    ('obs_files', 'size'): ('bigint', ''),
    ('import_bundle', 'bundle_number'): ('integer', ''),
    ('obs_preview', 'preview_images'): ('jsonb', ''),
}


def test_postgresql_columns_have_the_types_the_layout_promises(
    main_run: build_run.ImportRun, db_credentials: DatabaseCredentials
) -> None:
    """An id, a mult id and a mult field's column, a ``c_upper`` and an ``icu_level1``
    text, an enum, a ``real``, a date and time, a file's size, a bundle's number and a JSON
    column, each as the catalog of the imported schema shows it."""
    if not brand_sql.is_postgresql(db_credentials):
        pytest.skip('PostgreSQL alone: MySQL takes its types from the schema files as written')
    rows = golden_io.query(
        db_credentials,
        None,
        'SELECT c.relname, a.attname, '
        "CASE WHEN t.typtype = 'e' THEN 'enum ' || t.typname "
        'ELSE format_type(a.atttypid, a.atttypmod) END, '
        "COALESCE(o.collname, '') "
        'FROM pg_attribute AS a '
        'JOIN pg_class AS c ON c.oid = a.attrelid '
        'JOIN pg_namespace AS n ON n.oid = c.relnamespace '
        'JOIN pg_type AS t ON t.oid = a.atttypid '
        'LEFT JOIN pg_collation AS o ON o.oid = a.attcollation '
        "WHERE n.nspname = %s AND c.relkind IN ('r', 'p') AND a.attnum > 0 "
        'AND NOT a.attisdropped',
        [main_run.schema],
    )
    found = {
        (str(table), str(column)): (str(kind), str(collation))
        for table, column, kind, collation in rows
    }
    assert {key: found.get(key) for key in _POSTGRESQL_COLUMN_TYPES} == _POSTGRESQL_COLUMN_TYPES


#: The data type PostgreSQL's ``information_schema`` gives a schema file's string kind.
_POSTGRESQL_STRING_TYPES = {
    'varchar': 'character varying',
    'text': 'text',
    'enum': 'USER-DEFINED',
}


def _string_column_class(table: str, column: str, kind: str) -> tuple[str, str] | None:
    """Return a PostgreSQL string column's data type and the collation its layout gives.

    Parameters:
        table: The table, which has a packaged schema.
        column: The column.
        kind: The schema file's string kind: ``varchar``, ``text`` or ``enum``.

    Returns:
        The type and the collation, empty for an enum, which has none; None when the
        layout makes the column something other than text.
    """
    definition = packaged_table_definition(table)
    assert definition is not None
    (layout,) = [
        found for found in described_table_layout(definition).columns if found.name == column
    ]
    if layout.collation is None and kind != 'enum':
        return None
    collation = '' if layout.collation is None else layout.collation.name
    return _POSTGRESQL_STRING_TYPES[kind], collation


def test_every_table_the_import_creates_samples_its_statistics_widely(
    main_run: build_run.ImportRun, db_credentials: DatabaseCredentials
) -> None:
    """Each base table the import created carries `mysql.STATS_SAMPLE_PAGES`, so its
    persistent statistics come from that many leaf pages rather than the server's default.
    Django's applications create their own tables, which are left out."""
    if brand_sql.is_postgresql(db_credentials):
        pytest.skip(
            "MySQL alone: it checks InnoDB's per-table statistics sample "
            '(STATS_SAMPLE_PAGES), which PostgreSQL has no setting for'
        )
    options = {
        str(table): str(create_options)
        for table, create_options in golden_io.query(
            db_credentials,
            None,
            'SELECT TABLE_NAME, CREATE_OPTIONS FROM information_schema.TABLES '
            "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'",
            [main_run.schema],
        )
        if not str(table).startswith(_DJANGO_APP_PREFIXES)
    }
    assert {'obs_general_rows', 'obs_ring_geometry', 'mult'} <= options.keys()
    expected = f'stats_sample_pages={mysql.STATS_SAMPLE_PAGES}'
    assert {table for table, option in options.items() if expected not in option} == set()


def test_every_main_run_import_took_the_fresh_path(main_run: build_run.ImportRun) -> None:
    """Each bundle invocation logged its path, and it was the fresh import's."""
    import_steps = [step for step in main_run.steps if '--import' in step.arguments]
    assert import_steps != []
    for step in import_steps:
        assert f'{do_import.IMPORT_PATH_PREFIX}{do_import.IMPORT_PATH_FRESH}' in step.stdout


@dataclass
class _Planted:
    """One observation copied under a higher id.

    Attributes:
        original_id: The observation's ``obs_general`` id.
        copy_id: The copy's.
        opus_id: The OPUS id they share.
        bundle: The bundle the copy claims.
        rows: How many rows the observation has in each table, keyed by table.
    """

    original_id: int
    copy_id: int
    opus_id: str
    bundle: str
    rows: dict[str, int] = field(default_factory=dict)


@dataclass
class _Sequence:
    """What each stage of the sequence left.

    Attributes:
        run: The two import invocations.
        imported_rows: Each bundle's ``obs_general`` rows after them, keyed by bundle.
        planted: The two copies: under another bundle, then under the same one.
        finalize: The first ``--finalize``.
        rows_after_finalize: Each planted observation's rows per table after it, keyed
            by ``obs_general`` id.
        refused: The import into the finalized, unstamped schema.
        before_refusal: Every table's row count and checksum before it.
        after_refusal: The same, after it.
        keys_before_refusal: The server's keys before it.
        keys_after_refusal: The same, after it.
        dropped_keys: The keys dropped before the second ``--finalize``.
        recovery: The second ``--finalize``.
    """

    run: build_run.ImportRun
    imported_rows: dict[str, int]
    planted: list[_Planted]
    finalize: build_run.StepResult
    rows_after_finalize: dict[int, dict[str, int]]
    refused: build_run.StepResult
    before_refusal: dict[str, tuple[int, int]]
    after_refusal: dict[str, tuple[int, int]]
    keys_before_refusal: dict[str, set[TableKey]]
    keys_after_refusal: dict[str, set[TableKey]]
    dropped_keys: list[str]
    recovery: build_run.StepResult


def _observation_tables(credentials: DatabaseCredentials, schema: str) -> list[str]:
    """Return the schema's observation tables, ``obs_general`` first."""
    tables = [t for t in golden_io.list_tables(credentials, schema) if t.startswith('obs_')]
    return ['obs_general', *sorted(t for t in tables if t != 'obs_general')]


def _rows_of(credentials: DatabaseCredentials, schema: str, obs_general_id: int) -> dict[str, int]:
    """Return how many rows one observation has in each observation table."""
    counts = {}
    for table in _observation_tables(credentials, schema):
        column = 'id' if table == 'obs_general' else 'obs_general_id'
        (count,) = golden_io.query(
            credentials,
            schema,
            f'SELECT COUNT(*) FROM `{table}` WHERE `{column}` = %s',
            [obs_general_id],
        )[0]
        counts[table] = int(count)
    return counts


def _plant_copy(
    credentials: DatabaseCredentials, schema: str, original_id: int, copy_id: int, bundle: str
) -> _Planted:
    """Copy one observation's rows in every table under a new ``obs_general`` id.

    Parameters:
        credentials: How to reach the server.
        schema: The schema.
        original_id: The observation to copy.
        copy_id: The copy's ``obs_general`` id, above every existing one.
        bundle: The bundle the copy claims.

    Returns:
        The copy.
    """
    (opus_id,) = golden_io.query(
        credentials, schema, 'SELECT opus_id FROM obs_general WHERE id = %s', [original_id]
    )[0]
    planted = _Planted(original_id, copy_id, str(opus_id), bundle)
    planted.rows = _rows_of(credentials, schema, original_id)
    connection = golden_io.connect(credentials, schema)
    try:
        cursor = connection.cursor()
        for table in _observation_tables(credentials, schema):
            if table == 'obs_general':
                where, assign = '`id` = %s', '`id` = %s, `bundle_id` = %s'
                params = [copy_id, bundle]
            else:
                # A child keyed on its observation takes the copy's id; the surface
                # geometry tables, which number their own rows and hold the bundle, move
                # their ids clear of the originals' and name the bundle too.
                where = '`obs_general_id` = %s'
                columns = {
                    name for name, _type in golden_io.table_columns(credentials, schema, table)
                }
                parts, params = ['`obs_general_id` = %s'], [copy_id]
                if 'id' in columns:
                    parts.insert(0, '`id` = `id` + %s')
                    params.insert(0, _CHILD_ID_OFFSET + copy_id)
                if 'bundle_id' in columns:
                    parts.append('`bundle_id` = %s')
                    params.append(bundle)
                assign = ', '.join(parts)
            stored = generations.physical_table_name(table)
            run = functools.partial(_run_requoted, credentials, cursor)
            run(
                f'CREATE TEMPORARY TABLE `plant` AS SELECT * FROM `{stored}` WHERE {where}',
                [original_id],
            )
            run(f'UPDATE `plant` SET {assign}', params)
            run(f'INSERT INTO `{stored}` SELECT * FROM `plant`')
            run(brand_sql.drop_temporary_table(credentials, 'plant'))
        connection.commit()
    finally:
        connection.close()
    return planted


def _run_requoted(
    credentials: DatabaseCredentials, cursor: Any, statement: str, parameters: Any = None
) -> None:
    """Run a statement written with MySQL's quotes on a cursor of the credentials' brand."""
    cursor.execute(brand_sql.requoted(credentials, statement), parameters)


def _snapshot(credentials: DatabaseCredentials, schema: str) -> dict[str, tuple[int, int]]:
    """Return every table's row count and checksum."""
    snapshot = {}
    for table in golden_io.list_tables(credentials, schema):
        stored = generations.physical_table_name(table)
        (count,) = golden_io.query(credentials, schema, f'SELECT COUNT(*) FROM `{stored}`')[0]
        (_name, checksum) = golden_io.query(
            credentials, schema, brand_sql.checksum_query(credentials, stored)
        )[0]
        snapshot[table] = (int(count), int(checksum or 0))
    return snapshot


def _drop_two_keys(credentials: DatabaseCredentials, schema: str) -> list[str]:
    """Drop one plain key and one foreign key, as an interrupted finalization leaves them.

    Returns:
        What was dropped.
    """
    (constraint,) = golden_io.query(
        credentials, None, brand_sql.foreign_key_named_query(credentials, 'obs_pds'), [schema]
    )[0]
    indexes = [
        str(row[0])
        for row in golden_io.query(
            credentials,
            None,
            brand_sql.index_on_column_query(credentials, 'obs_general_rows', 'opus_id'),
            [schema],
        )
    ]
    index = indexes[0]
    golden_io.execute(
        credentials, schema, brand_sql.drop_foreign_key(credentials, 'obs_pds', constraint)
    )
    # On PostgreSQL the key's upper() twin, built in the key's own statement, goes with it.
    for dropped in brand_sql.by_brand(credentials, mysql=[index], postgresql=indexes):
        golden_io.execute(
            credentials, schema, brand_sql.drop_index(credentials, 'obs_general_rows', dropped)
        )
    return [f'obs_pds: {constraint}', f'obs_general: {index}']


@pytest.fixture(scope='module')
def sequence(
    tmp_path_factory: pytest.TempPathFactory,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
    subprocess_coverage: None,
) -> _Sequence:
    """Run the sequence, recording what each stage left.

    Returns:
        The stages' results.
    """
    root = tmp_path_factory.mktemp('mini_holdings_fresh')
    schema = fixture_layout.schema_name(os.getpid(), _CASE)
    created_schemas.append(schema)
    run = build_run.perform_run(
        root,
        schema,
        db_credentials,
        bundle_groups=[[_FIRST_BUNDLE], [_SECOND_BUNDLE]],
        finalize=False,
    )
    imported_rows = {
        bundle: int(
            golden_io.query(
                db_credentials,
                schema,
                'SELECT COUNT(*) FROM obs_general WHERE bundle_id = %s',
                [bundle],
            )[0][0]
        )
        for bundle in (_FIRST_BUNDLE, _SECOND_BUNDLE)
    }
    first_ids = [
        int(row[0])
        for row in golden_io.query(
            db_credentials,
            schema,
            'SELECT id FROM obs_general WHERE bundle_id = %s ORDER BY id LIMIT 2',
            [_FIRST_BUNDLE],
        )
    ]
    (top,) = golden_io.query(db_credentials, schema, 'SELECT MAX(id) FROM obs_general')[0]
    planted = [
        _plant_copy(db_credentials, schema, first_ids[0], int(top) + 1, _SECOND_BUNDLE),
        _plant_copy(db_credentials, schema, first_ids[1], int(top) + 2, _FIRST_BUNDLE),
    ]

    def step(*arguments: str) -> build_run.StepResult:
        """Run one invocation against the sequence's schema."""
        return build_run.run_pipeline_step(run.paths.config_file, arguments)

    finalize = step('--finalize')
    rows_after = {
        obs_id: _rows_of(db_credentials, schema, obs_id)
        for copy in planted
        for obs_id in (copy.original_id, copy.copy_id)
    }
    before = _snapshot(db_credentials, schema)
    keys_before = _server_keys(db_credentials, schema)
    refused = step('--import', _FIRST_BUNDLE)
    after = _snapshot(db_credentials, schema)
    keys_after = _server_keys(db_credentials, schema)
    dropped = _drop_two_keys(db_credentials, schema)
    recovery = step('--finalize')
    return _Sequence(
        run=run,
        imported_rows=imported_rows,
        planted=planted,
        finalize=finalize,
        rows_after_finalize=rows_after,
        refused=refused,
        before_refusal=before,
        after_refusal=after,
        keys_before_refusal=keys_before,
        keys_after_refusal=keys_after,
        dropped_keys=dropped,
        recovery=recovery,
    )


def test_a_second_invocation_keeps_the_first_invocations_bundles(
    sequence: _Sequence, main_run: build_run.ImportRun, db_credentials: DatabaseCredentials
) -> None:
    """Both invocations took the fresh path, and both bundles are whole afterwards."""
    for step in sequence.run.steps[1:]:
        assert step.returncode == 0, step.stderr
        assert f'{do_import.IMPORT_PATH_PREFIX}{do_import.IMPORT_PATH_FRESH}' in step.stdout
    query = 'SELECT COUNT(*) FROM obs_general WHERE bundle_id = %s'
    for bundle in (_FIRST_BUNDLE, _SECOND_BUNDLE):
        clean = golden_io.query(db_credentials, main_run.schema, query, [bundle])[0][0]
        assert sequence.imported_rows[bundle] == clean, bundle


def test_the_duplicate_step_keeps_each_copy_and_deletes_each_original(sequence: _Sequence) -> None:
    """The higher id wins in every table; the original's rows are gone from every table."""
    assert sequence.finalize.returncode == 0, sequence.finalize.stderr
    for copy in sequence.planted:
        assert sequence.rows_after_finalize[copy.copy_id] == copy.rows
        assert set(sequence.rows_after_finalize[copy.original_id].values()) == {0}


def test_the_duplicate_step_logs_another_bundle_at_info_and_the_same_bundle_as_a_warning(
    sequence: _Sequence,
) -> None:
    """A copy from another bundle is expected; one from the same bundle is a data fault."""
    other, same = sequence.planted
    warnings = run_logs.read_messages(sequence.run.paths.warnings_log)
    other_line = (
        f'Duplicate OPUS ID "{other.opus_id}": keeping obs_general id {other.copy_id} from '
        f'{other.bundle}, deleting id {other.original_id} from {_FIRST_BUNDLE}'
    )
    same_line = (
        f'Duplicate OPUS ID "{same.opus_id}": keeping obs_general id {same.copy_id} from '
        f'{same.bundle}, deleting id {same.original_id} from {_FIRST_BUNDLE}'
    )
    assert other_line in sequence.finalize.stdout
    assert not any(other_line in message for message in warnings)
    assert any(same_line in message for message in warnings)


def test_an_import_into_an_interrupted_finalization_is_refused_and_changes_nothing(
    sequence: _Sequence,
) -> None:
    """No version row but finalization's keys: the import exits with failure, naming --finalize."""
    assert sequence.refused.returncode != 0
    assert '--finalize' in sequence.refused.stdout
    assert sequence.after_refusal == sequence.before_refusal
    assert sequence.keys_after_refusal == sequence.keys_before_refusal


def test_a_finalization_only_rerun_completes_an_interrupted_finalization(
    sequence: _Sequence, db_credentials: DatabaseCredentials
) -> None:
    """The keys an interruption left out are added, and every table's keys are whole again."""
    assert len(sequence.dropped_keys) == 2
    assert sequence.recovery.returncode == 0, sequence.recovery.stderr
    assert _key_differences(db_credentials, sequence.run.schema) == {}
