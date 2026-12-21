"""What the comparer reads of one schema: its structure and a digest of its rows.

Everything here is plain data, so that a snapshot read from a server and one written by
hand for a test are compared by the same code (`benchmarks.pg_compare._diff`), and so that
a snapshot can be written to a report as JSON and read back (`snapshot_to_json`,
`snapshot_from_json`).

Definitions are the server's own text (``format_type``, ``pg_get_expr``,
``pg_get_indexdef``, ``pg_get_constraintdef``, ``pg_get_viewdef``, ``pg_get_triggerdef``,
``pg_get_ruledef``, ``pg_get_statisticsobjdef``, ``pg_get_functiondef``) read with the
schema alone on the search path, and with every qualification by the schema's own name
taken out, so that the same object in two schemas of different names reads the same
(`benchmarks.pg_compare._catalog`). Owners are role names and privileges the text of each
``aclitem``, sorted; an object whose privileges were never changed reads as its kind's
default privileges for its owner (``acldefault``), as the server treats it.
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
        default: Its default expression, or None; a generated column's is
            ``GENERATED ALWAYS AS (<expression>) STORED`` or ``VIRTUAL``.
        identity: ``always``, ``by default``, or empty for no identity.
        identity_sequence: The name of the sequence an identity draws from, or None.
        statistics: Its statistics target, or None for the server's default.
        storage: ``pg_attribute.attstorage``: ``p``, ``e``, ``m`` or ``x``.
        compression: ``pg_attribute.attcompression``: empty for the server's default.
        options: Its attribute options (``n_distinct=...``), sorted.
        privileges: Its column privileges, each ``aclitem`` as text, sorted.
        local: Whether it is defined by the relation itself rather than only inherited.
        inherited: How many parents it is inherited from.
    """

    name: str
    type: str
    collation: str | None = None
    not_null: bool = False
    default: str | None = None
    identity: str = ''
    identity_sequence: str | None = None
    statistics: int | None = None
    storage: str = ''
    compression: str = ''
    options: tuple[str, ...] = ()
    privileges: tuple[str, ...] = ()
    local: bool = True
    inherited: int = 0


