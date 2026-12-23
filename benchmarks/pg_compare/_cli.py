"""The ``python -m benchmarks.pg_compare`` command."""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg

from benchmarks.app_servers import ServerError
from benchmarks.bench_server import SERVER_TOML
from benchmarks.pg_compare._diff import Comparison, compare_snapshots
from benchmarks.pg_compare._model import snapshot_to_json
from benchmarks.pg_compare._read import read_snapshot
from benchmarks.pg_compare._rules import EXPECTED
from benchmarks.pg_server import PostgresServer, load_postgres_config

if TYPE_CHECKING:
    from collections.abc import Sequence

    from benchmarks.pg_compare._model import SchemaSnapshot
    from benchmarks.pg_compare._read import DigestPlan

#: The exit status of a comparison that found a difference, and of one that could not be
#: made.
DIFFERENT_EXIT = 1
REFUSED_EXIT = 2

#: How many objects of a class of expected difference the report lists before it counts
#: the rest.
LISTED_OBJECTS = 8


def parse_side(text: str) -> tuple[str, str]:
    """Read a ``DATABASE:SCHEMA`` argument.

    Parameters:
        text: The argument.

    Returns:
        The database and the schema.

    Raises:
        argparse.ArgumentTypeError: Unless it is two non-empty names joined by one colon.
    """
    database, separator, schema = text.partition(':')
    if separator == '' or database == '' or schema == '' or ':' in schema:
        raise argparse.ArgumentTypeError(f'{text!r} is not DATABASE:SCHEMA')
    return database, schema


def render_report(first: SchemaSnapshot, second: SchemaSnapshot, comparison: Comparison) -> str:
    """Write the comparison as the command prints it.

    Parameters:
        first: The first schema's snapshot.
        second: The second's.
        comparison: What `compare_snapshots` found.

    Returns:
        The two schemas, every difference, and what each class of expected difference
        left out or ruled on, with its rule and reason.
    """
    lines = []
    for label, snapshot in (('first', first), ('second', second)):
        rows = sum(table.rows for table in snapshot.data.values())
        lines.append(
            f'{label}: database {snapshot.database}, schema {snapshot.schema} '
            f'(PostgreSQL {snapshot.server_version}): {len(snapshot.tables)} tables, '
            f'{len(snapshot.views)} views, {len(snapshot.enums)} enum types, '
            f'{len(snapshot.data)} tables digested, {rows} rows'
        )
    lines.append('')
    if comparison.equal:
        lines.append('no difference outside the classes of expected difference')
    else:
        lines.append(f'{len(comparison.differences)} differences:')
        lines.extend(f'  {difference.describe()}' for difference in comparison.differences)
    lines.append('')
    lines.append('compared by rule or left out, by class of expected difference:')
    for key, expected in EXPECTED.items():
        found = comparison.expected.get(key, [])
        lines.append(f'  {key}: {len(found)} objects; {expected.rule}; because {expected.reason}')
        lines.extend(f'    {line}' for line in found[:LISTED_OBJECTS])
        if len(found) > LISTED_OBJECTS:
            lines.append(f'    and {len(found) - LISTED_OBJECTS} more')
    return '\n'.join(lines) + '\n'


def report_json(
    first: SchemaSnapshot,
    second: SchemaSnapshot,
    plans: Sequence[dict[str, DigestPlan]],
    comparison: Comparison,
) -> dict[str, Any]:
    """Return everything the comparison read and found, for its report file.

    Parameters:
        first: The first schema's snapshot.
        second: The second's.
        plans: Each schema's digest plans.
        comparison: What `compare_snapshots` found.

    Returns:
        ``equal``, the differences, the classes with what each did, and both snapshots
        with the columns each table's digest left out.
    """
    return {
        'equal': comparison.equal,
        'differences': [difference.__dict__ for difference in comparison.differences],
        'expected': {
            key: {
                'rule': expected.rule,
                'reason': expected.reason,
                'objects': comparison.expected.get(key, []),
            }
            for key, expected in EXPECTED.items()
        },
        'snapshots': [snapshot_to_json(first), snapshot_to_json(second)],
        'left_out_columns': [
            {name: list(plan.left_out) for name, plan in side.items()} for side in plans
        ],
        'by_rule_columns': [
            {name: list(plan.by_rule) for name, plan in side.items() if plan.by_rule}
            for side in plans
        ],
    }


