"""A read-only run of the import against a finished schema.

``--read-only`` reads the schema as a real run does and sends no write: each statement
that would change the database is logged with a ``[SIM]`` marker instead, and what the
run would have written and reads back later is kept in the run. The test copies the main
run's schema and runs a re-import of one bundle and a finalization on it read-only, with
``--log-sql`` so that the debug log holds every statement, sent or skipped. What is worth
pinning:

* **The schema is left exactly as it was**: every table's rows, every column as it is
  stored -- the ones the goldens leave out among them -- and the tables and views it
  holds.
* **Each step succeeds**, so a write that a later read depends on -- a table the run would
  have created and swapped in, an id range it would have registered -- is answered from
  what the run kept rather than failing.
* **The skipped writes are logged**: the statements, and the tables the run would have
  dropped, created, analyzed, settled and renamed.
"""

from __future__ import annotations

import datetime
import re
from typing import TYPE_CHECKING, Any

import pytest

from import_tests.tools import build_run, golden_io

if TYPE_CHECKING:
    from pathlib import Path

    from import_tests.tools.golden_io import DatabaseCredentials

#: The schema case this test runs under.
_CASE = 'read_only'

#: The schema case of the check that the snapshot sees every column.
_SEEN_CASE = 'read_only_seen'

#: A value unlike the run's for each column the goldens leave out.
_CHANGED: dict[str, Any] = {
    'started_at': datetime.datetime(2001, 2, 3, 4, 5, 6),
    'finished_at': datetime.datetime(2001, 2, 3, 4, 5, 7),
    'url': 'changed',
}

#: The options every invocation here adds: no write, and every statement logged.
_READ_ONLY_ARGS = ('--read-only', '--log-sql')

#: The debug logs, the only ones the statements of ``--log-sql`` go to.
_DEBUG_LOGS = 'opus_import_debug*.log'

#: A statement a read-only run skipped, as ``--log-sql`` logs it.
_SKIPPED_STATEMENT = re.compile(r'\[SIM\]\s+SQL COMMAND:')

#: A table a read-only run would have changed, as the database layer logs it.
_SKIPPED_TABLE_CHANGE = re.compile(r'\[SIM\] (Dropped|Created|Analyzed|Settled|Renamed) table')


def _contents(credentials: DatabaseCredentials, schema: str) -> dict[str, str]:
    """Return every table of a schema as it is stored, and the names of its views.

    Parameters:
        credentials: How to reach the server.
        schema: The schema.

    Returns:
        Each table's text (`golden_io.serialize_stored_table`), keyed by table name, and
        the views' names under ``views``.
    """
    contents = {
        table: golden_io.serialize_stored_table(credentials, schema, table)
        for table in golden_io.list_tables(credentials, schema)
    }
    contents['views'] = ','.join(golden_io.list_views(credentials, schema))
    return contents


def _debug_log_text(log_dir: Path) -> str:
    """Return the text of every debug log in a directory, oldest first.

    Parameters:
        log_dir: The directory.

    Returns:
        The logs' text, joined.
    """
    return ''.join(path.read_text(encoding='utf-8') for path in sorted(log_dir.glob(_DEBUG_LOGS)))


@pytest.fixture(scope='module')
def read_only_copy(
    main_run: build_run.ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
) -> build_run.SchemaCopy:
    """Return a copy of the main run's schema for the read-only invocations."""
    return build_run.copy_run_schema(main_run, db_credentials, created_schemas, _CASE)


def test_a_read_only_reimport_and_finalization_change_nothing(
    main_run: build_run.ImportRun,
    read_only_copy: build_run.SchemaCopy,
    db_credentials: DatabaseCredentials,
) -> None:
    """Both steps succeed, log the writes they skipped, and leave every table as it was."""
    before = _contents(db_credentials, read_only_copy.schema)
    bundle = build_run.reimport_bundle_id(main_run)

    imported = read_only_copy.step(*_READ_ONLY_ARGS, *build_run.IMPORT_ARGS, bundle)
    finalized = read_only_copy.step(*_READ_ONLY_ARGS, *build_run.AUX_ARGS)

    assert imported.returncode == 0, imported.stderr
    assert finalized.returncode == 0, finalized.stderr
    assert read_only_copy.errors() == ''
    assert _contents(db_credentials, read_only_copy.schema) == before
    logged = _debug_log_text(read_only_copy.paths.log_dir)
    assert _SKIPPED_STATEMENT.search(logged) is not None
    assert {match[1] for match in _SKIPPED_TABLE_CHANGE.finditer(logged)} == {
        'Dropped',
        'Created',
        'Analyzed',
        'Settled',
        'Renamed',
    }


def test_the_snapshot_sees_a_change_to_a_column_the_goldens_leave_out(
    main_run: build_run.ImportRun,
    db_credentials: DatabaseCredentials,
    created_schemas: list[str],
) -> None:
    """A write to a column stamped with the clock, or one another column derives, changes
    what the read-only check compares."""
    copy = build_run.copy_run_schema(main_run, db_credentials, created_schemas, _SEEN_CASE)
    left_out = [
        (table, column)
        for columns in (golden_io.WALL_CLOCK_COLUMNS, golden_io.DERIVED_COLUMNS)
        for table, names in columns.items()
        for column in sorted(names)
    ]
    for table, column in left_out:
        before = _contents(db_credentials, copy.schema)[table]
        golden_io.execute(
            db_credentials,
            copy.schema,
            f'UPDATE `{table}` SET `{column}` = %s',  # nosec B608 - the suite's own names
            [_CHANGED[column]],
        )
        assert _contents(db_credentials, copy.schema)[table] != before, f'{table}.{column}'
