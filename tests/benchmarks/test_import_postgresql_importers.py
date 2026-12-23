"""Import runs with several importers on PostgreSQL: the modes taken, the registry read, and
the configuration each importer is given.

The connections are stand-ins that record each statement and answer it from a table, so
nothing here needs a server.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from benchmarks import bench_import
from benchmarks.import_postgresql import NOT_MEASURED, PostgresImportBench, brand_refusals
from benchmarks.opus_config_file import DatabaseSection


class _Connection:
    """A connection that records each statement and answers it with fixed rows."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        """Answer every statement with `rows`."""
        self.rows = rows
        self.statements: list[str] = []

    def execute(self, statement: str, parameters: Any = None) -> _Connection:
        """Record a statement."""
        self.statements.append(statement)
        return self

    def fetchall(self) -> list[tuple[Any, ...]]:
        """Return the rows."""
        return self.rows

    def close(self) -> None:
        """Nothing to close."""


def _args(*extra: str) -> argparse.Namespace:
    """Return a PostgreSQL bench_import command line with the given options added."""
    return bench_import._parse_arguments(
        [
            '--scale', 'test', '--side', 'after', '--pr', 'PR-x', '--session', 's',
            '--python', 'python', '--repo-root', '.',
            '--brand', 'postgresql', '--database', 'd', *extra,
        ]
    )  # fmt: skip


@pytest.mark.parametrize(
    'options',
    [
        ('--coordinator', '6', '--import-key', 'workers=24'),
        ('--importers', '6', '--import-key', 'workers=24'),
    ],
    ids=['coordinator', 'importers'],
)
def test_a_postgresql_run_takes_the_modes_with_several_importers(
    options: tuple[str, ...],
) -> None:
    """The coordinator's and the queue importers' runs are refused nothing."""
    assert brand_refusals(_args(*options)) == []


def test_the_modes_with_several_importers_are_not_listed_as_refused() -> None:
    """What the brand refuses names only the modes it still refuses."""
    assert sorted(NOT_MEASURED) == ['--register-only', '--reuse-schema', '--workers-sweep']


def _bench(connection: _Connection) -> PostgresImportBench:
    """Return a PostgreSQL bench whose every connection is `connection`."""
    bench = object.__new__(PostgresImportBench)
    bench.target = SimpleNamespace(connect=lambda: connection)  # type: ignore[assignment]
    return bench


def test_the_registry_is_read_from_the_postgresql_schema() -> None:
    """Each bundle's row, in registration order, from the schema quoted for PostgreSQL."""
    connection = _Connection([('A', 30, 'done', 300), ('B', 10, 'pending', 0)])
    registry = _bench(connection)._registry('bench_x')
    assert registry == [
        {'bundle_id': 'A', 'size_estimate': 30, 'state': 'done', 'rows_done': 300},
        {'bundle_id': 'B', 'size_estimate': 10, 'state': 'pending', 'rows_done': 0},
    ]
    assert connection.statements == [
        'SELECT bundle_id, size_estimate::bigint, state::text, rows_done::bigint '
        'FROM "bench_x".import_bundle ORDER BY bundle_number'
    ]


class _StoppedError(Exception):
    """Stops a run once the importers' configurations are written."""


def test_each_importer_is_configured_for_the_runs_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every importer's configuration names the database the run imports into."""
    section = DatabaseSection(
        brand='PostgreSQL', host='/run/pg', database='d', user='me', password=''
    )
    written: list[DatabaseSection] = []

    def write(path: Path, **options: Any) -> Path:
        written.append(options['server'])
        if len(written) == 2:
            raise _StoppedError
        return path

    monkeypatch.setattr(bench_import, 'write_opus_config', write)
    monkeypatch.setattr(bench_import, 'holdings_for', lambda label: (tmp_path, tmp_path))
    bench = object.__new__(PostgresImportBench)
    bench.extra_import = {'workers': 4}
    bench.cache_location = '127.0.0.1:1'
    bench.label = SimpleNamespace(scratch_dir=tmp_path)  # type: ignore[assignment]
    bench.spelling = SimpleNamespace(register_bundles='--register-bundles', join='--join')  # type: ignore[assignment]
    monkeypatch.setattr(bench, '_group_descriptors', lambda: ['A'])
    monkeypatch.setattr(bench, 'schema_name', lambda index: 'bench_x')
    monkeypatch.setattr(bench, 'drop', lambda schema: None)
    monkeypatch.setattr(bench, '_prepare', lambda run_dir, schema: (None, None, None, ()))
    monkeypatch.setattr(bench, 'database_section', lambda: section)
    with pytest.raises(_StoppedError):
        bench.run_importers(1, 2)
    assert written == [section, section]