def compare_schemas(
    server: PostgresServer, first: tuple[str, str], second: tuple[str, str], *, data: bool
) -> tuple[SchemaSnapshot, SchemaSnapshot, list[dict[str, DigestPlan]], Comparison]:
    """Read two schemas of one server and compare them.

    Parameters:
        server: The owned PostgreSQL server, running.
        first: The first schema's database and name.
        second: The second's.
        data: Whether to compare the rows as well as the structure.

    Returns:
        Both snapshots, both sides' digest plans, and the comparison.
    """
    snapshots = []
    plans = []
    for database, schema in (first, second):
        with contextlib.closing(server.connect(database)) as connection:
            snapshot, plan = read_snapshot(connection, database=database, schema=schema, data=data)
        snapshots.append(snapshot)
        plans.append(plan)
    comparison = compare_snapshots(snapshots[0], snapshots[1])
    for name, table_plan in sorted(plans[0].items()):
        for column, key in (*table_plan.left_out, *table_plan.by_rule):
            comparison.note(key, f'{name}.{column}')
    return snapshots[0], snapshots[1], plans, comparison


def main(argv: Sequence[str] | None = None) -> int:
    """Compare two PostgreSQL schemas and print every difference.

    Parameters:
        argv: The arguments, or None for the command line's.

    Returns:
        0 when the schemas are equal outside the classes of expected difference,
        `DIFFERENT_EXIT` when they differ, `REFUSED_EXIT` when the comparison could not
        be made (the reason goes to standard error).
    """
    parser = argparse.ArgumentParser(
        prog='python -m benchmarks.pg_compare',
        description='Compare two schemas of the harness-owned PostgreSQL server: tables, '
        'columns, indexes, constraints, views, enum types, collations, sequences and rows.',
    )
    parser.add_argument('first', type=parse_side, help='DATABASE:SCHEMA, such as a copy')
    parser.add_argument('second', type=parse_side, help='DATABASE:SCHEMA, such as an import')
    parser.add_argument(
        '--structure-only', action='store_true', help='compare the structure, not the rows'
    )
    parser.add_argument(
        '--report', type=Path, default=None, help='write everything read and found as JSON'
    )
    parser.add_argument(
        '--server-file',
        type=Path,
        default=SERVER_TOML,
        help='a file in the form of server.toml naming the PostgreSQL server, in place of '
        'scenarios/server.toml',
    )
    args = parser.parse_args(argv)
    try:
        server = PostgresServer(load_postgres_config(path=args.server_file.expanduser()))
        if server.pid() is None:
            raise ServerError(
                f'no PostgreSQL server of {server.config.datadir} is running: start it with '
                '`python -m benchmarks.pg_server start`'
            )
        with server.held():
            first, second, plans, comparison = compare_schemas(
                server, args.first, args.second, data=not args.structure_only
            )
    except (ServerError, ValueError, OSError, psycopg.Error) as error:
        # An OSError is a file the command cannot read, the server file among them.
        sys.stderr.write(f'{parser.prog}: {error}\n')
        return REFUSED_EXIT
    sys.stdout.write(render_report(first, second, comparison))
    if args.report is not None:
        try:
            args.report.write_text(
                json.dumps(report_json(first, second, plans, comparison), indent=1, default=str)
                + '\n',
                encoding='utf-8',
            )
        except OSError as error:
            sys.stderr.write(f'{parser.prog}: cannot write the report {args.report}: {error}\n')
            return REFUSED_EXIT
    return 0 if comparison.equal else DIFFERENT_EXIT
