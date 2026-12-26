"""Read one schema's structure from the PostgreSQL catalog.

Each definition is the server's own text, read on a connection whose search path is the
schema alone, so that the server writes the schema's own types, collations and tables
without it; the text a function always qualifies (``pg_get_indexdef`` names its table
with the schema) has the schema's quoted name and the dot after it taken out wherever
they qualify an identifier (`benchmarks.pg_compare._sql_text.unqualified`); string
literals, quoted identifiers and dollar-quoted bodies are left as written. Two schemas of
different names that hold the same objects therefore read the same.

This module reads the schema's tables, views and sequences, everything that hangs off
them, its enum types and collations, and the schema's own owner and privileges; what else
the schema holds is read by `benchmarks.pg_compare._objects`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from benchmarks.brand_copy._pg_types import COLLATION_COLUMNS, collation_definition
from benchmarks.pg_compare._model import (
    ColumnShape,
    ConstraintShape,
    IndexShape,
    ObjectShape,
    SchemaSnapshot,
    SequenceShape,
    TableShape,
    ViewShape,
)
from benchmarks.pg_compare._objects import read_objects
from benchmarks.pg_compare._sql_text import unqualified
from opus_import.importdb.pg_layout.names import quote_identifier

if TYPE_CHECKING:
    import psycopg

#: ``pg_class.relkind`` of the relations read as tables, as views and as sequences.
TABLE_KINDS = ('r', 'p')
VIEW_KINDS = ('v',)
SEQUENCE_KINDS = ('S',)

#: ``pg_attribute.attidentity``, as `ColumnShape.identity` writes it.
IDENTITY_KINDS = {'a': 'always', 'd': 'by default', '': ''}

#: ``pg_attribute.attgenerated``, as a generated column's default ends.
GENERATED_KINDS = {'s': 'STORED', 'v': 'VIRTUAL'}

#: ``pg_policy.polcmd``, as a policy's definition writes it.
POLICY_COMMANDS = {'r': 'SELECT', 'a': 'INSERT', 'w': 'UPDATE', 'd': 'DELETE', '*': 'ALL'}

#: What `_POLICIES` reads a policy's role 0, every role, as. The server reserves the name.
PUBLIC_ROLE = 'public'

#: The attribute option key the server reserves for a column's version, which it sets
#: itself when the column is made (``ATTRIBUTE_VERSION_ATTOPTION`` of its
#: ``catalog/pg_attribute.h``): the same column made at two moments has two values, and
#: ``pg_dump`` does not write it. It is left out of a column's options.
ATTRIBUTE_VERSION_OPTION = 'pg_attver'

#: The first ``server_version_num`` whose catalog records ``conenforced``.
ENFORCED_SINCE = 180000

#: The relations of the schema: tables, views and sequences, each with its storage
#: parameters (its TOAST table's apart), access method, tablespace, replica identity,
#: row security, the type a typed table is of, partitioning, owner and privileges.
_RELATIONS = (
    'SELECT c.oid, c.relname, c.relkind, c.relpersistence, c.reloptions, tc.reloptions, '
    'am.amname, ts.spcname, c.relreplident, c.relrowsecurity, c.relforcerowsecurity, '
    'CASE WHEN c.reloftype <> 0 THEN format_type(c.reloftype, NULL) END, '
    "CASE WHEN c.relkind = 'p' THEN pg_get_partkeydef(c.oid) END, "
    'pg_get_expr(c.relpartbound, c.oid), pg_get_userbyid(c.relowner), '
    "coalesce(c.relacl, acldefault((CASE WHEN c.relkind = 'S' THEN 's' ELSE 'r' END)::\"char\", "
    'c.relowner))::text[] '
    'FROM pg_class c LEFT JOIN pg_class tc ON tc.oid = c.reltoastrelid '
    'LEFT JOIN pg_am am ON am.oid = c.relam '
    'LEFT JOIN pg_tablespace ts ON ts.oid = c.reltablespace '
    "WHERE c.relnamespace = %s AND c.relkind IN ('r', 'p', 'v', 'S') ORDER BY c.relname"
)

#: Each table's parents, in order, qualified when outside the schema.
_PARENTS = (
    'SELECT i.inhrelid, p.relname, pn.nspname FROM pg_inherits i '
    'JOIN pg_class c ON c.oid = i.inhrelid JOIN pg_class p ON p.oid = i.inhparent '
    'JOIN pg_namespace pn ON pn.oid = p.relnamespace '
    'WHERE c.relnamespace = %s ORDER BY i.inhrelid, i.inhseqno'
)

#: Every column of the tables and views, in order, with its default, collation,
#: statistics target, storage, compression, options and privileges.
_COLUMNS = (
    'SELECT a.attrelid, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, '
    'pg_get_expr(d.adbin, d.adrelid), a.attidentity, a.attgenerated, co.collname, '
    'cn.nspname, CASE WHEN a.attstattarget >= 0 THEN a.attstattarget END, a.attstorage, '
    'a.attcompression, a.attoptions, a.attacl::text[], a.attislocal, a.attinhcount '
    'FROM pg_attribute a '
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

#: Every index of the schema's tables, with its tablespace, marks, and the statistics
#: target of each of its columns that has one.
_INDEXES = (
    'SELECT i.indrelid, c.relname, pg_get_indexdef(i.indexrelid), i.indisunique, '
    'i.indisprimary, i.indisvalid, ts.spcname, i.indisclustered, i.indisreplident, '
    "ARRAY(SELECT ia.attnum || '=' || ia.attstattarget FROM pg_attribute ia "
    'WHERE ia.attrelid = i.indexrelid AND ia.attstattarget >= 0 ORDER BY ia.attnum) '
    'FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid '
    'JOIN pg_class t ON t.oid = i.indrelid '
    'LEFT JOIN pg_tablespace ts ON ts.oid = c.reltablespace '
    "WHERE c.relnamespace = %s AND t.relkind IN ('r', 'p')"
)

#: Every constraint of the schema's tables, with the column a NOT NULL one is of.
_CONSTRAINTS = (
    'SELECT con.conrelid, con.conname, con.contype, pg_get_constraintdef(con.oid), '
    'con.convalidated, con.condeferrable, con.condeferred, con.connoinherit, '
    'con.conislocal, con.coninhcount, {enforced}, '
    "CASE WHEN con.contype = 'n' THEN (SELECT a.attname FROM pg_attribute a "
    'WHERE a.attrelid = con.conrelid AND a.attnum = con.conkey[1]) END '
    'FROM pg_constraint con JOIN pg_class t ON t.oid = con.conrelid '
    "WHERE con.connamespace = %s AND t.relkind IN ('r', 'p')"
)

#: Every trigger of the schema's tables and views but those the server makes for a
#: foreign key.
_TRIGGERS = (
    'SELECT t.tgrelid, t.tgname, pg_get_triggerdef(t.oid), t.tgenabled FROM pg_trigger t '
    'JOIN pg_class c ON c.oid = t.tgrelid '
    "WHERE c.relnamespace = %s AND c.relkind IN ('r', 'p', 'v') AND NOT t.tgisinternal"
)

#: Every rule of the schema's tables and views but the one that makes a view.
_RULES = (
    'SELECT r.ev_class, r.rulename, pg_get_ruledef(r.oid), r.ev_enabled FROM pg_rewrite r '
    'JOIN pg_class c ON c.oid = r.ev_class '
    "WHERE c.relnamespace = %s AND c.relkind IN ('r', 'p', 'v') "
    "AND NOT (c.relkind = 'v' AND r.rulename = '_RETURN')"
)

#: Every row-security policy of the schema's tables.
_POLICIES = (
    'SELECT p.polrelid, p.polname, p.polcmd, p.polpermissive, '
    "ARRAY(SELECT CASE WHEN r = 0 THEN 'public' ELSE pg_get_userbyid(r) END "
    'FROM unnest(p.polroles) AS r ORDER BY 1), '
    'pg_get_expr(p.polqual, p.polrelid), pg_get_expr(p.polwithcheck, p.polrelid) '
    'FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid WHERE c.relnamespace = %s'
)

#: Every extended statistics object on the schema's tables, wherever it is.
_STATISTICS = (
    'SELECT s.stxrelid, s.stxname, pg_get_statisticsobjdef(s.oid), '
    'CASE WHEN s.stxstattarget >= 0 THEN s.stxstattarget END, pg_get_userbyid(s.stxowner) '
    'FROM pg_statistic_ext s JOIN pg_class c ON c.oid = s.stxrelid '
    "WHERE c.relnamespace = %s AND c.relkind IN ('r', 'p')"
)

#: Every enum type's labels, in their order.
_ENUMS = (
    'SELECT t.typname, e.enumlabel FROM pg_type t JOIN pg_enum e ON e.enumtypid = t.oid '
    'WHERE t.typnamespace = %s ORDER BY t.typname, e.enumsortorder'
)

#: What a collation defines beyond `COLLATION_COLUMNS`: libc's character classification,
#: the encoding, ICU's tailoring rules, and the owner.
_COLLATION_FACTS = (
    "SELECT co.collname, co.collctype, co.collencoding, to_jsonb(co) ->> 'collicurules', "
    'pg_get_userbyid(co.collowner) FROM pg_collation co WHERE co.collnamespace = %s'
)

#: Every sequence's definition.
_SEQUENCES = (
    'SELECT c.relname, format_type(s.seqtypid, NULL), s.seqstart, s.seqincrement, '
    's.seqmin, s.seqmax, s.seqcycle, s.seqcache FROM pg_sequence s '
    'JOIN pg_class c ON c.oid = s.seqrelid WHERE c.relnamespace = %s ORDER BY c.relname'
)

#: The schema's owner and privileges.
_SCHEMA = (
    "SELECT pg_get_userbyid(nspowner), coalesce(nspacl, acldefault('n', nspowner))::text[] "
    'FROM pg_namespace WHERE oid = %s'
)


def rows(connection: psycopg.Connection[Any], statement: str, parameters: Any = ()) -> list[Any]:
    """Run one statement and return its rows.

    Parameters:
        connection: The connection.
        statement: The statement.
        parameters: Its parameters.

    Returns:
        Every row.
    """
    return list(connection.execute(statement, parameters).fetchall())


def texts(values: Any) -> tuple[str, ...]:
    """Return a catalog array (options, privileges) as sorted text, empty for NULL.

    Parameters:
        values: The array as the driver gives it, or None.

    Returns:
        Its elements as text, sorted.
    """
    return tuple(sorted(str(value) for value in values or ()))


def schema_oid(connection: psycopg.Connection[Any], schema: str) -> int | None:
    """Return a schema's object id, or None when the database has no such schema.

    Parameters:
        connection: A connection to the database.
        schema: The schema.

    Returns:
        Its ``pg_namespace`` oid, or None.
    """
    found = rows(connection, 'SELECT oid FROM pg_namespace WHERE nspname = %s', [schema])
    return None if len(found) == 0 else int(found[0][0])


def _collation(name: str | None, namespace: str | None, schema: str) -> str | None:
    """Write a column's collation: its name alone when it is the schema's own."""
    if name is None:
        return None
    if namespace == schema:
        return name
    return f'{namespace}.{name}'


def _by_relation[Shape](found: list[tuple[int, str, Shape]]) -> dict[int, dict[str, Shape]]:
    """Group named shapes by the relation each belongs to."""
    grouped: dict[int, dict[str, Shape]] = {}
    for relid, name, shape in found:
        grouped.setdefault(relid, {})[name] = shape
    return grouped


def _columns(
    connection: psycopg.Connection[Any],
    oid: int,
    *,
    schema: str,
    quoted: str,
    names: dict[int, str],
    owned_by_column: dict[tuple[str, str], str],
) -> dict[int, list[ColumnShape]]:
    """Read every column of the schema's tables and views, by relation."""
    columns: dict[int, list[ColumnShape]] = {}
    for row in rows(connection, _COLUMNS, [oid]):
        relid, name, type_, not_null, default, identity, generated, coll, coll_ns = row[:9]
        statistics, storage, compression, options, privileges, local, inherited = row[9:]
        written = None if default is None else unqualified(str(default), quoted)
        if generated != '' and written is not None:
            written = f'GENERATED ALWAYS AS ({written}) {GENERATED_KINDS[str(generated)]}'
        columns.setdefault(int(relid), []).append(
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
                statistics=None if statistics is None else int(statistics),
                storage=str(storage),
                compression=str(compression),
                options=tuple(
                    option
                    for option in texts(options)
                    if not option.startswith(f'{ATTRIBUTE_VERSION_OPTION}=')
                ),
                privileges=texts(privileges),
                local=bool(local),
                inherited=int(inherited),
            )
        )
    return columns


