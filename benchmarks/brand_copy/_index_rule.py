"""The sort memory and threads an index build is given, by the import's own rule, on both servers.

The import sizes each index build's ``innodb_ddl_buffer_size`` from an estimate of the
sort (``rows x (key bytes + primary key bytes + 10) x 1.3``), raised to the server's
setting and held to its connection's share of a quarter of the buffer pool, divided
among the indexes built at once up to ``innodb_ddl_threads``; the thread count is left
at the server's. Both loads apply that rule with the import's own constants, on one
connection. The MySQL reload builds a table's secondary and unique keys in one
statement, as the import does, sized for its largest key over the indexes it builds
(`benchmarks.brand_copy._mysql_load.KeysStatement`). PostgreSQL builds each index in a
statement of its own, given as ``maintenance_work_mem`` the bytes the rule gives that
one key built alone, rounded up to a kilobyte and no fewer than PostgreSQL accepts, and
at most the same number of processes sorting: ``max_parallel_maintenance_workers`` is the
thread count less one, because the leader process of a parallel build sorts as well, and
it is a limit, of which the server may launch fewer. The two budgets therefore differ
where a MySQL statement builds more than one key; each load records what it gave every
build, and the PostgreSQL load the workers each build launched.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from opus_import.importdb.mysql import (
    MYSQL_CHARSET_BYTES,
    MYSQL_DEFAULT_CHARSET_BYTES,
    MYSQL_FIELD_TYPE_SQL,
    MYSQL_INDEX_ENTRY_OVERHEAD,
    MYSQL_INDEX_SORT_FACTOR,
    MYSQL_KEY_BYTES,
    MYSQL_MAX_DDL_BUFFER_SIZE,
    MYSQL_MIN_DDL_BUFFER_SIZE,
    MYSQL_UNSIZED_KEY_BYTES,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from benchmarks.brand_copy._definition import Column, KeyPart, Table

#: The import's field type for each MySQL type it renders, read backwards.
_FIELD_TYPE_OF_SQL = {sql: field_type for field_type, sql in MYSQL_FIELD_TYPE_SQL.items()}

#: A display width, which ``COLUMN_TYPE`` prints for some integer types.
_DISPLAY_WIDTH = re.compile(r'\(\d+\)')

#: The bytes past its characters a variable-width key part takes, for its length.
_LENGTH_BYTES = 2

#: The import's field type for an ``enum`` and a ``datetime``.
_ENUM_FIELD_TYPE = 'enum'
_DATETIME_FIELD_TYPE = 'datetime'

KIB = 1024

#: PostgreSQL's least ``maintenance_work_mem``, in kilobytes.
PG_MIN_MAINTENANCE_WORK_MEM_KB = 1024


def key_part_bytes(column: Column, prefix: int | None = None) -> int:
    """Return the index-entry bytes the import's estimate gives one key column.

    Parameters:
        column: The column.
        prefix: The characters a prefix key part indexes, or None for the whole value.

    Returns:
        The import's figure for the column's field type; for a ``varchar`` or ``char``,
        its characters times its character set's widest character, plus two; for any
        type the import does not size, its unsized figure.
    """
    if column.data_type in ('varchar', 'char') and column.length is not None:
        characters = column.length if prefix is None else min(prefix, column.length)
        width = MYSQL_CHARSET_BYTES.get(column.charset or '', MYSQL_DEFAULT_CHARSET_BYTES)
        return width * characters + _LENGTH_BYTES
    if column.data_type == 'enum':
        return MYSQL_KEY_BYTES[_ENUM_FIELD_TYPE]
    if column.data_type == 'datetime':
        return MYSQL_KEY_BYTES[_DATETIME_FIELD_TYPE]
    if column.data_type == 'binary' and column.length is not None:
        return column.length
    field_type = _FIELD_TYPE_OF_SQL.get(_DISPLAY_WIDTH.sub('', column.column_type))
    if field_type is not None and field_type in MYSQL_KEY_BYTES:
        return MYSQL_KEY_BYTES[field_type]
    return MYSQL_UNSIZED_KEY_BYTES


def index_sort_bytes(table: Table, parts: Iterable[KeyPart]) -> int:
    """Estimate an index build's sort as the import does.

    Parameters:
        table: The table, with its row count.
        parts: The index's key parts.

    Returns:
        ``rows x (key bytes + primary key bytes + 10) x 1.3``.
    """
    key = sum(key_part_bytes(table.column(part.column), part.prefix) for part in parts)
    primary = sum(key_part_bytes(table.column(name)) for name in table.primary_key)
    return int(table.rows * (key + primary + MYSQL_INDEX_ENTRY_OVERHEAD) * MYSQL_INDEX_SORT_FACTOR)


@dataclass(frozen=True)
class SortBounds:
    """What the rule sizes each build from, read from the MySQL server once.

    Attributes:
        current: The session's ``innodb_ddl_buffer_size`` as the server sets it.
        share: The connection's share of the sort memory: a quarter of the buffer pool,
            divided by the connections building at once (one here).
        threads: ``innodb_ddl_threads``.
    """

    current: int
    share: int
    threads: int

    @classmethod
    def from_server(cls, buffer_size: int, buffer_pool: int, threads: int) -> SortBounds:
        """Derive the bounds from the server's settings, for one building connection.

        Parameters:
            buffer_size: ``innodb_ddl_buffer_size``.
            buffer_pool: ``innodb_buffer_pool_size``.
            threads: ``innodb_ddl_threads``.

        Returns:
            The bounds.
        """
        return cls(current=buffer_size, share=buffer_pool // 4, threads=max(1, threads))


def ddl_buffer_size(bounds: SortBounds, sort_bytes: int, key_count: int = 1) -> int:
    """Size one build's ``innodb_ddl_buffer_size`` by the import's rule.

    Parameters:
        bounds: The server's bounds.
        sort_bytes: The estimated sort of the largest key the statement builds.
        key_count: How many indexes the statement builds.

    Returns:
        The estimate raised to the server's setting, within the share divided by the
        indexes built at once and the server's limits on the variable.
    """
    ceiling = bounds.share // max(1, min(key_count, bounds.threads))
    ceiling = max(MYSQL_MIN_DDL_BUFFER_SIZE, min(MYSQL_MAX_DDL_BUFFER_SIZE, ceiling))
    return min(ceiling, max(bounds.current, sort_bytes))


def maintenance_work_mem_kb(buffer_bytes: int) -> int:
    """Return the ``maintenance_work_mem`` that gives PostgreSQL the same bytes.

    Parameters:
        buffer_bytes: The MySQL build's buffer.

    Returns:
        Kilobytes, rounded up, and no fewer than the server accepts.
    """
    return max(PG_MIN_MAINTENANCE_WORK_MEM_KB, -(-buffer_bytes // KIB))


def parallel_maintenance_workers(threads: int) -> int:
    """Return the ``max_parallel_maintenance_workers`` that sort with as many processes.

    Parameters:
        threads: ``innodb_ddl_threads``.

    Returns:
        One fewer, since the leader of a parallel build sorts beside its workers.
    """
    return max(0, threads - 1)
