"""How the PostgreSQL brand reads rows: a caller's queries, a column's largest value, locks.

`PostgreSQLReads` runs the queries a caller assembles, whole (`PostgreSQLReads.general_select`)
or streamed through a server-side cursor (`PostgreSQLReads.stream_select`), and the reads
the brand writes whole: a column's largest value, the comparison of a ``mult_list``
column with its junction table, and the row locks the import's processes take.

Every value is read through the connection's loaders, so a row gives the same Python
values on either brand for the same stored data: a ``real`` to 6 significant digits, JSON
as its text, a date and time as a naive `datetime.datetime` in UTC, and every other type
as psycopg reads it, the type MySQL's driver gives for its counterpart (an integer an
`int`, a ``numeric`` a `decimal.Decimal`, a ``double precision`` a `float`, text a `str`,
an enum's label a `str`, ``bytea`` `bytes`).

A ``mult_list`` column's list is read as rows by ``jsonb_array_elements``, which
PostgreSQL 16 has where it lacks ``JSON_TABLE``.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

from opus_import import list_junctions
from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.postgresql.writes import PostgreSQLWrites

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from opus_import.importdb.super import ResultRow

#: The rows `PostgreSQLReads.stream_select` fetches from its server-side cursor at a time.
STREAM_FETCH_ROWS = 10_000

#: The name of the server-side cursor `PostgreSQLReads.stream_select` declares. A
#: connection streams one query at a time.
STREAM_CURSOR_NAME = 'opus_import_stream'


class PostgreSQLReads(PostgreSQLWrites):
    """A caller's queries, whole or streamed; a column's largest value; junctions; row locks."""

    def general_select(
        self, cmd: str, param_list: Sequence[Any] | None = None
    ) -> Sequence[ResultRow]:
        """Run `SELECT <cmd>` and return every row.

        Parameters:
            cmd: Everything after the SELECT keyword. Identifiers in it must be quoted with
                `quote_identifier`; any value it compares against must be a `%s`
                placeholder, never text.
            param_list: The parameters those placeholders consume.

        Returns:
            One tuple per row, in the order the query named its columns.

        Raises:
            ImportDBError: If the server rejects the query.
        """
        with self._operation('cmd'):
            res = self._execute_and_fetchall('SELECT ' + cmd, 'general_select', param_list)
        return res

    def stream_select(
        self, cmd: str, param_list: Sequence[Any] | None = None
    ) -> Iterator[ResultRow]:
        """Run `SELECT <cmd>` through a server-side cursor and yield its rows as they come.

        The query is declared as a cursor (`STREAM_CURSOR_NAME`) and read
        `STREAM_FETCH_ROWS` rows at a time, so a scan of a large table never holds more
        than that in memory. The cursor lasts until the transaction ends, which
        outside a transaction is when the last row has been read; the caller reads every
        row before it issues another statement on this connection, as MySQL requires.

        Outside a transaction a stream that ends early -- a fetch the server fails, or a
        reader that stops and closes the generator -- rolls the read's transaction back,
        so the connection is left idle and holds no lock on what it read. Inside one the
        caller's transaction ends it.

        Parameters:
            cmd: Everything after the SELECT keyword, quoted and parameterized as
                `general_select` requires.
            param_list: The parameters its placeholders consume.

        Yields:
            One tuple per row, in the order the query named its columns.

        Raises:
            ImportDBError: If the server rejects the query or the read fails.
        """
        with self._operation('stream_select'), self._statements('Failed in stream_select'):
            try:
                with self.conn.cursor(name=STREAM_CURSOR_NAME) as cur:
                    self._execute('SELECT ' + cmd, param_list, cur=cur)
                    while True:
                        rows = cur.fetchmany(STREAM_FETCH_ROWS)
                        if not rows:
                            break
                        yield from rows
            except BaseException:
                if not self._in_transaction:
                    # The stream's own failure, or the reader's close, is the one to
                    # raise; a connection too broken to roll back reports it next time.
                    with contextlib.suppress(ImportDBError):
                        self._rollback()
                raise

    def find_column_max(self, table_name: str, column_name: str) -> Any:
        """Return the largest value in a column.

        Parameters:
            table_name: The table.
            column_name: The column to take the maximum of.

        Returns:
            The maximum, or None if the table has no rows.

        Raises:
            ImportDBError: If the server rejects the query.
        """
        with self._operation('find_column_max'):
            # Identifiers are validated by quote_identifier; the query carries no value.
            cmd = (
                f'SELECT MAX({self.quote_identifier(column_name)}) '  # nosec B608
                f'FROM {self.quote_identifier(table_name)}'
            )
            res = self._execute_and_fetchall(cmd, 'find_column_max')
        return res[0][0]

    def list_junction_mismatches(
        self,
        table_name: str,
        column: str,
        junction: str,
        observation_column: str,
        first_id: int | None = None,
    ) -> tuple[int, int | None]:
        """Compare a ``mult_list`` column's lists with its junction table's rows.

        Each list is read as rows by ``jsonb_array_elements``, each element taken as an
        integer. One anti-join finds the ids of a list with no junction row; the other
        finds the junction rows whose observation's list lacks their id. Both scan their
        whole table, or with `first_id` each table's rows from that observation up.

        Parameters:
            table_name: The table holding the column.
            column: The ``mult_list`` column.
            junction: Its junction table.
            observation_column: The table's column holding the observation's
                ``obs_general`` id.
            first_id: Compare only the observations whose ``obs_general`` id is at least
                this, or every observation when None.

        Returns:
            How many observations disagree, and the least ``obs_general`` id among them,
            or None when none does.

        Raises:
            ImportDBError: If the server rejects the query.
        """
        q = self.quote_identifier
        table, ids, rows, found = q('t'), q('j'), q('x'), q('d')
        value, observation = q('v'), q(observation_column)
        mult_id = q(list_junctions.JUNCTION_MULT_COLUMN)
        linked = q(list_junctions.JUNCTION_OBSERVATION_COLUMN)
        listed_from = f'{table}.{observation} >= %s AND ' if first_id is not None else ''
        linked_from = f'{rows}.{linked} >= %s AND ' if first_id is not None else ''
        listed_id = f'({ids}.{value})::integer'
        # Every identifier is validated by quote_identifier; the only value is a parameter.
        listed = (
            f'{q(table_name)} AS {table} CROSS JOIN LATERAL '
            f'jsonb_array_elements({table}.{q(column)}) AS {ids}({value})'
        )
        unlinked = (
            f'SELECT {table}.{observation} AS {q("obs")} FROM {listed} '  # nosec B608
            f'WHERE {listed_from}NOT EXISTS (SELECT 1 FROM {q(junction)} AS {rows} '
            f'WHERE {rows}.{mult_id} = {listed_id} AND {rows}.{linked} = {table}.{observation})'
        )
        unlisted = (
            f'SELECT {rows}.{linked} FROM {q(junction)} AS {rows} '  # nosec B608
            f'WHERE {linked_from}NOT EXISTS (SELECT 1 FROM {listed} '
            f'WHERE {table}.{observation} = {rows}.{linked} AND {listed_id} = {rows}.{mult_id})'
        )
        statement = (
            f'COUNT(DISTINCT {found}.{q("obs")}), MIN({found}.{q("obs")}) '  # nosec B608
            f'FROM ({unlinked} UNION ALL {unlisted}) AS {found}'
        )
        if first_id is None:
            ((count, first),) = self.general_select(statement)
        else:
            ((count, first),) = self.general_select(statement, [first_id, first_id])
        return int(count), None if first is None else int(first)

    def lock_first_row(
        self,
        table_name: str,
        column: str,
        where: str,
        where_params: Sequence[Any],
        order_by: Sequence[str],
    ) -> Any:
        """Lock the first row with ``FOR UPDATE SKIP LOCKED`` and return one column of it.

        Parameters:
            table_name: The table.
            column: The column to return.
            where: The WHERE clause, with `%s` placeholders.
            where_params: The values for those placeholders.
            order_by: The columns to order by, each descending.

        Returns:
            The column's value in the row locked, or None.

        Raises:
            ImportDBError: If the server rejects the statement.
        """
        q = self.quote_identifier
        ordering = ', '.join(f'{q(name)} DESC' for name in order_by)
        # Identifiers are validated by quote_identifier; the caller's `where` fragment is
        # appended verbatim, and only its values are bound.
        cmd = (
            f'SELECT {q(column)} FROM {q(table_name)} WHERE {where} '  # nosec B608
            f'ORDER BY {ordering} LIMIT 1 FOR UPDATE SKIP LOCKED'
        )
        with self._operation('lock_first_row'):
            rows = self._execute_and_fetchall(cmd, 'lock_first_row', list(where_params))
        return rows[0][0] if rows else None

    def lock_row(
        self, table_name: str, columns: Sequence[str], where: str, where_params: Sequence[Any]
    ) -> ResultRow | None:
        """Lock one row with ``FOR UPDATE SKIP LOCKED`` and return its columns.

        Parameters:
            table_name: The table.
            columns: The columns to return.
            where: The WHERE clause, with `%s` placeholders, selecting at most one row.
            where_params: The values for those placeholders.

        Returns:
            The row's columns, or None when no row is selected or another session holds
            it.

        Raises:
            ImportDBError: If the server rejects the statement.
        """
        listed = ','.join(self.quote_identifier(name) for name in columns)
        # Identifiers are validated by quote_identifier; the caller's `where` fragment is
        # appended verbatim, and only its values are bound.
        cmd = (
            f'SELECT {listed} FROM '  # nosec B608
            f'{self.quote_identifier(table_name)} WHERE {where} FOR UPDATE SKIP LOCKED'
        )
        with self._operation('lock_row'):
            rows = self._execute_and_fetchall(cmd, 'lock_row', list(where_params))
        return tuple(rows[0]) if rows else None