def _indexes(
    connection: psycopg.Connection[Any], oid: int, quoted: str
) -> dict[int, dict[str, IndexShape]]:
    """Read every index of the schema's tables, by table."""
    return _by_relation(
        [
            (
                int(relid),
                str(name),
                IndexShape(
                    definition=unqualified(str(definition), quoted),
                    unique=bool(unique),
                    primary=bool(primary),
                    valid=bool(valid),
                    tablespace=None if tablespace is None else str(tablespace),
                    clustered=bool(clustered),
                    replica_identity=bool(replica_identity),
                    statistics=tuple(str(target) for target in targets),
                ),
            )
            for (
                relid,
                name,
                definition,
                unique,
                primary,
                valid,
                tablespace,
                clustered,
                replica_identity,
                targets,
            ) in rows(connection, _INDEXES, [oid])
        ]
    )


def _constraints(
    connection: psycopg.Connection[Any], oid: int, quoted: str, version: int
) -> tuple[
    dict[int, dict[str, ConstraintShape]], dict[int, dict[str, tuple[str, ConstraintShape]]]
]:
    """Read every constraint of the schema's tables, by table.

    Returns:
        The constraints but NOT NULL by name, and the NOT NULL ones by column, each with
        its name.
    """
    enforced = 'con.conenforced' if version >= ENFORCED_SINCE else 'true'
    named: list[tuple[int, str, ConstraintShape]] = []
    by_column: list[tuple[int, str, tuple[str, ConstraintShape]]] = []
    for row in rows(connection, _CONSTRAINTS.format(enforced=enforced), [oid]):
        relid, name, kind, definition, validated, deferrable, deferred = row[:7]
        no_inherit, local, inherited, is_enforced, column = row[7:]
        shape = ConstraintShape(
            kind=str(kind),
            definition=unqualified(str(definition), quoted),
            validated=bool(validated),
            deferrable=bool(deferrable),
            initially_deferred=bool(deferred),
            no_inherit=bool(no_inherit),
            local=bool(local),
            inherited=int(inherited),
            enforced=bool(is_enforced),
        )
        if column is None:
            named.append((int(relid), str(name), shape))
        else:
            by_column.append((int(relid), str(column), (str(name), shape)))
    return _by_relation(named), _by_relation(by_column)


