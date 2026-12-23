"""Writing many rows the fastest way the server allows, a transaction at a time.

`ImportDBBulkLoad` is the layer of `opus_import.importdb.super.ImportDBSuper` that owns a
bulk load's flow, the same for every brand. The rows go in chunks of at most
``transaction_rows``, each one transaction the brand loads its fastest way
(`ImportDBBulkLoad._load_chunk`). Where the brand has no fast path for this connection,
or the server refuses one at a chunk (`BulkLoadRefusedError`), the rows are written as
`opus_import.importdb.rows.ImportDBRows.insert_rows` packets instead, from that chunk on,
each packet its own transaction, and the import log says which path ran
(`BULK_LOAD_PATH_PREFIX`).

A load may be guarded (`LoadGuard`): each chunk is then one transaction on either path,
the guard's statements first and its check last, and a chunk the guard refuses is rolled
back.
"""

from __future__ import annotations

import abc
from typing import TYPE_CHECKING, Protocol, cast

from opus_import.importdb.rows import ImportDBRows

if TYPE_CHECKING:
    from collections.abc import Sequence

    from opus_import.importdb.super import DBRow, ImportDBSuper

#: What the import log names as the bulk-load path when rows go as ``INSERT`` statements,
#: on a line starting `BULK_LOAD_PATH_PREFIX`. A brand names its own fast path.
BULK_LOAD_PATH_INSERT = 'insert_rows packets'

#: What starts the import log's line naming the bulk-load path, which the benchmark
#: harness reads.
BULK_LOAD_PATH_PREFIX = 'Bulk load path: '


class BulkLoadRefusedError(Exception):
    """Raised by a chunk's load that the server or the connection refused.

    Its text says why, as the import log reports it beside `BULK_LOAD_PATH_INSERT`.
    """


class LoadGuard(Protocol):
    """What a bulk load runs in each chunk's transaction, around the chunk's rows.

    An importer drawing bundles from the queue passes one to
    `ImportDBBulkLoad.bulk_load_rows`, so that a chunk commits only while the importer
    still holds its bundle and its lock (`opus_import.import_processes.BundleGuard`).
    """

    def begin(self, db: ImportDBSuper, table_name: str, row_count: int) -> None:
        """Run the chunk transaction's first statements, before its rows are written.

        Parameters:
            db: The connection the chunk is written on, inside its transaction.
            table_name: The table the chunk goes into.
            row_count: How many rows the chunk holds.
        """

    def confirm(self, db: ImportDBSuper) -> None:
        """Check, after the rows are written and before the commit, that it may commit.

        Parameters:
            db: The connection the chunk is written on, inside its transaction.

        Raises:
            Exception: Any failure, which rolls the chunk back.
        """

    def committed(self) -> None:
        """Hear that the chunk committed."""


