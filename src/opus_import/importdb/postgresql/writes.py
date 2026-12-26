"""How the PostgreSQL brand writes rows: inserts, upserts, updates, counters, the cart, deletes.

`PostgreSQLWrites` renders each write the brand-independent layers hand it so that the
caller gets the same on either brand: the same rows stored, the same row counts, the same
effect on a key a stored row already holds, in the same transactions.

- An insert is ``INSERT ... VALUES`` with every value a parameter. One into a table with
  an identity column returns the identity's value (``RETURNING``) when the row does not
  give one, and `PostgreSQLWrites.last_insert_id` answers with that, as
  ``LAST_INSERT_ID()`` answers with the key the connection's last insert generated. A
  packet of rows of a table too wide for the server's limit on a statement's parameters
  carries fewer rows (`PostgreSQLWrites._packet_rows`).
- An upsert is ``ON CONFLICT (<key>) DO UPDATE``. MySQL's ``ON DUPLICATE KEY UPDATE``
  updates the row whichever unique key the new row meets; PostgreSQL's names one, so the
  conflict target is the table's one unique key in the layout of its packaged schema,
  and an upsert into a table with more than one unique key, which no one target covers,
  is refused (`conflict_target`). An insert that keeps a stored row is ``ON CONFLICT DO
  NOTHING``, which, like MySQL's assignment of the key to itself, keeps the stored row
  whichever unique key it holds and still fails on any other error.
- An update reports the rows its WHERE clause matched (`PostgreSQLWrites._update_matched_rows`),
  which is what PostgreSQL's row count is. A conditional update reports the rows it
  changed, as MySQL's row count does, by updating only the rows a new value differs in
  (`PostgreSQLWrites._changed_rows_update`).
- A counter is advanced by ``UPDATE ... RETURNING`` the value set, and the cart is
  pointed at a generation by ``UPDATE ... FROM`` and ``DELETE ... USING``.

Every value written into an ASCII column, one whose schema gives it the ``ascii``
``field_charset``, is checked first (`text_problem`): it must be ASCII, as MySQL's
``ascii`` character set requires, and may not end in a space, since MySQL's ASCII
collation ignores a trailing space when it compares and the column's ``"C"`` collation
does not. A value that breaks either fails the write before anything is sent, with an
error naming the table, the column and the row. No other text column is checked: MySQL
stores any character in it too. The layout gives every ASCII column the class
``c_upper``, and also a string-search column that is not ASCII, so the check reads the
``c_upper`` columns from the table's collations and keeps those the table's packaged
schema limits to ASCII (`opus_import.importdb.pg_layout.schema_files.
packaged_ascii_columns`); a table the package ships no schema of that name for has every
``c_upper`` column checked, since any of them may be an ASCII column.
"""

from __future__ import annotations

import functools
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from opus_import import generations
from opus_import.importdb.definition import packaged_table_definition
from opus_import.importdb.errors import ImportDBError
from opus_import.importdb.pg_layout.column_types import C_COLLATION_NAME, ColumnClass
from opus_import.importdb.pg_layout.schema_files import (
    described_table_layout,
    packaged_ascii_columns,
)
from opus_import.importdb.postgresql.connection import MAX_BOUND_PARAMETERS
from opus_import.importdb.postgresql.keys import PostgreSQLKeys
from opus_import.importdb.rows import INSERT_PACKET_ROWS

if TYPE_CHECKING:
    from collections.abc import Sequence

    from opus_import.importdb.super import DBRow

#: The query that reads, for each of a table's columns in order, its name, its
#: collation's name (None for a type without one) and whether it is an identity column,
#: which is what a write checks. The parameters are the schema and the table.
WRITE_COLUMNS_QUERY = (
    "SELECT a.attname, co.collname, a.attidentity <> '' "
    'FROM pg_attribute AS a '
    'JOIN pg_class AS c ON c.oid = a.attrelid '
    'JOIN pg_namespace AS n ON n.oid = c.relnamespace '
    'LEFT JOIN pg_collation AS co ON co.oid = a.attcollation '
    'WHERE n.nspname = %s AND c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped '
    'ORDER BY a.attnum'
)

