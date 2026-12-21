"""Reading and writing rows: packets of rows, updates and counters, and their simulation.

`ImportDBRows` is the layer of `opus_import.importdb.super.ImportDBSuper` that writes
rows in the shapes every brand shares. A batch of rows is split into packets, each one
statement the brand renders and sends (`ImportDBRows._insert_packet`,
`ImportDBRows._upsert_packet`), of at most the rows the brand takes in one statement of
the batch's width (`ImportDBRows._packet_rows`, `INSERT_PACKET_ROWS` unless the brand
limits a statement's parameters); an upsert's rows are first grouped by the columns they
carry, so that every row of a packet fills the same columns.

A read-only run sends no write. Each write is logged instead, and what the run would
have read back is answered here, the same for every brand: an update reports no rows, a
conditional update reports -1, a counter is advanced in the run's own copy of it
(`ImportDBRows._simulated_count`), and repointing the cart reports nothing moved.
"""

from __future__ import annotations

import abc
from typing import TYPE_CHECKING, Any

from opus_import.importdb.catalog import ImportDBCatalog
from opus_import.importdb.errors import ImportDBError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from opus_import.importdb.super import DBRow, ResultRow

#: The most rows one statement of `ImportDBRows.insert_rows` or `ImportDBRows.upsert_rows`
#: carries; a larger batch is written as several statements, each a packet of this many
#: rows but the last. A brand that limits how many parameters a statement binds carries
#: fewer rows of a wide table (`ImportDBRows._packet_rows`).
INSERT_PACKET_ROWS = 1000