class ImportDBBulkLoad(ImportDBRows):
    """The bulk load's chunks, transactions, guard and fallback, around a brand's loader.

    Attributes:
        bulk_load_path: How `bulk_load_rows` writes rows: `BULK_LOAD_PATH_INSERT`, or the
            name of the brand's fast path, which the brand sets once it knows the
            server accepts it.
    """

    bulk_load_path: str = BULK_LOAD_PATH_INSERT

    def bulk_load_rows(
        self, table_name: str, rows: Sequence[DBRow], guard: LoadGuard | None = None
    ) -> None:
        """Write many rows by the brand's fast path, or as `insert_rows` does.

        Without a guard, the fast path writes the rows in chunks of at most
        `transaction_rows`, each loaded and committed as one transaction (`_load_chunk`).
        Where the server or the connection refuses the fast path, at the start of the run
        or at this load, this chunk and every later one are written by `insert_rows`,
        which commits each of its packets on its own, however many rows
        `transaction_rows` allows, and the log says so.

        With a guard, each chunk is one transaction on either path: the guard's
        statements first, then the chunk's rows, then the guard's check, then the
        commit, and a chunk the guard refuses is rolled back.

        Parameters:
            table_name: The table.
            rows: The rows to write. Every row must have the same columns; an empty
                sequence writes nothing.
            guard: What each chunk's transaction runs first and checks last, or None.

        Raises:
            ImportDBError: If a load fails for any other reason, or does not write every
                row of its chunk unchanged.
        """
        if len(rows) == 0:
            return
        if guard is None and self.bulk_load_path == BULK_LOAD_PATH_INSERT:
            self.insert_rows(table_name, rows)
            return
        with self._operation('bulk_load_rows'):
            column_names = sorted(rows[0].keys())
            for start in range(0, len(rows), self.transaction_rows):
                end = min(len(rows), start + self.transaction_rows)
                if guard is not None:
                    self._load_guarded_chunk(table_name, column_names, rows, start, end, guard)
                    continue
                try:
                    self._load_chunk(table_name, column_names, rows, start, end)
                except BulkLoadRefusedError as e:
                    self._bulk_load_refused(e)
                    self.insert_rows(table_name, rows[start:])
                    return

    def _bulk_load_refused(self, error: BulkLoadRefusedError) -> None:
        """Switch every later load to ``INSERT`` statements, and log why.

        Parameters:
            error: The server's or the connection's refusal.
        """
        self.bulk_load_path = BULK_LOAD_PATH_INSERT
        self._log_bulk_load_path(str(error))

    def _log_bulk_load_path(self, reason: str | None = None) -> None:
        """Log which path `bulk_load_rows` writes rows by, on the line the harness reads.

        Parameters:
            reason: Why the path is `BULK_LOAD_PATH_INSERT`, or None for no reason.
        """
        because = '' if reason is None else f' ({reason})'
        self.logger.log('info', f'  {BULK_LOAD_PATH_PREFIX}{self.bulk_load_path}{because}')

    def _load_guarded_chunk(
        self,
        table_name: str,
        column_names: Sequence[str],
        rows: Sequence[DBRow],
        start: int,
        end: int,
        guard: LoadGuard,
    ) -> None:
        """Write rows ``start`` to ``end`` as one transaction the guard opens and checks.

        Parameters:
            table_name: The table.
            column_names: The columns, in the order the load sends them.
            rows: Every row of the load.
            start: The first row of the chunk.
            end: One past its last row.
            guard: What the transaction runs first and checks last.

        Raises:
            ImportDBError: If the load fails or does not write every row unchanged.
        """
        # Every instance is an ImportDBSuper, the interface a guard writes through; this
        # layer lies below that class, so its own type cannot say so.
        db = cast('ImportDBSuper', self)
        with self.transaction():
            guard.begin(db, table_name, end - start)
            if self.bulk_load_path != BULK_LOAD_PATH_INSERT:
                try:
                    self._load_chunk(table_name, column_names, rows, start, end)
                except BulkLoadRefusedError as e:
                    # A brand raises this only for a refusal that leaves the transaction
                    # open with the guard's statements in it, as MySQL's refused LOAD DATA
                    # does, so the rows follow as INSERT statements.
                    self._bulk_load_refused(e)
                    self.insert_rows(table_name, rows[start:end])
            else:
                self.insert_rows(table_name, rows[start:end])
            guard.confirm(db)
        guard.committed()

    @abc.abstractmethod
    def _load_chunk(
        self,
        table_name: str,
        column_names: Sequence[str],
        rows: Sequence[DBRow],
        start: int,
        end: int,
    ) -> None:
        """Load rows ``start`` to ``end`` by the brand's fast path, as one transaction.

        Inside `transaction` the load neither commits nor rolls back: the transaction
        does. Otherwise a load that fails or does not write every row unchanged is rolled
        back before it raises.

        Parameters:
            table_name: The table.
            column_names: The columns every row carries, in the order to send them.
            rows: Every row of the load.
            start: The first row of the chunk.
            end: One past its last row.

        Raises:
            ImportDBError: If the load fails or does not write every row unchanged.
            BulkLoadRefusedError: If the server or the connection refuses the fast path,
                having changed nothing.
        """
