"""The tables of the schema: what it holds, and creating, dropping and renaming them.

`ImportDBCatalog` is the layer of `opus_import.importdb.super.ImportDBSuper` that owns
the schema's tables. It keeps the two caches every brand needs -- the names of the
schema's tables, read once, and each table's columns, read once per table and forgotten
whenever a definition changes -- and it owns the walk from an OPUS table schema to a
table: it reads the schema into a neutral `opus_import.importdb.definition.TableDefinition`,
chooses the keys the table is created with, and hands both to the brand to render.

A table's statistics are recomputed in two ways. `ImportDBCatalog.analyze_table`
recomputes them alone, for a step that reads them next; `ImportDBCatalog.settle_table`,
which the finishing step ``--analyze-tables`` runs on each table it covers, settles the
table for reading: its statistics, and whatever housekeeping the brand's reads depend
on.

A read-only run sends no statement that changes a table: each is logged, with a
``[SIM]`` marker on the line that says what it did. A table the run would have created
or renamed is not added to the name cache, so a later read does not expect a table the
run never made; a table it would have dropped is taken out of the cache, as a real
run's is, so that a step which drops a table and creates it again is shown doing both.

A brand renders the statements and reads the server's catalog through the hooks this
class declares; it never walks a schema or touches the caches itself.
"""

from __future__ import annotations

import abc
from typing import TYPE_CHECKING

from opus_import import generations
from opus_import.importdb.connection import ImportDBConnection
from opus_import.importdb.definition import table_definition
from opus_import.importdb.errors import ImportDBError
from opus_import.table_keys import create_time_keys, is_key_filtered_table

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from opus_import.importdb.definition import TableDefinition
    from opus_import.importdb.super import SchemaColumn
    from opus_import.table_keys import TableKey


