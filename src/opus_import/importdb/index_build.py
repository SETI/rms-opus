"""Building keys on many tables at once, over sibling connections, within a space budget.

`ImportDBIndexBuild` is the layer of `opus_import.importdb.super.ImportDBSuper` that runs
the statements finalization adds keys with. `ImportDBIndexBuild.build_indexes` is the
same for every brand: it runs each table's statements in order on one connection, several
tables at once over sibling connections, each statement holding its estimated temporary
space from a shared budget while it runs. The brand turns a table's neutral key
descriptions (`opus_import.table_keys.TableKey`) into those statements -- which keys
share one, and what each is estimated to hold -- reads the keys a schema already has, and
prepares and sizes a session for the builds. `key_label` names a statement's keys the
same way for every brand, so that the timings of two brands compare.
"""

from __future__ import annotations

import abc
import contextlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import TYPE_CHECKING

from opus_import.importdb.bulk_load import ImportDBBulkLoad
from opus_import.importdb.errors import ImportDBError

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from opus_import.importdb.super import SchemaColumn
    from opus_import.table_keys import TableKey


def key_label(keys: Sequence[TableKey]) -> str:
    """Return what a statement adds, as the log and ``--timing-json`` name it.

    Parameters:
        keys: The keys the statement adds, in order.

    Returns:
        The keys' descriptions, joined by ``+``.
    """
    return '+'.join(key.describe() for key in keys)


@dataclass(frozen=True)
class IndexStatement:
    """One statement that adds keys to one table, for `ImportDBIndexBuild.build_indexes`.

    Attributes:
        sql: The statement.
        label: What the statement adds, as the log and ``--timing-json`` name it.
        space_bytes: The server's estimated temporary space for the sort the statement
            runs, which a space budget counts against.
        sort_bytes: The estimated sort of the largest key the statement builds, which
            the connection sizes its sort memory to before running it; 0 for a statement
            that builds no index.
        key_count: How many indexes the statement builds, which the sort memory is
            shared among; 0 for a statement that builds none.
    """

    sql: str
    label: str
    space_bytes: int
    sort_bytes: int
    key_count: int


class _SpaceBudget:
    """Temporary space the index builds running at once share, in bytes.

    A statement takes its estimate from the budget before it runs and returns it after,
    waiting while the statements already running hold too much for it to fit. No
    statement's estimate exceeds the whole budget, which the caller checks, so a waiting
    statement always fits once the others finish.
    """

    def __init__(self, total: int | None) -> None:
        """Start with the whole budget free.

        Parameters:
            total: The budget, or None for no budget, under which nothing waits.
        """
        self._total = total
        self._free = total
        self._condition = threading.Condition()

    @contextlib.contextmanager
    def held(self, space_bytes: int) -> Iterator[None]:
        """Hold a statement's share of the budget while the body runs.

        Parameters:
            space_bytes: The statement's estimate.

        Yields:
            Nothing; the body runs holding the share.
        """
        if self._total is None:
            yield
            return
        with self._condition:
            assert self._free is not None
            self._condition.wait_for(lambda: self._free is not None and self._free >= space_bytes)
            self._free -= space_bytes
        try:
            yield
        finally:
            with self._condition:
                assert self._free is not None
                self._free += space_bytes
                self._condition.notify_all()