def _relation_objects(
    connection: psycopg.Connection[Any], oid: int, quoted: str
) -> dict[str, dict[int, dict[str, ObjectShape]]]:
    """Read the triggers, rules, policies and extended statistics of the schema's
    relations, each kind by relation."""
    policies = []
    for relid, name, command, permissive, roles, using, check in rows(connection, _POLICIES, [oid]):
        # Each role is quoted, so that two roles and one role whose name holds ", " read
        # apart; ``public``, which no role may be named, stands for every role.
        to = ', '.join(role if role == PUBLIC_ROLE else quote_identifier(role) for role in roles)
        definition = (
            f'FOR {POLICY_COMMANDS[str(command)]} '
            f'AS {"PERMISSIVE" if permissive else "RESTRICTIVE"} TO {to}'
            + ('' if using is None else f' USING ({unqualified(str(using), quoted)})')
            + ('' if check is None else f' WITH CHECK ({unqualified(str(check), quoted)})')
        )
        policies.append((int(relid), str(name), ObjectShape(definition=definition)))
    return {
        'triggers': _by_relation(
            [
                (
                    int(relid),
                    str(name),
                    ObjectShape(
                        definition=unqualified(str(definition), quoted),
                        facts={'enabled': str(enabled)},
                    ),
                )
                for relid, name, definition, enabled in rows(connection, _TRIGGERS, [oid])
            ]
        ),
        'rules': _by_relation(
            [
                (
                    int(relid),
                    str(name),
                    ObjectShape(
                        definition=unqualified(str(definition), quoted),
                        facts={'enabled': str(enabled)},
                    ),
                )
                for relid, name, definition, enabled in rows(connection, _RULES, [oid])
            ]
        ),
        'policies': _by_relation(policies),
        'statistics': _by_relation(
            [
                (
                    int(relid),
                    str(name),
                    ObjectShape(
                        definition=unqualified(str(definition), quoted),
                        facts={'target': target, 'owner': str(owner)},
                    ),
                )
                for relid, name, definition, target, owner in rows(connection, _STATISTICS, [oid])
            ]
        ),
    }