#: The type a conditional update casts a new value to before it compares it with the
#: stored one, by the ``field_type`` the catalog reads the column back as, where the
#: stored value is the new one rounded: a ``real`` to single precision, a date and time
#: to the second.
_COMPARED_AS: dict[str, str] = {
    'real4': 'real',
    'datetime': 'timestamp(0) with time zone',
}

#: The ``field_type`` values of text columns, which a conditional update compares by
#: bytes whatever their collation, as MySQL compares a row's stored image with its new.
_TEXT_FIELD_TYPE_PREFIX = 'varchar'
_TEXT_FIELD_TYPE = 'text'


@dataclass(frozen=True)
class WriteColumns:
    """What a write checks of a table's columns.

    Attributes:
        ascii_columns: The text columns whose values are checked (`text_problem`): the
            ``c_upper`` columns the table's packaged schema limits to ASCII, or every
            ``c_upper`` column of a table the package ships no schema of that name for; in
            the table's order.
        identity: The identity column, or None when the table has none.
    """

    ascii_columns: tuple[str, ...]
    identity: str | None


def text_problem(value: Any) -> str | None:
    """Return what keeps a value out of an ASCII column, or None when it fits.

    Parameters:
        value: The value to be written; only text is checked.

    Returns:
        Why the value does not fit -- a character outside ASCII, or a space at its end --
        or None.
    """
    if not isinstance(value, str):
        return None
    if not value.isascii():
        return 'holds a character outside ASCII'
    if value.endswith(' '):
        return 'ends in a space'
    return None


@functools.cache
def conflict_target(table_name: str) -> tuple[str, ...]:
    """Return the columns of a table's one unique key, which an upsert names as its conflict.

    The key is the one the PostgreSQL layout of the table's packaged schema gives:
    its primary key, when it has no other unique key.

    Parameters:
        table_name: A table with a packaged schema.

    Returns:
        The key's columns, in order.

    Raises:
        ImportDBError: If the table has no packaged schema, or its layout has a unique
            key beside the primary key, so that no one conflict target stands for every
            key MySQL's ``ON DUPLICATE KEY UPDATE`` updates on.
    """
    definition = packaged_table_definition(table_name)
    if definition is None:
        raise ImportDBError(f'"{table_name}" has no packaged schema to name an upsert\'s key')
    layout = described_table_layout(definition)
    unique = [index.name for index in layout.indexes if index.unique]
    if unique:
        raise ImportDBError(
            f'"{table_name}" has unique keys beside its primary key ({", ".join(unique)}), '
            'so no one conflict target covers every key a row may meet'
        )
    return layout.primary_key