class ImportDBIndexBuild(ImportDBBulkLoad):
    """Key builds for several tables at once, and the brand's hooks that render and size them."""

    def build_indexes(
        self,
        table_to_statements: Mapping[str, Sequence[IndexStatement]],
        *,
        workers: int = 1,
        server_tmpdir: str | None = None,
        space_budget: int | None = None,
        serial: bool = False,
    ) -> dict[str, list[tuple[str, float]]]:
        """Run statements that add keys, different tables at once across sibling connections.

        Each table's statements run in order on one connection. Up to ``workers`` tables
        build at once, each over a sibling connection of its own (`open_sibling_connection`),
        unless ``serial`` asks for one table at a time on this connection. Every
        connection is prepared for the builds first (`_prepare_index_session`), and sizes
        its sort memory to each statement before running it (`_size_index_sort`). Under a
        space budget a statement waits until its estimate fits beside the statements
        already running. A failed statement stops its table's later statements; the
        other tables finish, and the failures are raised together once every table is
        done.

        Parameters:
            table_to_statements: Each table's statements, keyed by table name. A table
                with none is skipped.
            workers: The most tables that build at once; at least 1.
            server_tmpdir: The directory on the database server's host its sorts write
                to, or None to leave the server's setting.
            space_budget: The temporary space, in bytes, the statements running at once
                may hold together, or None for no budget. No statement's estimate may
                exceed it.
            serial: True to build one table at a time on this connection.

        Returns:
            Each table's statements, keyed by table, as ``(label, seconds)`` pairs in the
            order they ran, the table's own logged duration being their sum.

        Raises:
            ImportDBError: If any statement failed, naming every failure.
            ValueError: If ``workers`` is less than 1, or a statement's estimate exceeds
                the budget, before anything runs.
        """
        if workers < 1:
            raise ValueError(f'workers must be at least 1, not {workers}')
        tables = [table for table in sorted(table_to_statements) if table_to_statements[table]]
        if space_budget is not None:
            for table in tables:
                for statement in table_to_statements[table]:
                    if statement.space_bytes > space_budget:
                        raise ValueError(
                            f'{table}: {statement.label} needs an estimated '
                            f'{statement.space_bytes} bytes of temporary space, more than the '
                            f'{space_budget} available'
                        )
        budget = _SpaceBudget(space_budget)
        durations: dict[str, list[tuple[str, float]]] = {}
        failures: list[str] = []

        def build_table(db: ImportDBIndexBuild, table: str) -> list[tuple[str, float]]:
            """Run one table's statements in order on one connection.

            Parameters:
                db: The connection to run them on.
                table: The table.

            Returns:
                Each statement's label and seconds.
            """
            timed: list[tuple[str, float]] = []
            for statement in table_to_statements[table]:
                with budget.held(statement.space_bytes):
                    db._size_index_sort(statement.sort_bytes, statement.key_count)
                    started = time.perf_counter()
                    db.run_ddl(statement.sql)
                    timed.append((statement.label, time.perf_counter() - started))
            return timed

        def report(table: str, timed: list[tuple[str, float]]) -> None:
            """Record and log one finished table.

            Parameters:
                table: The table.
                timed: Its statements' labels and seconds.
            """
            durations[table] = timed
            self.logger.log(
                'info', f'  Built keys on "{table}" in {sum(s for _, s in timed):.2f} s'
            )

        if serial or workers == 1:
            self._prepare_index_session(1 if serial else workers, server_tmpdir)
            for table in tables:
                try:
                    report(table, build_table(self, table))
                except ImportDBError as e:
                    failures.append(f'{table}: {e}')
        else:
            local = threading.local()
            siblings: list[ImportDBIndexBuild] = []
            siblings_lock = threading.Lock()

            def build_on_sibling(table: str) -> list[tuple[str, float]]:
                """Run one table's statements on this thread's sibling connection.

                Parameters:
                    table: The table.

                Returns:
                    Each statement's label and seconds.
                """
                sibling = getattr(local, 'sibling', None)
                if sibling is None:
                    sibling = self.open_sibling_connection()
                    try:
                        sibling._prepare_index_session(workers, server_tmpdir)
                    except BaseException:
                        sibling.close()
                        raise
                    local.sibling = sibling
                    with siblings_lock:
                        siblings.append(sibling)
                return build_table(sibling, table)

            try:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = {pool.submit(build_on_sibling, table): table for table in tables}
                    for future in as_completed(futures):
                        table = futures[future]
                        try:
                            report(table, future.result())
                        except ImportDBError as e:
                            failures.append(f'{table}: {e}')
            finally:
                for sibling in siblings:
                    sibling.close()
        if failures:
            message = 'Building keys failed: ' + '; '.join(sorted(failures))
            self.logger.log('fatal', message)
            raise ImportDBError(message)
        return durations

    @abc.abstractmethod
    def _prepare_index_session(self, workers: int, server_tmpdir: str | None) -> None:
        """Set this connection's session up for building indexes.

        Parameters:
            workers: How many connections build at once, which the server's sort memory
                is divided among.
            server_tmpdir: The directory on the database server's host its sorts write
                to, or None to leave the server's setting.
        """

    @abc.abstractmethod
    def _size_index_sort(self, sort_bytes: int, key_count: int) -> None:
        """Size this connection's sort memory for the next statement that builds indexes.

        Parameters:
            sort_bytes: The estimated sort of the largest key the statement builds.
            key_count: How many indexes the statement builds.
        """

    @abc.abstractmethod
    def read_table_keys(self) -> dict[str, list[TableKey]]:
        """Return the keys every table in the schema has, as the server reports them.

        Returns:
            Each table's keys, keyed by table name; a table with no key is absent.
        """

    @abc.abstractmethod
    def add_keys_statements(
        self,
        table_name: str,
        schema: Sequence[SchemaColumn],
        keys: Sequence[TableKey],
        space_budget: int | None,
    ) -> list[IndexStatement]:
        """Return the statements that add a table's plain, unique or primary keys.

        Which keys share a statement is the brand's. Each statement carries its estimated
        space and sort, the number of indexes it builds, and `key_label` of its keys. A
        statement's estimate stays within the budget unless it adds one key whose own
        estimate exceeds it, which `build_indexes` refuses.

        Parameters:
            table_name: The table.
            schema: The table's schema, which gives its columns' types.
            keys: The keys to add, in order; no foreign key.
            space_budget: The temporary space the statements running at once may hold
                together, or None for none.

        Returns:
            The statements, to run in order.
        """

    @abc.abstractmethod
    def add_foreign_key_statement(self, table_name: str, key: TableKey) -> str:
        """Return one statement that adds a foreign key to a table.

        Parameters:
            table_name: The table.
            key: The foreign key.

        Returns:
            The statement.
        """

    @abc.abstractmethod
    def add_foreign_keys(self, statements: Sequence[IndexStatement]) -> list[tuple[str, float]]:
        """Add foreign keys one at a time.

        Whether a key is checked against the rows already there is the brand's: MySQL adds
        it unchecked and leaves orphans to the import's validation, PostgreSQL checks it.

        Parameters:
            statements: The statements, from `add_foreign_key_statement`.

        Returns:
            Each statement's label and seconds, in the order they ran.
        """

    @abc.abstractmethod
    def index_space_budget(self, server_tmpdir: str | None) -> int | None:
        """Return the temporary space the index builds running at once may hold together.

        Parameters:
            server_tmpdir: The directory on the database server's host its sorts write
                to, or None when none is configured.

        Returns:
            The budget in bytes, or None when there is none to enforce.
        """
