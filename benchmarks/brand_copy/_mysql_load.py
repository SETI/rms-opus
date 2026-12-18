"""Load a dump back into an empty schema on the MySQL server, the same work PostgreSQL's load does.

The schema is the source's name with `RELOAD_SUFFIX`, created with the source's
character set and collation. Each table is created from the source's own ``SHOW CREATE
TABLE`` with its secondary keys and foreign keys set apart (`split_secondary_keys`), so
its columns, collations, ``AUTO_INCREMENT`` counter and table options are the
source's, and filled from its row file with ``LOAD DATA LOCAL INFILE`` in a session
whose time zone is UTC, as the dump's was (`benchmarks.brand_copy._definition.UTC_SESSION`).
Then, table by table in name order: every secondary and unique key in one ``ALTER TABLE``, as the
import adds a table's deferred keys, sized by the import's rule for a statement that
builds several (`KeysStatement`, `benchmarks.brand_copy._index_rule`); the foreign keys, with
``foreign_key_checks`` off as the import adds them; the views; and ``ANALYZE TABLE``. Last,
the completion record (`benchmarks.brand_copy._record`) is created as the view
`COMPLETION_VIEW`.

The rows are written to InnoDB's redo log as ``LOAD DATA`` inserts them; InnoDB writes
no redo for a sorted index build, which ends with a checkpoint instead, as MySQL's
documentation of sorted index builds states.
"""

from __future__ import annotations

import contextlib
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import MySQLdb

from benchmarks.bench_server import DB_PASSWORD, DB_USER, query, quote_identifier
from benchmarks.brand_copy._definition import (
    UTC_SESSION,
    CopyError,
    SchemaDefinition,
    Table,
    read_index_build,
    views_in_order,
)
from benchmarks.brand_copy._dump import rows_file
from benchmarks.brand_copy._index_rule import SortBounds, ddl_buffer_size, index_sort_bytes
from benchmarks.brand_copy._record import (
    COMPLETION_VIEW,
    completion_record,
    dump_fingerprint,
    read_completion,
)
from benchmarks.brand_copy._timings import LoadTimings
from benchmarks.schema_copy import portable_view_definition, split_secondary_keys

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from benchmarks.bench_server import MysqlServer

#: What the reload schema's name adds to the source's.
RELOAD_SUFFIX = '_reload'

#: The longest schema name MySQL accepts.
MYSQL_NAME_CHARACTERS = 64

#: A key clause's name, as ``SHOW CREATE TABLE`` prints it.
_KEY_NAME = re.compile(r'\s*(?:UNIQUE\s+)?KEY\s+`((?:[^`]|``)*)`', re.IGNORECASE)

#: The warnings shown when a load is refused for having any.
_WARNINGS_SHOWN = 5

#: The characters of a table's definition shown when it is refused.
_STATEMENT_SHOWN = 80


def reload_schema(source: str) -> str:
    """Return the name of the schema a dump of ``source`` is reloaded into.

    Parameters:
        source: The dumped schema.

    Returns:
        The source's name with `RELOAD_SUFFIX`.

    Raises:
        CopyError: If that name is longer than MySQL accepts.
    """
    name = source + RELOAD_SUFFIX
    if len(name) > MYSQL_NAME_CHARACTERS:
        raise CopyError(f'the reload schema {name!r} is longer than {MYSQL_NAME_CHARACTERS}')
    return name


def connect_local_infile(server: MysqlServer) -> Any:
    """Open a connection that may send files with ``LOAD DATA LOCAL``.

    Parameters:
        server: The owned server.

    Returns:
        A MySQLdb connection as root through the socket, in autocommit mode.
    """
    return MySQLdb.connect(
        unix_socket=str(server.config.socket),
        user=DB_USER,
        passwd=DB_PASSWORD,
        charset='utf8mb4',
        autocommit=True,
        local_infile=1,
    )