class ImportDBCatalog(ImportDBConnection):
    """The schema's tables: their names and columns, cached, and the DDL that changes them."""

    def table_names(
        self, prefix: str | list[str] | tuple[str, ...] | None = None
    ) -> Collection[str]:
        """Return the names of the tables in the schema.

        The names are read from the server once (`_read_table_names`) and cached, so a run
        that creates and drops tables through this instance never re-queries for them.
        ``obs_general``'s base table is named ``obs_general``
        (`opus_import.generations.logical_table_name`).

        Parameters:
            prefix: One prefix, or several, that a name must start with; None for every
                name.

        Returns:
            The matching table names, sorted. That order is part of the contract, because
            a caller handing out row ids while iterating this would otherwise produce a
            different database on a different machine. Every path returns a new list.
        """
        with self._operation('table_names'):
            if self._table_names is None:
                # Table names are case-insensitive on some operating systems, and the
                # server returns them in its own case; table_exists matches without case.
                self._table_names = {
                    generations.logical_table_name(name) for name in self._read_table_names()
                }

        # Sorted, because the cache is a set filled from a query with no ORDER BY, so
        # its iteration order depends on both the hash seed and the order the server
        # happened to return rows in. A caller that hands out row ids in this order --
        # `do_param_info` does -- would otherwise give the same database different ids on
        # different machines, which is a difference nothing else can explain.
        ret_names = sorted(self._table_names)

        if prefix is None:
            return ret_names

        if isinstance(prefix, (list, tuple)):
            ret_list: list[str] = []
            for name in ret_names:
                for p in prefix:
                    if name.startswith(p):
                        ret_list.append(name)
                        break
            return ret_list

        return [x for x in ret_names if x.startswith(prefix)]

    def forget_table_names(self) -> None:
        """Read the table names from the server again, replacing the cached ones.

        Another process can create a table after the names were read, which the cache
        would not show.
        """
        self._table_names = None
        self.table_names()

    def table_exists(self, table_name: str) -> bool:
        """Return whether a table exists in the schema.

        Parameters:
            table_name: The table.

        Returns:
            True if a table of that name exists, matched without regard to case, because
            table names are case-sensitive on some operating systems and not others.
        """
        with self._operation('table_exists'):
            table_names = [x.lower() for x in self.table_names()]
        return table_name.lower() in table_names

    def table_info(self, table_name: str) -> list[SchemaColumn]:
        """Return the columns of a table as the server currently defines them.

        The answer is read once per table (`_read_columns`) and cached, and the cache is
        discarded whenever a table is created, dropped, renamed or altered through this
        instance.

        Parameters:
            table_name: The table.

        Returns:
            One dictionary per column, in the table's column order, as `_read_columns`
            describes it. A table the server does not have produces no columns rather
            than an error. This is the cached list itself, so a caller that reorders or
            edits it changes what every later call returns.
        """
        if table_name in self._table_info_cache:
            return self._table_info_cache[table_name]
        with self._operation('table_info'):
            column_list = self._read_columns(table_name)
        self._table_info_cache[table_name] = column_list
        return column_list

    def create_table(
        self,
        table_name: str,
        schema: Sequence[SchemaColumn],
        ignore_if_exists: bool = True,
    ) -> bool:
        """Create a new table from the given OPUS table schema.

        The schema is read into a `opus_import.importdb.definition.TableDefinition`, which
        the brand renders (`_create_table_statement`). The table carries every key its
        schema declares, except an observation or mult table, which carries only the keys
        a load needs (`opus_import.table_keys.create_time_keys`); finalization adds the
        rest. Creating ``obs_general`` creates its view too (`create_obs_general_view`),
        and a schema whose ``obs_general`` table has no view is given one.

        Parameters:
            table_name: The table.
            schema: The column definitions, as `opus_import.import_util` read them from
                the packaged JSON schema.
            ignore_if_exists: True to leave an existing table alone.

        Returns:
            True if the statement ran, False if this connection already knew the table
            and ``ignore_if_exists`` was True. With ``ignore_if_exists`` the statement
            leaves alone a table another process created meanwhile.

        Raises:
            ImportDBError: If the server rejects the statement.
            ValueError: If the schema cannot be read as a definition.
            NotImplementedError: If a column has a type the brand has no rendering for.
        """
        with self._operation('create_table'):
            if ignore_if_exists and self.table_exists(table_name):
                if table_name == generations.OBS_GENERAL_VIEW and self._obs_general_type() is None:
                    # The base table is there but not its view, as when the view's
                    # statement failed after the table's: create it, as for a new table.
                    self.create_obs_general_view(schema)
                return False

            definition = table_definition(table_name, schema)
            keys = (
                create_time_keys(table_name, schema)
                if is_key_filtered_table(table_name)
                else list(definition.keys)
            )
            # Another process importing into the schema may create the table between
            # the check above and this statement, so leaving it alone is the server's
            # decision, not the cache's.
            cmd = self._create_table_statement(definition, keys, if_not_exists=ignore_if_exists)
            self._run(cmd, failure=f'Failed to create table "{table_name}"', mutates=True)

            simulated = '[SIM] ' if self.read_only else ''
            self.logger.log('debug', f'{simulated}Created table "{table_name}"')
            if not self.read_only:
                # A read-only run created nothing, so the cache does not claim it did:
                # a later read of the table would expect it to be there.
                assert self._table_names is not None
                self._table_names.add(table_name)

            self._table_info_cache.clear()

        if table_name == generations.OBS_GENERAL_VIEW:
            self.create_obs_general_view(schema)
        return True

    def drop_table(self, table_name: str, ignore_if_not_exists: bool = True) -> None:
        """Delete the given table if it exists.

        Parameters:
            table_name: The table.
            ignore_if_not_exists: True to do nothing when the table is absent.

        Raises:
            ImportDBError: If the table is absent and ``ignore_if_not_exists`` is False,
                or the server rejects the statement.
        """
        with self._operation('drop_table'):
            # table_exists caches the table names, which we need below for read_only
            if not self.table_exists(table_name):
                if ignore_if_not_exists:
                    self.logger.log('debug', f'drop_table "{table_name}" - no table found')
                else:
                    self._log_failure(f'Attempted to drop table "{table_name}" that doesn\'t exist')
                    raise ImportDBError()
            else:
                cmd = self._drop_table_statement(table_name)
                self._run(cmd, failure=f'Failed in drop_table on "{table_name}"', mutates=True)

                simulated = '[SIM] ' if self.read_only else ''
                self.logger.log('debug', f'{simulated}Dropped table "{table_name}"')

                # The constructor fills the cache and `forget_table_names` refills it at
                # once, so it is a set from the moment the instance exists; the None is
                # only the load-once sentinel.
                assert self._table_names is not None
                if table_name in self._table_names:
                    self._table_names.remove(table_name)
                else:
                    assert table_name.lower() in self._table_names, table_name
                    self._table_names.remove(table_name.lower())

            self._table_info_cache.clear()

    def rename_tables_atomically(
        self,
        renames: Sequence[tuple[str, str]],
        *,
        schemas: Mapping[str, Sequence[SchemaColumn]],
        lock_wait_timeout_s: int,
        attempts: int,
    ) -> None:
        """Rename several tables in one statement, which takes effect all at once or not at all.

        A reader sees every table under its old name or every table under its new one,
        never a mixture and never a moment with a name missing. The renames apply in
        order, so a pair may name a table an earlier pair just freed. Each attempt waits
        at most ``lock_wait_timeout_s`` for the tables' locks, which a reader's open
        transaction holds (`_execute_waiting_for_locks`). A brand that names a table's
        indexes, constraints and other objects after the table renames them with it, by
        the table schema each table was created from.

        Parameters:
            renames: ``(from, to)`` table names, in the order they apply.
            schemas: Each renamed table's schema, by the name it is renamed from. Only the
                names a schema gives enter a rename, so a schema whose foreign keys
                reference another table of the same set under another name serves.
            lock_wait_timeout_s: How long one attempt waits for the tables' locks.
            attempts: How many times to try before the wait is a failure.

        Raises:
            ImportDBError: If the server rejects the statement, or every attempt timed out.
            ValueError: If ``attempts`` is less than 1, or the brand needs a schema
                ``schemas`` lacks, before anything is changed.
        """
        if attempts < 1:
            raise ValueError(f'attempts must be at least 1, not {attempts}')
        with self._operation('rename_tables_atomically'):
            cmd = self._rename_tables_statement(renames, schemas)
            if self.read_only:
                self._execute(cmd, mutates=True)
                self.logger.log('debug', f'[SIM] Renamed tables: {cmd}')
                return

            self._execute_waiting_for_locks(
                cmd, 'RENAME TABLE', lock_wait_timeout_s=lock_wait_timeout_s, attempts=attempts
            )

            self.logger.log('debug', f'Renamed tables: {cmd}')
            assert self._table_names is not None
            for old, new in renames:
                if old in self._table_names:
                    self._table_names.remove(old)
                else:
                    self._table_names.remove(old.lower())
                self._table_names.add(new)
            self._table_info_cache.clear()

    def run_ddl(self, cmd: str) -> None:
        """Run one statement that changes a table's definition.

        Parameters:
            cmd: The statement, which carries no parameters.

        Raises:
            ImportDBError: If the server rejects it.
        """
        with self._operation('run_ddl'):
            self._run(cmd, failure=f'Failed in "{cmd}"', mutates=True)
            self._table_info_cache.clear()

    def analyze_table(self, table_name: str) -> None:
        """Recompute a table's key distribution statistics.

        Parameters:
            table_name: The table.

        Raises:
            ImportDBError: If the server rejects the statement.
        """
        with self._operation('analyze_table'):
            cmd = self._analyze_table_statement(table_name)
            self._run(cmd, failure=f'Failed to analyze table "{table_name}"', mutates=True)

            simulated = '[SIM] ' if self.read_only else ''
            self.logger.log('debug', f'{simulated}Analyzed table "{table_name}"')

    def settle_table(self, table_name: str) -> None:
        """Settle a table for reading, once the import has finished writing it.

        A settled table has statistics that count its rows, and whatever housekeeping the
        brand's reads depend on has been done on it (`_settle_table`). It is what the
        finishing step ``--analyze-tables`` does to each table it covers; `analyze_table`
        is what a step that goes on to use the table's statistics itself runs. A table is
        settled outside a transaction, since each brand's statements end or refuse one.

        Parameters:
            table_name: The table.

        Raises:
            ImportDBError: If the server rejects a statement, or a transaction is open on
                this connection, before anything is sent.
        """
        if self._in_transaction:
            raise ImportDBError(
                f'Table "{table_name}" is settled outside a transaction, and one is open'
            )
        with self._operation('settle_table'):
            self._settle_table(table_name)

            simulated = '[SIM] ' if self.read_only else ''
            self.logger.log('debug', f'{simulated}Settled table "{table_name}"')

    @abc.abstractmethod
    def _read_table_names(self) -> list[str]:
        """Return the names of the schema's base tables, as the server has them.

        Returns:
            The names, in any order; views are not tables here.
        """

    @abc.abstractmethod
    def _read_columns(self, table_name: str) -> list[SchemaColumn]:
        """Return a table's columns as the server defines them.

        Parameters:
            table_name: The table.

        Returns:
            One dictionary per column, in the table's column order, each carrying
            ``field_name``, ``field_default``, ``field_notnull`` and the OPUS
            ``field_type`` the server's own type maps to, and ``field_charset`` when the
            column is in a character set a table schema may name; none for a table the
            server does not have.
        """

    @abc.abstractmethod
    def _create_table_statement(
        self, definition: TableDefinition, keys: Sequence[TableKey], *, if_not_exists: bool
    ) -> str:
        """Return the statement that creates a table.

        Parameters:
            definition: The table, its columns and named constraints in order.
            keys: The keys the table is created with, in order.
            if_not_exists: True to leave alone a table of that name the server already
                has.

        Returns:
            The statement, which carries no parameters.

        Raises:
            NotImplementedError: If a column has a type or a character set the brand has
                no rendering for.
        """

    @abc.abstractmethod
    def _drop_table_statement(self, table_name: str) -> str:
        """Return the statement that drops a table, after anything that must go first.

        Parameters:
            table_name: The table, which exists.

        Returns:
            The statement.
        """

    @abc.abstractmethod
    def _rename_tables_statement(
        self,
        renames: Sequence[tuple[str, str]],
        schemas: Mapping[str, Sequence[SchemaColumn]],
    ) -> str:
        """Return the one statement that applies several renames at once.

        Parameters:
            renames: ``(from, to)`` table names, in the order they apply.
            schemas: Each renamed table's schema, by the name it is renamed from.

        Returns:
            The statement, which may be several statements the server runs as one
            transaction.

        Raises:
            ValueError: If the brand needs a schema ``schemas`` lacks.
        """

    @abc.abstractmethod
    def _execute_waiting_for_locks(
        self, cmd: str, what: str, *, lock_wait_timeout_s: int, attempts: int
    ) -> None:
        """Run a DDL statement with a bounded wait for the locks it needs, retried.

        Parameters:
            cmd: The statement.
            what: What the log and the failure call it.
            lock_wait_timeout_s: How long one attempt waits for the locks.
            attempts: How many times to try before the wait is a failure, at least 1.
        """

    @abc.abstractmethod
    def _analyze_table_statement(self, table_name: str) -> str:
        """Return the statement that recomputes a table's statistics.

        Parameters:
            table_name: The table.

        Returns:
            The statement.
        """

    @abc.abstractmethod
    def _settle_table(self, table_name: str) -> None:
        """Send what settles a table for reading: its statistics and the brand's housekeeping.

        A read-only run logs each statement and sends none.

        Parameters:
            table_name: The table.

        Raises:
            ImportDBError: If the server rejects a statement, logged.
        """

    @abc.abstractmethod
    def _obs_general_type(self) -> str | None:
        """Return what ``obs_general`` is, in the brand's catalog's words, or None if absent."""

    @abc.abstractmethod
    def create_obs_general_view(
        self,
        schema: Sequence[SchemaColumn],
        served: int | None = None,
        *,
        lock_wait_timeout_s: int | None = None,
        attempts: int = 1,
    ) -> None:
        """Create, or re-create, ``obs_general`` as the view of the served generation.

        Parameters:
            schema: ``obs_general``'s table schema.
            served: The served generation, when the view must hide the rows of others;
                None for a view of every row.
            lock_wait_timeout_s: How long one attempt waits for the view's lock, which
                every transaction that has read the view holds, or None for the
                session's own wait.
            attempts: How many times to try before a bounded wait is a failure.
        """

    @abc.abstractmethod
    def drop_obs_general_view(self) -> None:
        """Drop the ``obs_general`` view, if the schema has it."""