def _parents(connection: psycopg.Connection[Any], oid: int, schema: str) -> dict[int, list[str]]:
    """Read each table's parents, in order."""
    parents: dict[int, list[str]] = {}
    for relid, name, namespace in rows(connection, _PARENTS, [oid]):
        written = str(name) if namespace == schema else f'{namespace}.{name}'
        parents.setdefault(int(relid), []).append(written)
    return parents


def _collations(connection: psycopg.Connection[Any], oid: int) -> dict[str, dict[str, Any]]:
    """Read the collations the schema defines, by name."""
    facts = {
        str(name): {
            'ctype': ctype,
            'encoding': int(encoding),
            'icu_rules': rules_,
            'owner': str(owner),
        }
        for name, ctype, encoding, rules_, owner in rows(connection, _COLLATION_FACTS, [oid])
    }
    collations = {}
    for row in rows(
        connection,
        f'SELECT {COLLATION_COLUMNS} FROM pg_collation co '  # nosec B608 - fixed columns
        'JOIN pg_namespace cn ON cn.oid = co.collnamespace WHERE co.collnamespace = %s',
        [oid],
    ):
        definition = collation_definition(row)
        collations[definition['name']] = {
            **{key: value for key, value in definition.items() if key not in ('schema', 'version')},
            **facts[definition['name']],
        }
    return collations


