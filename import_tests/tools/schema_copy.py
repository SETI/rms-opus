"""Copy a schema a run built into a new one, on the brand the credentials name.

A case that takes a finished run further copies the run's schema first, so that cases
do not share one. The copy has the source's tables, columns, keys, foreign keys, views
and rows under the same names, and its identities hand out the ids the source's would
next.

MySQL copies a table from ``SHOW CREATE TABLE`` with ``foreign_key_checks`` off, so
that tables may be created and filled in any order, and a view from ``SHOW CREATE VIEW``
with its source schema's name replaced and its definer left out.

PostgreSQL has neither statement, so the copy is rebuilt from the catalog, read with the
source alone on the ``search_path`` so that every name the catalog's functions write is
unqualified, and replayed with the target alone on it: the schema's ICU collation
(`opus_import.importdb.pg_layout.column_types.APPLICATION_TEXT_COLLATION`) and enum
types, each table with its columns and identity, its rows, its primary, unique and check
constraints, its other indexes, the identities' sequences set where the source's are,
the views, and last the foreign keys.
"""

from __future__ import annotations

import contextlib
import re
from typing import TYPE_CHECKING, Any

from import_tests.tools import brand_sql, golden_io
from opus_import import generations
from opus_import.importdb.pg_layout.column_types import APPLICATION_TEXT_COLLATION
from opus_import.importdb.pg_layout.names import quote_identifier, quote_literal

if TYPE_CHECKING:
    from import_tests.tools.golden_io import DatabaseCredentials


def clone_schema(credentials: DatabaseCredentials, source: str, target: str) -> None:
    """Copy every table of a schema, keys, foreign keys and rows, and its views.

    The target is dropped first if it exists.

    Parameters:
        credentials: How to reach the database server.
        source: The schema to copy.
        target: The new schema.
    """
    golden_io.execute(credentials, None, brand_sql.drop_schema(credentials, target))
    if brand_sql.is_postgresql(credentials):
        _clone_postgresql(credentials, source, target)
        return
    golden_io.execute(credentials, None, f'CREATE DATABASE `{target}`')
    with contextlib.closing(golden_io.connect(credentials, target)) as connection:
        with contextlib.closing(connection.cursor()) as cursor:
            cursor.execute('SET SESSION foreign_key_checks = 0')
            for listed in golden_io.list_tables(credentials, source):
                table = generations.physical_table_name(listed)
                cursor.execute(f'SHOW CREATE TABLE `{source}`.`{table}`')
                cursor.execute(cursor.fetchall()[0][1])
                cursor.execute(f'INSERT INTO `{table}` SELECT * FROM `{source}`.`{table}`')
            for view in golden_io.list_views(credentials, source):
                cursor.execute(f'SHOW CREATE VIEW `{source}`.`{view}`')
                definition = str(cursor.fetchall()[0][1]).replace(f'`{source}`.', f'`{target}`.')
                cursor.execute(re.sub(r' DEFINER=`[^`]*`@`[^`]*`', '', definition))
            cursor.execute('SET SESSION foreign_key_checks = 1')
        connection.commit()


#: The source's ordinary tables, by name.
_TABLES = (
    'SELECT c.oid, c.relname, c.reloptions FROM pg_class c '
    "WHERE c.relnamespace = %s::regnamespace AND c.relkind = 'r' ORDER BY c.relname"
)

#: A table's columns, in order: name, type, collation, NOT NULL, identity, default, the
#: identity's sequence, and whether the type is an enum.
_COLUMNS = (
    'SELECT a.attname, format_type(a.atttypid, a.atttypmod), co.collname, a.attnotnull, '
    'a.attidentity, pg_get_expr(d.adbin, d.adrelid), '
    '(SELECT s.relname FROM pg_depend p JOIN pg_class s ON s.oid = p.objid '
    "WHERE p.refobjid = a.attrelid AND p.refobjsubid = a.attnum AND s.relkind = 'S'), "
    "(SELECT t.typtype = 'e' FROM pg_type t WHERE t.oid = a.atttypid) "
    'FROM pg_attribute a '
    'LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum '
    'LEFT JOIN pg_collation co ON co.oid = a.attcollation '
    'AND a.attcollation <> (SELECT t.typcollation FROM pg_type t WHERE t.oid = a.atttypid) '
    'WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum'
)

#: A table's constraints other than NOT NULL, foreign keys last: name, kind, definition.
_CONSTRAINTS = (
    'SELECT conname, contype, pg_get_constraintdef(oid) FROM pg_constraint '
    "WHERE conrelid = %s AND contype IN ('p', 'u', 'c', 'f', 'x') ORDER BY contype = 'f', conname"
)

#: A table's indexes that no constraint of its own makes.
_INDEXES = (
    'SELECT pg_get_indexdef(i.indexrelid) FROM pg_index i '
    'JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid = %s AND NOT EXISTS '
    '(SELECT 1 FROM pg_constraint k WHERE k.conrelid = i.indrelid AND k.conindid = i.indexrelid) '
    'ORDER BY c.relname'
)