def load_data_statement(schema: str, table: Table) -> str:
    """Return the ``LOAD DATA LOCAL INFILE`` that reads a table's row file.

    A binary column's field (``\\x`` and hex digits once unescaped) is read into a
    variable and stored as ``UNHEX`` of its digits.

    Parameters:
        schema: The schema loaded into.
        table: The table.

    Returns:
        The statement, with one ``%s`` placeholder for the file's path.
    """
    targets = []
    assignments = []
    for position, column in enumerate(table.columns):
        if column.kind == 'binary':
            variable = f'@binary_{position}'
            targets.append(variable)
            assignments.append(f'{quote_identifier(column.name)} = UNHEX(SUBSTRING({variable}, 3))')
        else:
            targets.append(quote_identifier(column.name))
    statement = (
        f'LOAD DATA LOCAL INFILE %s INTO TABLE {quote_identifier(schema)}.'
        f'{quote_identifier(table.name)} CHARACTER SET utf8mb4 '
        "FIELDS TERMINATED BY '\\t' ESCAPED BY '\\\\' LINES TERMINATED BY '\\n' "
        f'({", ".join(targets)})'
    )
    if len(assignments) > 0:
        statement += ' SET ' + ', '.join(assignments)
    return statement


def key_clauses(table: Table) -> dict[str, str]:
    """Return each secondary or unique key's clause from the table's own definition.

    Parameters:
        table: The table.

    Returns:
        Each key's ``KEY`` clause by the key's name.

    Raises:
        CopyError: If the definition's keys and the catalog's differ.
    """
    clauses = {}
    for clause in split_secondary_keys(table.create_statement).keys:
        match = _KEY_NAME.match(clause)
        if match is None:
            raise CopyError(f'{table.name}: cannot read a key name in {clause!r}')
        clauses[match[1].replace('``', '`')] = clause
    if set(clauses) != {key.name for key in table.keys}:
        raise CopyError(f'{table.name}: SHOW CREATE TABLE and the catalog list different keys')
    return clauses


def table_statement(table: Table) -> str:
    """Return the ``CREATE TABLE`` that makes a table without its secondary and foreign keys.

    Parameters:
        table: The table.

    Returns:
        Its ``SHOW CREATE TABLE`` statement with those keys set apart
        (`split_secondary_keys`).

    Raises:
        CopyError: If the statement does not begin as ``SHOW CREATE TABLE`` begins a
            ``CREATE TABLE`` of the table's own name.
    """
    statement = split_secondary_keys(table.create_statement).definition
    if not statement.startswith(f'CREATE TABLE {quote_identifier(table.name)} (\n'):
        raise CopyError(
            f'{table.name}: its definition in the dump is not a CREATE TABLE of {table.name}: '
            f'{statement[:_STATEMENT_SHOWN]!r}'
        )
    return statement


@dataclass(frozen=True)
class KeysStatement:
    """The one ``ALTER TABLE`` that adds every secondary and unique key of a table.

    It is sized as the import sizes a statement adding a table's deferred keys: by the
    estimated sort of its largest key, over as many indexes as it builds.

    Attributes:
        keys: The keys' names, in the catalog's order.
        sort_bytes: The estimated sort of the largest key.
        buffer_bytes: The ``innodb_ddl_buffer_size`` the import's rule gives it.
    """

    keys: tuple[str, ...]
    sort_bytes: int
    buffer_bytes: int

    @classmethod
    def for_table(cls, table: Table, bounds: SortBounds) -> KeysStatement:
        """Size the statement for a table's keys.

        Parameters:
            table: The table, with at least one key.
            bounds: The server's bounds.

        Returns:
            The statement's sizing.
        """
        sort_bytes = max(index_sort_bytes(table, key.parts) for key in table.keys)
        return cls(
            keys=tuple(key.name for key in table.keys),
            sort_bytes=sort_bytes,
            buffer_bytes=ddl_buffer_size(bounds, sort_bytes, len(table.keys)),
        )

    def statement(self, schema: str, table: Table) -> str:
        """Return the ``ALTER TABLE``, each key's clause from the table's definition.

        Parameters:
            schema: The schema the table is in.
            table: The table.

        Returns:
            The statement.
        """
        clauses = key_clauses(table)
        adds = ', '.join(f'ADD {clauses[name]}' for name in self.keys)
        return f'ALTER TABLE {quote_identifier(schema)}.{quote_identifier(table.name)} {adds}'

    def settings(self, bounds: SortBounds) -> dict[str, Any]:
        """Return what the session gave the statement, for the result's details.

        Parameters:
            bounds: The server's bounds.

        Returns:
            The keys, their count, the sort estimate and the two settings.
        """
        return {
            'keys': list(self.keys),
            'key_count': len(self.keys),
            'sort_estimate_bytes': self.sort_bytes,
            'innodb_ddl_buffer_size': self.buffer_bytes,
            'innodb_ddl_threads': bounds.threads,
        }


