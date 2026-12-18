"""Read each table's rows and bytes on either server, after its load settled.

On MySQL they are read as ``benchmarks.bench_db`` reads them: ``DATA_LENGTH`` (the
clustered index, so the primary key and the rows together) and ``INDEX_LENGTH`` (every
secondary index) from ``information_schema.TABLES`` with ``information_schema_stats_expiry``
zero, and an exact ``COUNT(*)``; each index's own size is its persistent statistics'
page count times the page size. On PostgreSQL the table's heap (with its free-space and
visibility maps) and its TOAST relation (with the TOAST index) are apart, and each index,
the primary key's included, is sized alone; an ``upper()`` twin is counted apart from
the straight copy's indexes.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from benchmarks.bench_server import query, quote_identifier
from benchmarks.brand_copy._pg_schema import UPPER_TWIN_SUFFIX, index_name, primary_key
from benchmarks.brand_copy._pg_types import PRIMARY, pg_name, qualified
from benchmarks.brand_copy._timings import METRIC_PREFIX

if TYPE_CHECKING:
    from benchmarks.bench_server import MysqlServer
    from benchmarks.brand_copy._definition import SchemaDefinition
    from benchmarks.pg_server import PostgresServer


@dataclass
class TableSize:
    """One table's rows and bytes.

    Attributes:
        rows: Its exact row count.
        data_bytes: MySQL's ``DATA_LENGTH``; PostgreSQL's heap with its maps.
        index_bytes: MySQL's ``INDEX_LENGTH``; PostgreSQL's indexes, the primary key's
            included and the ``upper()`` twins not.
        toast_bytes: PostgreSQL's TOAST relation and its index; zero on MySQL.
        upper_index_bytes: PostgreSQL's ``upper()`` twins; zero on MySQL.
        indexes: Each index's bytes, by its MySQL key name (``PRIMARY`` for the primary
            key; a twin as ``<key>.upper``).
    """

    rows: int
    data_bytes: int
    index_bytes: int
    toast_bytes: int = 0
    upper_index_bytes: int = 0
    indexes: dict[str, int] = field(default_factory=dict)


def mysql_sizes(server: MysqlServer, schema: str) -> dict[str, TableSize]:
    """Read every base table's size on the MySQL server.

    Parameters:
        server: The owned MySQL server, running.
        schema: The schema.

    Returns:
        Each table's size, by name.
    """
    with contextlib.closing(server.connect()) as connection:
        query(connection, 'SET SESSION information_schema_stats_expiry = 0')
        page = int(query(connection, 'SELECT @@innodb_page_size')[0][0])
        per_index: dict[str, dict[str, int]] = {}
        for table, index, pages in query(
            connection,
            'SELECT table_name, index_name, stat_value FROM mysql.innodb_index_stats '
            "WHERE database_name = %s AND stat_name = 'size'",
            [schema],
        ):
            per_index.setdefault(str(table), {})[str(index)] = int(pages) * page
        sizes = {}
        for table, data, index in query(
            connection,
            'SELECT TABLE_NAME, DATA_LENGTH, INDEX_LENGTH FROM information_schema.TABLES '
            "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE' ORDER BY TABLE_NAME",
            [schema],
        ):
            name = str(table)
            rows = query(
                connection,
                f'SELECT COUNT(*) FROM {quote_identifier(schema)}.{quote_identifier(name)}',  # nosec B608 - quoted identifiers
            )[0][0]
            sizes[name] = TableSize(
                rows=int(rows),
                data_bytes=int(data),
                index_bytes=int(index),
                indexes=per_index.get(name, {}),
            )
    return sizes


def _postgres_index_labels(definition: SchemaDefinition) -> dict[str, str]:
    """Map each PostgreSQL index name the copy makes to its MySQL key name."""
    labels = {}
    for table in definition.tables:
        labels[pg_name(table.name, PRIMARY)] = PRIMARY
        for key in (primary_key(table), *table.keys):
            labels[index_name(table, key)] = key.name
            labels[index_name(table, key, upper=True)] = f'{key.name}.{UPPER_TWIN_SUFFIX}'
    return labels


def postgres_sizes(
    server: PostgresServer, database: str, definition: SchemaDefinition
) -> dict[str, TableSize]:
    """Read every base table's size on the PostgreSQL server.

    Parameters:
        server: The owned PostgreSQL server, running.
        database: The probe's database.
        definition: The dump's definition, which names the tables and indexes.

    Returns:
        Each table's size, by name.
    """
    labels = _postgres_index_labels(definition)
    schema = definition.schema
    sizes = {}
    with server.connect(database) as connection:
        for table in definition.tables:
            name = qualified(schema, table.name)
            data, toast = connection.execute(
                "SELECT pg_relation_size(c.oid, 'main') + pg_relation_size(c.oid, 'fsm') "
                "+ pg_relation_size(c.oid, 'vm'), "
                'COALESCE(pg_total_relation_size(NULLIF(c.reltoastrelid, 0)), 0) '
                'FROM pg_class c WHERE c.oid = %s::regclass',
                [name],
            ).fetchall()[0]
            indexes = {
                labels.get(str(index), str(index)): int(size)
                for index, size in connection.execute(
                    'SELECT i.relname, pg_relation_size(i.oid) FROM pg_index x '
                    'JOIN pg_class i ON i.oid = x.indexrelid WHERE x.indrelid = %s::regclass',
                    [name],
                ).fetchall()
            }
            rows = connection.execute(f'SELECT count(*) FROM {name}').fetchall()[0][0]  # nosec B608 - quoted identifiers
            twins = sum(
                size for label, size in indexes.items() if label.endswith(f'.{UPPER_TWIN_SUFFIX}')
            )
            sizes[table.name] = TableSize(
                rows=int(rows),
                data_bytes=int(data),
                index_bytes=sum(indexes.values()) - twins,
                toast_bytes=int(toast),
                upper_index_bytes=twins,
                indexes=indexes,
            )
    return sizes


def size_metrics(sizes: dict[str, TableSize]) -> dict[str, float]:
    """Return sizes as result metrics.

    Parameters:
        sizes: Each table's size.

    Returns:
        ``brand_load.size.table.<table>.<figure>`` for rows, data, index, TOAST and twin
        bytes, ``brand_load.size.table.<table>.index.<key>_bytes`` per index, and the
        schema's totals as ``brand_load.size.schema.<figure>``.
    """
    metrics: dict[str, float] = {}
    totals = dict.fromkeys(
        ('rows', 'data_bytes', 'index_bytes', 'toast_bytes', 'upper_index_bytes'), 0
    )
    for table, size in sizes.items():
        prefix = f'{METRIC_PREFIX}.size.table.{table}'
        for figure in totals:
            value = getattr(size, figure)
            metrics[f'{prefix}.{figure}'] = value
            totals[figure] += value
        for index, value in size.indexes.items():
            metrics[f'{prefix}.index.{index}_bytes'] = value
    for figure, value in totals.items():
        metrics[f'{METRIC_PREFIX}.size.schema.{figure}'] = value
    return metrics


def format_sizes(sizes: dict[str, TableSize]) -> str:
    """Write sizes as a table for a terminal.

    Parameters:
        sizes: Each table's size.

    Returns:
        One line per table and a total line.
    """
    lines = [f'{"table":<32} {"rows":>10} {"data":>12} {"index":>12} {"toast":>10} {"upper":>10}']
    total = TableSize(rows=0, data_bytes=0, index_bytes=0)
    for name, size in sizes.items():
        lines.append(
            f'{name:<32} {size.rows:>10} {size.data_bytes:>12} {size.index_bytes:>12} '
            f'{size.toast_bytes:>10} {size.upper_index_bytes:>10}'
        )
        total.rows += size.rows
        total.data_bytes += size.data_bytes
        total.index_bytes += size.index_bytes
        total.toast_bytes += size.toast_bytes
        total.upper_index_bytes += size.upper_index_bytes
    lines.append(
        f'{"total":<32} {total.rows:>10} {total.data_bytes:>12} {total.index_bytes:>12} '
        f'{total.toast_bytes:>10} {total.upper_index_bytes:>10}'
    )
    return '\n'.join(lines)
