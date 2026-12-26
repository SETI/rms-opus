"""The database interface every import step runs through, independent of brand.

`ImportDBSuper` is the class the pipeline holds; a subclass per database brand supplies
the SQL and the driver: `opus_import.importdb.mysql` and `opus_import.importdb.postgresql`.
Every method a brand must supply is abstract, so a brand that lacks one cannot be
instantiated.

The brand-independent half is built in layers, each a module of its own and each the
base class of the next, so that a flow every brand shares is written once:

* `opus_import.importdb.statements.StatementRunner` sends a statement, logs it, and
  translates its failure.
* `opus_import.importdb.connection.ImportDBConnection` holds the connection's settings,
  its transactions, and the Python warnings an operation collects.
* `opus_import.importdb.catalog.ImportDBCatalog` owns the schema's tables: the caches of
  their names and columns, and the walk from a table schema to a neutral definition
  (`opus_import.importdb.definition`) the brand renders.
* `opus_import.importdb.rows.ImportDBRows` writes rows in packets, and answers for the
  writes a read-only run does not send.
* `opus_import.importdb.bulk_load.ImportDBBulkLoad` loads rows a transaction at a time,
  guarded or not, falling back to packets.
* `opus_import.importdb.index_build.ImportDBIndexBuild` builds keys on several tables at
  once over sibling connections.

This module adds the rest: running a transaction again after a lock conflict
(`ImportDBSuper.retrying`), holding a named lock (`ImportDBSuper.named_lock`), and the
operations each brand writes whole.
"""

from __future__ import annotations

import abc
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from opus_import.importdb.errors import ImportDBError, RollbackError
from opus_import.importdb.index_build import ImportDBIndexBuild

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

DBRow = dict[str, Any]
"""One row to write, keyed by column name."""

SchemaColumn = dict[str, Any]
"""One column's definition.

A schema read from a packaged ``table_schemas`` JSON file is a list of these, and
`opus_import.importdb.catalog.ImportDBCatalog.table_info` returns the same shape built
from what the server says the table currently holds.
"""

ResultRow = tuple[Any, ...]
"""One row of a query result, in the order the query named its columns."""

#: The seconds `ImportDBSuper.retrying` sleeps after each failed attempt but the last; one
#: more attempt than there are sleeps is made in all.
RETRY_SLEEPS = (0.5, 1.0, 2.0, 4.0)


@dataclass(frozen=True)
class CarriedOver:
    """What `ImportDBSuper.carry_over_sessions` copied into the target schema.

    Attributes:
        sessions: The unexpired sessions that own a cart row, copied.
        cart_rows: The cart rows copied.
        source_cart_rows: The cart rows the source schema held, so that the ones not
            copied (their observation or their session is not in the target) are
            ``source_cart_rows - cart_rows``.
    """

    sessions: int
    cart_rows: int
    source_cart_rows: int

    @property
    def dropped_cart_rows(self) -> int:
        """The source's cart rows that were not copied."""
        return self.source_cart_rows - self.cart_rows


