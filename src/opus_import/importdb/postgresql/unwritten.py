"""The members of the database interface the PostgreSQL brand does not implement.

`PostgreSQLUnwritten` is the lowest layer of the PostgreSQL brand, directly above
`opus_import.importdb.super.ImportDBSuper`. It gives every abstract member the brand's
other layers do not implement a body that raises `NotImplementedError` naming it, so
that the brand can be constructed, connect, read its catalog, take its locks, and
create, rename, drop and key its tables, while an operation it lacks fails at once and by
name rather than at construction. A layer above that implements a member overrides the
one here.

They are, in the order of the layers that declare them: the row writes, counters and
the cart; the bulk load; the switch of foreign key checks; and the operations the brand
writes whole -- inserts and upserts, deletes, the row locks, the reads a caller
assembles, the junction check, the session carry-over and the last insert id.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opus_import.importdb.super import ImportDBSuper

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from opus_import.importdb.super import CarriedOver, DBRow, ResultRow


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
