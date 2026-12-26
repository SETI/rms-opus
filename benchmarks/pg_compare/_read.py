"""Read a whole snapshot of one schema: its structure, then its rows reduced.

Everything is read in one ``REPEATABLE READ`` read-only transaction, so the structure and
every table's figures are of one moment of the schema.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

from benchmarks.pg_compare._catalog import read_structure
from benchmarks.pg_compare._data import (
    DigestedColumn,
    create_canonical_json,
    read_table_data,
    render,
    render_unordered,
)
from benchmarks.pg_compare._rules import (
    UNORDERED_LIST,
    column_left_out,
    table_left_out,
    unordered_list,
)
from opus_import.importdb.pg_layout.names import quote_identifier

if TYPE_CHECKING:
    from collections.abc import Collection

    import psycopg

    from benchmarks.pg_compare._model import SchemaSnapshot, TableShape


@dataclasses.dataclass(frozen=True)
class DigestPlan:
    """How one table's rows are reduced.

    Attributes:
        columns: The columns digested, in the table's order.
        identities: The identity columns whose largest value is read.
        left_out: Each column left out of the rows, with the key of the class that
            leaves it out.
        by_rule: Each column digested by a class's rule rather than its type's, with
            the class's key.
    """

    columns: tuple[DigestedColumn, ...]
    identities: tuple[str, ...]
    left_out: tuple[tuple[str, str], ...]
    by_rule: tuple[tuple[str, str], ...] = ()


def digest_plan(name: str, table: TableShape, enums: Collection[str]) -> DigestPlan:
    """Decide how a table's rows are reduced.

    Parameters:
        name: The table.
        table: Its structure.
        enums: The schema's enum types.

    Returns:
        Every column digested by its type's rendering, but those a class of expected
        difference leaves out, and those whose JSON list it compares unordered
        (`benchmarks.pg_compare._data.render_unordered`).

    Raises:
        ValueError: For a column of a type no rule renders.
    """
    columns = []
    left_out = []
    by_rule = []
    for column in table.columns:
        expected = column_left_out(name, column)
        if expected is not None:
            left_out.append((column.name, expected.key))
            continue
        expression = f't.{quote_identifier(column.name)}'
        path = unordered_list(name, column)
        if path is None:
            rendered = render(expression, column.type, enums)
        else:
            rendered = render_unordered(expression, column.type, path)
            by_rule.append((column.name, UNORDERED_LIST.key))
        columns.append(DigestedColumn(name=column.name, rendered=rendered))
    identities = tuple(column.name for column in table.columns if column.identity != '')
    return DigestPlan(
        columns=tuple(columns),
        identities=identities,
        left_out=tuple(left_out),
        by_rule=tuple(by_rule),
    )


def read_snapshot(
    connection: psycopg.Connection[Any], *, database: str, schema: str, data: bool = True
) -> tuple[SchemaSnapshot, dict[str, DigestPlan]]:
    """Read a schema's structure and, unless told not to, its rows reduced.

    Parameters:
        connection: An autocommit connection to the database holding the schema; its
            search path is left set to the schema.
        database: The database's name.
        schema: The schema.
        data: Whether to read the rows.

    Returns:
        The snapshot, and each table's digest plan (empty when the rows were not read).
        A table a class of expected difference leaves out is not read.

    Raises:
        ValueError: If the database has no such schema, or a column has a type no rule
            renders.
    """
    if data:
        create_canonical_json(connection)
    with connection.transaction():
        connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        snapshot = read_structure(connection, database=database, schema=schema)
        plans = {}
        figures = {}
        if data:
            for name, table in snapshot.tables.items():
                if table_left_out(name) is not None:
                    continue
                plan = digest_plan(name, table, snapshot.enums)
                plans[name] = plan
                figures[name] = read_table_data(
                    connection, schema, name, plan.columns, plan.identities
                )
    return dataclasses.replace(snapshot, data=figures), plans