class ImportDBRows(ImportDBCatalog):
    """Rows read and written in packets, and a read-only run's answers for its writes."""

    def _simulates_writes(self) -> bool:
        """Return whether a write is logged rather than sent, as in a read-only run."""
        return self.read_only

    def read_rows(
        self,
        table_name: str,
        column_names: Sequence[str],
        where: str | None = None,
        where_params: Sequence[Any] | None = None,
    ) -> Sequence[ResultRow]:
        """Return the given columns of the rows the WHERE clause selects.

        Parameters:
            table_name: The table.
            column_names: The columns to read, quoted and validated here.
            where: The WHERE clause, or None for every row. Any value it
                compares against must be a `%s` placeholder, never text.
            where_params: The parameters that clause's placeholders consume.

        Returns:
            One tuple per row, with the values in ``column_names`` order.
        """
        with self._operation('read_rows'):
            q = self.quote_identifier
            columns = ','.join([q(c) for c in column_names])

            # Identifiers are validated by quote_identifier (^[A-Za-z0-9_]+$). The
            # caller's `where` fragment is appended verbatim below and is not
            # validated; only the values inside it are bound, through where_params.
            # This method is for trusted callers.
            cmd = f'SELECT {columns} FROM {q(table_name)}'  # nosec B608
            if where:
                cmd += f' WHERE {where}'
            res = self._execute_and_fetchall(
                cmd, 'read_rows', list(where_params) if where_params else None
            )
        return res

    def _packet_rows(self, column_count: int) -> int:
        """Return the most rows one statement of `insert_rows` or `upsert_rows` carries.

        `INSERT_PACKET_ROWS`, whatever the width. A packet's statement binds a parameter
        per column per row, and a brand whose server limits how many parameters one
        statement binds gives fewer rows of a wide table.

        Parameters:
            column_count: The columns each row of the packet carries.

        Returns:
            The rows in each packet but the last.
        """
        return INSERT_PACKET_ROWS

    def insert_rows(self, table_name: str, rows: Sequence[DBRow]) -> None:
        """Insert multiple rows, a packet of `_packet_rows` at a time.

        Parameters:
            table_name: The table.
            rows: The rows to write. All rows must have the same columns; an empty
                sequence writes nothing.

        Raises:
            ImportDBError: If the server rejects a statement.
        """
        if len(rows) == 0:
            return

        with self._operation('insert_rows'):
            column_names = sorted(rows[0].keys())
            packet_rows = self._packet_rows(len(column_names))
            for start in range(0, len(rows), packet_rows):
                packet = rows[start : start + packet_rows]
                for row in packet:
                    assert column_names == sorted(row.keys()), (column_names, sorted(row.keys()))
                self._insert_packet(table_name, column_names, packet)

    def upsert_rows(self, table_name: str, key_name: str, rows: Sequence[DBRow]) -> None:
        """Insert or update multiple rows, a packet of rows per statement.

        Parameters:
            table_name: The table.
            key_name: The column identifying a row. It is written on an insert and never
                assigned on an update; rows of nothing but the key produce a plain
                insert.
            rows: The rows to write. They do not have to share a column set; rows that
                do are batched together, in the order they were given. An empty sequence
                writes nothing.

        Raises:
            ImportDBError: If the server rejects a statement.
        """
        if len(rows) == 0:
            return

        with self._operation('upsert_rows'):
            # Group by column set so that every row in one statement contributes the
            # same VALUES tuple. In practice all the rows of a mult table match.
            groups: dict[tuple[str, ...], list[DBRow]] = {}
            for row in rows:
                groups.setdefault(tuple(sorted(row.keys())), []).append(row)

            for column_names, group_rows in groups.items():
                packet_rows = self._packet_rows(len(column_names))
                for start in range(0, len(group_rows), packet_rows):
                    packet = group_rows[start : start + packet_rows]
                    self._upsert_packet(table_name, key_name, column_names, packet)

    def _check_assigned(self, table_name: str, row: DBRow) -> None:
        """Refuse, before an update is sent, a value the brand's column cannot hold.

        Every value is accepted here; a brand whose columns refuse values the server
        would store differently checks them.

        Parameters:
            table_name: The table.
            row: The values to assign, keyed by column name.
        """

    def _update_statement(self, table_name: str, column_names: Sequence[str], where: str) -> str:
        """Return an ``UPDATE`` that assigns columns of the rows a WHERE clause selects.

        Parameters:
            table_name: The table.
            column_names: The columns assigned, each a `%s` placeholder, in order.
            where: The WHERE clause, appended as it is.

        Returns:
            The statement.
        """
        q = self.quote_identifier
        # Identifiers are validated by quote_identifier; the caller's `where` fragment
        # is appended verbatim and is not validated: only the values inside it are
        # bound. The update methods are for trusted callers.
        return (
            f'UPDATE {q(table_name)} SET '  # nosec B608
            + ','.join(f'{q(name)}=%s' for name in column_names)
            + f' WHERE {where}'
        )

    def update_row(
        self,
        table_name: str,
        row: DBRow,
        where: str,
        where_params: Sequence[Any] | None = None,
    ) -> int:
        """Assign new values to the columns of the rows a WHERE clause selects.

        Parameters:
            table_name: The table.
            row: The values to assign, keyed by column name.
            where: The WHERE clause. Any value it compares against must be a `%s`
                placeholder, never text.
            where_params: The parameters that clause's placeholders consume. They follow
                the assigned values in the statement's parameter list.

        Returns:
            How many rows the clause matched, changed or not (`_update_matched_rows`); 0
            when the statement is not sent.

        Raises:
            ImportDBError: If a value is one the brand refuses to assign
                (`_check_assigned`), or the server rejects the statement.
        """
        with self._operation('insert_row'):
            self._check_assigned(table_name, row)
            column_names = sorted(row.keys())
            cmd = self._update_statement(table_name, column_names, where)
            param_list = [row[name] for name in column_names] + list(where_params or [])
            if self._simulates_writes():
                self._execute(cmd, param_list, mutates=True)
                return 0
            return self._update_matched_rows(
                cmd, param_list, f'Failed to update row in "{table_name}"'
            )

    def conditional_update(
        self, table_name: str, row: DBRow, where: str, where_params: Sequence[Any]
    ) -> int:
        """Run an ``UPDATE`` whose WHERE clause is its condition, and count the rows changed.

        Parameters:
            table_name: The table.
            row: The values to assign, keyed by column name.
            where: The WHERE clause, the condition the change depends on. Any value it
                compares against must be a `%s` placeholder, never text.
            where_params: The parameters that clause's placeholders consume.

        Returns:
            The rows the server reports changed (`_update_changed_rows`); 0 when no row
            met the condition. A read-only run sends nothing and returns -1.

        Raises:
            ImportDBError: If a value is one the brand refuses to assign
                (`_check_assigned`), or the server rejects the statement.
        """
        self._check_assigned(table_name, row)
        cmd, params = self._changed_rows_update(table_name, row, where, where_params)
        if self._simulates_writes():
            self._execute(cmd, params, mutates=True)
            return -1
        with self._operation('conditional_update'):
            return self._update_changed_rows(
                cmd, params, f'Failed to update rows in "{table_name}"'
            )

    def _changed_rows_update(
        self, table_name: str, row: DBRow, where: str, where_params: Sequence[Any]
    ) -> tuple[str, list[Any]]:
        """Return the ``UPDATE`` `conditional_update` sends, and its parameters.

        It is `_update_statement` of the row's columns, sorted, under the caller's
        condition, whose row count `_update_changed_rows` reads as the rows changed. A
        brand whose server counts every row an ``UPDATE`` matches narrows the condition
        to the rows a new value changes.

        Parameters:
            table_name: The table.
            row: The values to assign, keyed by column name.
            where: The WHERE clause.
            where_params: The parameters its placeholders consume.

        Returns:
            The statement, and the assigned values followed by the caller's parameters.
        """
        names = sorted(row.keys())
        cmd = self._update_statement(table_name, names, where)
        return cmd, [row[name] for name in names] + list(where_params)

    def increment_counter(self, table_name: str, column: str, key_column: str, key: Any) -> int:
        """Add one to a counter column of one row, and return the new value.

        The statement locks only the counter's row, and only until the caller's
        transaction ends; the caller runs it inside
        `opus_import.importdb.super.ImportDBSuper.retrying`.

        Parameters:
            table_name: The table.
            column: The counter column.
            key_column: The column identifying the row.
            key: The row's key.

        Returns:
            The counter's value after the addition, as this connection set it
            (`_advance_counter`). A read-only run logs the statement instead of sending
            it, and returns the stored value advanced by every addition the run has made
            to that row (`_simulated_count`).

        Raises:
            ImportDBError: If the server rejects a statement, or no row has the key.
        """
        with self._operation('increment_counter'):
            cmd = self._counter_statement(table_name, column, key_column)
            if self._simulates_writes():
                self._execute(cmd, [key], mutates=True)
                return self._simulated_count(table_name, column, key_column, key)
            return self._advance_counter(cmd, table_name, key_column, key)

    def _simulated_count(self, table_name: str, column: str, key_column: str, key: Any) -> int:
        """Advance a read-only run's copy of a counter, read from the row the first time.

        Parameters:
            table_name: The table.
            column: The counter column.
            key_column: The column identifying the row.
            key: The row's key.

        Returns:
            The value the counter would hold had the run's additions been made.

        Raises:
            ImportDBError: If no row has the key.
        """
        counter = (table_name, column, key)
        if counter not in self._simulated_counters:
            rows = self.read_rows(
                table_name, [column], f'{self.quote_identifier(key_column)}=%s', [key]
            )
            if len(rows) == 0:
                raise ImportDBError(
                    f'"{table_name}" has no row whose {key_column} is {key!r} to count in'
                )
            self._simulated_counters[counter] = int(rows[0][0])
        self._simulated_counters[counter] += 1
        return self._simulated_counters[counter]

    def repoint_cart(self, generation: int) -> tuple[int, int]:
        """Point every cart row at an observation of a generation, by OPUS id.

        One transaction (`_repoint_cart_statements`). A cart row whose observation is not
        in the generation is pointed at the generation's row with the same ``opus_id``;
        one the generation has no row for is deleted. A cart row already in the
        generation is left alone, so running it again changes nothing.

        Parameters:
            generation: The generation the cart is to name.

        Returns:
            How many rows were pointed at another observation, and how many deleted;
            none of either in a read-only run, which sends nothing.

        Raises:
            ImportDBError: If the server rejects a statement.
        """
        statements = self._repoint_cart_statements(generation)
        with self._operation('repoint_cart'):
            if self._simulates_writes():
                for cmd, params in statements:
                    self._execute(cmd, params, mutates=True)
                return 0, 0
            pointed, deleted = self._counted_writes(
                statements, f'Failed to point the cart at generation {generation}'
            )
        return pointed, deleted

    @abc.abstractmethod
    def _insert_packet(
        self, table_name: str, column_names: Sequence[str], rows: Sequence[DBRow]
    ) -> None:
        """Send one statement that inserts a packet of rows.

        Parameters:
            table_name: The table.
            column_names: The columns every row carries, sorted.
            rows: At most `_packet_rows` rows.
        """

    @abc.abstractmethod
    def _upsert_packet(
        self,
        table_name: str,
        key_name: str,
        column_names: Sequence[str],
        rows: Sequence[DBRow],
    ) -> None:
        """Send one statement that inserts a packet of rows, updating any already present.

        Parameters:
            table_name: The table.
            key_name: The column identifying a row, never assigned on an update.
            column_names: The columns every row carries, sorted.
            rows: At most `_packet_rows` rows.
        """

    @abc.abstractmethod
    def _update_matched_rows(self, cmd: str, params: Sequence[Any], failure: str) -> int:
        """Send an ``UPDATE`` and return how many rows its WHERE clause matched.

        Parameters:
            cmd: The statement (`_update_statement`).
            params: Its parameters.
            failure: The message a failure is logged with.

        Returns:
            The rows matched, whether or not their values changed.
        """

    @abc.abstractmethod
    def _update_changed_rows(self, cmd: str, params: Sequence[Any], failure: str) -> int:
        """Send an ``UPDATE`` and return how many rows it changed.

        Parameters:
            cmd: The statement (`_changed_rows_update`).
            params: Its parameters.
            failure: The message a failure is logged with.

        Returns:
            The rows changed.
        """

    @abc.abstractmethod
    def _counter_statement(self, table_name: str, column: str, key_column: str) -> str:
        """Return the statement that adds one to a counter, its row's key a parameter.

        Parameters:
            table_name: The table.
            column: The counter column.
            key_column: The column identifying the row.

        Returns:
            The statement, whose one parameter is the row's key.
        """

    @abc.abstractmethod
    def _advance_counter(self, cmd: str, table_name: str, key_column: str, key: Any) -> int:
        """Send a counter's statement and return the value it set.

        Parameters:
            cmd: The statement (`_counter_statement`).
            table_name: The table, for the failure.
            key_column: The column identifying the row, for the failure.
            key: The row's key.

        Returns:
            The counter's new value.

        Raises:
            ImportDBError: If the server rejects a statement, or no row has the key.
        """

    @abc.abstractmethod
    def _repoint_cart_statements(self, generation: int) -> list[tuple[str, list[Any]]]:
        """Return the statements that point the cart at a generation, with their parameters.

        Parameters:
            generation: The generation the cart is to name.

        Returns:
            The statement that points a cart row at the generation's observation, then
            the one that deletes a row the generation has none for.
        """

    @abc.abstractmethod
    def _counted_writes(
        self, statements: Sequence[tuple[str, Sequence[Any]]], failure: str
    ) -> list[int]:
        """Send statements as one transaction, and return how many rows each changed.

        Parameters:
            statements: Each statement and its parameters, in order.
            failure: The message a failure is logged with; the transaction is rolled back.

        Returns:
            Each statement's row count, in order.
        """
