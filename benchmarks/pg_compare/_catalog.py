"""Read one schema's structure from the PostgreSQL catalog.

Each definition is the server's own text, read on a connection whose search path is the
schema alone, so that the server writes the schema's own types, collations and tables
without it; the text a function always qualifies (``pg_get_indexdef`` names its table
with the schema) has the schema's quoted name and the dot after it taken out
(`unqualified`). Two schemas of different names that hold the same objects therefore
read the same.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from benchmarks.brand_copy._pg_types import COLLATION_COLUMNS, collation_definition
from benchmarks.pg_compare._model import (
    ColumnShape,
    ConstraintShape,
    IndexShape,
    SchemaSnapshot,
    SequenceShape,
    TableShape,
    ViewShape,
)
from benchmarks.pg_dialect import quote_identifier

if TYPE_CHECKING:
    import psycopg

#: ``pg_class.relkind`` of the relations read as tables and as views.
TABLE_KINDS = ('r', 'p')
VIEW_KINDS = ('v',)

#: ``pg_attribute.attidentity``, as `ColumnShape.identity` writes it.
IDENTITY_KINDS = {'a': 'always', 'd': 'by default', '': ''}

#: The relations of the schema: tables and views.
_RELATIONS = (
    'SELECT c.oid, c.relname, c.relkind, c.relpersistence, c.reloptions FROM pg_class c '
    "WHERE c.relnamespace = %s AND c.relkind IN ('r', 'p', 'v') ORDER BY c.relname"
)

#: Every column of those relations, in order, with its default and collation.
_COLUMNS = (
    'SELECT a.attrelid, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, '
    'pg_get_expr(d.adbin, d.adrelid), a.attidentity, a.attgenerated, co.collname, '
    'cn.nspname FROM pg_attribute a '
    'JOIN pg_class c ON c.oid = a.attrelid '
    'LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum '
    'LEFT JOIN pg_collation co ON co.oid = a.attcollation '
    'LEFT JOIN pg_namespace cn ON cn.oid = co.collnamespace '
    "WHERE c.relnamespace = %s AND c.relkind IN ('r', 'p', 'v') "
    'AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attrelid, a.attnum'
)

#: The sequences of the schema that a column of the schema owns, by that column.
_OWNED_SEQUENCES = (
    'SELECT s.relname, t.relname, a.attname FROM pg_depend d '
    'JOIN pg_class s ON s.oid = d.objid '
    'JOIN pg_class t ON t.oid = d.refobjid '
    'JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid '
    "WHERE d.classid = 'pg_class'::regclass AND d.refclassid = 'pg_class'::regclass "
    "AND s.relkind = 'S' AND d.deptype IN ('a', 'i') AND s.relnamespace = %s"
)

#: Every index of the schema's tables.
_INDEXES = (
    'SELECT i.indrelid, c.relname, pg_get_indexdef(i.indexrelid), i.indisunique, '
    'i.indisprimary, i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid '
    'WHERE c.relnamespace = %s'
)

#: Every constraint of the schema's tables.
_CONSTRAINTS = (
    'SELECT con.conrelid, con.conname, con.contype, pg_get_constraintdef(con.oid), '
    'con.convalidated, con.condeferrable FROM pg_constraint con '
    'WHERE con.connamespace = %s AND con.conrelid <> 0'
)

#: Every enum type's labels, in their order.
_ENUMS = (
    'SELECT t.typname, e.enumlabel FROM pg_type t JOIN pg_enum e ON e.enumtypid = t.oid '
    'WHERE t.typnamespace = %s ORDER BY t.typname, e.enumsortorder'
)

#: Every sequence's definition.
_SEQUENCES = (
    'SELECT c.relname, format_type(s.seqtypid, NULL), s.seqstart, s.seqincrement, '
    's.seqmin, s.seqmax, s.seqcycle FROM pg_sequence s JOIN pg_class c ON c.oid = s.seqrelid '
    'WHERE c.relnamespace = %s ORDER BY c.relname'
)


def _rows(connection: psycopg.Connection[Any], statement: str, parameters: Any = ()) -> list[Any]:
    """Run one statement and return its rows."""
    return list(connection.execute(statement, parameters).fetchall())


def unqualified(text: str, quoted_schema: str) -> str:
    """Take a schema's own qualification out of a definition.

    Parameters:
        text: The definition, as the server wrote it.
        quoted_schema: The schema's name as ``quote_ident`` writes it.

    Returns:
        The text with every ``<quoted schema>.`` removed.
    """
    return text.replace(f'{quoted_schema}.', '')


def schema_oid(connection: psycopg.Connection[Any], schema: str) -> int | None:
    """Return a schema's object id, or None when the database has no such schema.

    Parameters:
        connection: A connection to the database.
        schema: The schema.

    Returns:
        Its ``pg_namespace`` oid, or None.
    """
    found = _rows(connection, 'SELECT oid FROM pg_namespace WHERE nspname = %s', [schema])
    return None if len(found) == 0 else int(found[0][0])


def _collation(name: str | None, namespace: str | None, schema: str) -> str | None:
    """Write a column's collation: its name alone when it is the schema's own."""
    if name is None:
        return None
    if namespace == schema:
        return name
    return f'{namespace}.{name}'


def read_structure(
    connection: psycopg.Connection[Any], *, database: str, schema: str
) -> SchemaSnapshot:
    """Read a schema's tables, views, enum types, collations and sequences.

    The connection's search path is set to the schema for the reading; it is left so.

    Parameters:
        connection: An autocommit connection to the database holding the schema.
        database: The database's name, which the snapshot records.
        schema: The schema.

    Returns:
        The snapshot, with no data.

    Raises:
        ValueError: If the database has no such schema.
    """
    oid = schema_oid(connection, schema)
    if oid is None:
        raise ValueError(f'database {database} has no schema {schema}')
    connection.execute(f'SET search_path = {quote_identifier(schema)}')
    quoted = str(_rows(connection, 'SELECT quote_ident(%s)', [schema])[0][0])
    version = str(_rows(connection, 'SHOW server_version')[0][0])
    relations = _rows(connection, _RELATIONS, [oid])
    owners = {
        str(sequence): (str(table), str(column))
        for sequence, table, column in _rows(connection, _OWNED_SEQUENCES, [oid])
    }
    owned_by_column = {owner: sequence for sequence, owner in owners.items()}
    names = {int(row[0]): str(row[1]) for row in relations}
    columns: dict[int, list[ColumnShape]] = {relid: [] for relid in names}
    for relid, name, type_, not_null, default, identity, generated, coll, coll_ns in _rows(
        connection, _COLUMNS, [oid]
    ):
        written = None if default is None else unqualified(str(default), quoted)
        if generated != '' and written is not None:
            written = f'GENERATED ALWAYS AS ({written}) STORED'
        columns[int(relid)].append(
            ColumnShape(
                name=str(name),
                type=unqualified(str(type_), quoted),
                collation=_collation(coll, coll_ns, schema),
                not_null=bool(not_null),
                default=written,
                identity=IDENTITY_KINDS[str(identity)],
                identity_sequence=owned_by_column.get((names[int(relid)], str(name)))
                if identity != ''
                else None,
            )
        )
    indexes: dict[int, dict[str, IndexShape]] = {relid: {} for relid in names}
    for relid, name, definition, unique, primary, valid in _rows(connection, _INDEXES, [oid]):
        indexes[int(relid)][str(name)] = IndexShape(
            definition=unqualified(str(definition), quoted),
            unique=bool(unique),
            primary=bool(primary),
            valid=bool(valid),
        )
    constraints: dict[int, dict[str, ConstraintShape]] = {relid: {} for relid in names}
    for relid, name, kind, definition, validated, deferrable in _rows(
        connection, _CONSTRAINTS, [oid]
    ):
        constraints[int(relid)][str(name)] = ConstraintShape(
            kind=str(kind),
            definition=unqualified(str(definition), quoted),
            validated=bool(validated),
            deferrable=bool(deferrable),
        )
    tables: dict[str, TableShape] = {}
    views: dict[str, ViewShape] = {}
    for relid, name, kind, persistence, options in relations:
        if kind in TABLE_KINDS:
            tables[str(name)] = TableShape(
                columns=tuple(columns[int(relid)]),
                indexes=indexes[int(relid)],
                constraints=constraints[int(relid)],
                persistence=str(persistence),
            )
        else:
            definition = _rows(connection, 'SELECT pg_get_viewdef(%s::oid)', [int(relid)])[0][0]
            views[str(name)] = ViewShape(
                columns=tuple(columns[int(relid)]),
                definition=unqualified(str(definition), quoted),
                options=tuple(sorted(str(option) for option in options or ())),
            )
    enums: dict[str, list[str]] = {}
    for type_name, label in _rows(connection, _ENUMS, [oid]):
        enums.setdefault(str(type_name), []).append(str(label))
    collations = {}
    for row in _rows(
        connection,
        f'SELECT {COLLATION_COLUMNS} FROM pg_collation co '  # nosec B608 - fixed columns
        'JOIN pg_namespace cn ON cn.oid = co.collnamespace WHERE co.collnamespace = %s',
        [oid],
    ):
        definition = collation_definition(row)
        collations[definition['name']] = {
            key: value for key, value in definition.items() if key not in ('schema', 'version')
        }
    sequences = {}
    for name, type_, start, increment, minimum, maximum, cycle in _rows(
        connection, _SEQUENCES, [oid]
    ):
        last, called = _rows(
            connection,
            f'SELECT last_value, is_called FROM {quote_identifier(schema)}.'  # nosec B608 - quoted identifiers
            f'{quote_identifier(str(name))}',
        )[0]
        owner = owners.get(str(name))
        sequences[str(name)] = SequenceShape(
            type=str(type_),
            start=int(start),
            increment=int(increment),
            minimum=int(minimum),
            maximum=int(maximum),
            cycle=bool(cycle),
            next_value=int(last) + int(increment) if called else int(last),
            owner=None if owner is None else f'{owner[0]}.{owner[1]}',
        )
    return SchemaSnapshot(
        database=database,
        schema=schema,
        server_version=version,
        tables=tables,
        views=views,
        enums={name: tuple(labels) for name, labels in enums.items()},
        collations=collations,
        sequences=sequences,
    )
