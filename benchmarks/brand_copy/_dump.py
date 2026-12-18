"""Write a MySQL schema's definition and rows to a dump directory.

The rows include the web application's sessions and carts, so the dump directory, its
row directory and every file the dump writes are the harness account's alone
(`PRIVATE_DIRECTORY`, `PRIVATE_FILE`).
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
from typing import TYPE_CHECKING, Any, TextIO

import MySQLdb.cursors

from benchmarks.bench_server import query, quote_identifier
from benchmarks.brand_copy._definition import (
    DEFINITION_FILE,
    ROWS_DIR,
    ROWS_SUFFIX,
    UTC_SESSION,
    CopyError,
    SchemaDefinition,
    Table,
    read_definition,
)
from benchmarks.brand_copy._values import NULL_FIELD, select_expression, value_writer

if TYPE_CHECKING:
    from pathlib import Path

    from benchmarks.bench_server import MysqlServer

#: The rows fetched from the server at a time while a table streams.
FETCH_ROWS = 10_000

#: The access of the dump directory and its row directory: the owner's alone.
PRIVATE_DIRECTORY = 0o700

#: The access of every file the dump writes: the owner may read and write it, no one else.
PRIVATE_FILE = 0o600


def _private_text(path: Path) -> TextIO:
    """Create a file that only its owner may read, and open it for writing text.

    Parameters:
        path: The file, which must not exist.

    Returns:
        The open stream, UTF-8, every line ending written as ``\\n``.
    """
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE)
    return open(descriptor, 'w', encoding='utf-8', newline='\n')


def rows_file(directory: Path, table: str) -> Path:
    """Return the row file of a table in a dump directory.

    Parameters:
        directory: The dump directory.
        table: The table's name.

    Returns:
        The file's path.

    Raises:
        CopyError: If the name would place the file outside the directory's row files.
    """
    if '/' in table or table.startswith('.') or '\x00' in table:
        raise CopyError(f'table name {table!r} cannot name a file')
    return directory / ROWS_DIR / f'{table}{ROWS_SUFFIX}'


def stream_rows(connection: Any, schema: str, table: Table) -> Any:
    """Yield a table's rows in primary-key order, each value exactly as stored.

    Parameters:
        connection: An open connection, on which nothing else runs meanwhile.
        schema: The schema.
        table: The table.

    Yields:
        Each row as a tuple, in column order; a ``float`` column's value widened to a
        double (`select_expression`).
    """
    columns = ', '.join(select_expression(column, quote_identifier) for column in table.columns)
    order = ', '.join(quote_identifier(name) for name in table.primary_key)
    statement = (
        f'SELECT {columns} FROM {quote_identifier(schema)}.{quote_identifier(table.name)} '  # nosec B608 - quoted identifiers
        f'ORDER BY {order}'
    )
    with contextlib.closing(connection.cursor(MySQLdb.cursors.SSCursor)) as cursor:
        cursor.execute(statement)
        while True:
            batch = cursor.fetchmany(FETCH_ROWS)
            if len(batch) == 0:
                break
            yield from batch


def _server_counts(connection: Any, schema: str, table: Table) -> list[int]:
    """Return the table's row count and each column's non-NULL count, as the server counts."""
    counts = ', '.join(f'COUNT({quote_identifier(column.name)})' for column in table.columns)
    row = query(
        connection,
        f'SELECT COUNT(*), {counts} FROM {quote_identifier(schema)}.{quote_identifier(table.name)}',  # nosec B608 - quoted identifiers
    )[0]
    return [int(value) for value in row]


def dump_table(connection: Any, schema: str, table: Table, path: Path) -> Table:
    """Write one table's rows to its row file.

    The server's own row and non-NULL counts are read first and compared with what was
    written, so that a value the driver turned into None (as it does with a date it
    cannot read) fails the dump instead of becoming NULL.

    Parameters:
        connection: An open connection.
        schema: The schema.
        table: The table's definition.
        path: The row file.

    Returns:
        The table with its row count and its integer columns' maxima.

    Raises:
        CopyError: If a value cannot be written exactly, or the counts disagree.
    """
    expected = _server_counts(connection, schema, table)
    writers = [value_writer(column, table.name) for column in table.columns]
    integer_positions = [
        position for position, column in enumerate(table.columns) if column.kind == 'integer'
    ]
    maxima: dict[int, int | None] = dict.fromkeys(integer_positions)
    present = [0] * len(table.columns)
    rows = 0
    with _private_text(path) as stream:
        for row in stream_rows(connection, schema, table):
            fields = []
            for position, (writer, value) in enumerate(zip(writers, row, strict=True)):
                if value is None:
                    fields.append(NULL_FIELD)
                    continue
                present[position] += 1
                fields.append(writer(value))
            for position in integer_positions:
                value = row[position]
                if value is not None:
                    largest = maxima[position]
                    maxima[position] = value if largest is None else max(largest, value)
            stream.write('\t'.join(fields) + '\n')
            rows += 1
    if rows != expected[0]:
        raise CopyError(f'{table.name}: wrote {rows} rows, the server counts {expected[0]}')
    for column, written, counted in zip(table.columns, present, expected[1:], strict=True):
        if written != counted:
            raise CopyError(
                f'{table.name}.{column.name}: {written} values arrived, the server counts '
                f'{counted}; the driver could not read some of them'
            )
    return dataclasses.replace(
        table,
        rows=rows,
        integer_maxima={
            table.columns[position].name: None if value is None else int(value)
            for position, value in maxima.items()
        },
    )


def dump_schema(server: MysqlServer, schema: str, directory: Path) -> SchemaDefinition:
    """Write a schema's definition and every base table's rows to a directory.

    The session's time zone is UTC (`UTC_SESSION`), so that a ``timestamp`` is written as
    its UTC value; a ``datetime`` is written as stored. Nothing is written until the
    schema's definition has been read, so a schema that does not exist or that the copy
    cannot carry leaves the directory as it was. The directory is created, or an empty
    one made, `PRIVATE_DIRECTORY`; it is made private rather than refused, since it holds
    nothing yet.

    Parameters:
        server: The owned MySQL server, running.
        schema: The schema; it is only read.
        directory: The dump directory, which must not exist or be empty.

    Returns:
        The definition written, with each table's row count and integer maxima.

    Raises:
        CopyError: If the directory holds anything, or the schema holds anything no rule
            copies exactly.
    """
    if directory.exists() and any(directory.iterdir()):
        raise CopyError(f'{directory} is not empty; dump into a new directory')
    with contextlib.closing(server.connect()) as connection:
        query(connection, UTC_SESSION)
        definition = read_definition(connection, schema)
        directory.mkdir(mode=PRIVATE_DIRECTORY, parents=True, exist_ok=True)
        directory.chmod(PRIVATE_DIRECTORY)
        (directory / ROWS_DIR).mkdir(mode=PRIVATE_DIRECTORY)
        tables = tuple(
            dump_table(connection, schema, table, rows_file(directory, table.name))
            for table in definition.tables
        )
    definition = dataclasses.replace(definition, tables=tables)
    with _private_text(directory / DEFINITION_FILE) as stream:
        stream.write(definition.to_json())
    return definition
