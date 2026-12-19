"""How the PostgreSQL brand bulk loads rows: ``COPY ... FROM STDIN``, its foreign keys checked.

`PostgreSQLCopyLoad` is the brand's fast path for
`opus_import.importdb.bulk_load.ImportDBBulkLoad`: each chunk is one ``COPY <table>
(<columns>) FROM STDIN`` in the text format, its rows written through psycopg's copy
API, so that each value is dumped by the connection's own adapters, as a statement's
parameter is (`opus_import.importdb.postgresql.connection.CopyRows`). Before a chunk is
sent its text is checked (`opus_import.importdb.postgresql.writes.text_problem`): a value
a ``c_upper`` or ``icu_level1`` column cannot hold fails the load, naming the table, the
column and the row, with nothing of the chunk sent.

Nothing refuses ``COPY ... FROM STDIN`` that would leave ``INSERT`` statements working:
it needs no file on the server, no setting and no privilege beyond ``INSERT``. So the
brand never raises `opus_import.importdb.bulk_load.BulkLoadRefusedError`, and a load
takes the ``INSERT`` path only when the configuration says ``[import] bulk_load =
false``, or in a read-only run. Where MySQL's load turns a duplicate key or a value its
column cannot hold into a skipped row or a warning, which the load then reads back and
fails on, ``COPY`` fails at once with the server's error; the load also checks that the
server stored every row it was sent.

PostgreSQL has no switch that stops checking foreign keys for a session short of the
server's replication role, which only a superuser may take. So
`PostgreSQLCopyLoad._set_foreign_key_checks` changes nothing, and the brand says so
(`keeps_foreign_keys_checked`): a bundle's rows are checked as they are loaded, and the
load writes a parent's waiting rows before a chunk of a table that references it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.postgresql.connection import CopyRows
from opus_import.importdb.postgresql.reads import PostgreSQLReads

if TYPE_CHECKING:
    from collections.abc import Sequence

    from opus_import.importdb.super import DBRow

#: What the import log names as the bulk-load path when rows are copied in, on a line
#: starting `opus_import.importdb.bulk_load.BULK_LOAD_PATH_PREFIX`.
BULK_LOAD_PATH_COPY = 'COPY FROM STDIN'


class PostgreSQLCopyLoad(PostgreSQLReads):
    """Chunks loaded by ``COPY ... FROM STDIN``, text checked, foreign keys left checked.

    Attributes:
        bulk_load_path: `BULK_LOAD_PATH_COPY`, or
            `opus_import.importdb.bulk_load.BULK_LOAD_PATH_INSERT` in a read-only run or
            when the configuration turns the bulk load off.
    """

    #: PostgreSQL checks every statement's rows against the foreign keys, whatever
    #: `foreign_keys_unchecked` asks.
    keeps_foreign_keys_checked = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Connect, then choose the bulk-load path and log it.

        Parameters:
            args: The connection's positional arguments.
            kwargs: Its keyword arguments.
        """
        super().__init__(*args, **kwargs)
        if self.read_only:
            self._log_bulk_load_path('a read-only run')
        elif not self.bulk_load:
            self._log_bulk_load_path('[import] bulk_load is false')
        else:
            self.bulk_load_path = BULK_LOAD_PATH_COPY
            self._log_bulk_load_path()

    def _load_chunk(
        self,
        table_name: str,
        column_names: Sequence[str],
        rows: Sequence[DBRow],
        start: int,
        end: int,
    ) -> None:
        """Copy rows ``start`` to ``end`` into a table, as one transaction, and check the count.

        Inside `transaction` the load neither commits nor rolls back: the transaction
        does.

        Parameters:
            table_name: The table.
            column_names: The columns, in the order the statement names them.
            rows: Every row of the load.
            start: The first row of the chunk.
            end: One past its last row.

        Raises:
            ImportDBError: If a value does not fit its text column's class, before
                anything is sent; if the server rejects the load; or if it stored a
                number of rows other than the chunk's. The transaction is rolled back
                first, unless `transaction` holds it.
        """
        chunk = rows[start:end]
        columns = set(column_names)
        for row in chunk:
            assert row.keys() == columns, (column_names, sorted(row.keys()))
        self._check_text(table_name, chunk, first=start, total=len(rows))
        listed = ','.join(self.quote_identifier(name) for name in column_names)
        # Identifiers are validated by quote_identifier; the rows go as copy data.
        cmd = f'COPY {self.quote_identifier(table_name)} ({listed}) FROM STDIN'
        data = CopyRows(chunk, column_names)
        with (
            self._statements(f'Failed to bulk load into "{table_name}"', rollback=True),
            self.conn.cursor() as cur,
        ):
            self._execute(cmd, data, cur=cur, mutates=True)
            if cur.rowcount != len(chunk):
                message = (
                    f'Bulk load into "{table_name}": the server stored {cur.rowcount} rows '
                    f'of {len(chunk)}'
                )
                self._log_failure(message)
                raise ImportDBError(message)

    def _set_foreign_key_checks(self, enabled: bool) -> None:
        """Change nothing: PostgreSQL keeps checking foreign keys (`keeps_foreign_keys_checked`).

        Parameters:
            enabled: Unused.
        """