def next_value(
    last: int, *, called: bool, increment: int, minimum: int, maximum: int, cycle: bool
) -> int:
    """Return the value a sequence's next draw gives, as ``nextval`` computes it.

    Parameters:
        last: Its ``last_value``.
        called: Its ``is_called``: whether `last` has been drawn.
        increment: Its increment.
        minimum: Its least value.
        maximum: Its largest value.
        cycle: Whether it cycles.

    Returns:
        `last` when it has not been drawn; otherwise `last` advanced by `increment`, a
        cycling sequence past a bound starting again at the other. A sequence that does
        not cycle and is past its bound gives the advanced value, which no draw can give.
    """
    if not called:
        return last
    advanced = last + increment
    if cycle and advanced > maximum:
        return minimum
    if cycle and advanced < minimum:
        return maximum
    return advanced


def _sequences(
    connection: psycopg.Connection[Any],
    oid: int,
    *,
    schema: str,
    owners: dict[str, tuple[str, str]],
    relations: dict[str, tuple[Any, ...]],
) -> dict[str, SequenceShape]:
    """Read the schema's sequences, by name."""
    sequences = {}
    for name, type_, start, increment, minimum, maximum, cycle, cache in rows(
        connection, _SEQUENCES, [oid]
    ):
        last, called = rows(
            connection,
            f'SELECT last_value, is_called FROM {quote_identifier(schema)}.'  # nosec B608 - quoted identifiers
            f'{quote_identifier(str(name))}',
        )[0]
        owner = owners.get(str(name))
        relation = relations[str(name)]
        sequences[str(name)] = SequenceShape(
            type=str(type_),
            start=int(start),
            increment=int(increment),
            minimum=int(minimum),
            maximum=int(maximum),
            cycle=bool(cycle),
            next_value=next_value(
                int(last),
                called=bool(called),
                increment=int(increment),
                minimum=int(minimum),
                maximum=int(maximum),
                cycle=bool(cycle),
            ),
            owner=None if owner is None else f'{owner[0]}.{owner[1]}',
            cache=int(cache),
            persistence=str(relation[3]),
            owner_role=str(relation[14]),
            privileges=texts(relation[15]),
        )
    return sequences