class ImportDBSuper(ImportDBIndexBuild):
    """The import pipeline's database interface, whatever the brand.

    A subclass supplies the SQL and the driver for one database brand. Instances are
    created through `opus_import.importdb.get_db` rather than directly.
    """

    #: The alias `delete_joined_rows` gives the parent table, which its WHERE clause
    #: qualifies the parent's columns by.
    JOINED_PARENT_ALIAS = 'p'

    def retrying[T](
        self,
        description: str,
        body: Callable[[], T],
        expected: Callable[[BaseException], bool] | None = None,
    ) -> T:
        """Run a transaction, running it again when the server reports a lock conflict.

        Each attempt runs `body` inside `transaction`. An attempt that fails with an
        error `is_retryable_error` accepts -- a deadlock, or a lock wait that timed out
        -- is rolled back and run again after the next of `RETRY_SLEEPS`; the attempt
        after the last sleep is the final one. Any other failure, or the final attempt's,
        is logged as fatal with the last statement run and raised. An attempt whose
        rollback failed (`RollbackError`) is always one of these.

        Parameters:
            description: What the transaction does, for the fatal message.
            body: The transaction's statements. It may run more than once, so it reads
                what it needs inside itself.
            expected: Says whether a failure is one the caller handles, such as a
                duplicate key it reads back; such a failure is raised without being
                logged or retried. None expects none.

        Returns:
            What the successful attempt's `body` returned.

        Raises:
            ImportDBError: If an attempt fails with an error that is not retried, or
                the final attempt fails.
        """
        attempts = len(RETRY_SLEEPS) + 1
        attempt = 0
        while True:
            attempt += 1
            try:
                with self.failures_expected(), self.transaction():
                    return body()
            except ImportDBError as e:
                rollback_failed = isinstance(e, RollbackError)
                if not rollback_failed and expected is not None and expected(e):
                    raise
                if not rollback_failed and attempt < attempts and self.is_retryable_error(e):
                    self.logger.log(
                        'debug',
                        f'{description}: attempt {attempt} of {attempts} met a lock '
                        f'conflict ({e}); running it again',
                    )
                    time.sleep(RETRY_SLEEPS[attempt - 1])
                    continue
                statement = self._cmds_executed[-1] if self._cmds_executed else '(none)'
                self.logger.log(
                    'fatal',
                    f'{description} failed on attempt {attempt} of {attempts}: {e}; '
                    f'the statement: {statement}',
                )
                raise

    @abc.abstractmethod
    def is_retryable_error(self, exc: BaseException) -> bool:
        """Return whether a failed transaction may succeed if it is run again.

        Parameters:
            exc: The failure, an `ImportDBError` or the driver's own error.

        Returns:
            True for a deadlock or a lock wait that timed out.
        """

    @abc.abstractmethod
    def is_duplicate_key_error(self, exc: BaseException) -> bool:
        """Return whether a failed insert met a row already holding one of its keys.

        Parameters:
            exc: The failure, an `ImportDBError` or the driver's own error.

        Returns:
            True for a duplicate primary or unique key.
        """

    @contextlib.contextmanager
    def named_lock(self, name: str) -> Iterator[None]:
        """Hold a server-wide named lock while the body runs, waiting for it first.

        The lock belongs to the connection, not to a transaction, so it survives the
        commits the body makes, and the server frees it when the connection closes. A
        run that sends no write takes no lock (`_simulates_writes`).

        Parameters:
            name: The lock's name, from `opus_import.importdb.lock_name`.

        Yields:
            Nothing; the body runs holding the lock, which is freed however the body
            ends. When the body raises, a release that fails as well is not reported, so
            the body's failure is the one raised.

        Raises:
            ImportDBError: If the server does not grant the lock.
        """
        if self._simulates_writes():
            yield
            return
        self._wait_for_named_lock(name)
        try:
            yield
        except BaseException:
            # The body's failure is the one to report: a release that fails too, on a
            # connection the failure broke, must not replace it, and the server frees the
            # lock when the connection closes.
            with self.failures_expected(), contextlib.suppress(ImportDBError):
                self._free_named_lock(name)
            raise
        self._free_named_lock(name)

    @abc.abstractmethod
    def _wait_for_named_lock(self, name: str) -> None:
        """Take a server-wide named lock for `named_lock`, waiting as long as it takes.

        Parameters:
            name: The lock's name.

        Raises:
            ImportDBError: If the server does not grant the lock, logged.
        """

    @abc.abstractmethod
    def _free_named_lock(self, name: str) -> None:
        """Free a lock `named_lock` took.

        Parameters:
            name: The lock's name.
        """

    @abc.abstractmethod
    def insert_rows_keeping_existing(
        self, table_name: str, key_name: str, rows: Sequence[DBRow]
    ) -> None:
        """Insert rows, leaving alone any row whose key a stored row already holds.

        Unlike an insert that ignores errors, a value a column cannot hold still fails.

        Parameters:
            table_name: The table.
            key_name: A column of the key a stored row may already hold.
            rows: The rows, all with the same columns; none writes nothing.
        """

    @abc.abstractmethod
    def lock_first_row(
        self,
        table_name: str,
        column: str,
        where: str,
        where_params: Sequence[Any],
        order_by: Sequence[str],
    ) -> Any:
        """Lock and return the first row a query selects that no other session has locked.

        Rows another session holds are passed over rather than waited for. The lock lasts
        until the caller's transaction ends, so this runs inside `transaction`.

        Parameters:
            table_name: The table.
            column: The column to return.
            where: The WHERE clause, with `%s` placeholders.
            where_params: The values for those placeholders.
            order_by: The columns to order by, each descending, so the first row is the
                one with the highest values.

        Returns:
            The column's value in the row locked, or None when every selected row is
            locked by another session or none is selected.
        """

    @abc.abstractmethod
    def lock_row(
        self, table_name: str, columns: Sequence[str], where: str, where_params: Sequence[Any]
    ) -> ResultRow | None:
        """Lock one row unless another session holds it, and return its columns.

        The lock lasts until the caller's transaction ends, so this runs inside
        `transaction`. A row another session has locked is passed over, not waited for.

        Parameters:
            table_name: The table.
            columns: The columns to return.
            where: The WHERE clause, with `%s` placeholders, selecting at most one row.
            where_params: The values for those placeholders.

        Returns:
            The row's columns, or None when no row is selected or another session holds
            it.
        """

    @abc.abstractmethod
    def set_idle_timeout(self, seconds: int) -> None:
        """Set how long the server keeps this connection open while it sends nothing.

        Parameters:
            seconds: The idle time after which the server closes the connection.
        """

    @abc.abstractmethod
    def last_insert_id(self) -> int:
        """Return the automatic key this connection's last insert generated.

        Returns:
            The key.
        """

    @abc.abstractmethod
    def try_named_lock(self, name: str) -> bool:
        """Take a server-wide named lock for this connection's life, without waiting.

        Unlike `named_lock`, the lock is not released when a body ends: the server frees
        it when this connection closes, however the process holding it ends.

        Parameters:
            name: The lock's name, from `opus_import.importdb.lock_name`.

        Returns:
            True if the lock was granted; False if another connection holds it.
        """

    @abc.abstractmethod
    def release_named_lock(self, name: str) -> None:
        """Free a lock `try_named_lock` took on this connection.

        Parameters:
            name: The lock's name.
        """

    @abc.abstractmethod
    def holds_named_lock(self, name: str) -> bool:
        """Return whether this connection holds a named lock.

        Parameters:
            name: The lock's name.

        Returns:
            True if this connection holds it; False if no connection or another does.
        """

    @abc.abstractmethod
    def named_lock_holder(self, name: str) -> int | None:
        """Return the server's id of the connection holding a named lock, or None.

        Parameters:
            name: The lock's name.

        Returns:
            The holding connection's id, which ``KILL`` takes; None when the lock is
            free, which it is once its holder's connection has closed.
        """

    @abc.abstractmethod
    def carry_over_sessions(self, source_schema: str) -> CarriedOver:
        """Replace this schema's sessions and cart rows with another schema's.

        One transaction: ``django_session`` and ``cart`` are emptied first, so running it
        again gives the same result, and a failure leaves them as they were. The source's
        unexpired sessions that own a cart row are copied, then each source cart row
        whose observation (by OPUS ID) and session are both in this schema, with this
        schema's ``obs_general_id``; a cart row's own id is not copied. A source that is
        this schema is refused before anything is written, since emptying this schema's
        tables would empty the source.

        Parameters:
            source_schema: The schema to copy from, on the same server; not this one.

        Returns:
            The sessions and cart rows copied, and the cart rows the source held.
        """

    @abc.abstractmethod
    def set_next_id(self, table_name: str, next_id: int) -> None:
        """Make the next row a table's auto-increment key hands out take a given id.

        Parameters:
            table_name: The table, whose primary key is an auto-increment column.
            next_id: The id the next row is given.
        """

    @abc.abstractmethod
    def insert_row(self, table_name: str, row: DBRow) -> None:
        """Insert one row.

        Parameters:
            table_name: The table.
            row: The values to write, keyed by column name.
        """

    @abc.abstractmethod
    def upsert_row(self, table_name: str, key_name: str, row: DBRow) -> None:
        """Insert one row, or update it if its key is already present.

        Parameters:
            table_name: The table.
            key_name: The column identifying the row, which is written on an insert but
                never assigned on an update.
            row: The values to write, keyed by column name.
        """

    @abc.abstractmethod
    def delete_rows(
        self,
        table_name: str,
        where: str | None = None,
        where_params: Sequence[Any] | None = None,
        *,
        all_rows: bool = False,
    ) -> None:
        """Delete the rows a WHERE clause selects, or every row when asked to.

        Parameters:
            table_name: The table.
            where: The WHERE clause. Any value it compares against must be a `%s`
                placeholder, never text.
            where_params: The parameters that clause's placeholders consume.
            all_rows: True to delete every row, which is the only way to; ``where`` must
                then be None.
        """

    @abc.abstractmethod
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

        The rows go whose `join_column` equals the `parent_column` of a parent row the
        clause selects; the parent rows stay.

        Parameters:
            table_name: The table rows are deleted from.
            join_column: Its column naming a parent row.
            parent_table: The parent table.
            parent_column: The parent's column `join_column` holds.
            where: The WHERE clause selecting parent rows. It names the parent's columns
                qualified by `JOINED_PARENT_ALIAS`, each part quoted by
                `quote_identifier`; any value it compares against must be a `%s`
                placeholder, never text.
            where_params: The parameters that clause's placeholders consume.
        """

    @abc.abstractmethod
    def general_select(
        self, cmd: str, param_list: Sequence[Any] | None = None
    ) -> Sequence[ResultRow]:
        """Run a query the caller assembled and return every row.

        Parameters:
            cmd: Everything after the SELECT keyword.
            param_list: The parameters that query's placeholders consume.

        Returns:
            One tuple per row, in the order the query named its columns.
        """

    @abc.abstractmethod
    def stream_select(
        self, cmd: str, param_list: Sequence[Any] | None = None
    ) -> Iterator[ResultRow]:
        """Run a query the caller assembled and yield its rows as the server sends them.

        Parameters:
            cmd: Everything after the SELECT keyword.
            param_list: The parameters that query's placeholders consume.

        Yields:
            One tuple per row, in the order the query named its columns. The caller
            reads every row before it issues another statement on this connection.
        """

    @abc.abstractmethod
    def list_junction_mismatches(
        self,
        table_name: str,
        column: str,
        junction: str,
        observation_column: str,
        first_id: int | None = None,
    ) -> tuple[int, int | None]:
        """Compare a ``mult_list`` column's lists with its junction table's rows.

        An observation disagrees when an id of its list has no junction row, or a junction
        row names an id its list lacks (`opus_import.list_junctions`).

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
        """

    @abc.abstractmethod
    def find_column_max(self, table_name: str, column_name: str) -> Any:
        """Return the largest value in a column.

        Parameters:
            table_name: The table.
            column_name: The column to take the maximum of.

        Returns:
            The maximum, or None if the table has no rows.
        """

    # A step that writes its own query (`general_select`, or a WHERE clause) takes from
    # the methods below each part of it whose form differs by brand. Each returns SQL text
    # holding the caller's expression as it was given: a quoted column, qualified or not.

    def count_nulls(
        self, columns: Sequence[str], source: str, param_list: Sequence[Any] | None = None
    ) -> list[int]:
        """Count the NULLs of several columns over the rows one query selects, in one scan.

        Parameters:
            columns: The columns, each as the query names it, quoted
                (`quote_identifier`).
            source: Everything after the FROM keyword: the table, and any join and WHERE
                clause. Any value it compares against must be a `%s` placeholder.
            param_list: The values of those placeholders.

        Returns:
            How many selected rows hold NULL in each column, in the order of `columns`;
            0 for each when no row is selected.
        """
        counts = ', '.join(self._null_count(column) for column in columns)
        (row,) = self.general_select(f'{counts} FROM {source}', param_list)
        return [0 if count is None else int(count) for count in row]

    @abc.abstractmethod
    def _null_count(self, column: str) -> str:
        """Return the aggregate `count_nulls` counts one column's NULLs with.

        Parameters:
            column: The column, quoted.

        Returns:
            The aggregate: a count, or NULL when no row is selected.
        """

    @abc.abstractmethod
    def value_or_null_text(self, column: str, field_type: str) -> str:
        """Return a number column's value as text, ``NULL`` for NULL.

        ``MIN`` and ``MAX`` over it count a NULL as one more value, so that they differ
        exactly when the rows hold more than one value, NULL included, and order the
        values as text, punctuation before digits before letters. A ``real4`` is written
        to 6 significant digits, so two values that agree to 6 digits are one; a
        ``real8`` with the fewest digits that name it; an integer as it is. A ``real4``
        from 1e-10 to below 1e12 and a ``real8`` from 1e-15 to below 1e15 have the same
        text on every brand; outside those ranges MySQL writes a value with an exponent,
        which PostgreSQL's text never has.

        Parameters:
            column: The column, quoted.
            field_type: Its type as its table schema names it, such as ``real4``.

        Returns:
            The expression.
        """

    @abc.abstractmethod
    def null_safe_equal(self, column: str) -> str:
        """Return the test that a column equals a value, NULL equalling NULL.

        Parameters:
            column: The column, quoted.

        Returns:
            The condition, with one `%s` placeholder, the value.
        """

    @abc.abstractmethod
    def like_ignoring_case(self, column: str) -> str:
        """Return the test that a text column matches a ``LIKE`` pattern, ignoring case.

        The pattern's ``%`` and ``_`` match as ``LIKE``'s do, and a backslash escapes the
        character after it. The brands agree where the pattern and the values are ASCII;
        where either holds a letter outside ASCII, MySQL's collation of a free-text
        column ignores its accents and PostgreSQL's comparison does not.

        Parameters:
            column: The column, quoted.

        Returns:
            The condition, with one `%s` placeholder, the pattern.
        """

    def in_values_condition(self, column: str, values: Sequence[Any]) -> tuple[str, list[Any]]:
        """Return the test that a column holds one of a list of values, and its parameters.

        ``<column> IN (%s,...)``, a placeholder per value, unless the brand binds the
        list another way: one whose server limits how many parameters a statement binds
        binds it as one.

        Parameters:
            column: The column, quoted.
            values: The values; at least one.

        Returns:
            The condition, and the parameters its placeholders consume, in order.
        """
        return f'{column} IN ({",".join(["%s"] * len(values))})', list(values)

    @abc.abstractmethod
    def folded_text(self, column: str) -> str:
        """Return what an ASCII column is compared, grouped and ordered by, ignoring case.

        The column's schema gives it the ``ascii`` ``field_charset``. Two values are
        equal when they differ only in the case of their letters; values are ordered as
        their upper case is, byte by byte, so that ``_`` sorts after every letter.

        Parameters:
            column: The column, quoted.

        Returns:
            The expression.
        """

    @abc.abstractmethod
    def repeated_values_query(self, column: str, source: str, condition: str) -> str:
        """Return the query for the values of an ASCII column more than one row holds.

        Values are compared as `folded_text` compares them. The query's one column is
        named `column` and holds, for each repeated value, the text one of its rows
        holds.

        Parameters:
            column: The column, quoted and unqualified.
            source: The table, quoted, and its alias, if any.
            condition: The WHERE clause selecting the rows compared, with `%s`
                placeholders.

        Returns:
            The query, beginning with SELECT; it takes the condition's parameters.
        """

    @abc.abstractmethod
    def largest_integer(self, table_name: str, column_name: str) -> int:
        """Return the largest value an integer column of a packaged table can hold.

        Parameters:
            table_name: A table whose schema the package ships.
            column_name: One of its integer columns.

        Returns:
            The largest value of the column's type on this brand.

        Raises:
            ImportDBError: If the package ships no schema for the table, or the table has
                no integer column of that name.
        """
