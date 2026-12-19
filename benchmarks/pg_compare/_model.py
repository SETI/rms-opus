"""What the comparer reads of one schema: its structure and a digest of its rows.

Everything here is plain data, so that a snapshot read from a server and one written by
hand for a test are compared by the same code (`benchmarks.pg_compare._diff`), and so that
a snapshot can be written to a report as JSON and read back (`snapshot_to_json`,
`snapshot_from_json`).

Definitions are the server's own text (``format_type``, ``pg_get_expr``,
``pg_get_indexdef``, ``pg_get_constraintdef``, ``pg_get_viewdef``) read with the schema
alone on the search path, and with every qualification by the schema's own name taken
out, so that the same object in two schemas of different names reads the same
(`benchmarks.pg_compare._catalog`).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ColumnShape:
    """One column of a table or view.

    Attributes:
        name: The column's name.
        type: Its type, as ``format_type`` writes it.
        collation: Its collation: the name alone for one of the schema's own, the
            qualified name for any other, None for a type without one.
        not_null: Whether it refuses NULL.
        default: Its default expression, or None.
        identity: ``always``, ``by default``, or empty for no identity.
        identity_sequence: The name of the sequence an identity draws from, or None.
    """

    name: str
    type: str
    collation: str | None = None
    not_null: bool = False
    default: str | None = None
    identity: str = ''
    identity_sequence: str | None = None


@dataclass(frozen=True)
class IndexShape:
    """One index of a table, the primary key's and every ``upper()`` twin among them.

    Attributes:
        definition: ``pg_get_indexdef``, the schema's own name taken out.
        unique: Whether it is unique.
        primary: Whether it is the primary key's.
        valid: Whether the server counts it valid.
    """

    definition: str
    unique: bool = False
    primary: bool = False
    valid: bool = True


@dataclass(frozen=True)
class ConstraintShape:
    """One constraint of a table.

    Attributes:
        kind: ``pg_constraint.contype``: ``p``, ``u``, ``f``, ``c``, ``x``, or ``n``
            for the NOT NULL constraints PostgreSQL 18 and later record.
        definition: ``pg_get_constraintdef``, the schema's own name taken out; a
            foreign key's actions are in it.
        validated: Whether the server has validated it.
        deferrable: Whether it may be deferred.
    """

    kind: str
    definition: str
    validated: bool = True
    deferrable: bool = False


@dataclass(frozen=True)
class TableShape:
    """One base table.

    Attributes:
        columns: Its columns, in order.
        indexes: Its indexes, by name.
        constraints: Its constraints, by name.
        persistence: ``pg_class.relpersistence``: ``p`` for a logged table.
    """

    columns: tuple[ColumnShape, ...]
    indexes: dict[str, IndexShape] = field(default_factory=dict)
    constraints: dict[str, ConstraintShape] = field(default_factory=dict)
    persistence: str = 'p'


@dataclass(frozen=True)
class ViewShape:
    """One view.

    Attributes:
        columns: Its columns, in order.
        definition: ``pg_get_viewdef``, the schema's own name taken out.
        options: Its ``reloptions``, sorted (``security_invoker=true``, say).
    """

    columns: tuple[ColumnShape, ...]
    definition: str
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class SequenceShape:
    """One sequence of the schema.

    Attributes:
        type: The type of its values.
        start: Its start value.
        increment: Its increment.
        minimum: Its least value.
        maximum: Its largest value.
        cycle: Whether it cycles.
        next_value: The value its next draw gives.
        owner: The ``table.column`` it belongs to, or None.
    """

    type: str
    start: int
    increment: int
    minimum: int
    maximum: int
    cycle: bool
    next_value: int
    owner: str | None = None


@dataclass(frozen=True)
class ColumnDigest:
    """One column's values in a table, reduced.

    Attributes:
        nulls: How many are NULL.
        digest: The sum of the digests of its rendered values, as text.
    """

    nulls: int
    digest: str


@dataclass(frozen=True)
class TableData:
    """One table's rows, reduced to figures that do not depend on their order.

    Attributes:
        rows: How many rows it holds.
        digest: The sum of the digests of its rendered rows, as text.
        columns: Each digested column's figures, by name.
        largest_ids: Each identity column's largest value, None in an empty table.
    """

    rows: int
    digest: str
    columns: dict[str, ColumnDigest] = field(default_factory=dict)
    largest_ids: dict[str, int | None] = field(default_factory=dict)


@dataclass(frozen=True)
class SchemaSnapshot:
    """What the comparer read of one schema.

    Attributes:
        database: The database holding it.
        schema: The schema.
        server_version: The server's ``server_version``.
        tables: Its base tables, by name.
        views: Its views, by name.
        enums: Its enum types, each with its labels in order, by name.
        collations: The collations defined in it, by name, each as the catalog defines
            it (`benchmarks.brand_copy._pg_types.collation_definition`, less its schema
            and the provider's version).
        sequences: Its sequences, by name.
        data: Each table's rows, by name; empty when the data was not read.
    """

    database: str
    schema: str
    server_version: str
    tables: dict[str, TableShape] = field(default_factory=dict)
    views: dict[str, ViewShape] = field(default_factory=dict)
    enums: dict[str, tuple[str, ...]] = field(default_factory=dict)
    collations: dict[str, dict[str, Any]] = field(default_factory=dict)
    sequences: dict[str, SequenceShape] = field(default_factory=dict)
    data: dict[str, TableData] = field(default_factory=dict)


def snapshot_to_json(snapshot: SchemaSnapshot) -> dict[str, Any]:
    """Return a snapshot as JSON-ready data.

    Parameters:
        snapshot: The snapshot.

    Returns:
        Its fields, nested dataclasses as dictionaries and tuples as lists.
    """
    return dataclasses.asdict(snapshot)


def _columns(raw: list[dict[str, Any]]) -> tuple[ColumnShape, ...]:
    """Read columns back from JSON."""
    return tuple(ColumnShape(**column) for column in raw)


def snapshot_from_json(raw: dict[str, Any]) -> SchemaSnapshot:
    """Read a snapshot back from what `snapshot_to_json` wrote.

    Parameters:
        raw: The JSON data.

    Returns:
        The snapshot.
    """
    return SchemaSnapshot(
        database=raw['database'],
        schema=raw['schema'],
        server_version=raw['server_version'],
        tables={
            name: TableShape(
                columns=_columns(table['columns']),
                indexes={key: IndexShape(**value) for key, value in table['indexes'].items()},
                constraints={
                    key: ConstraintShape(**value) for key, value in table['constraints'].items()
                },
                persistence=table['persistence'],
            )
            for name, table in raw['tables'].items()
        },
        views={
            name: ViewShape(
                columns=_columns(view['columns']),
                definition=view['definition'],
                options=tuple(view['options']),
            )
            for name, view in raw['views'].items()
        },
        enums={name: tuple(labels) for name, labels in raw['enums'].items()},
        collations=dict(raw['collations']),
        sequences={name: SequenceShape(**value) for name, value in raw['sequences'].items()},
        data={
            name: TableData(
                rows=table['rows'],
                digest=table['digest'],
                columns={key: ColumnDigest(**value) for key, value in table['columns'].items()},
                largest_ids=dict(table['largest_ids']),
            )
            for name, table in raw['data'].items()
        },
    )