def read_structure(
    connection: psycopg.Connection[Any], *, database: str, schema: str
) -> SchemaSnapshot:
    """Read a schema's structure: everything the snapshot holds but the rows.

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
    quoted = str(rows(connection, 'SELECT quote_ident(%s)', [schema])[0][0])
    version = str(rows(connection, 'SHOW server_version')[0][0])
    version_number = int(rows(connection, 'SHOW server_version_num')[0][0])
    relations = {str(row[1]): tuple(row) for row in rows(connection, _RELATIONS, [oid])}
    owners = {
        str(sequence): (str(table), str(column))
        for sequence, table, column in rows(connection, _OWNED_SEQUENCES, [oid])
    }
    names = {int(row[0]): name for name, row in relations.items()}
    columns = _columns(
        connection,
        oid,
        schema=schema,
        quoted=quoted,
        names=names,
        owned_by_column={owner: sequence for sequence, owner in owners.items()},
    )
    indexes = _indexes(connection, oid, quoted)
    constraints, not_null = _constraints(connection, oid, quoted, version_number)
    objects = _relation_objects(connection, oid, quoted)
    parents = _parents(connection, oid, schema)
    tables: dict[str, TableShape] = {}
    views: dict[str, ViewShape] = {}
    for name, row in relations.items():
        relid, _name, kind, persistence, options, toast_options, method, tablespace = row[:8]
        replica, security, force, of_type, key, bound, owner_role, privileges = row[8:]
        relid = int(relid)
        if kind in TABLE_KINDS:
            nulls = not_null.get(relid, {})
            tables[name] = TableShape(
                columns=tuple(columns.get(relid, ())),
                indexes=indexes.get(relid, {}),
                constraints=constraints.get(relid, {}),
                persistence=str(persistence),
                kind=str(kind),
                options=texts(options) + tuple(f'toast.{item}' for item in texts(toast_options)),
                access_method=None if method is None else str(method),
                tablespace=None if tablespace is None else str(tablespace),
                replica_identity=str(replica),
                row_security=bool(security),
                force_row_security=bool(force),
                of_type=None if of_type is None else unqualified(str(of_type), quoted),
                inherits=tuple(parents.get(relid, ())),
                partition_key=None if key is None else unqualified(str(key), quoted),
                partition_bound=None if bound is None else unqualified(str(bound), quoted),
                not_null={column: shape for column, (_, shape) in nulls.items()},
                not_null_names={column: constraint for column, (constraint, _) in nulls.items()},
                triggers=objects['triggers'].get(relid, {}),
                rules=objects['rules'].get(relid, {}),
                policies=objects['policies'].get(relid, {}),
                statistics=objects['statistics'].get(relid, {}),
                owner_role=str(owner_role),
                privileges=texts(privileges),
            )
        elif kind in VIEW_KINDS:
            definition = rows(connection, 'SELECT pg_get_viewdef(%s::oid)', [relid])[0][0]
            views[name] = ViewShape(
                columns=tuple(columns.get(relid, ())),
                definition=unqualified(str(definition), quoted),
                options=texts(options),
                triggers=objects['triggers'].get(relid, {}),
                rules=objects['rules'].get(relid, {}),
                owner_role=str(owner_role),
                privileges=texts(privileges),
            )
    enums: dict[str, list[str]] = {}
    for type_name, label in rows(connection, _ENUMS, [oid]):
        enums.setdefault(str(type_name), []).append(str(label))
    schema_owner, schema_privileges = rows(connection, _SCHEMA, [oid])[0]
    found = read_objects(connection, oid, schema=schema, quoted=quoted)
    return SchemaSnapshot(
        database=database,
        schema=schema,
        server_version=version,
        tables=tables,
        views=views,
        enums={name: tuple(labels) for name, labels in enums.items()},
        collations=_collations(connection, oid),
        sequences=_sequences(connection, oid, schema=schema, owners=owners, relations=relations),
        owner_role=str(schema_owner),
        privileges=texts(schema_privileges),
        comments=found.comments,
        security_labels=found.security_labels,
        objects=found.objects,
    )