#: The enum types of the source, with their labels in order.
_ENUMS = (
    'SELECT t.typname, array_agg(e.enumlabel ORDER BY e.enumsortorder) FROM pg_type t '
    'JOIN pg_enum e ON e.enumtypid = t.oid WHERE t.typnamespace = %s::regnamespace '
    'GROUP BY t.typname ORDER BY t.typname'
)

#: The collations of the source.
_COLLATIONS = 'SELECT collname FROM pg_collation WHERE collnamespace = %s::regnamespace'

#: The views of the source, with their definitions.
_VIEWS = (
    'SELECT relname, pg_get_viewdef(oid) FROM pg_class '
    "WHERE relnamespace = %s::regnamespace AND relkind = 'v' ORDER BY relname"
)


def _clone_postgresql(credentials: DatabaseCredentials, source: str, target: str) -> None:
    """Copy a schema on PostgreSQL, as the module's docstring says.

    Parameters:
        credentials: How to reach the server.
        source: The schema to copy.
        target: The new schema, which does not exist.

    Raises:
        ValueError: If the source holds a collation the layout does not create.
    """
    src, tgt = quote_identifier(source), quote_identifier(target)
    with contextlib.closing(golden_io.connect(credentials, source)) as connection:
        cursor: Any = connection.cursor()
        collations = [row[0] for row in cursor.execute(_COLLATIONS, [src]).fetchall()]
        unknown = sorted(set(collations) - {APPLICATION_TEXT_COLLATION.name})
        if unknown:
            raise ValueError(
                f'schema {source} holds collations the layout does not make: {unknown}'
            )
        enums = cursor.execute(_ENUMS, [src]).fetchall()
        tables = []
        for oid, name, options in cursor.execute(_TABLES, [src]).fetchall():
            columns = cursor.execute(_COLUMNS, [oid]).fetchall()
            constraints = cursor.execute(_CONSTRAINTS, [oid]).fetchall()
            indexes = [row[0] for row in cursor.execute(_INDEXES, [oid]).fetchall()]
            tables.append((name, options, columns, constraints, indexes))
        views = cursor.execute(_VIEWS, [src]).fetchall()

        cursor.execute(f'CREATE SCHEMA {tgt}')
        cursor.execute(f'SET search_path TO {tgt}')
        if collations:
            cursor.execute(APPLICATION_TEXT_COLLATION.create_statement(target))
        for name, labels in enums:
            enum_labels = ', '.join(quote_literal(label) for label in labels)
            cursor.execute(f'CREATE TYPE {quote_identifier(name)} AS ENUM ({enum_labels})')
        sequences: list[str] = []
        for name, options, columns, _constraints, _indexes in tables:
            lines = []
            # An enum value is the source's type; through text it becomes the copy's.
            values: list[str] = []
            for column, kind, collation, not_null, identity, default, sequence, enum in columns:
                line = f'{quote_identifier(column)} {kind}'
                quoted = quote_identifier(column)
                values.append(f'{quoted}::text::{kind}' if enum else quoted)
                if collation is not None:
                    line += f' COLLATE {quote_identifier(collation)}'
                if identity:
                    always = 'ALWAYS' if identity == 'a' else 'BY DEFAULT'
                    line += f' GENERATED {always} AS IDENTITY (SEQUENCE NAME {quote_identifier(sequence)})'
                    sequences.append(sequence)
                elif default is not None:
                    line += f' DEFAULT {default}'
                if not_null:
                    line += ' NOT NULL'
                lines.append(line)
            with_options = f' WITH ({", ".join(options)})' if options else ''
            cursor.execute(
                f'CREATE TABLE {quote_identifier(name)} ({", ".join(lines)}){with_options}'
            )
            # Every name is the catalog's own; every value stays on the server.
            cursor.execute(
                f'INSERT INTO {quote_identifier(name)} OVERRIDING SYSTEM VALUE '  # nosec B608
                f'SELECT {", ".join(values)} FROM {src}.{quote_identifier(name)}'
            )
        for name, _options, _columns, constraints, indexes in tables:
            for constraint, kind, definition in constraints:
                if kind != 'f':
                    cursor.execute(
                        f'ALTER TABLE {quote_identifier(name)} '
                        f'ADD CONSTRAINT {quote_identifier(constraint)} {definition}'
                    )
            for index in indexes:
                # The catalog names the source quoted only where it must be.
                for named in (src, source):
                    index = index.replace(f' ON {named}.', f' ON {tgt}.')
                cursor.execute(index)
        for sequence in sequences:
            ((last, called),) = cursor.execute(
                f'SELECT last_value, is_called FROM {src}.{quote_identifier(sequence)}'  # nosec B608
            ).fetchall()
            cursor.execute(
                'SELECT setval(%s::regclass, %s::bigint, %s)',
                [f'{tgt}.{quote_identifier(sequence)}', last, 'true' if called else 'false'],
            )
        for name, definition in views:
            cursor.execute(f'CREATE VIEW {quote_identifier(name)} AS {definition}')
        for name, _options, _columns, constraints, _indexes in tables:
            for constraint, kind, definition in constraints:
                if kind == 'f':
                    cursor.execute(
                        f'ALTER TABLE {quote_identifier(name)} '
                        f'ADD CONSTRAINT {quote_identifier(constraint)} {definition}'
                    )
        connection.commit()