@dataclass(frozen=True)
class IndexShape:
    """One index of a table, the primary key's and every ``upper()`` twin among them.

    Attributes:
        definition: ``pg_get_indexdef``, the schema's own name taken out; its storage
            parameters are in it.
        unique: Whether it is unique.
        primary: Whether it is the primary key's.
        valid: Whether the server counts it valid.
        tablespace: Its tablespace, or None for the database's default.
        clustered: Whether its table is marked to be clustered on it.
        replica_identity: Whether it is its table's replica identity.
        statistics: The statistics target of each of its columns that has one, as
            ``<column number>=<target>``.
    """

    definition: str
    unique: bool = False
    primary: bool = False
    valid: bool = True
    tablespace: str | None = None
    clustered: bool = False
    replica_identity: bool = False
    statistics: tuple[str, ...] = ()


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
        initially_deferred: Whether it is deferred until it is told otherwise.
        no_inherit: Whether it is not inherited by a child table.
        local: Whether it is defined by the table itself rather than only inherited.
        inherited: How many parents it is inherited from.
        enforced: Whether it is enforced (``NOT ENFORCED``, PostgreSQL 18 and later).
    """

    kind: str
    definition: str
    validated: bool = True
    deferrable: bool = False
    initially_deferred: bool = False
    no_inherit: bool = False
    local: bool = True
    inherited: int = 0
    enforced: bool = True


@dataclass(frozen=True)
class ObjectShape:
    """One object compared by its definition and a few facts about it.

    A trigger, a rule, a row-security policy, an extended statistics object, or any
    object of a kind the import never makes (`SchemaSnapshot.objects`).

    Attributes:
        definition: Its definition, the schema's own name taken out, as the server writes
            it where it has a function for it, else as the comparer writes it from the
            catalog.
        facts: What else is compared, by name: a trigger's or rule's ``enabled`` state,
            a statistics object's ``target``, an object's ``owner`` and ``privileges``.
    """

    definition: str
    facts: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TableShape:
    """One base table.

    Attributes:
        columns: Its columns, in order.
        indexes: Its indexes, by name.
        constraints: Its constraints but NOT NULL, by name.
        persistence: ``pg_class.relpersistence``: ``p`` for a logged table.
        kind: ``pg_class.relkind``: ``r``, or ``p`` for a partitioned table.
        options: Its storage parameters, sorted, its TOAST table's after them as
            ``toast.<name>=<value>``.
        access_method: Its table access method (``heap``).
        tablespace: Its tablespace, or None for the database's default.
        replica_identity: ``pg_class.relreplident``: ``d``, ``n``, ``f`` or ``i``.
        row_security: Whether row security is enabled.
        force_row_security: Whether row security applies to its owner as well.
        of_type: The composite type a typed table is of, or None.
        inherits: The tables it inherits from, in order.
        partition_key: A partitioned table's key (``pg_get_partkeydef``), or None.
        partition_bound: A partition's bound (``FOR VALUES ...``), or None.
        not_null: Its NOT NULL constraints (PostgreSQL 18 and later), by column.
        not_null_names: Those constraints' names, by column: read, not compared.
        triggers: Its triggers but those the server makes for its foreign keys, by name.
        rules: Its rules, by name.
        policies: Its row-security policies, by name.
        statistics: The extended statistics objects on it, by name.
        owner_role: The role that owns it.
        privileges: Its privileges, each ``aclitem`` as text, sorted.
    """

    columns: tuple[ColumnShape, ...]
    indexes: dict[str, IndexShape] = field(default_factory=dict)
    constraints: dict[str, ConstraintShape] = field(default_factory=dict)
    persistence: str = 'p'
    kind: str = 'r'
    options: tuple[str, ...] = ()
    access_method: str | None = None
    tablespace: str | None = None
    replica_identity: str = 'd'
    row_security: bool = False
    force_row_security: bool = False
    of_type: str | None = None
    inherits: tuple[str, ...] = ()
    partition_key: str | None = None
    partition_bound: str | None = None
    not_null: dict[str, ConstraintShape] = field(default_factory=dict)
    not_null_names: dict[str, str] = field(default_factory=dict)
    triggers: dict[str, ObjectShape] = field(default_factory=dict)
    rules: dict[str, ObjectShape] = field(default_factory=dict)
    policies: dict[str, ObjectShape] = field(default_factory=dict)
    statistics: dict[str, ObjectShape] = field(default_factory=dict)
    owner_role: str = ''
    privileges: tuple[str, ...] = ()


@dataclass(frozen=True)
class ViewShape:
    """One view.

    Attributes:
        columns: Its columns, in order.
        definition: ``pg_get_viewdef``, the schema's own name taken out.
        options: Its ``reloptions``, sorted (``security_invoker=true``, say).
        triggers: Its triggers, by name.
        rules: Its rules but the one that makes it a view, by name.
        owner_role: The role that owns it.
        privileges: Its privileges, each ``aclitem`` as text, sorted.
    """

    columns: tuple[ColumnShape, ...]
    definition: str
    options: tuple[str, ...] = ()
    triggers: dict[str, ObjectShape] = field(default_factory=dict)
    rules: dict[str, ObjectShape] = field(default_factory=dict)
    owner_role: str = ''
    privileges: tuple[str, ...] = ()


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
        cache: How many values a session draws at once.
        persistence: ``pg_class.relpersistence``: ``p`` for a logged sequence.
        owner_role: The role that owns it.
        privileges: Its privileges, each ``aclitem`` as text, sorted.
    """

    type: str
    start: int
    increment: int
    minimum: int
    maximum: int
    cycle: bool
    next_value: int
    owner: str | None = None
    cache: int = 1
    persistence: str = 'p'
    owner_role: str = ''
    privileges: tuple[str, ...] = ()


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
            and the provider's version) with its ``owner``.
        sequences: Its sequences, by name.
        data: Each table's rows, by name; empty when the data was not read.
        owner_role: The role that owns the schema.
        privileges: The schema's privileges, each ``aclitem`` as text, sorted.
        comments: Every comment on the schema or an object in it, by the object's kind
            and identity (``table column obs_pds.id``); the schema's own is ``schema``.
        security_labels: Every security label on the schema or an object in it, by its
            provider, the object's kind and identity.
        objects: Every object of the schema not compared above, by its kind and
            identity (``function f(integer)``): every type, with its owner and
            privileges, and every object of a kind the import never makes
            (`benchmarks.pg_compare._objects`).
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
    owner_role: str = ''
    privileges: tuple[str, ...] = ()
    comments: dict[str, str] = field(default_factory=dict)
    security_labels: dict[str, str] = field(default_factory=dict)
    objects: dict[str, ObjectShape] = field(default_factory=dict)