@dataclass
class MysqlLoad:
    """What a MySQL reload did and how long each step took.

    Attributes:
        schema: The schema loaded into.
        timings: The steps' timings and each index build's settings.
        wall_seconds: The load's wall time, settings and checks included.
    """

    schema: str
    timings: LoadTimings = field(default_factory=LoadTimings)
    wall_seconds: float = 0.0


def _load_rows(connection: Any, schema: str, table: Table, path: Path) -> None:
    """Run one table's ``LOAD DATA`` and refuse any row it skipped or changed.

    With ``LOCAL`` the server reports a value it could not store as a warning rather
    than an error, so any warning fails the load.

    Raises:
        CopyError: If the server warned, or took another number of rows than the dump
            wrote.
    """
    with contextlib.closing(connection.cursor()) as cursor:
        cursor.execute(load_data_statement(schema, table), (str(path),))
        loaded = cursor.rowcount
    if connection.warning_count() > 0:
        shown = query(connection, f'SHOW WARNINGS LIMIT {_WARNINGS_SHOWN}')
        raise CopyError(f'{table.name}: LOAD DATA warned: {shown}')
    if loaded != table.rows:
        raise CopyError(f'{table.name}: LOAD DATA took {loaded} rows, not {table.rows}')


def schema_exists(connection: Any, schema: str) -> bool:
    """Return whether a schema exists on the server.

    Parameters:
        connection: An open connection.
        schema: The schema.

    Returns:
        True when it does.
    """
    return (
        len(
            query(
                connection,
                'SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s',
                [schema],
            )
        )
        > 0
    )


