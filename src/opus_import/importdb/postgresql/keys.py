"""How the PostgreSQL brand reads and builds a table's keys, and sets an identity's next id.

`PostgreSQLKeys` builds a key as the objects the PostgreSQL layout gives it
(`opus_import.importdb.pg_layout.schema_files.key_indexes`): one statement per key,
building its index and then its ``upper()`` twin, if it has one, each lifting the
session's ``lock_timeout`` for its transaction as every table-locking statement of the
brand does (`opus_import.importdb.postgresql.ddl.lock_wait_lifted`). A foreign key is the
layout's, named from its table and columns, and is added checked against the rows the
table holds, so a row naming no parent fails the statement that adds the key.

The build is the server's to size. A build sorts within the server's
``maintenance_work_mem`` and uses up to its ``max_parallel_maintenance_workers``, both
the server's own settings, which the import does not raise: the configuration grants
the import its connections (``index_workers``), not the server's memory or processors.
No estimate of a build's temporary space is made and no budget holds the builds,
because the configuration's ``server_tmpdir`` names a directory of MySQL's server, which
PostgreSQL does not sort in.

The keys a table has are read from ``pg_index`` and ``pg_constraint`` as
`opus_import.table_keys.TableKey` values: an index whose every part is a column is a
primary, unique or plain key; an ``upper()`` twin, whose parts are expressions, stands
beside its key and is not one.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from opus_import import generations
from opus_import.importdb.definition import table_definition
from opus_import.importdb.index_build import IndexStatement, key_label
from opus_import.importdb.pg_layout.layout import foreign_key_layout
from opus_import.importdb.pg_layout.schema_files import described_foreign_key, key_indexes
from opus_import.importdb.pg_layout.statements import (
    foreign_key_statement,
    identity_restart_statement,
    index_statement,
)
from opus_import.importdb.postgresql.ddl import PostgreSQLDDL, lock_wait_lifted
from opus_import.table_keys import TableKey

if TYPE_CHECKING:
    from collections.abc import Sequence

    from opus_import.importdb.super import SchemaColumn
    from opus_import.table_keys import KeyKind, OnDelete

#: The query for every index of the schema's tables. A row gives the table, the index,
#: whether it is the primary key and whether it is unique, its key columns in order, and
#: whether any part is an expression or the index has a predicate. The parameter is the
#: schema.
INDEXES_QUERY = (
    'SELECT t.relname, i.relname, x.indisprimary, x.indisunique, '
    'array(SELECT a.attname FROM unnest(x.indkey::int2[]) WITH ORDINALITY AS k(attnum, n) '
    'JOIN pg_attribute AS a ON a.attrelid = x.indrelid AND a.attnum = k.attnum '
    'WHERE k.n <= x.indnkeyatts ORDER BY k.n), '
    '(0 = ANY (x.indkey::int2[]) OR x.indpred IS NOT NULL) '
    'FROM pg_index AS x '
    'JOIN pg_class AS i ON i.oid = x.indexrelid '
    'JOIN pg_class AS t ON t.oid = x.indrelid '
    'JOIN pg_namespace AS n ON n.oid = t.relnamespace '
    'WHERE n.nspname = %s '
    'ORDER BY t.relname, i.relname'
)

#: The query for every foreign key of the schema's tables, a row per column. A row gives
#: the table, the key, the column, the referenced table and column, and what a delete
#: does. The parameter is the schema.
FOREIGN_KEYS_QUERY = (
    'SELECT t.relname, c.conname, a.attname, r.relname, ra.attname, c.confdeltype '
    'FROM pg_constraint AS c '
    'JOIN pg_class AS t ON t.oid = c.conrelid '
    'JOIN pg_class AS r ON r.oid = c.confrelid '
    'JOIN pg_namespace AS n ON n.oid = t.relnamespace '
    'CROSS JOIN LATERAL unnest(c.conkey, c.confkey) WITH ORDINALITY AS k(attnum, refnum, n) '
    'JOIN pg_attribute AS a ON a.attrelid = c.conrelid AND a.attnum = k.attnum '
    'JOIN pg_attribute AS ra ON ra.attrelid = c.confrelid AND ra.attnum = k.refnum '
    "WHERE c.contype = 'f' AND n.nspname = %s "
    'ORDER BY t.relname, c.conname, k.n'
)

#: The query for a table's identity column; the parameters are the schema and the table.
IDENTITY_COLUMN_QUERY = (
    'SELECT a.attname FROM pg_attribute AS a '
    'JOIN pg_class AS c ON c.oid = a.attrelid '
    'JOIN pg_namespace AS n ON n.oid = c.relnamespace '
    "WHERE n.nspname = %s AND c.relname = %s AND a.attidentity <> '' "
    'AND a.attnum > 0 AND NOT a.attisdropped'
)

#: The lock `PostgreSQLKeys.set_next_id` holds on a table from its read of the largest
#: id to the identity's restart. It blocks every insert, and it is the lock the restart
#: takes itself, so the transaction holds one lock on the table throughout and never
#: upgrades it, which could deadlock with a reader's transaction that goes on to write.
NEXT_ID_LOCK_MODE = 'ACCESS EXCLUSIVE'

#: ``pg_constraint.confdeltype`` of a foreign key whose delete cascades.
_CASCADE_DELETE = 'c'


class PostgreSQLKeys(PostgreSQLDDL):
    """A table's keys, read and built as the layout gives them, and an identity's next id."""

    def read_table_keys(self) -> dict[str, list[TableKey]]:
        """Return the keys every table in the schema has, from ``pg_catalog``.

        Primary, unique and plain keys are the indexes whose every part is a column
        (`INDEXES_QUERY`): an ``upper()`` twin is left out, as is a partial index, which
        no table schema declares. Foreign keys come from ``pg_constraint``
        (`FOREIGN_KEYS_QUERY`), a delete either cascading or restricting.

        Returns:
            Each table's keys, keyed by table name (``obs_general`` for its base table,
            and in what a foreign key references), primary, unique and plain keys first,
            in the order of their indexes' names; a table with no key is absent.

        Raises:
            ImportDBError: If the server rejects a query.
        """
        index_rows = self._execute_and_fetchall(INDEXES_QUERY, 'read_table_keys', [self.db_schema])
        foreign_rows = self._execute_and_fetchall(
            FOREIGN_KEYS_QUERY, 'read_table_keys', [self.db_schema]
        )
        keys: dict[str, list[TableKey]] = {}
        for table_name, _index, primary, unique, columns, expression in index_rows:
            if expression:
                continue
            kind: KeyKind = 'primary' if primary else 'unique' if unique else 'key'
            keys.setdefault(generations.logical_table_name(table_name), []).append(
                TableKey(kind, tuple(str(column) for column in columns))
            )
        foreign: dict[tuple[str, str], tuple[str, list[str], list[str], OnDelete]] = {}
        for table_name, constraint, column, ref_table, ref_column, rule in foreign_rows:
            on_delete: OnDelete = 'cascade' if rule == _CASCADE_DELETE else 'restrict'
            entry = foreign.setdefault(
                (generations.logical_table_name(table_name), constraint),
                (generations.logical_table_name(ref_table), [], [], on_delete),
            )
            entry[1].append(column)
            entry[2].append(ref_column)
        for (table_name, _name), (ref_table, columns, ref_columns, on_delete) in foreign.items():
            keys.setdefault(table_name, []).append(
                TableKey('foreign', tuple(columns), (ref_table, tuple(ref_columns)), on_delete)
            )
        return keys

    def add_keys_statements(
        self,
        table_name: str,
        schema: Sequence[SchemaColumn],
        keys: Sequence[TableKey],
        space_budget: int | None,
    ) -> list[IndexStatement]:
        """Return one statement per key, building the key's index and its ``upper()`` twin.

        Parameters:
            table_name: The table.
            schema: Its schema, which lays it out.
            keys: The keys to add, none of them a foreign key.
            space_budget: Unused: no estimate is made (`index_space_budget`).

        Returns:
            For each key in order, `lock_wait_lifted` of the layout's ``CREATE INDEX`` for
            each of its indexes (`opus_import.importdb.pg_layout.schema_files.key_indexes`),
            labeled by the key (`opus_import.importdb.index_build.key_label`), with no
            estimate and the count of indexes it builds.

        Raises:
            ImportDBError: If the table's name is not a safe identifier.
            ValueError: If the schema cannot be laid out, or the layout has no index for a
                key.
        """
        layout = self._table_layout(table_definition(table_name, schema))
        statements: list[IndexStatement] = []
        for key in keys:
            indexes = key_indexes(layout, key)
            statements.append(
                IndexStatement(
                    sql=lock_wait_lifted(
                        [index_statement(self.db_schema, layout.name, index) for index in indexes]
                    ),
                    label=key_label([key]),
                    space_bytes=0,
                    sort_bytes=0,
                    key_count=len(indexes),
                )
            )
        return statements

    def add_foreign_key_statement(self, table_name: str, key: TableKey) -> str:
        """Return the statement that adds the layout's foreign key for a key, checked.

        Parameters:
            table_name: The table.
            key: The foreign key.

        Returns:
            `lock_wait_lifted` of the layout's ``ALTER TABLE ... ADD CONSTRAINT``
            (`opus_import.importdb.pg_layout.statements.foreign_key_statement`), named
            from the table and the key's columns.

        Raises:
            ImportDBError: If the table's name is not a safe identifier.
            ValueError: If the key is not a foreign key.
        """
        self.quote_identifier(table_name)
        table = generations.physical_table_name(table_name)
        foreign = foreign_key_layout(table, described_foreign_key(key))
        return lock_wait_lifted(
            [foreign_key_statement(self.db_schema, table, foreign, validated=True)]
        )

    def add_foreign_keys(self, statements: Sequence[IndexStatement]) -> list[tuple[str, float]]:
        """Add foreign keys one at a time, each checked against the rows already there.

        Parameters:
            statements: The statements, from `add_foreign_key_statement`.

        Returns:
            Each statement's label and seconds, in the order they ran.

        Raises:
            ImportDBError: If the server rejects a statement, as it does a key some row
                breaks.
        """
        timed: list[tuple[str, float]] = []
        for statement in statements:
            started = time.perf_counter()
            self.run_ddl(statement.sql)
            timed.append((statement.label, time.perf_counter() - started))
        return timed

    def index_space_budget(self, server_tmpdir: str | None) -> int | None:
        """Return no budget: PostgreSQL's builds are not held to a space budget.

        Parameters:
            server_tmpdir: Unused: it names a directory of MySQL's server.

        Returns:
            None.
        """
        return None

    def _prepare_index_session(self, workers: int, server_tmpdir: str | None) -> None:
        """Leave the session's sort memory and parallel workers at the server's settings.

        Parameters:
            workers: Unused: each connection's builds take the server's
                ``maintenance_work_mem`` and ``max_parallel_maintenance_workers``.
            server_tmpdir: Unused: it names a directory of MySQL's server.
        """

    def _size_index_sort(self, sort_bytes: int, key_count: int) -> None:
        """Leave ``maintenance_work_mem`` at the server's setting for the next build.

        Parameters:
            sort_bytes: Unused: no estimate is made.
            key_count: Unused: PostgreSQL builds one index at a time.
        """

    def set_next_id(self, table_name: str, next_id: int) -> None:
        """Make the next row a table's identity column hands out take a given id.

        As MySQL's ``AUTO_INCREMENT = n`` does, an id at or below the largest the column
        holds gives the next one above it instead. The largest is read and the identity
        restarted in one transaction of their own, which holds `NEXT_ID_LOCK_MODE` on the
        table from before the read, waiting for it as long as it takes, so that no other
        connection inserts a row between the two. A read-only connection takes no lock and
        restarts nothing.

        Parameters:
            table_name: The table, whose primary key is an identity column.
            next_id: The id the next row is given.

        Raises:
            ImportDBError: If the server rejects a statement, or a transaction is already
                open on the connection.
            ValueError: If the table has no identity column.
        """
        table = generations.physical_table_name(table_name)
        quoted = self.quote_identifier(table_name)
        columns = self._execute_and_fetchall(
            IDENTITY_COLUMN_QUERY, 'set_next_id', [self.db_schema, table]
        )
        if not columns:
            raise ValueError(f'{table_name} has no identity column')
        column = str(columns[0][0])
        lock = f'LOCK TABLE {self._qualified_table(table_name)} IN {NEXT_ID_LOCK_MODE} MODE'
        with self.transaction():
            self._run(
                lock_wait_lifted([lock]),
                failure=f'Failed to lock "{table_name}" for its next id',
                mutates=True,
            )
            # quote_identifier quotes every identifier; the query has no value.
            largest = self._execute_and_fetchall(
                f'SELECT max({self.quote_identifier(column)}) FROM {quoted}',  # nosec B608
                'set_next_id',
            )[0][0]
            restart = int(next_id) if largest is None else max(int(next_id), int(largest) + 1)
            self.run_ddl(identity_restart_statement(self.db_schema, table, column, restart))