def snapshot_to_json(snapshot: SchemaSnapshot) -> dict[str, Any]:
    """Return a snapshot as JSON-ready data.

    Parameters:
        snapshot: The snapshot.

    Returns:
        Its fields, nested dataclasses as dictionaries and tuples as lists.
    """
    return dataclasses.asdict(snapshot)


def _frozen(value: Any) -> Any:
    """Return a JSON value with every list as a tuple, as the model holds sequences."""
    if isinstance(value, list):
        return tuple(_frozen(item) for item in value)
    if isinstance(value, dict):
        return {key: _frozen(item) for key, item in value.items()}
    return value


def _shape[Shape](cls: type[Shape], raw: dict[str, Any]) -> Shape:
    """Build a dataclass of plain fields from JSON, each list as a tuple."""
    return cls(**{key: _frozen(value) for key, value in raw.items()})


def _shapes[Shape](cls: type[Shape], raw: dict[str, dict[str, Any]]) -> dict[str, Shape]:
    """Build a mapping of dataclasses of plain fields from JSON."""
    return {key: _shape(cls, value) for key, value in raw.items()}


def _columns(raw: list[dict[str, Any]]) -> tuple[ColumnShape, ...]:
    """Read columns back from JSON."""
    return tuple(_shape(ColumnShape, column) for column in raw)


def _table(raw: dict[str, Any]) -> TableShape:
    """Read a table back from JSON."""
    nested: dict[str, Any] = {
        'columns': _columns(raw['columns']),
        'indexes': _shapes(IndexShape, raw['indexes']),
        'constraints': _shapes(ConstraintShape, raw['constraints']),
        'not_null': _shapes(ConstraintShape, raw['not_null']),
        **{key: _shapes(ObjectShape, raw[key]) for key in _TABLE_OBJECTS},
    }
    plain = {key: _frozen(value) for key, value in raw.items() if key not in nested}
    return TableShape(**nested, **plain)


def _view(raw: dict[str, Any]) -> ViewShape:
    """Read a view back from JSON."""
    nested: dict[str, Any] = {
        'columns': _columns(raw['columns']),
        'triggers': _shapes(ObjectShape, raw['triggers']),
        'rules': _shapes(ObjectShape, raw['rules']),
    }
    plain = {key: _frozen(value) for key, value in raw.items() if key not in nested}
    return ViewShape(**nested, **plain)


#: The fields of a table that hold objects compared by `ObjectShape`.
_TABLE_OBJECTS = ('triggers', 'rules', 'policies', 'statistics')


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
        tables={name: _table(table) for name, table in raw['tables'].items()},
        views={name: _view(view) for name, view in raw['views'].items()},
        enums={name: tuple(labels) for name, labels in raw['enums'].items()},
        collations=dict(raw['collations']),
        sequences=_shapes(SequenceShape, raw['sequences']),
        data={
            name: TableData(
                rows=table['rows'],
                digest=table['digest'],
                columns=_shapes(ColumnDigest, table['columns']),
                largest_ids=dict(table['largest_ids']),
            )
            for name, table in raw['data'].items()
        },
        owner_role=raw['owner_role'],
        privileges=tuple(raw['privileges']),
        comments=dict(raw['comments']),
        security_labels=dict(raw['security_labels']),
        objects=_shapes(ObjectShape, raw['objects']),
    )