def load_mysql(
    server: MysqlServer,
    directory: Path,
    definition: SchemaDefinition,
    *,
    replace: bool = False,
    before_change: Callable[[], None] | None = None,
) -> MysqlLoad:
    """Load a dump into a new schema on the MySQL server, timing every step on one connection.

    Every check that can refuse the load runs before the reload schema is dropped or
    created.

    Parameters:
        server: The owned MySQL server, running.
        directory: The dump directory.
        definition: Its definition.
        replace: Whether to drop the reload schema first if it exists.
        before_change: Called once every check has passed, just before the reload
            schema is dropped or created; None to call nothing.

    Returns:
        The load's record.

    Raises:
        CopyError: If the reload schema exists and ``replace`` is false, the server's
            index-build variables differ from those the dump recorded (which PostgreSQL's
            load is sized from), a table's definition is not a ``CREATE TABLE`` of that
            table (`table_statement`), or a step fails.
    """
    started = time.perf_counter()
    target = reload_schema(definition.schema)
    names = {table.name for table in definition.tables} | {view.name for view in definition.views}
    if COMPLETION_VIEW in names:
        raise CopyError(f'the schema has its own {COMPLETION_VIEW}, the completion record name')
    fingerprint = dump_fingerprint(directory, definition)
    statements = {table.name: table_statement(table) for table in definition.tables}
    load = MysqlLoad(schema=target)
    timings = load.timings
    with contextlib.closing(connect_local_infile(server)) as connection:
        live = read_index_build(connection)
        if live != definition.index_build:
            raise CopyError(
                f'the server sizes index builds from {live}, the dump recorded '
                f'{definition.index_build}; the two loads would not be sized alike'
            )
        bounds = SortBounds.from_server(
            live['innodb_ddl_buffer_size'],
            live['innodb_buffer_pool_size'],
            live['innodb_ddl_threads'],
        )
        exists = schema_exists(connection, target)
        if exists and not replace:
            raise CopyError(f'schema {target!r} exists; pass --replace or drop-reload it')
        if before_change is not None:
            before_change()
        if exists:
            query(connection, f'DROP DATABASE {quote_identifier(target)}')
        query(
            connection,
            f'CREATE DATABASE {quote_identifier(target)} CHARACTER SET {definition.charset} '
            f'COLLATE {definition.collation}',
        )
        query(connection, f'USE {quote_identifier(target)}')
        query(connection, 'SET SESSION foreign_key_checks = 0')
        query(connection, UTC_SESSION)
        for table in definition.tables:
            with timings.timed(table.name, 'create'):
                query(connection, statements[table.name])
            with timings.timed(table.name, 'rows'):
                _load_rows(connection, target, table, rows_file(directory, table.name))
        buffer = bounds.current
        for table in definition.tables:
            if len(table.keys) == 0:
                continue
            build = KeysStatement.for_table(table, bounds)
            if build.buffer_bytes != buffer:
                query(connection, f'SET SESSION innodb_ddl_buffer_size = {build.buffer_bytes}')
                buffer = build.buffer_bytes
            with timings.timed(table.name, 'indexes'):
                query(connection, build.statement(target, table))
            timings.index_settings[f'{table.name}.indexes'] = build.settings(bounds)
        for table in definition.tables:
            name = f'{quote_identifier(target)}.{quote_identifier(table.name)}'
            statement = split_secondary_keys(table.create_statement).foreign_key_statement(name)
            if statement is not None:
                with timings.timed(table.name, 'foreign_keys'):
                    query(connection, statement)
        for view in views_in_order(definition.views):
            with timings.timed(view.name, 'views'):
                query(
                    connection,
                    portable_view_definition(view.create_statement, definition.schema, target),
                )
        for table in definition.tables:
            with timings.timed(table.name, 'settle'):
                result = query(
                    connection,
                    f'ANALYZE TABLE {quote_identifier(target)}.{quote_identifier(table.name)}',
                )
            failed = [row for row in result if str(row[2]).lower() == 'error']
            if len(failed) > 0:
                raise CopyError(f'{table.name}: ANALYZE TABLE failed: {failed}')
        query(
            connection,
            f'CREATE VIEW {quote_identifier(target)}.{quote_identifier(COMPLETION_VIEW)} '
            'AS SELECT %s AS `record`',
            [completion_record(fingerprint)],
        )
    load.wall_seconds = time.perf_counter() - started
    return load


def read_mysql_completion(connection: Any, schema: str) -> dict[str, Any] | None:
    """Return the completion record a load left in a reload schema, or None.

    Parameters:
        connection: An open connection.
        schema: The reload schema.

    Returns:
        The record (`benchmarks.brand_copy._record.read_completion`), or None when the
        schema has no `COMPLETION_VIEW`.
    """
    found = query(
        connection,
        'SELECT 1 FROM information_schema.VIEWS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s',
        [schema, COMPLETION_VIEW],
    )
    if len(found) == 0:
        return None
    rows = query(
        connection,
        f'SELECT `record` FROM {quote_identifier(schema)}.{quote_identifier(COMPLETION_VIEW)}',  # nosec B608 - quoted identifiers
    )
    return read_completion(str(rows[0][0]) if len(rows) == 1 else None)


def drop_reload(server: MysqlServer, source: str) -> bool:
    """Drop the reload schema of a dumped schema.

    Parameters:
        server: The owned MySQL server, running.
        source: The dumped schema's name; only its reload schema is dropped.

    Returns:
        Whether the schema existed.
    """
    target = reload_schema(source)
    with contextlib.closing(server.connect()) as connection:
        existed = schema_exists(connection, target)
        query(connection, f'DROP DATABASE IF EXISTS {quote_identifier(target)}')
    return existed