class PostgreSQLWrites(PostgreSQLKeys):
    """Rows inserted, upserted, updated, counted and deleted, as every brand leaves them."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Connect as `opus_import.importdb.postgresql.connection.PostgreSQLConnection` does.

        Parameters:
            args: The connection's positional arguments.
            kwargs: Its keyword arguments.
        """
        # What each table's columns are for a write, read once per table and read again
        # whenever the catalog layer forgets the table's columns (`_write_columns`).
        self._write_columns_cache: dict[str, WriteColumns] = {}
        # The identity value the last insert of this connection generated; 0 before one.
        self._last_insert_id = 0
        super().__init__(*args, **kwargs)

    # What a write checks.

    def _write_columns(self, table_name: str) -> WriteColumns:
        """Return what a write checks of a table's columns, read from the catalog.

        The answer is kept as long as the catalog layer keeps the table's columns
        (`table_info`), which forgets them whenever a table is created, dropped, renamed
        or altered through this connection.

        Parameters:
            table_name: The table; ``obs_general`` is read as ``obs_general_rows``.

        Returns:
            The table's checked text columns and identity column; none of either for a
            table the schema lacks.

        Raises:
            ImportDBError: If the server rejects the query.
        """
        cached = self._write_columns_cache.get(table_name)
        if cached is not None and table_name in self._table_info_cache:
            return cached
        self.table_info(table_name)
        rows = self._execute_and_fetchall(
            WRITE_COLUMNS_QUERY,
            'write_columns',
            [self.db_schema, generations.physical_table_name(table_name)],
        )
        limited = packaged_ascii_columns(table_name)
        ascii_columns = tuple(
            str(name)
            for name, collation, _identity in rows
            if collation is not None
            and str(collation) == C_COLLATION_NAME
            and (limited is None or str(name) in limited)
        )
        identity = next((str(name) for name, _collation, flag in rows if flag), None)
        found = WriteColumns(ascii_columns=ascii_columns, identity=identity)
        self._write_columns_cache[table_name] = found
        return found

    def _check_text(
        self, table_name: str, rows: Sequence[DBRow], *, first: int = 0, total: int | None = None
    ) -> None:
        """Refuse rows whose text an ASCII column cannot hold.

        Parameters:
            table_name: The table the rows are for.
            rows: The rows.
            first: The number of rows of the whole write before the first of these.
            total: How many rows the whole write holds, or None for ``len(rows)``.

        Raises:
            ImportDBError: For the first value that does not fit (`text_problem`), naming
                the table, the column, the class, the row's number in the write and the
                value; logged.
        """
        ascii_columns = self._write_columns(table_name).ascii_columns
        if not ascii_columns:
            return
        count = len(rows) if total is None else total
        for offset, row in enumerate(rows):
            for column in ascii_columns:
                if column not in row:
                    continue
                problem = text_problem(row[column])
                if problem is None:
                    continue
                message = (
                    f'Row {first + offset + 1} of {count} written to "{table_name}": its '
                    f'{ColumnClass.C_UPPER.value} column "{column}" {problem}: {row[column]!r}'
                )
                self._log_failure(message)
                raise ImportDBError(message)

    def _check_assigned(self, table_name: str, row: DBRow) -> None:
        """Refuse an update whose text an ASCII column cannot hold.

        Parameters:
            table_name: The table.
            row: The values to assign, keyed by column name.

        Raises:
            ImportDBError: For the first value that does not fit (`_check_text`).
        """
        self._check_text(table_name, [row])

    # Inserts and upserts.

    def _packet_rows(self, column_count: int) -> int:
        """Return the most rows of a width one statement binds within PostgreSQL's limit.

        A packet binds a parameter per column per row, and no statement binds more than
        `MAX_BOUND_PARAMETERS`, so a table too wide for a packet of `INSERT_PACKET_ROWS`
        rows is written in smaller packets.

        Parameters:
            column_count: The columns each row of the packet carries.

        Returns:
            `INSERT_PACKET_ROWS`, or as many rows as the limit allows if fewer; at least
            one.
        """
        return max(1, min(INSERT_PACKET_ROWS, MAX_BOUND_PARAMETERS // max(1, column_count)))

    def _values_clause(
        self, rows: Sequence[DBRow], column_names: Sequence[str], params: list[Any]
    ) -> str:
        """Return ``VALUES`` with a tuple of placeholders per row, appending their values.

        Parameters:
            rows: The rows.
            column_names: The columns each row gives, in the order of the statement's list.
            params: The statement's parameters, extended in place.

        Returns:
            ``VALUES (%s,...),(%s,...)``.
        """
        tuples = []
        for row in rows:
            params.extend(row[name] for name in column_names)
            tuples.append('(' + ','.join(['%s'] * len(column_names)) + ')')
        return 'VALUES ' + ','.join(tuples)

    def _insert_statement(
        self, table_name: str, column_names: Sequence[str], rows: Sequence[DBRow]
    ) -> tuple[str, list[Any]]:
        """Return the ``INSERT`` of some rows, and its parameters.

        Parameters:
            table_name: The table.
            column_names: The columns each row gives.
            rows: The rows.

        Returns:
            ``INSERT INTO <table> (<columns>) VALUES ...`` and every row's values.

        Raises:
            ImportDBError: If a name is not a safe identifier.
        """
        params: list[Any] = []
        columns = ','.join(self.quote_identifier(name) for name in column_names)
        values = self._values_clause(rows, column_names, params)
        # Identifiers are validated by quote_identifier; every value is a parameter.
        cmd = f'INSERT INTO {self.quote_identifier(table_name)} ({columns}) {values}'  # nosec B608
        return cmd, params

    def insert_row(self, table_name: str, row: DBRow) -> None:
        """Insert one row, remembering the identity value it generates.

        When the table has an identity column the row does not give, the statement
        returns the value the column took (``RETURNING``), which `last_insert_id` gives
        until another insert generates one.

        Parameters:
            table_name: The table.
            row: The values to write, keyed by column name.

        Raises:
            ImportDBError: If a value does not fit its ASCII column, or the server
                rejects the statement.
        """
        with self._operation('insert_row'):
            self._check_text(table_name, [row])
            column_names = sorted(row.keys())
            cmd, params = self._insert_statement(table_name, column_names, [row])
            identity = self._write_columns(table_name).identity
            if identity is None or identity in row:
                self._run(
                    cmd, params, failure=f'Failed to insert row into "{table_name}"', mutates=True
                )
                return
            cmd += f' RETURNING {self.quote_identifier(identity)}'
            with (
                self._statements(f'Failed to insert row into "{table_name}"'),
                self.conn.cursor() as cur,
            ):
                self._execute(cmd, params, cur=cur, mutates=True)
                if not self.read_only:
                    self._last_insert_id = int(cur.fetchall()[0][0])

    def last_insert_id(self) -> int:
        """Return the identity value this connection's last `insert_row` generated.

        It is what that insert's own statement returned, so no other statement, of this
        session or another, can change it.

        Returns:
            The value, or 0 when no insert of this connection has generated one, as
            MySQL's ``LAST_INSERT_ID()`` answers then.
        """
        return self._last_insert_id

    def _insert_packet(
        self, table_name: str, column_names: Sequence[str], rows: Sequence[DBRow]
    ) -> None:
        """Send one ``INSERT`` carrying a packet of rows, every value a parameter.

        Parameters:
            table_name: The table.
            column_names: The columns every row carries, sorted.
            rows: The packet's rows.

        Raises:
            ImportDBError: If a value does not fit its ASCII column, or the server
                rejects the statement.
        """
        self._check_text(table_name, rows)
        cmd, params = self._insert_statement(table_name, column_names, rows)
        self._run(cmd, params, failure=f'Failed to insert row into "{table_name}"', mutates=True)

    def insert_rows_keeping_existing(
        self, table_name: str, key_name: str, rows: Sequence[DBRow]
    ) -> None:
        """Insert rows with ``ON CONFLICT DO NOTHING``, which keeps a stored row as it is.

        No conflict target is named, so a row meeting any unique key a stored row holds is
        passed over, as MySQL's ``ON DUPLICATE KEY UPDATE key = key`` passes over a row
        meeting any of them; any other failure still fails. The rows go in packets of
        `_packet_rows`, a statement each.

        Parameters:
            table_name: The table.
            key_name: Unused: every unique key is kept to.
            rows: The rows, all with the same columns; none writes nothing.

        Raises:
            ImportDBError: If a value does not fit its ASCII column, or the server
                rejects the statement.
        """
        if len(rows) == 0:
            return
        with self._operation('insert_rows_keeping_existing'):
            self._check_text(table_name, rows)
            column_names = sorted(rows[0].keys())
            packet_rows = self._packet_rows(len(column_names))
            for start in range(0, len(rows), packet_rows):
                cmd, params = self._insert_statement(
                    table_name, column_names, rows[start : start + packet_rows]
                )
                self._run(
                    cmd + ' ON CONFLICT DO NOTHING',
                    params,
                    failure=f'Failed to insert row into "{table_name}"',
                    mutates=True,
                )

    def _upsert_statement(
        self,
        table_name: str,
        key_name: str,
        column_names: Sequence[str],
        rows: Sequence[DBRow],
    ) -> tuple[str, list[Any]]:
        """Return the ``INSERT ... ON CONFLICT ... DO UPDATE`` of some rows, and its parameters.

        Every column but ``key_name`` is assigned the new row's value (``EXCLUDED``); a row
        of nothing but the key has nothing to assign, and is a plain insert, on both brands.

        Parameters:
            table_name: The table.
            key_name: The column never assigned on an update.
            column_names: The columns every row carries, sorted.
            rows: The rows.

        Returns:
            The statement and every row's values.

        Raises:
            ImportDBError: If a name is not a safe identifier, or the table has no one
                conflict target (`conflict_target`).
        """
        cmd, params = self._insert_statement(table_name, column_names, rows)
        q = self.quote_identifier
        assigned = [name for name in column_names if name != key_name]
        if not assigned:
            return cmd, params
        target = ','.join(q(name) for name in conflict_target(table_name))
        assignments = ','.join(f'{q(name)}=EXCLUDED.{q(name)}' for name in assigned)
        # Every identifier is validated by quote_identifier; every value is a parameter.
        return f'{cmd} ON CONFLICT ({target}) DO UPDATE SET {assignments}', params  # nosec B608

    def upsert_row(self, table_name: str, key_name: str, row: DBRow) -> None:
        """Insert one row, or update the stored row holding its key.

        Parameters:
            table_name: The table.
            key_name: The column identifying the row, written on an insert and never
                assigned on an update.
            row: The values to write, keyed by column name.

        Raises:
            ImportDBError: If a value does not fit its ASCII column, the table has
                no one conflict target, or the server rejects the statement.
        """
        with self._operation('upsert_row'):
            self._check_text(table_name, [row])
            cmd, params = self._upsert_statement(table_name, key_name, sorted(row.keys()), [row])
            self._run(
                cmd, params, failure=f'Failed to insert row into "{table_name}"', mutates=True
            )

    def _upsert_packet(
        self,
        table_name: str,
        key_name: str,
        column_names: Sequence[str],
        rows: Sequence[DBRow],
    ) -> None:
        """Send one ``INSERT ... ON CONFLICT ... DO UPDATE`` carrying a packet of rows.

        Parameters:
            table_name: The table.
            key_name: The column identifying a row, never assigned on an update.
            column_names: The columns every row carries, sorted.
            rows: The packet's rows.

        Raises:
            ImportDBError: If a value does not fit its ASCII column, the table has
                no one conflict target, or the server rejects the statement.
        """
        self._check_text(table_name, rows)
        cmd, params = self._upsert_statement(table_name, key_name, column_names, rows)
        self._run(cmd, params, failure=f'Failed to insert row into "{table_name}"', mutates=True)

    # Updates.

    def _update_matched_rows(self, cmd: str, params: Sequence[Any], failure: str) -> int:
        """Send an ``UPDATE`` and return its row count, the rows its WHERE clause matched.

        PostgreSQL writes every row an ``UPDATE`` selects, whether or not a value
        changes, and counts each.

        Parameters:
            cmd: The statement.
            params: Its parameters.
            failure: The message a failure is logged with.

        Returns:
            The rows matched, changed or not.

        Raises:
            ImportDBError: If the server rejects the statement.
        """
        with self._statements(failure), self.conn.cursor() as cur:
            self._execute(cmd, params, cur=cur, mutates=True)
            matched = int(cur.rowcount)
        return matched

    def _changed_rows_update(
        self, table_name: str, row: DBRow, where: str, where_params: Sequence[Any]
    ) -> tuple[str, list[Any]]:
        """Return an ``UPDATE`` of only the rows a new value differs in, and its parameters.

        The caller's condition is kept whole, and a row is updated only where some
        column's stored value is distinct from its new one, so that the row count is the
        rows changed on both brands: MySQL's counts the rows changed, and PostgreSQL's,
        the rows updated, then counts only those. A new value is
        compared as it would be stored: text by its bytes whatever the column's collation,
        as MySQL compares a row's stored image with its new one; a ``real`` rounded to
        single precision and a date and time to the second (`_COMPARED_AS`).

        Parameters:
            table_name: The table.
            row: The values to assign, keyed by column name.
            where: The caller's WHERE clause.
            where_params: The parameters its placeholders consume.

        Returns:
            The statement, and the assigned values, the caller's parameters and the
            assigned values again, in that order.

        Raises:
            ImportDBError: If a name is not a safe identifier, or the server rejects the
                catalog's query.
        """
        names = sorted(row.keys())
        field_types = {
            str(column['field_name']): str(column['field_type'])
            for column in self.table_info(table_name)
        }
        differs = []
        for name in names:
            stored = self.quote_identifier(name)
            field_type = field_types.get(name, '')
            if field_type == _TEXT_FIELD_TYPE or field_type.startswith(_TEXT_FIELD_TYPE_PREFIX):
                stored += ' COLLATE "C"'
            new = f'CAST(%s AS {_COMPARED_AS[field_type]})' if field_type in _COMPARED_AS else '%s'
            differs.append(f'{stored} IS DISTINCT FROM {new}')
        values = [row[name] for name in names]
        cmd = self._update_statement(table_name, names, f'({where}) AND ({" OR ".join(differs)})')
        return cmd, [*values, *where_params, *values]

    def _update_changed_rows(self, cmd: str, params: Sequence[Any], failure: str) -> int:
        """Send an ``UPDATE`` of the rows it changes (`_changed_rows_update`), and count them.

        Parameters:
            cmd: The statement.
            params: Its parameters.
            failure: The message a failure is logged with.

        Returns:
            The rows changed.

        Raises:
            ImportDBError: If the server rejects the statement.
        """
        return self._update_matched_rows(cmd, params, failure)

    # Counters and the cart.

    def _counter_statement(self, table_name: str, column: str, key_column: str) -> str:
        """Return the ``UPDATE`` that adds one to a counter and returns the value it set.

        Parameters:
            table_name: The table.
            column: The counter column.
            key_column: The column identifying the row, whose value is the parameter.

        Returns:
            The statement.
        """
        q = self.quote_identifier
        # Identifiers are validated by quote_identifier; the key is bound.
        return (
            f'UPDATE {q(table_name)} SET {q(column)} = {q(column)} + 1 '  # nosec B608
            f'WHERE {q(key_column)} = %s RETURNING {q(column)}'
        )

    def _advance_counter(self, cmd: str, table_name: str, key_column: str, key: Any) -> int:
        """Send a counter's ``UPDATE``, and read the value it set from what it returns.

        Parameters:
            cmd: The statement (`_counter_statement`).
            table_name: The table, for the failure.
            key_column: The column identifying the row, for the failure.
            key: The row's key.

        Returns:
            The counter's new value.

        Raises:
            ImportDBError: If the server rejects the statement, or no row has the key.
        """
        with (
            self._statements(f'Failed to count in "{table_name}"'),
            self.conn.cursor() as cur,
        ):
            self._execute(cmd, [key], cur=cur, mutates=True)
            rows = cur.fetchall()
            if len(rows) != 1:
                raise ImportDBError(
                    f'"{table_name}" has no row whose {key_column} is {key!r} to count in'
                )
        return int(rows[0][0])

    def _repoint_cart_statements(self, generation: int) -> list[tuple[str, list[Any]]]:
        """Return the ``UPDATE`` and the ``DELETE`` that point the cart at a generation.

        Both take ``cart``'s row's observation from ``obs_general_rows`` as ``o``, and the
        update takes the generation's row with the same ``opus_id`` as ``n``, the two
        compared without regard to case (`folded_text`), as MySQL's collation of the
        column compares them and as duplicate detection and the carrying over of carts
        do.

        Parameters:
            generation: The generation the cart is to name.

        Returns:
            Each statement with its parameters, every one the generation.
        """
        q = self.quote_identifier
        cart, old, new = q('cart'), q('o'), q('n')
        rows = q(generations.OBS_GENERAL_ROWS)
        old_in = generations.in_generation_condition(q, 'o')
        new_in = generations.in_generation_condition(q, 'n')
        # Every identifier is quoted by quote_identifier; the values are parameters.
        new_id = self.folded_text(f'{new}.{q("opus_id")}')
        old_id = self.folded_text(f'{old}.{q("opus_id")}')
        update = (
            f'UPDATE {cart} AS {q("c")} SET {q("obs_general_id")} = {new}.{q("id")} '  # nosec B608
            f'FROM {rows} AS {old} JOIN {rows} AS {new} '
            f'ON {new_id} = {old_id} AND {new_in} '
            f'WHERE {old}.{q("id")} = {q("c")}.{q("obs_general_id")} AND NOT ({old_in})'
        )
        delete = (
            f'DELETE FROM {cart} AS {q("c")} USING {rows} AS {old} '  # nosec B608
            f'WHERE {old}.{q("id")} = {q("c")}.{q("obs_general_id")} AND NOT ({old_in})'
        )
        return [(update, [generation] * 4), (delete, [generation] * 2)]

    def _counted_writes(
        self, statements: Sequence[tuple[str, Sequence[Any]]], failure: str
    ) -> list[int]:
        """Send statements on one cursor as one transaction, and read each one's row count.

        Parameters:
            statements: Each statement and its parameters, in order.
            failure: The message a failure is logged with; the transaction is rolled back.

        Returns:
            Each statement's ``rowcount``, in order.

        Raises:
            ImportDBError: If the server rejects a statement.
        """
        counts: list[int] = []
        with self._statements(failure, rollback=True), self.conn.cursor() as cur:
            for cmd, params in statements:
                self._execute(cmd, params, cur=cur, mutates=True)
                counts.append(int(cur.rowcount))
        return counts

    # Deletes.

    def delete_rows(
        self,
        table_name: str,
        where: str | None = None,
        where_params: Sequence[Any] | None = None,
        *,
        all_rows: bool = False,
    ) -> None:
        """Delete the rows a WHERE clause selects, or every row when asked to.

        A missing WHERE clause is refused rather than read as "every row", so a caller
        whose clause came out empty deletes nothing instead of the whole table.

        Parameters:
            table_name: The table.
            where: The WHERE clause. Any value it compares against must be a `%s`
                placeholder, never text.
            where_params: The parameters that clause's placeholders consume.
            all_rows: True to delete every row; ``where`` must then be None.

        Raises:
            ImportDBError: If there is a WHERE clause and ``all_rows`` is True, or neither,
                or the server rejects the statement.
        """
        if bool(where) == all_rows:
            raise ImportDBError(
                f'delete_rows on "{table_name}" needs a WHERE clause or all_rows=True, and not both'
            )
        with self._operation('delete_rows'):
            # The table name is validated by quote_identifier; the caller's `where` is
            # appended verbatim, and only the values inside it are bound.
            cmd = f'DELETE FROM {self.quote_identifier(table_name)}'  # nosec B608
            if where:
                cmd += f' WHERE {where}'
            self._run(
                cmd,
                list(where_params) if where_params else None,
                failure=f'Failed to delete rows from "{table_name}"',
                mutates=True,
            )

    def delete_joined_rows(
        self,
        table_name: str,
        join_column: str,
        parent_table: str,
        parent_column: str,
        where: str,
        where_params: Sequence[Any],
    ) -> None:
        """Delete the rows of a table that join a parent row a WHERE clause selects.

        Renders ``DELETE FROM <table> AS c USING <parent> AS p WHERE p.<parent_column> =
        c.<join_column> AND (<where>)``.

        Parameters:
            table_name: The table rows are deleted from.
            join_column: Its column naming a parent row.
            parent_table: The parent table.
            parent_column: The parent's column `join_column` holds.
            where: The WHERE clause selecting parent rows, over the parent's columns
                qualified by `JOINED_PARENT_ALIAS`. Any value it compares against must be
                a `%s` placeholder, never text.
            where_params: The parameters that clause's placeholders consume.

        Raises:
            ImportDBError: If the server rejects the statement.
        """
        q = self.quote_identifier
        child, parent = q('c'), q(self.JOINED_PARENT_ALIAS)
        with self._operation('delete_joined_rows'):
            # Every identifier is validated by quote_identifier; the caller's `where` is
            # appended verbatim, in parentheses, and only its values are bound.
            cmd = (
                f'DELETE FROM {q(table_name)} AS {child} '  # nosec B608
                f'USING {q(parent_table)} AS {parent} '
                f'WHERE {parent}.{q(parent_column)} = {child}.{q(join_column)} AND ({where})'
            )
            self._run(
                cmd,
                list(where_params),
                failure=f'Failed to delete rows from "{table_name}"',
                mutates=True,
            )
