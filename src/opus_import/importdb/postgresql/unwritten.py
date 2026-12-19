"""The members of the database interface the PostgreSQL brand does not implement.

`PostgreSQLUnwritten` is the lowest layer of the PostgreSQL brand, directly above
`opus_import.importdb.super.ImportDBSuper`. It gives every abstract member the brand's
other layers do not implement a body that raises `NotImplementedError` naming it, so
that the brand can be constructed, connect, read its catalog and take its locks, while
an operation it lacks fails at once and by name rather than at construction. A layer
above that implements a member overrides the one here.

They are, in the order of the layers that declare them: the statements that create,
drop, rename and analyze a table, and the ``obs_general`` view; the index build; the row
writes, counters and the cart; the bulk load; the switch of foreign key checks; and the
operations the brand writes whole -- inserts and upserts, deletes, the row locks, the
reads a caller assembles, the junction check, the session carry-over, the last insert
id and the next id.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opus_import.importdb.super import ImportDBSuper

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from opus_import.importdb.definition import TableDefinition
    from opus_import.importdb.index_build import IndexStatement
    from opus_import.importdb.super import CarriedOver, DBRow, ResultRow, SchemaColumn
    from opus_import.table_keys import TableKey


def _unwritten(member: str) -> NotImplementedError:
    """Return the error a member the PostgreSQL brand does not implement raises.

    Parameters:
        member: The member's name.

    Returns:
        The error, naming the member and the brand.
    """
    return NotImplementedError(f'The PostgreSQL brand does not implement {member}')


class PostgreSQLUnwritten(ImportDBSuper):
    """Every member the PostgreSQL brand lacks, each raising `NotImplementedError`."""

    # The catalog's statements.

    def _create_table_statement(
        self, definition: TableDefinition, keys: Sequence[TableKey], *, if_not_exists: bool
    ) -> str:
        """Raise `NotImplementedError`: the brand does not create a table."""
        raise _unwritten('_create_table_statement')

    def _drop_table_statement(self, table_name: str) -> str:
        """Raise `NotImplementedError`: the brand does not drop a table."""
        raise _unwritten('_drop_table_statement')

    def _rename_tables_statement(self, renames: Sequence[tuple[str, str]]) -> str:
        """Raise `NotImplementedError`: the brand does not rename a table."""
        raise _unwritten('_rename_tables_statement')

    def _execute_waiting_for_locks(
        self, cmd: str, what: str, *, lock_wait_timeout_s: int, attempts: int
    ) -> None:
        """Raise `NotImplementedError`: the brand does not bound a statement's lock wait."""
        raise _unwritten('_execute_waiting_for_locks')

    def _analyze_table_statement(self, table_name: str) -> str:
        """Raise `NotImplementedError`: the brand does not analyze a table."""
        raise _unwritten('_analyze_table_statement')

    def create_obs_general_view(
        self,
        schema: Sequence[SchemaColumn],
        served: int | None = None,
        *,
        lock_wait_timeout_s: int | None = None,
        attempts: int = 1,
    ) -> None:
        """Raise `NotImplementedError`: the brand does not create the view."""
        raise _unwritten('create_obs_general_view')

    def drop_obs_general_view(self) -> None:
        """Raise `NotImplementedError`: the brand does not drop the view."""
        raise _unwritten('drop_obs_general_view')

    # The index build.

    def _prepare_index_session(self, workers: int, server_tmpdir: str | None) -> None:
        """Raise `NotImplementedError`: the brand does not build indexes."""
        raise _unwritten('_prepare_index_session')

    def _size_index_sort(self, sort_bytes: int, key_count: int) -> None:
        """Raise `NotImplementedError`: the brand does not build indexes."""
        raise _unwritten('_size_index_sort')

    def read_table_keys(self) -> dict[str, list[TableKey]]:
        """Raise `NotImplementedError`: the brand does not read a table's keys."""
        raise _unwritten('read_table_keys')

    def add_keys_statements(
        self,
        table_name: str,
        schema: Sequence[SchemaColumn],
        keys: Sequence[TableKey],
        space_budget: int | None,
    ) -> list[IndexStatement]:
        """Raise `NotImplementedError`: the brand does not add keys."""
        raise _unwritten('add_keys_statements')

    def add_foreign_key_statement(self, table_name: str, key: TableKey) -> str:
        """Raise `NotImplementedError`: the brand does not add a foreign key."""
        raise _unwritten('add_foreign_key_statement')

    def add_foreign_keys(self, statements: Sequence[IndexStatement]) -> list[tuple[str, float]]:
        """Raise `NotImplementedError`: the brand does not add a foreign key."""
        raise _unwritten('add_foreign_keys')

    def index_space_budget(self, server_tmpdir: str | None) -> int | None:
        """Raise `NotImplementedError`: the brand does not build indexes."""
        raise _unwritten('index_space_budget')

    # Rows, counters and the cart.

    def _insert_packet(
        self, table_name: str, column_names: Sequence[str], rows: Sequence[DBRow]
    ) -> None:
        """Raise `NotImplementedError`: the brand does not insert rows."""
        raise _unwritten('_insert_packet')

    def _upsert_packet(
        self,
        table_name: str,
        key_name: str,
        column_names: Sequence[str],
        rows: Sequence[DBRow],
    ) -> None:
        """Raise `NotImplementedError`: the brand does not upsert rows."""
        raise _unwritten('_upsert_packet')

    def _update_matched_rows(self, cmd: str, params: Sequence[Any], failure: str) -> int:
        """Raise `NotImplementedError`: the brand does not update rows."""
        raise _unwritten('_update_matched_rows')

    def _update_changed_rows(self, cmd: str, params: Sequence[Any], failure: str) -> int:
        """Raise `NotImplementedError`: the brand does not update rows."""
        raise _unwritten('_update_changed_rows')

    def _counter_statement(self, table_name: str, column: str, key_column: str) -> str:
        """Raise `NotImplementedError`: the brand does not advance a counter."""
        raise _unwritten('_counter_statement')

    def _advance_counter(self, cmd: str, table_name: str, key_column: str, key: Any) -> int:
        """Raise `NotImplementedError`: the brand does not advance a counter."""
        raise _unwritten('_advance_counter')

    def _repoint_cart_statements(self, generation: int) -> list[tuple[str, list[Any]]]:
        """Raise `NotImplementedError`: the brand does not repoint the cart."""
        raise _unwritten('_repoint_cart_statements')

    def _counted_writes(
        self, statements: Sequence[tuple[str, Sequence[Any]]], failure: str
    ) -> list[int]:
        """Raise `NotImplementedError`: the brand does not repoint the cart."""
        raise _unwritten('_counted_writes')

    # The bulk load and the foreign key checks it runs without.

    def _load_chunk(
        self,
        table_name: str,
        column_names: Sequence[str],
        rows: Sequence[DBRow],
        start: int,
        end: int,
    ) -> None:
        """Raise `NotImplementedError`: the brand does not bulk load."""
        raise _unwritten('_load_chunk')

    def _set_foreign_key_checks(self, enabled: bool) -> None:
        """Raise `NotImplementedError`: the brand does not switch foreign key checks."""
        raise _unwritten('_set_foreign_key_checks')

    # The operations a brand writes whole.

    def insert_row(self, table_name: str, row: DBRow) -> None:
        """Raise `NotImplementedError`: the brand does not insert a row."""
        raise _unwritten('insert_row')

    def upsert_row(self, table_name: str, key_name: str, row: DBRow) -> None:
        """Raise `NotImplementedError`: the brand does not upsert a row."""
        raise _unwritten('upsert_row')

    def insert_rows_keeping_existing(
        self, table_name: str, key_name: str, rows: Sequence[DBRow]
    ) -> None:
        """Raise `NotImplementedError`: the brand does not insert rows."""
        raise _unwritten('insert_rows_keeping_existing')

    def delete_rows(
        self,
        table_name: str,
        where: str | None = None,
        where_params: Sequence[Any] | None = None,
        *,
        all_rows: bool = False,
    ) -> None:
        """Raise `NotImplementedError`: the brand does not delete rows."""
        raise _unwritten('delete_rows')

    def delete_joined_rows(
        self,
        table_name: str,
        join_column: str,
        parent_table: str,
        parent_column: str,
        where: str,
        where_params: Sequence[Any],
    ) -> None:
        """Raise `NotImplementedError`: the brand does not delete rows."""
        raise _unwritten('delete_joined_rows')

    def lock_first_row(
        self,
        table_name: str,
        column: str,
        where: str,
        where_params: Sequence[Any],
        order_by: Sequence[str],
    ) -> Any:
        """Raise `NotImplementedError`: the brand does not lock a row."""
        raise _unwritten('lock_first_row')

    def lock_row(
        self, table_name: str, columns: Sequence[str], where: str, where_params: Sequence[Any]
    ) -> ResultRow | None:
        """Raise `NotImplementedError`: the brand does not lock a row."""
        raise _unwritten('lock_row')

    def general_select(
        self, cmd: str, param_list: Sequence[Any] | None = None
    ) -> Sequence[ResultRow]:
        """Raise `NotImplementedError`: the brand does not run a caller's query."""
        raise _unwritten('general_select')

    def stream_select(
        self, cmd: str, param_list: Sequence[Any] | None = None
    ) -> Iterator[ResultRow]:
        """Raise `NotImplementedError`: the brand does not stream a caller's query."""
        raise _unwritten('stream_select')

    def find_column_max(self, table_name: str, column_name: str) -> Any:
        """Raise `NotImplementedError`: the brand does not read a column's largest value."""
        raise _unwritten('find_column_max')

    def list_junction_mismatches(
        self,
        table_name: str,
        column: str,
        junction: str,
        observation_column: str,
        first_id: int | None = None,
    ) -> tuple[int, int | None]:
        """Raise `NotImplementedError`: the brand does not compare a junction table."""
        raise _unwritten('list_junction_mismatches')

    def carry_over_sessions(self, source_schema: str) -> CarriedOver:
        """Raise `NotImplementedError`: the brand does not carry sessions over."""
        raise _unwritten('carry_over_sessions')

    def last_insert_id(self) -> int:
        """Raise `NotImplementedError`: the brand does not read an insert's key."""
        raise _unwritten('last_insert_id')

    def set_next_id(self, table_name: str, next_id: int) -> None:
        """Raise `NotImplementedError`: the brand does not set an identity's next value."""
        raise _unwritten('set_next_id')
